"""FastAPI entry point wired to the supported OperatorService path."""
from __future__ import annotations

import asyncio
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import Body, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from .adapters.external import build_external_services
from .adapters.fakes import FakeServices
from .adapters.inventory import contract_inventory
from .config import ConfigError, Settings
from .contracts.common import InboundEventType
from .contracts.events import InboundEvent, parse_owner_command
from .core.auth import UnauthorizedError
from .core.clock import DeterministicClock
from .model.approved import ApprovedChatModel, FallbackChatModel
from .model.scripted import ScriptedModel
from .persistence.async_db import CURRENT_SCHEMA_VERSION, AsyncDatabase
from .persistence.db import Database
from .simhours_mcp.frontdoor import SimHoursFrontDoor
from .simhours_mcp.server import build_mcp_server
from .simhours_mcp.signature import WebhookReplayStore, WebhookSignatureMiddleware
from .simhours_mcp.world_services import build_world_services
from .worker.scheduler import InternalScheduler
from .worker.service import CommandRejected, OperatorService

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class LocalEventInput(BaseModel):
    """Untrusted local market event body.

    ``source`` is adapter-supplied and therefore not accepted from the body;
    unknown fields are rejected before any model call or write.
    """

    model_config = ConfigDict(extra="forbid")

    event_id: NonEmptyStr | None = None
    external_event_id: NonEmptyStr
    type: InboundEventType
    received_at: datetime
    prospect_id: str | None = None
    contact_id: str | None = None
    thread_id: str | None = None
    subject: str | None = None
    text: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    schema_version: Literal["1"] = "1"

    @field_validator("received_at")
    @classmethod
    def _require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("received_at must be timezone-aware")
        return value


def create_app(
    settings: Settings | None = None,
    *,
    clock=None,
    services: FakeServices | None = None,
    model: ScriptedModel | None = None,
) -> FastAPI:
    if settings is None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="operator-agent-"))
        settings = Settings(
            db_path=tmp_dir / "operator.sqlite",
            artifact_dir=tmp_dir / "artifacts",
        )
    settings.ensure_dirs()
    if (
        not settings.offline
        and not settings.webhook_secret
        and not settings.allow_unsigned
    ):
        raise ConfigError(
            "non-local profile requires OPERATOR_WEBHOOK_SECRET "
            "(or OPERATOR_ALLOW_UNSIGNED=1 for local testing)"
        )
    if services is None:
        if getattr(settings, "use_world_mcp", False):
            services = build_world_services(settings, clock=clock)
        elif settings.offline:
            services = FakeServices(clock or DeterministicClock())
        else:
            services = build_external_services(settings, clock=clock)
    sync_clock = getattr(services, "sync_clock", None)
    if callable(sync_clock):
        try:
            sync_clock()
        except Exception as exc:
            if not settings.offline:
                raise ConfigError(f"market clock sync failed: {type(exc).__name__}") from exc
    if model is None:
        if not settings.offline and settings.model_provider == "approved":
            if not settings.model_api_key:
                raise ConfigError(
                    "approved model provider requires OPERATOR_MODEL_API_KEY"
                )
            primary = ApprovedChatModel(
                base_url=settings.model_base_url,
                api_key=settings.model_api_key,
                model_name=settings.model_name,
                timeout=settings.model_timeout_seconds,
                retry_budget_seconds=settings.model_retry_budget_seconds,
                input_usd_per_1k=settings.model_input_usd_per_1k,
                output_usd_per_1k=settings.model_output_usd_per_1k,
            )
            if settings.model_fallback_name:
                backup = ApprovedChatModel(
                    base_url=settings.model_fallback_base_url or primary.base_url,
                    api_key=settings.model_fallback_api_key or settings.model_api_key,
                    model_name=settings.model_fallback_name,
                    timeout=settings.model_timeout_seconds,
                    retry_budget_seconds=settings.model_retry_budget_seconds,
                    input_usd_per_1k=settings.model_input_usd_per_1k,
                    output_usd_per_1k=settings.model_output_usd_per_1k,
                )
                model = FallbackChatModel(primary=primary, backup=backup)
            else:
                model = primary
        else:
            model = ScriptedModel(model_name=settings.model_name)

    db = Database(settings.db_path)
    db.migrate()
    async_db = AsyncDatabase(settings.db_path)
    service = OperatorService(db=db, services=services, model=model, settings=settings)
    try:
        service.restore_market_clock()
    except Exception:
        pass
    frontdoor = SimHoursFrontDoor(service=service, settings=settings)
    scheduler = InternalScheduler(service=service, frontdoor=frontdoor, settings=settings)
    mcp_server = build_mcp_server(frontdoor)
    mcp_starlette = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        host="0.0.0.0",
    )
    signed_mcp_app = WebhookSignatureMiddleware(
        mcp_starlette,
        secret=settings.webhook_secret,
        store=WebhookReplayStore(db),
    )

    async def _scheduler_loop(runner: InternalScheduler) -> None:
        while not runner._stop.is_set():
            await asyncio.sleep(runner.interval)
            if runner._stop.is_set():
                break
            try:
                await asyncio.to_thread(runner.run_once)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.ensure_dirs()
        await asyncio.to_thread(db.migrate)
        try:
            await asyncio.to_thread(frontdoor.reconnect_persisted_session)
        except Exception:
            pass
        scheduler_task = None
        if scheduler.enabled:
            try:
                await asyncio.to_thread(scheduler.startup_recovery)
            except Exception:
                pass
            scheduler_task = asyncio.create_task(_scheduler_loop(scheduler))
        mcp_lifespan = mcp_starlette.router.lifespan_context(mcp_starlette)
        await mcp_lifespan.__aenter__()
        try:
            yield
        finally:
            try:
                scheduler.close()
            except Exception:
                pass
            if scheduler_task is not None:
                scheduler_task.cancel()
                try:
                    await scheduler_task
                except (asyncio.CancelledError, Exception):
                    pass
            try:
                frontdoor.close()
            except Exception:
                pass
            try:
                service.close()
            except Exception:
                pass
            for closeable in (services, model):
                close_fn = getattr(closeable, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
            db.close()
            await async_db.close()
            try:
                await mcp_lifespan.__aexit__(None, None, None)
            except Exception:
                pass

    app = FastAPI(title="Operator Agent", lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.async_db = async_db
    app.state.services = services
    app.state.model = model
    app.state.service = service
    app.state.frontdoor = frontdoor
    app.state.scheduler = scheduler
    app.state.mcp_server = mcp_server

    def _require_local_profile() -> None:
        if settings.profile != "local":
            raise HTTPException(
                status_code=404,
                detail="local routes are disabled outside the local profile",
            )

    def _require_credential(authorization: str | None) -> str:
        if not authorization or not authorization.strip():
            raise HTTPException(status_code=401, detail="missing credential")
        return authorization

    def _require_owner(authorization: str | None) -> Any:
        credential = _require_credential(authorization)
        try:
            principal = app.state.service.auth.authenticate_command(credential)
        except UnauthorizedError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        if principal.role != "owner":
            raise HTTPException(status_code=403, detail="owner credential required")
        return principal

    @app.middleware("http")
    async def _guard_local_routes(request, call_next):
        path = request.url.path
        if path.startswith("/local/"):
            try:
                _require_local_profile()
                authorization = request.headers.get("authorization")
                if path == "/local/events":
                    credential = _require_credential(authorization)
                    if not app.state.service.auth.verify_event_source(credential):
                        raise HTTPException(status_code=401, detail="invalid source token")
                elif path in {"/local/approvals", "/local/actions"}:
                    _require_owner(authorization)
                elif path == "/local/owner/commands":
                    credential = _require_credential(authorization)
                    try:
                        app.state.service.auth.authenticate_command(credential)
                    except UnauthorizedError as exc:
                        raise HTTPException(status_code=401, detail=str(exc)) from exc
            except HTTPException as exc:
                return JSONResponse(
                    status_code=exc.status_code, content={"detail": exc.detail}
                )
        return await call_next(request)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "profile": settings.profile}

    @app.get("/contract")
    @app.get("/v1/contract")
    async def contract() -> dict[str, Any]:
        return {
            "service": "operator-agent",
            "profile": settings.profile,
            "inventory": contract_inventory(settings.profile),
        }

    @app.get("/ready")
    async def ready():
        try:
            version = await app.state.async_db.schema_version()
        except Exception as exc:  # noqa: BLE001 - readiness reports unavailability
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "detail": type(exc).__name__},
            )
        if version < CURRENT_SCHEMA_VERSION:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "schema_version": version},
            )
        return {"status": "ready", "schema_version": version}

    @app.post("/local/events", status_code=202)
    async def accept_local_event(
        payload: LocalEventInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_local_profile()
        credential = _require_credential(authorization)
        event = InboundEvent(
            event_id=payload.event_id or f"evt-{uuid4()}",
            source="local_market",
            external_event_id=payload.external_event_id,
            type=payload.type,
            received_at=payload.received_at,
            prospect_id=payload.prospect_id,
            contact_id=payload.contact_id,
            thread_id=payload.thread_id,
            subject=payload.subject,
            text=payload.text,
            metadata=payload.metadata,
            schema_version=payload.schema_version,
        )
        try:
            result = await asyncio.to_thread(
                app.state.service.ingest_event, event, credential
            )
        except UnauthorizedError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        processing = None
        if settings.auto_process:
            processing = await asyncio.to_thread(app.state.service.run_until_idle)
        return {
            "status": result.get("status"),
            "event_id": result.get("event_id", event.event_id),
            "type": result.get("type", event.type.value),
            "work_item_id": result.get("work_item_id"),
            "result": result,
            "processing": processing,
        }

    @app.post("/local/owner/commands")
    async def submit_owner_command_endpoint(
        payload: dict[str, Any] = Body(...),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_local_profile()
        try:
            command = parse_owner_command(payload)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "loc": ".".join(str(part) for part in err.get("loc", [])),
                        "msg": err.get("msg", ""),
                        "type": err.get("type", ""),
                    }
                    for err in exc.errors()[:10]
                ],
            ) from exc
        try:
            result = await asyncio.to_thread(
                app.state.service.submit_owner_command, command, authorization
            )
        except UnauthorizedError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except CommandRejected as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        processing = None
        if settings.auto_process and result.get("status") != "rejected":
            processing = await asyncio.to_thread(app.state.service.run_until_idle)
        return {
            "status": result.get("status"),
            "result": result,
            "processing": processing,
        }

    @app.get("/local/approvals")
    async def list_approvals(
        status: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        _require_local_profile()
        _require_owner(authorization)
        sql = (
            "SELECT ap.approval_id AS approval_id, ap.action_id AS action_id, ap.status AS status, "
            "ap.revision AS revision, ap.payload_hash AS payload_hash, "
            "ap.registry_version AS registry_version, ap.recipient AS recipient, "
            "ap.price_credits AS price_credits, ap.product_id AS product_id, "
            "ap.expires_at AS expires_at, o.action_type AS action_type, "
            "COALESCE(ap.operation_id, o.operation_id) AS operation_id, "
            "o.prospect_id AS prospect_id, o.rendered_payload AS body "
            "FROM approvals ap LEFT JOIN outbox_actions o ON o.action_id = ap.action_id "
        )
        params: list[Any] = []
        if status:
            sql += "WHERE ap.status = ? "
            params.append(status)
        sql += "ORDER BY ap.requested_at, ap.rowid"
        try:
            return await app.state.async_db.fetch_all(sql, params)
        except Exception as exc:  # noqa: BLE001 - database unavailable
            raise HTTPException(
                status_code=503, detail=f"database unavailable: {type(exc).__name__}"
            ) from exc

    @app.get("/local/actions")
    async def list_actions(
        status: str | None = Query(default=None),
        prospect_id: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        _require_local_profile()
        _require_owner(authorization)
        sql = (
            "SELECT action_id, action_type, status, operation_id, outbox_key, prospect_id, "
            "contact_id, approval_id, receipt_id, attempt_id, held_reason, policy_tier, "
            "payload_hash, registry_version, price_credits, rendered_payload AS body "
            "FROM outbox_actions"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if prospect_id:
            clauses.append("prospect_id = ?")
            params.append(prospect_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at, rowid"
        try:
            return await app.state.async_db.fetch_all(sql, params)
        except Exception as exc:  # noqa: BLE001 - database unavailable
            raise HTTPException(
                status_code=503, detail=f"database unavailable: {type(exc).__name__}"
            ) from exc

    # MCP front door mounted last at /mcp (streamable HTTP); existing routes
    # above take precedence.  Signature middleware wraps only the MCP app.
    app.mount("/", signed_mcp_app)
    return app
