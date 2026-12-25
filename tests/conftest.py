"""Shared fixtures for the canonical Operator Agent test suite.

Maps the former prototype suite onto the supported stack from
``plan/phase1-coordination.md``:
``create_app``/CLI -> ``OperatorService`` -> ``Database`` with
``FakeServices``, ``ScriptedModel`` and ``DeterministicClock``.
"""
from __future__ import annotations

import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

# The workspace venv editable .pth can be skipped on macOS when its hidden
# attribute is set; make src importable for pytest regardless.
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from operator_agent.adapters.fakes import FakeServices
from operator_agent.config import Settings
from operator_agent.contracts import InboundEvent
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel
from operator_agent.persistence.db import Database
from operator_agent.worker.fault_doubles import FaultyOperatorService
from operator_agent.worker.service import OperatorService

START = datetime(2026, 12, 23, 12, tzinfo=UTC)
OWNER_TOKEN = "synthetic-test-token"
SOURCE_TOKEN = "local-market-token"
STAKEHOLDER_TOKEN = "synthetic-stakeholder-token"

SNAPSHOT_TABLES = [
    "inbox_events",
    "work_items",
    "outbox_actions",
    "attempts",
    "receipts",
    "messages",
    "approvals",
    "proposals",
    "contacts",
    "contact_suppressions",
    "contact_holds",
    "opportunities",
    "runs",
    "leases",
    "owner_commands",
    "calendar_bookings",
    "delivery_orders",
    "pilots",
    "memory_entries",
    "commitments",
    "checkpoints",
    "dead_letters",
    "policy_decisions",
]


class RecordingModel:
    """Scripted model wrapper that records the structured task it saw."""

    def __init__(self, inner: ScriptedModel | None = None) -> None:
        self.inner = inner or ScriptedModel()
        self.tasks: list[Any] = []
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    def invoke(self, task):
        with self._lock:
            self.tasks.append(task)
        response = self.inner.invoke(task)
        with self._lock:
            self.calls.append(
                {
                    "kind": task.kind,
                    "agent_id": task.agent_id,
                    "work_item_id": task.task.get("work_item_id"),
                }
            )
        return response

    def program(self, key: str, response: Any, count: int = 1) -> None:
        self.inner.program(key, response, count)

    def clear_programmed(self) -> None:
        self.inner.clear_programmed()


class PausingModel:
    """Scripted model wrapper that blocks a chosen invocation for concurrency tests."""

    def __init__(
        self,
        inner: ScriptedModel | None = None,
        *,
        pause_work_item_id: str | None = None,
        pause_first: bool = True,
    ) -> None:
        self.inner = inner or ScriptedModel()
        self.pause_work_item_id = pause_work_item_id
        self.pause_first = pause_first
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.RLock()
        self._paused_once = False
        self.started: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    def invoke(self, task):
        should_pause = False
        with self._lock:
            entry = {
                "kind": task.kind,
                "agent_id": task.agent_id,
                "work_item_id": task.task.get("work_item_id"),
            }
            self.started.append(entry)
            if not self._paused_once and self.pause_first:
                if self.pause_work_item_id is None or entry["work_item_id"] == self.pause_work_item_id:
                    should_pause = True
                    self._paused_once = True
        if should_pause:
            self.entered.set()
            if not self.release.wait(timeout=10):
                raise TimeoutError("PausingModel was not released by the test")
        response = self.inner.invoke(task)
        with self._lock:
            self.calls.append(
                {
                    "kind": task.kind,
                    "agent_id": task.agent_id,
                    "work_item_id": task.task.get("work_item_id"),
                }
            )
        return response

    def program(self, key: str, response: Any, count: int = 1) -> None:
        self.inner.program(key, response, count)

    def clear_programmed(self) -> None:
        self.inner.clear_programmed()


def _local_event_payload(
    external_event_id: str = "synthetic-1",
    event_type: str = "reply",
    *,
    text: str = "",
    prospect_id: str | None = "synthetic-team",
    contact_id: str | None = "synthetic-contact",
    metadata: dict[str, Any] | None = None,
    received_at: datetime | str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    when = received_at if received_at is not None else START
    payload: dict[str, Any] = {
        "external_event_id": external_event_id,
        "type": event_type,
        "received_at": when.isoformat() if isinstance(when, datetime) else when,
        "prospect_id": prospect_id,
        "contact_id": contact_id,
        "text": text,
        "metadata": {"product_id": "forge"} if metadata is None else metadata,
    }
    payload.update(extra)
    return payload


def _inbound_event(
    external_event_id: str = "event-1",
    event_type: str = "reply",
    *,
    event_id: str | None = None,
    source: str = "local_market",
    text: str = "",
    prospect_id: str | None = "synthetic-team",
    contact_id: str | None = "synthetic-contact",
    metadata: dict[str, Any] | None = None,
    received_at: datetime | None = None,
    **extra: Any,
) -> InboundEvent:
    data: dict[str, Any] = {
        "event_id": event_id or f"evt-{external_event_id}",
        "source": source,
        "external_event_id": external_event_id,
        "type": event_type,
        "received_at": received_at or START,
        "prospect_id": prospect_id,
        "contact_id": contact_id,
        "text": text,
        "metadata": {"product_id": "forge"} if metadata is None else metadata,
    }
    data.update(extra)
    return InboundEvent(**data)


def _seed_prospect(
    service: OperatorService,
    *,
    prospect_id: str = "synthetic-team",
    contact_id: str = "synthetic-contact",
    contacts: list[dict[str, Any]] | None = None,
    company: str = "Synthetic Team",
    need_type: str = "forge",
    budget_credits: int = 1200,
    **profile: Any,
) -> dict[str, Any]:
    if contacts is None:
        contacts = [
            {
                "contact_id": contact_id,
                "name": "Casey Prospect",
                "role": "Engineering Lead",
                "email": f"{contact_id}@market.example",
                "consent": "unknown",
            }
        ]
    prospect = {
        "prospect_id": prospect_id,
        "company": company,
        "primary_contact_id": contact_id,
        "need_type": need_type,
        "budget_credits": budget_credits,
        "builds": "a synthetic software release backlog",
        "need_summary": "one agreed backlog item blocking a release",
        "pilot_scope": "one agreed backlog item",
        "acceptance_reviewer": "Morgan Reviewer",
        "fixture_ref": "synthetic-fixture-v1",
        **profile,
    }
    return service.add_prospect(prospect, contacts, enqueue=False)


def _snapshot_business(db: Database, tables: list[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    selected = tables or SNAPSHOT_TABLES
    return {
        table: [dict(row) for row in db.fetch_all(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in selected
    }


@pytest.fixture
def make_harness(tmp_path):
    """Build one canonical OperatorService harness on a temporary database."""

    def build(
        *,
        db_name: str = "operator.sqlite",
        settings: Settings | None = None,
        settings_overrides: dict[str, Any] | None = None,
        clock: DeterministicClock | None = None,
        services: FakeServices | None = None,
        model=None,
        faults: set[str] | None = None,
        routing: str = "direct",
        auto_migrate: bool = True,
    ):
        if services is not None and clock is None:
            clock = services.clock
        if clock is None:
            clock = DeterministicClock(START)
        if services is None:
            services = FakeServices(clock)
        if model is None:
            model = ScriptedModel()
        if settings is None:
            overrides: dict[str, Any] = {
                "db_path": tmp_path / db_name,
                "artifact_dir": tmp_path / "artifacts",
                "owner_token": OWNER_TOKEN,
                "source_token": SOURCE_TOKEN,
                "stakeholder_token": STAKEHOLDER_TOKEN,
                **(settings_overrides or {}),
            }
            settings = Settings(**overrides)
        settings.ensure_dirs()
        db = Database(settings.db_path)
        service = FaultyOperatorService(
            db=db,
            services=services,
            model=model,
            settings=settings,
            faults=faults,
            routing=routing,
            auto_migrate=auto_migrate,
        )
        return SimpleNamespace(
            service=service,
            db=db,
            clock=clock,
            services=services,
            model=model,
            settings=settings,
            path=settings.db_path,
        )

    return build


@pytest.fixture
def event_payload():
    return _local_event_payload


@pytest.fixture
def make_event():
    return _inbound_event


@pytest.fixture
def seed_prospect():
    return _seed_prospect


@pytest.fixture
def snapshot_business():
    return _snapshot_business


@pytest.fixture
def owner_command():
    def build(command_id: str = "cmd-1", command_type: str = "approve_action", **fields: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "command_id": command_id,
            "type": command_type,
            "issued_at": START.isoformat(),
        }
        payload.update(fields)
        return payload

    return build


@pytest.fixture
def recording_model_cls():
    return RecordingModel


@pytest.fixture
def pausing_model_cls():
    return PausingModel


@pytest.fixture
def constants():
    return SimpleNamespace(
        start=START,
        owner_token=OWNER_TOKEN,
        source_token=SOURCE_TOKEN,
        stakeholder_token=STAKEHOLDER_TOKEN,
    )
