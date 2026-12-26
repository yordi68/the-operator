"""Sim Hours Operator-contract front door: sessions, deliver, status, stop."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from .. import __version__
from ..contracts.common import TraceKind, ensure_utc
from ..contracts.events import (
    ApproveActionCommand,
    InboundEvent,
    RejectApprovalCommand,
    UpdatePriceCommand,
    UpdateRuleCommand,
)
from ..core.auth import UnauthorizedError
from ..persistence.db import iso, parse_iso
from ..worker.service import CommandRejected
from . import event_parsing as parsing
from . import world_mapping as mapping
from .market_agent import MARKET_MARKER_TOOLS, ChatClient, MarketAgent
from .world_client import WorldClient, WorldMCPTransport, save_tools_snapshot

CONTRACT_NAME = "operator"
CONTRACT_VERSION = "1"
DELIVERY_KINDS = (
    "tick",
    "mail.received",
    "approval.decided",
    "owner.changed",
    "call.updated",
    "delivery.updated",
)
OPEN_ACTION_STATUSES = (
    "pending_approval",
    "eligible",
    "held",
    "attempted",
    "ambiguous",
)


def _truncate(value: str, limit: int = 2000) -> str:
    value = str(value)
    return value if len(value) <= limit else value[: limit - 3] + "..."


class SimHoursFrontDoor:
    """Implements the five Operator contract tools on top of OperatorService."""

    def __init__(
        self,
        *,
        service: Any,
        settings: Any,
        deliver_timeout: float | None = None,
        world_timeout: float = 90.0,  # asking a simulated person is slow
    ) -> None:
        self.service = service
        self.db = service.db
        self.settings = settings
        timeout = float(
            deliver_timeout
            if deliver_timeout is not None
            else getattr(settings, "deliver_timeout_seconds", 60.0) or 60.0
        )
        self._deliver_timeout = max(0.1, min(timeout, 120.0))
        self._world_timeout = float(world_timeout)
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="simhours-deliver"
        )
        self._state_lock = threading.RLock()
        self._in_flight: dict[str, Future[Any]] = {}
        self._executing: set[str] = set()
        self._world_transport: WorldMCPTransport | None = None
        self._raw_tools: list[dict[str, Any]] = []
        self._known_tools: dict[str, dict[str, Any]] = {}
        self._world_stopped = False
        self._world_stop_control_version = 0
        self._closed = False
        self._market: MarketAgent | None = None
        # Replaceable in tests; returns None when no real model is configured.
        self.market_model_factory = self._build_market_model
        if hasattr(service.services, "set_trace_callback"):
            try:
                service.services.set_trace_callback(self._trace_callback)
            except Exception:  # noqa: BLE001
                pass
        if hasattr(service.services, "set_stop_check"):
            try:
                service.services.set_stop_check(self._world_writes_stopped)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ helpers
    def _trace_callback(self, kind: TraceKind | str, data: dict[str, Any]) -> None:
        try:
            self.service._trace_now(kind, data=data)
        except Exception:  # noqa: BLE001 - tracing must never break a request
            pass

    def _trace(self, event: str, **data: Any) -> None:
        kind = (
            TraceKind.ERROR
            if ("error" in event or "unavailable" in event)
            else TraceKind.INGRESS
        )
        self._trace_callback(kind, {"event": event, **data})

    def _world_writes_stopped(self) -> bool:
        """Gate world mutations on persisted control state.

        A local hard block set by ``stop`` stays closed until the owner's
        resume bumps the persisted control version; then it is cleared so
        sending resumes without a restart.
        """
        with self._state_lock:
            local_stopped = self._world_stopped
            stop_version = self._world_stop_control_version
        try:
            control = self.service._control()
        except Exception:  # noqa: BLE001 - unreadable control keeps writes blocked
            return bool(local_stopped)
        if bool(control.get("stopped")):
            return True
        if local_stopped:
            try:
                version = int(control.get("control_version") or 0)
            except Exception:  # noqa: BLE001
                return True
            if version > stop_version:
                with self._state_lock:
                    self._world_stopped = False
                    if hasattr(self.service.services, "unblock_writes"):
                        try:
                            self.service.services.unblock_writes()
                        except Exception:  # noqa: BLE001
                            pass
                return False
            return True
        return False

    def _advance_clock(self, virtual_now: Any, *, new_run: bool = False) -> datetime | None:
        parsed = parsing.parse_iso(virtual_now)
        if parsed is None:
            return None
        parsed = ensure_utc(parsed)
        clock = getattr(self.service, "clock", None) or getattr(
            self.service.services, "clock", None
        )
        if clock is None:
            result = parsed
        else:
            try:
                current = clock.now()
                if new_run and hasattr(clock, "set"):
                    result = clock.set(parsed)
                elif new_run and hasattr(clock, "_now"):
                    clock._now = result = parsed
                elif parsed <= current:
                    result = current
                elif hasattr(clock, "set_now"):
                    result = clock.set_now(parsed)
                elif hasattr(clock, "set"):
                    result = clock.set(parsed)
                elif hasattr(clock, "_now"):
                    clock._now = parsed
                    result = parsed
                else:
                    result = parsed
            except Exception:  # noqa: BLE001
                return None
        persist = getattr(self.service, "_persist_market_clock", None)
        if callable(persist) and result is not None:
            try:
                persist(result, replace=new_run)
            except Exception:  # noqa: BLE001 - audit clock persistence is best effort
                pass
        return result

    @staticmethod
    def _normalize_answer(
        event_id: str,
        status: str,
        summary: str | None = None,
        *,
        ack: Any = None,
        usage: Any = None,
    ) -> dict[str, Any]:
        if status not in {"handled", "deferred", "ignored", "accepted"}:
            status = "deferred"
        answer: dict[str, Any] = {
            "event_id": event_id,
            "status": status,
        }
        if ack is not None:
            answer["ack"] = ack
        if summary is not None:
            answer["summary"] = _truncate(summary)
        if usage is not None:
            answer["usage"] = usage
        return answer

    def close(self) -> None:
        self._closed = True
        try:
            self._executor.shutdown(wait=False, cancel_futures=False)
        except Exception:  # noqa: BLE001
            pass
        transport = self._world_transport
        self._world_transport = None
        if transport is not None:
            try:
                transport.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ describe
    def describe(self) -> dict[str, Any]:
        # Only the required fields: the optional ones (models, products,
        # capabilities) have undocumented types and failed Sim Hours'
        # output-schema check on 2026-12-25.
        return {
            "contract": CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "name": "operator-agent",
            "version": __version__,
        }

    def _lift_earlier_run_stop(self, run_id: str) -> None:
        """A Sim Hours ``stop`` ends that run; a new run must not inherit it.

        Only a stop that came through the ``stop`` tool is lifted. A stop the
        owner set any other way stays in force.
        """
        control = self.service._control()
        if not control.get("stopped"):
            return
        from_sim_hours = self.db.fetch_one(
            "SELECT 1 FROM simhours_stops WHERE reason=? LIMIT 1",
            (str(control.get("reason") or ""),),
        )
        if from_sim_hours is None:
            return
        self.service.resume(
            credential=self.settings.owner_token,
            reason=f"new run {run_id}",
            command_id=f"simhours-new-run:{run_id}",
        )
        self._trace("earlier_run_stop_lifted", run_id=run_id)

    # ------------------------------------------------------------------ start_session
    def start_session(
        self,
        *,
        run_id: str,
        client_name: str,
        brief: str,
        goal: Any,
        world: Any,
        virtual_now: str,
        owner_brief_id: str | None = None,
        products: Any = None,
        deadline_at: str | None = None,
    ) -> dict[str, Any]:
        run_id = str(run_id or "").strip()
        if not run_id or not str(client_name or "").strip() or not str(brief or "").strip():
            return {"accepted": False, "message": "invalid_session_fields"}
        if not isinstance(goal, dict) or not isinstance(world, dict):
            return {"accepted": False, "message": "invalid_goal_or_world"}
        mcp_url = str(world.get("mcp_url") or "").strip()
        operator_token = str(world.get("operator_token") or "").strip()
        if not mcp_url or not operator_token:
            return {"accepted": False, "message": "world_mcp_url_or_token_missing"}
        now_iso = iso(parsing.parse_iso(virtual_now) or self.service.clock.now())
        created_at = iso(self.service.clock.now())
        answer: dict[str, Any]
        is_new = False
        stored_existing: dict[str, Any] | None = None
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT first_answer, status, world_url, world_token "
                "FROM simhours_sessions WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if existing is not None:
                stored_existing = {
                    "first_answer": json.loads(existing["first_answer"]),
                    "status": str(existing["status"] or ""),
                    "world_url": str(existing["world_url"] or ""),
                    "world_token": str(existing["world_token"] or ""),
                }
            else:
                open_row = conn.execute(
                    "SELECT run_id FROM simhours_sessions WHERE status='open' "
                    "ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if open_row is not None and open_row["run_id"] != run_id:
                    answer = {
                        "accepted": False,
                        "message": f"run_already_open:{open_row['run_id']}",
                    }
                    conn.execute(
                        "INSERT INTO simhours_sessions(run_id, client_name, brief, goal, world_url, "
                        "world_token, world_expires_at, virtual_now, owner_brief_id, products, "
                        "deadline_at, status, first_answer, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            run_id,
                            str(client_name),
                            str(brief),
                            json.dumps(goal, sort_keys=True, default=str),
                            mcp_url,
                            operator_token,
                            str(world.get("expires_at") or ""),
                            now_iso,
                            owner_brief_id,
                            json.dumps(products, sort_keys=True, default=str)
                            if products is not None
                            else None,
                            deadline_at,
                            "rejected",
                            json.dumps(answer, sort_keys=True),
                            created_at,
                        ),
                    )
                    self._trace(
                        "start_session_rejected",
                        run_id=run_id,
                        reason="run_already_open",
                    )
                    return answer
                answer = {"accepted": True, "message": "session accepted"}
                conn.execute(
                    "INSERT INTO simhours_sessions(run_id, client_name, brief, goal, world_url, "
                    "world_token, world_expires_at, virtual_now, owner_brief_id, products, "
                    "deadline_at, status, first_answer, created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        str(client_name),
                        str(brief),
                        json.dumps(goal, sort_keys=True, default=str),
                        mcp_url,
                        operator_token,
                        str(world.get("expires_at") or ""),
                        now_iso,
                        owner_brief_id,
                        json.dumps(products, sort_keys=True, default=str)
                        if products is not None
                        else None,
                        deadline_at,
                        "open",
                        json.dumps(answer, sort_keys=True),
                        created_at,
                    ),
                )
                is_new = True
        if stored_existing is not None:
            # Same run_id returns the first answer without redoing session
            # effects. After a restart the in-memory world transport is gone;
            # rebind it from the persisted session so pending work can send.
            if (
                stored_existing["status"] == "open"
                and stored_existing["world_url"]
                and stored_existing["world_token"]
                and self._world_transport is None
            ):
                self._rebind_world_if_needed(
                    run_id,
                    stored_existing["world_url"],
                    stored_existing["world_token"],
                    source="start_session_repeat",
                )
            return stored_existing["first_answer"]
        if is_new:
            self._lift_earlier_run_stop(run_id)
            self._set_aside_earlier_events(run_id)
            self._advance_clock(virtual_now, new_run=True)  # each run has its own calendar
            self._trace(
                "start_session_accepted",
                run_id=run_id,
                client_name=str(client_name),
            )
            self._connect_world(run_id, mcp_url, operator_token)
            for wait in self.world_retry_waits:  # a gateway error often passes at once
                if self._world_transport is not None:
                    break
                time.sleep(wait)
                self._connect_world(run_id, mcp_url, operator_token)
            if self._market is not None:
                self._begin_market()
                return answer
            if self._world_transport is None and self.market_model_factory() is not None:
                return answer  # a market run: the next event tries the world again
            try:
                self.service.apply_session_brief(
                    run_id, brief, goal, products, owner_brief_id
                )
            except Exception as exc:  # noqa: BLE001 - session still accepted
                self._trace(
                    "session_brief_error",
                    run_id=run_id,
                    error_type=type(exc).__name__,
                )
            self._discover_prospects(run_id, brief, goal, products)
        return answer

    world_retry_waits: tuple[float, ...] = (1.0, 3.0)

    def _begin_market(self) -> None:
        try:
            self._market.brief_owners()
        except Exception as exc:  # noqa: BLE001 - outreach still runs
            self._trace("market_owner_brief_error", error_type=type(exc).__name__)
        self._executor.submit(self._kickoff_market)

    def _market_world_missing(self) -> bool:
        """Reconnect a market run whose world never answered. True while it still has not."""
        if self._world_transport is not None:
            return False
        row = self.db.fetch_one(
            "SELECT run_id, world_url, world_token FROM simhours_sessions "
            "WHERE status IN ('open','stopped') ORDER BY rowid DESC LIMIT 1"
        )
        if row is None or not row["world_url"] or self.market_model_factory() is None:
            return False
        with self._state_lock:
            if self._world_transport is None and not self._closed:
                self._connect_world(str(row["run_id"]), str(row["world_url"]), str(row["world_token"]))
                if self._market is not None:
                    self._begin_market()
        return self._world_transport is None

    def _rebind_world_if_needed(
        self, run_id: str, mcp_url: str, operator_token: str, *, source: str
    ) -> None:
        with self._state_lock:
            if self._world_transport is not None or self._closed:
                return
            self._connect_world(run_id, mcp_url, operator_token)
            self._trace(
                "world_rebound",
                run_id=run_id,
                source=source,
                connected=self._world_transport is not None,
            )

    def reconnect_persisted_session(self) -> bool:
        """Rebind the world for the open persisted session after a restart.

        Reads the world URL and token only from the local session row and
        never traces either value.
        """
        try:
            row = self.db.fetch_one(
                "SELECT run_id, world_url, world_token, brief, goal, products, owner_brief_id "
                "FROM simhours_sessions WHERE status IN ('open','stopped') "
                "ORDER BY rowid DESC LIMIT 1"
            )
        except Exception:  # noqa: BLE001 - startup degrades to no world binding
            return False
        if row is None:
            return False
        run_id = str(row["run_id"] or "")
        url = str(row["world_url"] or "")
        token = str(row["world_token"] or "")
        if not run_id or not url or not token:
            return False
        self._rebind_world_if_needed(run_id, url, token, source="startup")
        if self._market is not None:
            return True
        try:
            goal_value = json.loads(row["goal"] or "{}")
            products_value = (
                json.loads(row["products"]) if row["products"] is not None else None
            )
            self.service.apply_session_brief(
                run_id,
                row["brief"] or "",
                goal_value,
                products_value,
                row["owner_brief_id"],
            )
        except Exception:  # noqa: BLE001 - brief loading never blocks reconnect
            pass
        return self._world_transport is not None

    def _connect_world(self, run_id: str, mcp_url: str, operator_token: str) -> None:
        transport: WorldMCPTransport | None = None
        try:
            transport = WorldMCPTransport(
                mcp_url, operator_token, timeout=self._world_timeout
            )
            tools = transport.list_tools()
            self._raw_tools = list(tools)
            self._known_tools = {
                str(tool.get("name")): tool
                for tool in tools
                if isinstance(tool, dict) and tool.get("name")
            }
            path = save_tools_snapshot(
                self.settings.artifact_dir, run_id, mcp_url, tools
            )
            self._world_transport = transport
            if hasattr(self.service.services, "bind_world"):
                self.service.services.bind_world(transport, tools)
            self._trace(
                "world_tools_learned",
                run_id=run_id,
                tool_count=len(tools),
                tool_names=sorted(self._known_tools),
                snapshot_path=str(path),
            )
            self._start_market(run_id, transport, tools)
        except Exception as exc:  # noqa: BLE001 - session remains accepted
            if transport is not None:
                try:
                    transport.close()
                except Exception:  # noqa: BLE001
                    pass
            self._raw_tools = []
            self._known_tools = {}
            self._world_transport = None
            if hasattr(self.service.services, "bind_world"):
                try:
                    self.service.services.bind_world(None, None)
                except Exception:  # noqa: BLE001
                    pass
            self._trace(
                "world_tools_unavailable",
                run_id=run_id,
                error_type=type(exc).__name__,
            )

    def _set_aside_earlier_events(self, run_id: str) -> None:
        """Every run numbers its events from the start, so earlier ones step aside."""
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE simhours_delivered_events SET event_id='before:' || ? || ':' || event_id, "
                "status='done' WHERE event_id NOT LIKE 'before:%'",
                (run_id,),
            )

    # ------------------------------------------------------------------ market agent
    def _build_market_model(self) -> Any:
        key = getattr(self.settings, "model_api_key", None)
        url = getattr(self.settings, "model_base_url", None)
        if not key or not url:
            return None
        return ChatClient(url, key, self.settings.model_name)

    def _start_market(self, run_id: str, transport: Any, tools: list[dict[str, Any]]) -> None:
        self._market = None
        if not MARKET_MARKER_TOOLS <= set(self._known_tools):
            return
        model = self.market_model_factory()
        row = self.db.fetch_one(
            "SELECT client_name, brief, goal FROM simhours_sessions WHERE run_id=?", (run_id,)
        )
        if model is None or row is None:
            self._trace("market_agent_unavailable", run_id=run_id)
            return
        settings = self.settings
        self._market = MarketAgent(
            db=self.db,
            clock=self.service.clock,
            transport=transport,
            tools=tools,
            model=model,
            is_stopped=self.service.is_stopped,
            trace=self._trace_callback,
            limits=(
                float(getattr(settings, "spend_total_usd", None) or 20.0),
                float(getattr(settings, "spend_daily_usd", None) or 10.0),
                float(getattr(settings, "spend_agent_daily_usd", None) or 5.0),
            ),
            prices_per_1k=(
                float(getattr(settings, "model_input_usd_per_1k", None) or 0.003),
                float(getattr(settings, "model_output_usd_per_1k", None) or 0.015),
            ),
            run_id=run_id,
            client_name=str(row["client_name"]),
            brief=str(row["brief"]),
            goal=str(row["goal"]),
        )

    def _kickoff_market(self) -> None:
        try:
            summary = self._market.kickoff() if self._market is not None else ""
            self._trace("market_kickoff_done", summary=summary)
        except Exception as exc:  # noqa: BLE001 - the next tick retries
            self._trace("market_kickoff_error", error_type=type(exc).__name__, error=str(exc)[:300])

    # ------------------------------------------------------------------ discovery
    def _discover_prospects(
        self, run_id: str, brief: str, goal: dict[str, Any], products: Any
    ) -> None:
        client = getattr(self.service.services, "world_client", None)
        if not isinstance(client, WorldClient):
            client = WorldClient(
                tool_map=getattr(self.settings, "world_tools", None) or None,
                trace_callback=self._trace_callback,
            )
            client.bind(self._world_transport, self._raw_tools)
        if not client.tool_available("prospects_list"):
            self._trace(
                "prospect_discovery_unavailable",
                run_id=run_id,
                reason="no_read_tool_identified",
                logical_key="prospects_list",
                available_tools=sorted(client.known_tools),
            )
            return
        try:
            raw = client.call(
                "prospects_list", mapping.build_prospects_list_args(), purpose="read"
            )
            items = mapping.parse_prospects(raw)
        except Exception as exc:  # noqa: BLE001
            self._trace(
                "prospect_discovery_error",
                run_id=run_id,
                error_type=type(exc).__name__,
            )
            return
        if not items:
            self._trace(
                "prospect_discovery_empty",
                run_id=run_id,
                reason="read_tool_returned_no_prospects",
                tool=client.resolved_tool_name("prospects_list"),
            )
            return
        registered: list[str] = []
        skipped = 0
        for item in items:
            try:
                prospect_id = (
                    item.get("prospect_id")
                    or item.get("prospectId")
                    or item.get("id")
                )
                company = (
                    item.get("company")
                    or item.get("name")
                    or item.get("organization")
                    or item.get("team_name")
                )
                if not prospect_id or not company:
                    skipped += 1
                    continue
                contacts = self._normalize_contacts(item)
                if not contacts:
                    skipped += 1
                    continue
                prospect = {
                    "prospect_id": str(prospect_id),
                    "company": str(company),
                }
                for key, value in item.items():
                    if key in {
                        "contacts",
                        "people",
                        "stakeholders",
                        "prospect_id",
                        "prospectId",
                        "id",
                        "company",
                    }:
                        continue
                    prospect[key] = value
                prospect.setdefault("primary_contact_id", contacts[0]["contact_id"])
                result = self.service.add_prospect(prospect, contacts, enqueue=True)
                registered.append(str(result.get("prospect_id", prospect_id)))
            except Exception:  # noqa: BLE001
                skipped += 1
        self._trace(
            "prospect_discovery_completed",
            run_id=run_id,
            tool=client.resolved_tool_name("prospects_list"),
            registered=registered[:100],
            registered_count=len(registered),
            skipped=skipped,
        )

    @staticmethod
    def _normalize_contacts(item: dict[str, Any]) -> list[dict[str, Any]]:
        raw_contacts = None
        for key in ("contacts", "people", "stakeholders"):
            value = item.get(key)
            if isinstance(value, list):
                raw_contacts = value
                break
            if isinstance(value, dict):
                raw_contacts = [value]
                break
        if not raw_contacts:
            flat: dict[str, Any] = {}
            cid = (
                item.get("primary_contact_id")
                or item.get("contact_id")
                or item.get("contactId")
            )
            email = item.get("contact_email") or item.get("contactEmail") or item.get("email")
            name = item.get("contact_name") or item.get("contactName")
            role = item.get("contact_role") or item.get("contactRole")
            if cid or email:
                if cid:
                    flat["contact_id"] = cid
                if email:
                    flat["email"] = email
                if name:
                    flat["name"] = name
                if role:
                    flat["role"] = role
                raw_contacts = [flat]
        normalized: list[dict[str, Any]] = []
        for raw in raw_contacts or []:
            if not isinstance(raw, dict):
                continue
            cid = raw.get("contact_id") or raw.get("contactId") or raw.get("id") or raw.get("email")
            if not cid:
                continue
            contact: dict[str, Any] = {"contact_id": str(cid)}
            for key in ("name", "role", "email", "consent"):
                if raw.get(key) not in (None, ""):
                    contact[key] = raw[key]
            contact.setdefault("name", str(contact.get("email") or cid))
            normalized.append(contact)
        return normalized

    # ------------------------------------------------------------------ deliver
    def deliver(
        self,
        *,
        event_id: str,
        kind: str,
        virtual_now: str,
        payload: Any = None,
    ) -> dict[str, Any]:
        event_id = str(event_id or "").strip()
        kind = str(kind or "").strip()
        if not event_id or not kind:
            return self._normalize_answer(event_id, "ignored", "invalid_event")
        if not isinstance(payload, dict):
            payload = {} if payload is None else {"value": payload}
        now_iso = iso(self.service.clock.now())
        existing = None
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM simhours_delivered_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if existing is not None:
                if existing["status"] == "done":
                    if existing["first_answer"]:
                        return json.loads(existing["first_answer"])
                    if existing["response"]:
                        return json.loads(existing["response"])
                    return self._normalize_answer(
                        event_id, "accepted", "event already completed"
                    )
                existing = dict(existing)
            else:
                conn.execute(
                    "INSERT INTO simhours_delivered_events(event_id, kind, virtual_now, payload, "
                    "status, created_at) VALUES(?,?,?,?, 'running', ?)",
                    (
                        event_id,
                        kind,
                        str(virtual_now) if virtual_now is not None else None,
                        json.dumps(payload, sort_keys=True, default=str),
                        now_iso,
                    ),
                )
        if existing is not None:
            # A stored row that is not done was left by a crash or a previous
            # process. Resume from the stored event data so recovery is
            # idempotent and uses the original payload.
            stored_kind = str(existing.get("kind") or kind)
            stored_virtual_now = existing.get("virtual_now")
            try:
                stored_payload = json.loads(existing.get("payload") or "{}")
            except Exception:  # noqa: BLE001
                stored_payload = {}
            if not isinstance(stored_payload, dict):
                stored_payload = {}
            run_kind, run_virtual_now, run_payload = (
                stored_kind,
                stored_virtual_now,
                stored_payload,
            )
            recovering = True
            first_answer = existing.get("first_answer")
        else:
            run_kind, run_virtual_now, run_payload = kind, virtual_now, payload
            recovering = False
            first_answer = None
        with self._state_lock:
            active_future = self._in_flight.get(event_id)
            in_flight = active_future is not None and not active_future.done()
            if in_flight or event_id in self._executing:
                if first_answer:
                    return json.loads(first_answer)
                return self._normalize_answer(
                    event_id, "accepted", "event already in progress"
                )
            future = self._executor.submit(
                self._run_delivery,
                event_id,
                run_kind,
                run_virtual_now,
                run_payload,
                recovering,
            )
            self._in_flight[event_id] = future
        future.add_done_callback(lambda f, eid=event_id: self._on_delivery_done(eid, f))
        try:
            answer = future.result(timeout=self._deliver_timeout)
            return answer
        except FutureTimeoutError:
            if future.done():
                try:
                    return future.result(timeout=0)
                except Exception:  # noqa: BLE001
                    pass
            answer = self._normalize_answer(
                event_id, "accepted", "work continues in background"
            )
            try:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE simhours_delivered_events SET first_answer=COALESCE(first_answer, ?) "
                        "WHERE event_id=?",
                        (json.dumps(answer, sort_keys=True), event_id),
                    )
            except Exception:  # noqa: BLE001
                pass
            return answer

    def _on_delivery_done(self, event_id: str, future: Future[Any]) -> None:
        with self._state_lock:
            if self._in_flight.get(event_id) is future:
                self._in_flight.pop(event_id, None)
        exc = future.exception() if not future.cancelled() else None
        if exc is not None:
            # Leave the stored delivery unfinished so redelivery retries it;
            # marking it done would strand a temporary failure for good.
            try:
                self._trace(
                    "delivery_worker_error",
                    event_id=event_id,
                    error_type=type(exc).__name__,
                )
            except Exception:  # noqa: BLE001
                pass

    def _run_delivery(
        self,
        event_id: str,
        kind: str,
        virtual_now: Any,
        payload: dict[str, Any],
        recovering: bool = False,
    ) -> dict[str, Any]:
        with self._state_lock:
            self._executing.add(event_id)
        try:
            row = self.db.fetch_one(
                "SELECT status, response, first_answer FROM simhours_delivered_events WHERE event_id=?",
                (event_id,),
            )
            if row is not None and row["status"] == "done":
                if row["response"]:
                    return json.loads(row["response"])
                if row["first_answer"]:
                    return json.loads(row["first_answer"])
            exception_deferred = False
            try:
                # Finish older interrupted deliveries before this one, so a
                # recovered change can never overwrite a newer one.
                recovered = (
                    []
                    if recovering
                    else self._recover_unfinished_events(exclude_event_id=event_id)
                )
                self._advance_clock(virtual_now)
                answer = self._handle_delivery(event_id, kind, virtual_now, payload)
                # The market agent asks for a retry when it recorded the event
                # but could not act on it yet (stop, spend limit, outage).
                exception_deferred = bool(answer.get("retry"))
                answer = self._normalize_answer(
                    event_id,
                    str(answer.get("status") or "deferred"),
                    answer.get("summary"),
                    ack=answer.get("ack"),
                    usage=answer.get("usage"),
                )
                if recovered and kind == "tick":
                    answer["summary"] = f"{answer.get('summary', '')} recovered={len(recovered)}".strip()
                if recovering and self._market is None:
                    # Complete any queued work or eligible outbound action left
                    # behind by the interrupted attempt. Re-running is idempotent.
                    self.service.run_until_idle()
            except Exception as exc:  # noqa: BLE001 - keep event retryable
                exception_deferred = True
                self._trace(
                    "deliver_error",
                    event_id=event_id,
                    kind=kind,
                    error_type=type(exc).__name__,
                )
                answer = self._normalize_answer(
                    event_id, "deferred", f"delivery error: {type(exc).__name__}; retryable"
                )
            if exception_deferred:
                # Do not mark the event done: a redelivery or tick retry must
                # be able to finish it, while ingest/dispatch stay idempotent.
                return answer
            try:
                now_iso = iso(self.service.clock.now())
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE simhours_delivered_events SET status='done', response=?, "
                        "first_answer=COALESCE(first_answer, ?), completed_at=? "
                        "WHERE event_id=? AND status != 'done'",
                        (
                            json.dumps(answer, sort_keys=True),
                            json.dumps(answer, sort_keys=True),
                            now_iso,
                            event_id,
                        ),
                    )
            except Exception:  # noqa: BLE001
                pass
            return answer
        finally:
            with self._state_lock:
                self._executing.discard(event_id)

    def recover_unfinished_events(self) -> list[dict[str, Any]]:
        """Public startup recovery entry for interrupted Sim Hours deliveries."""
        if self._market is not None:
            # Market events take minutes of model calls; never run them under
            # the scheduler's service lock, which ``stop`` also needs.
            self._executor.submit(self._recover_unfinished_events)
            return []
        return self._recover_unfinished_events()

    def _recover_unfinished_events(
        self, *, exclude_event_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Complete stored deliveries left running by a crashed process."""
        recovered: list[dict[str, Any]] = []
        try:
            rows = self.db.fetch_all(
                "SELECT * FROM simhours_delivered_events WHERE status != 'done' "
                "ORDER BY created_at, rowid"
            )
        except Exception:  # noqa: BLE001
            return recovered
        for row in rows:
            row_event_id = str(row["event_id"])
            if exclude_event_id and row_event_id == exclude_event_id:
                continue
            with self._state_lock:
                if row_event_id in self._executing:
                    continue
                active = self._in_flight.get(row_event_id)
                if active is not None and not active.done():
                    continue
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:  # noqa: BLE001
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            try:
                recovered.append(
                    self._run_delivery(
                        row_event_id,
                        str(row["kind"]),
                        row["virtual_now"],
                        payload,
                        recovering=True,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self._trace(
                    "delivery_recovery_error",
                    event_id=row_event_id,
                    error_type=type(exc).__name__,
                )
        return recovered

    def _handle_delivery(
        self, event_id: str, kind: str, virtual_now: Any, payload: dict[str, Any]
    ) -> dict[str, Any]:
        self._trace("deliver_received", event_id=event_id, kind=kind)
        if self._market is None and self._market_world_missing():
            return {"status": "deferred", "retry": True, "summary": "world not reachable yet; will retry"}
        if self._market is not None:
            return self._market.handle(event_id, kind, payload)
        if kind == "tick":
            if parsing.parse_iso(virtual_now) is None:
                return {"status": "deferred", "summary": "missing_or_invalid_virtual_now"}
            lock = getattr(self.service, "_lock", None)
            if lock is not None:
                with lock:
                    heartbeat = self.service.heartbeat_tick()
                    if heartbeat.get("stopped"):
                        return {
                            "status": "handled",
                            "summary": "operator stopped; heartbeat made no model calls",
                        }
                    processing = self.service.run_until_idle()
            else:
                heartbeat = self.service.heartbeat_tick()
                if heartbeat.get("stopped"):
                    return {
                        "status": "handled",
                        "summary": "operator stopped; heartbeat made no model calls",
                    }
                processing = self.service.run_until_idle()
            summary = (
                f"heartbeat={json.dumps(heartbeat, sort_keys=True)} "
                f"processed={processing.get('processed', 0)} "
                f"dispatched={processing.get('dispatched', 0)}"
            )
            return {"status": "handled", "summary": summary}
        if kind == "mail.received":
            return self._handle_mail(event_id, virtual_now, payload)
        if kind == "approval.decided":
            return self._handle_approval(event_id, payload)
        if kind == "owner.changed":
            return self._handle_owner_changed(event_id, payload)
        if kind == "call.updated":
            return self._handle_call_updated(event_id, payload)
        if kind == "delivery.updated":
            return self._handle_delivery_updated(event_id, payload)
        return {"status": "ignored", "summary": f"unknown_event_kind:{kind}"}

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        in_flight: list[str] = []
        try:
            with self._state_lock:
                for eid, future in list(self._in_flight.items()):
                    if not future.done():
                        in_flight.append(eid)
                    else:
                        self._in_flight.pop(eid, None)
        except Exception:  # noqa: BLE001
            in_flight = []
        stopped = False
        try:
            row = self.db.fetch_one("SELECT stopped FROM control WHERE id=1")
            stopped = bool(row and row["stopped"])
        except Exception:  # noqa: BLE001
            stopped = self._world_stopped
        if stopped:
            state = "stopped"
        elif in_flight:
            state = "working"
        else:
            state = "idle"
        result: dict[str, Any] = {"state": state}
        if in_flight:
            result["in_flight"] = in_flight
        return result

    # ------------------------------------------------------------------ stop
    def stop(
        self,
        *,
        stop_id: str,
        reason: str,
        virtual_now: str,
    ) -> dict[str, Any]:
        stop_id = str(stop_id or "").strip()
        if not stop_id:
            return {"stopped": True, "open_actions": self._open_action_count()}
        # Sim Hours reuses stop ids, so each one belongs to the run it arrived in.
        run = self.db.fetch_one(
            "SELECT run_id FROM simhours_sessions WHERE status IN ('open','stopped') "
            "ORDER BY rowid DESC LIMIT 1"
        )
        key = f"{run['run_id']}:{stop_id}" if run else stop_id
        # A replayed stop changes nothing, even after the owner has resumed.
        seen = self.db.fetch_one("SELECT first_answer FROM simhours_stops WHERE stop_id=?", (key,))
        if seen is not None and seen["first_answer"]:
            return json.loads(seen["first_answer"])
        try:
            current_version = int(self.service._control().get("control_version") or 0)
        except Exception:  # noqa: BLE001
            current_version = self._world_stop_control_version
        with self._state_lock:
            self._world_stopped = True
            self._world_stop_control_version = current_version
        if hasattr(self.service.services, "block_writes"):
            try:
                self.service.services.block_writes()
            except Exception:  # noqa: BLE001
                pass
        claimed = False
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT first_answer FROM simhours_stops WHERE stop_id=?", (key,)
            ).fetchone()
            if existing is not None:
                if existing["first_answer"]:
                    return json.loads(existing["first_answer"])
            else:
                conn.execute(
                    "INSERT INTO simhours_stops(stop_id, reason, virtual_now, first_answer, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (
                        key,
                        str(reason or ""),
                        str(virtual_now) if virtual_now is not None else None,
                        "",
                        iso(self.service.clock.now()),
                    ),
                )
                claimed = True
        if not claimed:
            for _ in range(100):
                row = self.db.fetch_one(
                    "SELECT first_answer FROM simhours_stops WHERE stop_id=?", (key,)
                )
                if row is not None and row["first_answer"]:
                    return json.loads(row["first_answer"])
                if self.service.is_stopped():
                    break
                import time as _time

                _time.sleep(0.02)
            return {
                "stopped": bool(self.service.is_stopped()),
                "open_actions": self._open_action_count(),
            }
        self._advance_clock(virtual_now)
        stopped = False
        try:
            result = self.service.stop(
                credential=self.settings.owner_token,
                reason=str(reason or ""),
                command_id=f"simhours-stop:{key}",
            )
            stopped = bool(result.get("stopped", True))
        except Exception as exc:  # noqa: BLE001
            self._trace("stop_control_error", stop_id=stop_id, error_type=type(exc).__name__)
            try:
                stopped = bool(self.service.is_stopped())
            except Exception:  # noqa: BLE001
                stopped = True
        open_actions = self._open_action_count()
        answer = {"stopped": stopped, "open_actions": max(0, open_actions)}
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE simhours_stops SET first_answer=? WHERE stop_id=?",
                (json.dumps(answer, sort_keys=True), key),
            )
            conn.execute(
                "UPDATE simhours_sessions SET status='stopped' WHERE status='open'"
            )
        self._trace(
            "stop_applied",
            stop_id=stop_id,
            stopped=stopped,
            open_actions=answer["open_actions"],
        )
        return answer

    def _open_action_count(self) -> int:
        try:
            row = self.db.fetch_one(
                "SELECT COUNT(*) AS c FROM outbox_actions WHERE status IN (?,?,?,?,?)",
                OPEN_ACTION_STATUSES,
            )
            return int(row["c"]) if row else 0
        except Exception:  # noqa: BLE001
            return 0

    # ------------------------------------------------------------------ mail.received
    def _handle_mail(
        self, event_id: str, virtual_now: Any, payload: dict[str, Any]
    ) -> dict[str, Any]:
        fields = parsing.extract_mail_fields(payload)
        contact_row = None
        if fields["contact_id"]:
            contact_row = self.db.fetch_one(
                "SELECT * FROM contacts WHERE contact_id=?", (fields["contact_id"],)
            )
        if contact_row is None and fields["email"]:
            contact_row = self.db.fetch_one(
                "SELECT * FROM contacts WHERE lower(email)=lower(?) LIMIT 1",
                (fields["email"],),
            )
        if contact_row is None:
            if fields["contact_id"] or fields["email"]:
                return {
                    "status": "deferred",
                    "summary": "mail payload contact not found; raw payload saved",
                }
            return {
                "status": "deferred",
                "summary": "mail payload missing contact_id/email; raw payload saved",
            }
        if not fields["text"] and not fields["subject"]:
            return {
                "status": "deferred",
                "summary": "mail payload missing text/subject; raw payload saved",
            }
        contact_id = str(contact_row["contact_id"])
        prospect_id = str(fields["prospect_id"] or contact_row["prospect_id"])
        received_at = (
            fields["received_at"]
            or parsing.parse_iso(virtual_now)
            or self.service.clock.now()
        )
        metadata = dict(fields["metadata"])
        metadata["simhours_event_id"] = event_id
        metadata["simhours_kind"] = "mail.received"
        try:
            event = InboundEvent(
                event_id=f"simhours-{event_id}",
                source="simhours_mcp",
                external_event_id=event_id,
                type=fields["type"],
                received_at=ensure_utc(received_at),
                prospect_id=prospect_id,
                contact_id=contact_id,
                thread_id=fields["thread_id"],
                subject=fields["subject"],
                text=fields["text"],
                metadata=metadata,
            )
        except ValidationError as exc:
            self._trace(
                "mail_payload_invalid", event_id=event_id, error_type=type(exc).__name__
            )
            return {
                "status": "deferred",
                "summary": "mail payload failed event validation; raw payload saved",
            }
        result = self.service.ingest_event(event, None)
        ingest_status = result.get("status")
        if ingest_status == "quarantined":
            return {
                "status": "deferred",
                "summary": f"mail quarantined: {result.get('reason', 'unknown')}",
            }
        if ingest_status == "deduplicated":
            # The event was already recorded; still drain any work left queued
            # by an interrupted delivery so recovery completes exactly once.
            processing = self.service.run_until_idle()
            return {
                "status": "handled",
                "summary": (
                    f"mail deduplicated for contact {contact_id}; "
                    f"processed={processing.get('processed', 0)} "
                    f"dispatched={processing.get('dispatched', 0)}"
                ),
            }
        processing = self.service.run_until_idle()
        return {
            "status": "handled",
            "summary": (
                f"mail ingested ({ingest_status}) for contact {contact_id}; "
                f"processed={processing.get('processed', 0)} "
                f"dispatched={processing.get('dispatched', 0)}"
            ),
        }

    # ------------------------------------------------------------------ approval.decided
    def _approval_id_for_reference(self, reference: str) -> str | None:
        """Map a world notification / request reference back to a local approval id."""
        reference = str(reference or "").strip()
        if not reference:
            return None
        try:
            row = self.db.fetch_one(
                "SELECT approval_id FROM approval_requests "
                "WHERE provider_ref=? OR request_key=? OR operation_id=? ORDER BY rowid DESC LIMIT 1",
                (reference, reference, reference),
            )
        except Exception:  # noqa: BLE001 - older databases may lack this table
            row = None
        if row is not None and row["approval_id"]:
            return str(row["approval_id"])
        queries = (
            (
                "SELECT o.payload AS payload FROM receipts r "
                "JOIN outbox_actions o ON o.action_id = r.action_id "
                "WHERE r.provider_ref = ? AND o.action_type = 'approval_request' "
                "ORDER BY r.received_at DESC, r.rowid DESC LIMIT 1",
            ),
            (
                "SELECT o.payload AS payload FROM attempts a "
                "JOIN outbox_actions o ON o.action_id = a.action_id "
                "WHERE a.provider_key = ? AND o.action_type = 'approval_request' "
                "ORDER BY a.started_at DESC, a.rowid DESC LIMIT 1",
            ),
            (
                "SELECT payload FROM outbox_actions WHERE action_type = 'approval_request' "
                "AND (operation_id = ? OR outbox_key = ?) ORDER BY rowid DESC LIMIT 1",
            ),
        )
        for (sql,) in queries:
            try:
                if sql.count("?") == 2:
                    row = self.db.fetch_one(sql, (reference, reference))
                else:
                    row = self.db.fetch_one(sql, (reference,))
            except Exception:  # noqa: BLE001 - unreadable mapping is not a match
                row = None
            if row is None:
                continue
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:  # noqa: BLE001
                payload = {}
            if isinstance(payload, dict) and payload.get("approval_id"):
                return str(payload["approval_id"])
        return None

    def _resolve_approval_row(
        self, fields: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        direct = fields.get("approval_id")
        row = None
        if direct:
            found = self.db.fetch_one(
                "SELECT * FROM approvals WHERE approval_id=?", (direct,)
            )
            if found is not None:
                row = dict(found)
        refs = [
            value
            for value in (fields.get("notification_id"), fields.get("idempotency_key"))
            if value
        ]
        mapping_refs = list(refs)
        if direct:
            mapping_refs.append(direct)
        for ref in mapping_refs:
            mapped = self._approval_id_for_reference(ref)
            if mapped is None:
                continue
            if row is not None and mapped != row["approval_id"]:
                return None, "approval_binding_mismatch:approval_request_reference"
            if row is None:
                found = self.db.fetch_one(
                    "SELECT * FROM approvals WHERE approval_id=?", (mapped,)
                )
                if found is not None:
                    row = dict(found)
        if row is None and fields.get("action_id"):
            candidates = [
                dict(candidate)
                for candidate in self.db.fetch_all(
                    "SELECT * FROM approvals WHERE action_id=? AND status='pending' "
                    "ORDER BY requested_at DESC, rowid DESC",
                    (fields["action_id"],),
                )
            ]

            def _matches(candidate: dict[str, Any]) -> bool:
                if (
                    fields.get("payload_hash")
                    and fields["payload_hash"] != candidate.get("payload_hash")
                ):
                    return False
                if (
                    fields.get("registry_version") is not None
                    and fields["registry_version"] != str(candidate.get("registry_version") or "")
                ):
                    return False
                if fields.get("revision") is not None:
                    try:
                        if int(fields["revision"]) != int(candidate["revision"]):
                            return False
                    except (TypeError, ValueError):
                        return False
                return True

            filtered = [candidate for candidate in candidates if _matches(candidate)]
            if len(filtered) == 1:
                row = filtered[0]
            elif len(candidates) > 1:
                return None, "approval_binding_ambiguous"
        if row is None:
            return None, None
        # A direct id that is not the local approval id must still resolve to
        # the same local row through the stored request mapping.
        if direct and direct != row["approval_id"]:
            if self._approval_id_for_reference(direct) != row["approval_id"]:
                return None, "approval_binding_mismatch:approval_id"
        for ref in refs:
            mapped = self._approval_id_for_reference(ref)
            if mapped is not None and mapped != row["approval_id"]:
                return None, "approval_binding_mismatch:approval_request_reference"
        return row, None

    def _handle_approval(
        self, event_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        fields = parsing.extract_approval_fields(payload)
        approval, resolve_error = self._resolve_approval_row(fields)
        if resolve_error is not None:
            return {"status": "ignored", "summary": resolve_error}
        if approval is None:
            approval_id = fields["approval_id"]
            if not approval_id:
                if fields.get("notification_id") or fields.get("idempotency_key"):
                    return {
                        "status": "ignored",
                        "summary": "unknown_approval_request_reference",
                    }
                return {"status": "ignored", "summary": "missing_approval_id"}
            return {"status": "ignored", "summary": f"unknown_approval:{approval_id}"}
        approval_id = str(approval["approval_id"])
        decision = None
        if fields["approved"] is True:
            decision = "approved"
        elif fields["approved"] is False:
            decision = "rejected"
        elif fields["decision"]:
            raw_decision = fields["decision"].lower()
            if raw_decision in {"approved", "approve", "accepted", "accept", "yes", "true", "allow"}:
                decision = "approved"
            elif raw_decision in {
                "rejected",
                "reject",
                "denied",
                "deny",
                "declined",
                "decline",
                "no",
                "false",
            }:
                decision = "rejected"
        if decision is None:
            return {"status": "ignored", "summary": "unsupported_approval_decision"}
        if fields["payload_hash"] and fields["payload_hash"] != approval["payload_hash"]:
            return {"status": "ignored", "summary": "approval_binding_mismatch:payload_hash"}
        stored_version = str(approval.get("registry_version") or "")
        if (
            fields["registry_version"] is not None
            and fields["registry_version"] != stored_version
        ):
            return {"status": "ignored", "summary": "approval_binding_mismatch:registry_version"}
        if fields["revision"] is not None:
            try:
                requested_revision = int(fields["revision"])
            except (TypeError, ValueError):
                return {"status": "ignored", "summary": "approval_binding_mismatch:revision"}
            if requested_revision != int(approval["revision"]):
                return {"status": "ignored", "summary": "approval_binding_mismatch:revision"}
        if fields["action_id"] and fields["action_id"] != approval["action_id"]:
            return {"status": "ignored", "summary": "approval_binding_mismatch:action_id"}
        if approval["status"] != "pending":
            return {
                "status": "ignored",
                "summary": f"approval_not_pending:{approval['status']}",
            }
        now = self.service.clock.now()
        try:
            if decision == "approved":
                command = ApproveActionCommand(
                    command_id=f"simhours-approval:{event_id}",
                    issued_at=now,
                    approval_id=approval_id,
                    payload_hash=str(approval["payload_hash"]),
                    registry_version=stored_version,
                )
            else:
                command = RejectApprovalCommand(
                    command_id=f"simhours-approval:{event_id}",
                    issued_at=now,
                    approval_id=approval_id,
                    reason=fields["reason"] or "rejected_via_simhours",
                )
            result = self.service.submit_owner_command(
                command, self.settings.owner_token
            )
        except (CommandRejected, UnauthorizedError, ValidationError) as exc:
            self._trace(
                "approval_command_rejected",
                event_id=event_id,
                approval_id=approval_id,
                reason=str(exc)[:200],
            )
            return {
                "status": "ignored",
                "summary": f"approval command rejected: {str(exc)[:160]}",
            }
        processing = self.service.run_until_idle()
        return {
            "status": "handled",
            "summary": (
                f"approval {decision} for {approval_id} action {approval['action_id']} "
                f"(status={result.get('status')}); processed={processing.get('processed', 0)} "
                f"dispatched={processing.get('dispatched', 0)}"
            ),
        }

    # ------------------------------------------------------------------ owner.changed
    def _handle_owner_changed(
        self, event_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        changes = parsing.extract_owner_changes(payload)
        if not changes:
            return {"status": "ignored", "summary": "owner.changed has no changes"}
        now = self.service.clock.now()
        applied: list[str] = []
        rejected: list[str] = []
        unsupported = 0
        for index, item in enumerate(changes):
            lowered = {str(key).lower() for key in item.keys()}
            kind = str(
                parsing.find_value(item, ("type", "kind", "change_type", "change")) or ""
            ).lower()
            price_keys = {
                "price_credits",
                "new_price_credits",
                "price",
                "new_price",
                "list_price_credits",
            }
            rule_keys = {"rule_id", "rule_text", "rule"}
            use_rule = "rule" in kind or (
                bool(lowered & rule_keys) and not bool(lowered & price_keys)
            )
            use_price = "price" in kind or (
                bool(lowered & price_keys) and "product_id" in lowered
            )
            command = None
            label = ""
            if use_rule and not use_price:
                parsed = parsing.parse_rule_change(item)
                if parsed is not None:
                    label = f"rule:{parsed['rule_id']}"
                    try:
                        command = UpdateRuleCommand(
                            command_id=f"simhours-owner:{event_id}:{index}",
                            issued_at=now,
                            rule_id=parsed["rule_id"],
                            text=parsed["text"],
                            scope=parsed["scope"],
                            rationale=parsed["rationale"],
                        )
                    except ValidationError:
                        command = None
            elif use_price or (lowered & price_keys and "product_id" in lowered):
                parsed = parsing.parse_price_change(item)
                if parsed is not None:
                    label = f"price:{parsed['product_id']}"
                    try:
                        command = UpdatePriceCommand(
                            command_id=f"simhours-owner:{event_id}:{index}",
                            issued_at=now,
                            product_id=parsed["product_id"],
                            price_credits=parsed["price_credits"],
                            change_reason=parsed["change_reason"],
                        )
                    except ValidationError:
                        command = None
            else:
                rule = parsing.parse_rule_change(item)
                price = parsing.parse_price_change(item)
                if rule is not None:
                    label = f"rule:{rule['rule_id']}"
                    try:
                        command = UpdateRuleCommand(
                            command_id=f"simhours-owner:{event_id}:{index}",
                            issued_at=now,
                            rule_id=rule["rule_id"],
                            text=rule["text"],
                            scope=rule["scope"],
                            rationale=rule["rationale"],
                        )
                    except ValidationError:
                        command = None
                elif price is not None:
                    label = f"price:{price['product_id']}"
                    try:
                        command = UpdatePriceCommand(
                            command_id=f"simhours-owner:{event_id}:{index}",
                            issued_at=now,
                            product_id=price["product_id"],
                            price_credits=price["price_credits"],
                            change_reason=price["change_reason"],
                        )
                    except ValidationError:
                        command = None
            if command is None:
                unsupported += 1
                continue
            try:
                self.service.submit_owner_command(command, self.settings.owner_token)
                applied.append(label)
            except (CommandRejected, UnauthorizedError, ValidationError) as exc:
                rejected.append(f"{label}:{str(exc)[:80]}")
        if not applied:
            if rejected:
                return {
                    "status": "ignored",
                    "summary": "owner changes rejected: " + "; ".join(rejected[:5]),
                }
            return {
                "status": "ignored",
                "summary": f"no supported owner changes (unsupported={unsupported})",
            }
        processing = self.service.run_until_idle()
        summary = (
            f"owner changes applied={applied} rejected={len(rejected)} "
            f"unsupported={unsupported}; processed={processing.get('processed', 0)} "
            f"dispatched={processing.get('dispatched', 0)}"
        )
        return {"status": "handled", "summary": summary}

    # ------------------------------------------------------------------ call.updated
    def _handle_call_updated(
        self, event_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        opportunity_id = parsing.find_value(
            payload, ("opportunity_id", "opportunityId")
        )
        prospect_id = parsing.find_value(
            payload, ("prospect_id", "prospectId", "team_id", "teamId")
        )
        opp = None
        if opportunity_id:
            opp = self.db.fetch_one(
                "SELECT * FROM opportunities WHERE opportunity_id=?",
                (str(opportunity_id),),
            )
        elif prospect_id:
            opp = self.db.fetch_one(
                "SELECT * FROM opportunities WHERE prospect_id=? "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (str(prospect_id),),
            )
        if opp is None:
            return {"status": "ignored", "summary": "unknown_opportunity"}
        stage = parsing.find_value(payload, ("stage", "pipeline_stage"))
        outcome = parsing.find_value(payload, ("outcome", "result", "disposition"))
        call_status = parsing.find_value(payload, ("call_status", "status", "state"))
        booked_slot = parsing.find_value(
            payload, ("booked_slot", "slot", "scheduled_at", "booked_at", "start_time")
        )
        if stage is None and outcome is None and call_status is None and booked_slot is None:
            return {"status": "ignored", "summary": "call.updated has no state fields"}
        now_iso = iso(self.service.clock.now())
        with self.service._write_tx() as conn:
            current = conn.execute(
                "SELECT * FROM opportunities WHERE opportunity_id=?",
                (opp["opportunity_id"],),
            ).fetchone()
            if current is None:
                return {"status": "ignored", "summary": "unknown_opportunity"}
            try:
                fields = json.loads(current["fields"] or "{}")
                if not isinstance(fields, dict):
                    fields = {}
            except Exception:  # noqa: BLE001
                fields = {}
            if call_status is not None:
                fields["last_call_status"] = str(call_status)
            if booked_slot is not None:
                fields["booked_slot"] = str(booked_slot)
            columns: dict[str, Any] = {}
            if stage is not None:
                columns["stage"] = str(stage)
            if outcome is not None:
                columns["outcome"] = str(outcome)
            if not columns and call_status is None and booked_slot is None:
                return {"status": "ignored", "summary": "call.updated has no state fields"}
            self.service._update_opportunity(
                conn,
                current["opportunity_id"],
                fields=fields,
                **columns,
            )
            self.service._trace(
                conn,
                TraceKind.INGRESS,
                prospect_id=current["prospect_id"],
                data={
                    "event": "call_updated",
                    "event_id": event_id,
                    "opportunity_id": current["opportunity_id"],
                    "stage": columns.get("stage"),
                    "outcome": columns.get("outcome"),
                    "call_status": fields.get("last_call_status"),
                },
            )
        return {
            "status": "handled",
            "summary": f"call.updated applied to opportunity {opp['opportunity_id']}",
        }

    # ------------------------------------------------------------------ delivery.updated
    def _handle_delivery_updated(
        self, event_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        order_id = parsing.find_value(payload, ("order_id", "orderId", "id"))
        status = parsing.find_value(payload, ("status", "delivery_status", "state"))
        if not order_id:
            return {"status": "ignored", "summary": "missing_order_id"}
        if status is None:
            return {"status": "ignored", "summary": "missing_delivery_status"}
        order_id = str(order_id)
        new_status = str(status)
        now_iso = iso(self.service.clock.now())
        work_item_id = None
        changed = False
        missing = False
        with self.service._write_tx() as conn:
            order = conn.execute(
                "SELECT * FROM delivery_orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None:
                missing = True
            else:
                order = dict(order)
                previous_status = str(order["status"])
                changed = new_status != previous_status
                detail = parsing.find_value(payload, ("detail", "message", "note"))
                reviewer = parsing.find_value(payload, ("reviewer",))
                conn.execute(
                    "UPDATE delivery_orders SET status=?, response=?, updated_at=? WHERE order_id=?",
                    (
                        new_status,
                        json.dumps(
                            {
                                "order_id": order_id,
                                "status": new_status,
                                "detail": str(detail) if detail is not None else None,
                                "reviewer": str(reviewer) if reviewer is not None else None,
                            },
                            sort_keys=True,
                        ),
                        now_iso,
                        order_id,
                    ),
                )
                opp = None
                if order.get("opportunity_id"):
                    opp = conn.execute(
                        "SELECT * FROM opportunities WHERE opportunity_id=?",
                        (order["opportunity_id"],),
                    ).fetchone()
                if opp is not None and changed:
                    try:
                        fields = json.loads(opp["fields"] or "{}")
                        if not isinstance(fields, dict):
                            fields = {}
                    except Exception:  # noqa: BLE001
                        fields = {}
                    fields["last_order_status"] = new_status
                    self.service._update_opportunity(
                        conn, opp["opportunity_id"], fields=fields
                    )
                if changed and not self.service.is_stopped():
                    contact_id = None
                    if opp is not None:
                        try:
                            contact_id = self.service._opp_contact_id(conn, opp)
                        except Exception:  # noqa: BLE001
                            contact_id = None
                    if not contact_id and order.get("prospect_id"):
                        contact_row = conn.execute(
                            "SELECT contact_id FROM contacts WHERE prospect_id=? "
                            "ORDER BY contact_id LIMIT 1",
                            (order["prospect_id"],),
                        ).fetchone()
                        if contact_row is not None:
                            contact_id = contact_row["contact_id"]
                    if contact_id:
                        flow_id = hashlib.sha256(
                            f"simhours-delivery:{order_id}:{new_status}".encode("utf-8")
                        ).hexdigest()[:32]
                        work_item_id, _created = self.service._enqueue_work(
                            conn,
                            purpose="pilot_status_update",
                            cause_key=f"simhours:delivery_updated:{order_id}:{new_status}",
                            prospect_id=order.get("prospect_id"),
                            opportunity_id=order.get("opportunity_id"),
                            payload={
                                "order_id": order_id,
                                "prospect_id": order.get("prospect_id"),
                                "contact_id": contact_id,
                                "opportunity_id": order.get("opportunity_id"),
                                "product_id": order.get("product_id"),
                                "scheduled": True,
                                "scheduled_reason": "delivery_updated",
                                "latest_event": {
                                    "event_id": f"delivery-updated:{event_id}:{order_id}:{new_status}",
                                    "text": f"Delivery status changed to {new_status}.",
                                    "subject": f"Order {order_id} status: {new_status}",
                                    "metadata": {
                                        "order_id": order_id,
                                        "status": new_status,
                                        "previous_status": previous_status,
                                    },
                                    "type": "pilot_status_changed",
                                },
                                "flow_trace_id": flow_id,
                            },
                            created_at=now_iso,
                        )
                self.service._trace(
                    conn,
                    TraceKind.INGRESS,
                    work_item_id=work_item_id,
                    prospect_id=order.get("prospect_id"),
                    data={
                        "event": "delivery_updated",
                        "event_id": event_id,
                        "order_id": order_id,
                        "previous_status": previous_status,
                        "status": new_status,
                        "changed": changed,
                        "status_update_work_item_id": work_item_id,
                    },
                )
        if missing:
            return {"status": "ignored", "summary": f"unknown_order:{order_id}"}
        processing = None
        if work_item_id and not self.service.is_stopped():
            processing = self.service.run_until_idle()
        summary = f"delivery.updated order={order_id} status={new_status} changed={changed}"
        if processing is not None:
            summary += (
                f"; processed={processing.get('processed', 0)} "
                f"dispatched={processing.get('dispatched', 0)}"
            )
        return {"status": "handled", "summary": summary}
