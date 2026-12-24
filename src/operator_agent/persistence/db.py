"""SQLite database access and versioned migrations."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def parse_iso(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


MIGRATION_001 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    external_event_id TEXT NOT NULL,
    type TEXT NOT NULL,
    received_at TEXT NOT NULL,
    committed_at TEXT,
    prospect_id TEXT,
    contact_id TEXT,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    cause TEXT,
    UNIQUE(source, external_event_id)
);

CREATE TABLE IF NOT EXISTS contact_suppressions (
    suppression_id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'contact',
    reason TEXT NOT NULL,
    source_event_id TEXT,
    committed_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    evidence TEXT
);
CREATE INDEX IF NOT EXISTS idx_suppression_contact ON contact_suppressions(contact_id, active);

CREATE TABLE IF NOT EXISTS contact_holds (
    hold_id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    source_event_id TEXT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    resolved_at TEXT,
    resolved_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_holds_contact ON contact_holds(contact_id, status);

CREATE TABLE IF NOT EXISTS prospects (
    prospect_id TEXT PRIMARY KEY,
    company TEXT NOT NULL,
    profile TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    contact_id TEXT PRIMARY KEY,
    prospect_id TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT,
    email TEXT,
    consent TEXT NOT NULL DEFAULT 'unknown',
    profile TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS opportunities (
    opportunity_id TEXT PRIMARY KEY,
    prospect_id TEXT NOT NULL,
    product_id TEXT,
    contact_id TEXT,
    stage TEXT NOT NULL DEFAULT 'new',
    outcome TEXT,
    handoff_reason TEXT,
    next_follow_up_at TEXT,
    order_id TEXT,
    receipt_id TEXT,
    fields TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_opp_prospect ON opportunities(prospect_id);

CREATE TABLE IF NOT EXISTS work_items (
    work_item_id TEXT PRIMARY KEY,
    prospect_id TEXT,
    opportunity_id TEXT,
    inbound_event_id TEXT,
    cause_key TEXT NOT NULL,
    purpose TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    failure_cause TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(cause_key)
);
CREATE INDEX IF NOT EXISTS idx_work_status ON work_items(status, created_at);

CREATE TABLE IF NOT EXISTS leases (
    lease_id TEXT PRIMARY KEY,
    prospect_id TEXT NOT NULL,
    run_id TEXT,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    version INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_one_active_lease ON leases(prospect_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    lease_id TEXT,
    prospect_id TEXT,
    work_item_id TEXT,
    agent_id TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    control_version INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    returned_at TEXT,
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    run_id TEXT,
    lease_id TEXT,
    work_item_id TEXT,
    prospect_id TEXT,
    inbound_event_id TEXT,
    reply_purpose TEXT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    rejected_reason TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    operation_id TEXT,
    action_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_proposals_event ON proposals(inbound_event_id, reply_purpose);

CREATE TABLE IF NOT EXISTS policy_decisions (
    decision_id TEXT PRIMARY KEY,
    action_id TEXT,
    operation_id TEXT,
    work_item_id TEXT,
    prospect_id TEXT,
    agent_id TEXT,
    action_type TEXT NOT NULL,
    tier TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT,
    payload_hash TEXT,
    registry_versions TEXT NOT NULL DEFAULT '{}',
    origin TEXT NOT NULL DEFAULT '{}',
    trace_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox_actions (
    action_id TEXT PRIMARY KEY,
    operation_id TEXT,
    outbox_key TEXT NOT NULL,
    work_item_id TEXT,
    prospect_id TEXT,
    contact_id TEXT,
    action_type TEXT NOT NULL,
    recipient TEXT,
    payload TEXT NOT NULL,
    rendered_payload TEXT,
    payload_hash TEXT,
    payload_revision INTEGER NOT NULL DEFAULT 1,
    registry_version TEXT,
    price_credits INTEGER,
    policy_tier TEXT,
    status TEXT NOT NULL,
    approval_id TEXT,
    created_at TEXT NOT NULL,
    dispatch_after TEXT,
    dispatch_due_at TEXT,
    claimed_origin TEXT,
    verified_origin TEXT NOT NULL DEFAULT '{}',
    attempt_id TEXT,
    receipt_id TEXT,
    held_reason TEXT,
    updated_at TEXT NOT NULL,
    cause TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_outbox_operation_active
    ON outbox_actions(operation_id)
    WHERE operation_id IS NOT NULL AND status NOT IN ('blocked', 'rejected', 'stale', 'expired', 'held');
CREATE UNIQUE INDEX IF NOT EXISTS uq_outbox_key_active
    ON outbox_actions(outbox_key)
    WHERE status NOT IN ('blocked', 'rejected', 'stale', 'expired', 'held');

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL,
    operation_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    requested_at TEXT NOT NULL,
    requested_by TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    approved_by TEXT,
    decided_at TEXT,
    expires_at TEXT,
    payload_hash TEXT NOT NULL,
    recipient TEXT,
    registry_version TEXT,
    price_credits INTEGER,
    product_id TEXT,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL,
    operation_id TEXT,
    adapter TEXT,
    provider_key TEXT,
    order_id TEXT,
    started_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'started',
    request_fingerprint TEXT,
    receipt_id TEXT,
    error TEXT,
    resolved_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL UNIQUE,
    attempt_id TEXT,
    action_id TEXT,
    adapter TEXT,
    provider_ref TEXT,
    status TEXT NOT NULL DEFAULT 'committed',
    payload_hash TEXT,
    registry_version TEXT,
    price_credits INTEGER,
    recipient TEXT,
    received_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'response',
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS dead_letters (
    letter_id TEXT PRIMARY KEY,
    source_table TEXT,
    source_id TEXT,
    cause TEXT NOT NULL,
    payload TEXT,
    status TEXT NOT NULL DEFAULT 'quarantined',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT,
    original_cause TEXT
);

CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    seq INTEGER,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    work_item_id TEXT,
    prospect_id TEXT,
    agent_id TEXT,
    action_id TEXT,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    data TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_traces_ts ON traces(ts);
CREATE INDEX IF NOT EXISTS idx_traces_kind ON traces(kind);

CREATE TABLE IF NOT EXISTS control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    stopped INTEGER NOT NULL DEFAULT 0,
    control_version INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS scheduler_slots (
    job_key TEXT PRIMARY KEY,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL,
    work_item_id TEXT
);
"""

MIGRATION_002 = """
CREATE TABLE IF NOT EXISTS registry_entries (
    kind TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    version TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    activated_at TEXT,
    effective_at TEXT,
    previous_version TEXT,
    change_reason TEXT,
    PRIMARY KEY (kind, entry_id, version)
);
CREATE INDEX IF NOT EXISTS idx_registry_active ON registry_entries(kind, entry_id, status);

CREATE TABLE IF NOT EXISTS memory_entries (
    entry_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'record',
    observed_at TEXT NOT NULL,
    supersedes TEXT,
    superseded_by TEXT,
    forgotten INTEGER NOT NULL DEFAULT 0,
    tombstone INTEGER NOT NULL DEFAULT 0,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_memory_scope ON memory_entries(scope, scope_id);

CREATE TABLE IF NOT EXISTS commitments (
    commitment_id TEXT PRIMARY KEY,
    prospect_id TEXT,
    work_item_id TEXT,
    text TEXT NOT NULL,
    source_receipt_id TEXT,
    source_message TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    fulfilled_at TEXT
);

CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    work_item_id TEXT,
    redacted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (thread_id, step)
);

CREATE TABLE IF NOT EXISTS spend_reservations (
    reservation_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    day TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    reserved_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'held',
    actual_usd REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    model TEXT,
    settlement_note TEXT
);

CREATE TABLE IF NOT EXISTS spend_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT,
    agent_id TEXT,
    day TEXT,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS goals (
    goal_id TEXT PRIMARY KEY,
    metric TEXT NOT NULL,
    target REAL NOT NULL,
    window_start TEXT,
    window_end TEXT,
    counting_rule TEXT,
    created_at TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS forecasts (
    forecast_id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    predicted REAL NOT NULL,
    assumptions TEXT,
    plan_ref TEXT,
    created_at TEXT NOT NULL,
    outcome REAL,
    error REAL,
    evaluated_at TEXT
);

CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    plan_ref TEXT NOT NULL,
    adjustment TEXT NOT NULL,
    metric TEXT,
    target REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS owner_commands (
    command_id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    verified_channel TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    result TEXT,
    status TEXT NOT NULL DEFAULT 'applied'
);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    direction TEXT NOT NULL,
    contact_id TEXT,
    prospect_id TEXT,
    thread_id TEXT,
    receipt_id TEXT,
    event_id TEXT,
    subject TEXT,
    body TEXT NOT NULL,
    action_type TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_contact ON messages(contact_id, sent_at);

CREATE TABLE IF NOT EXISTS calendar_bookings (
    booking_id TEXT PRIMARY KEY,
    contact_id TEXT,
    prospect_id TEXT,
    slot TEXT NOT NULL,
    receipt_id TEXT,
    provider_ref TEXT,
    status TEXT NOT NULL DEFAULT 'confirmed',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_orders (
    order_id TEXT PRIMARY KEY,
    product_id TEXT,
    prospect_id TEXT,
    opportunity_id TEXT,
    receipt_id TEXT,
    status TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pilots (
    pilot_id TEXT PRIMARY KEY,
    prospect_id TEXT NOT NULL,
    opportunity_id TEXT,
    product_id TEXT,
    scope TEXT NOT NULL,
    signed_by TEXT,
    signed_at TEXT,
    price_credits INTEGER,
    terms_version TEXT,
    acceptance_reviewer TEXT,
    fixture_ref TEXT,
    acceptance_criteria TEXT,
    order_id TEXT,
    status TEXT NOT NULL DEFAULT 'signed',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    version TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'candidate',
    created_at TEXT NOT NULL,
    activated_at TEXT,
    required_cases TEXT NOT NULL DEFAULT '[]',
    results TEXT
);

CREATE TABLE IF NOT EXISTS eval_trials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL,
    mode TEXT NOT NULL,
    case_id TEXT NOT NULL,
    trial INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS redaction_tombstones (
    tombstone_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    subject_ref TEXT,
    requested_by TEXT,
    requested_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    marker TEXT
);

CREATE TABLE IF NOT EXISTS tool_invocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    agent_id TEXT,
    tool_name TEXT,
    allowed INTEGER,
    reason TEXT,
    scope TEXT,
    ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stakeholder_answers (
    answer_id TEXT PRIMARY KEY,
    question_id TEXT,
    topic TEXT NOT NULL,
    answer TEXT NOT NULL,
    answered_by TEXT NOT NULL,
    verified_channel TEXT NOT NULL,
    scope TEXT,
    committed_at TEXT NOT NULL
);
"""

MIGRATION_003 = """
CREATE TABLE IF NOT EXISTS simhours_sessions (
    run_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    brief TEXT NOT NULL,
    goal TEXT NOT NULL,
    world_url TEXT NOT NULL,
    world_token TEXT NOT NULL,
    world_expires_at TEXT,
    virtual_now TEXT,
    owner_brief_id TEXT,
    products TEXT,
    deadline_at TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    first_answer TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS simhours_delivered_events (
    event_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    virtual_now TEXT,
    payload TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    response TEXT,
    first_answer TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS simhours_stops (
    stop_id TEXT PRIMARY KEY,
    reason TEXT,
    virtual_now TEXT,
    first_answer TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS simhours_webhooks (
    webhook_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    response_status INTEGER,
    response_headers TEXT,
    response_body BLOB,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
"""

MIGRATION_004 = """
ALTER TABLE work_items ADD COLUMN next_retry_at TEXT;
"""

MIGRATIONS: list[tuple[int, str]] = [
    (1, MIGRATION_001),
    (2, MIGRATION_002),
    (3, MIGRATION_003),
    (4, MIGRATION_004),
]


class Database:
    """Small SQLite wrapper: one short-lived connection per transaction."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._memory_conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        if str(path) == ":memory:":
            self._memory_conn = self._new_connection()
            self._memory_conn.execute("PRAGMA journal_mode=MEMORY")

    def _new_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.path) if str(self.path) != ":memory:" else ":memory:",
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        if str(self.path) != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            with self._lock:
                conn = self._memory_conn
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            return
        conn = self._new_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            with self._lock:
                yield self._memory_conn
            return
        conn = self._new_connection()
        try:
            yield conn
        finally:
            conn.close()

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> None:
        with self.transaction() as conn:
            conn.execute(sql, params)

    def fetch_one(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> sqlite3.Row | None:
        with self.read() as conn:
            return conn.execute(sql, params).fetchone()

    def fetch_all(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[sqlite3.Row]:
        with self.read() as conn:
            return list(conn.execute(sql, params).fetchall())

    def current_version(self) -> int:
        with self.read() as conn:
            try:
                row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            except sqlite3.OperationalError:
                return 0
            return int(row["v"] or 0) if row else 0

    def migrate(self) -> list[int]:
        applied: list[int] = []
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        for version, sql in MIGRATIONS:
            with self.transaction() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
                exists = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version=?", (version,)
                ).fetchone()
                if exists:
                    continue
                for statement in sql.split(";"):
                    statement = statement.strip()
                    if statement:
                        conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES(?, ?)",
                    (version, iso(datetime.now(timezone.utc))),
                )
                applied.append(version)
        return applied

    def compact(self) -> None:
        """Checkpoint WAL contents into the DB and rebuild the file after forgetting."""
        if self._memory_conn is not None:
            with self._lock:
                try:
                    self._memory_conn.execute("VACUUM")
                except sqlite3.Error:
                    pass
            return
        conn = self._new_connection()
        try:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            try:
                conn.execute("VACUUM")
            except sqlite3.Error:
                pass
        finally:
            conn.close()

    def close(self) -> None:
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None
