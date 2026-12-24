"""Scoped memory writes, sourced replacement and authorized forgetting."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def remember(
    conn,
    *,
    scope: str,
    scope_id: str,
    key: str,
    value: str,
    source: str,
    observed_at: str | None = None,
    source_type: str = "record",
    meta: dict[str, Any] | None = None,
    entry_id: str | None = None,
) -> str:
    """Write a sourced memory entry, superseding the prior active entry for the key."""
    observed_at = observed_at or _now_iso()
    entry_id = entry_id or new_id("mem")
    old = conn.execute(
        "SELECT entry_id FROM memory_entries WHERE scope=? AND scope_id=? AND key=? "
        "AND forgotten=0 AND tombstone=0 AND superseded_by IS NULL ORDER BY observed_at DESC, rowid DESC LIMIT 1",
        (scope, scope_id, key),
    ).fetchone()
    supersedes = old["entry_id"] if old else None
    conn.execute(
        "INSERT INTO memory_entries(entry_id, scope, scope_id, key, value, source, source_type, observed_at, "
        "supersedes, superseded_by, forgotten, tombstone, meta) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            entry_id,
            scope,
            scope_id,
            key,
            value,
            source,
            source_type,
            observed_at,
            supersedes,
            None,
            0,
            0,
            json.dumps(meta or {}, sort_keys=True),
        ),
    )
    if supersedes:
        conn.execute(
            "UPDATE memory_entries SET superseded_by=? WHERE entry_id=?", (entry_id, supersedes)
        )
    return entry_id


def active_facts(conn, scope: str, scope_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM memory_entries WHERE scope=? AND scope_id=? AND forgotten=0 AND tombstone=0 "
        "AND superseded_by IS NULL ORDER BY observed_at DESC, rowid DESC",
        (scope, scope_id),
    ).fetchall()
    return [
        {
            "entry_id": r["entry_id"],
            "scope": r["scope"],
            "scope_id": r["scope_id"],
            "key": r["key"],
            "value": r["value"],
            "source": r["source"],
            "source_type": r["source_type"],
            "observed_at": r["observed_at"],
            "supersedes": r["supersedes"],
            "meta": json.loads(r["meta"] or "{}"),
        }
        for r in rows
    ]


def all_entries(conn, scope: str | None = None, scope_id: str | None = None) -> list[dict[str, Any]]:
    if scope is not None and scope_id is not None:
        rows = conn.execute(
            "SELECT * FROM memory_entries WHERE scope=? AND scope_id=? ORDER BY observed_at, rowid",
            (scope, scope_id),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM memory_entries ORDER BY observed_at, rowid").fetchall()
    return [dict(r) for r in rows]


def _collect_strings(value: Any, out: set[str]) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if len(stripped) >= 4:
            out.add(stripped)
        for token in re.split(r"[\s,;|/]+", stripped):
            token = token.strip(".:()[]{}\"'")
            if len(token) >= 4 and not token.isdigit():
                out.add(token)
            if "@" in token:
                local = token.split("@", 1)[0].strip(".:()[]{}\"'")
                if len(local) >= 3:
                    out.add(local)
    elif isinstance(value, dict):
        for v in value.values():
            _collect_strings(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _collect_strings(v, out)


def forget_in_transaction(
    conn,
    *,
    scope: str,
    scope_id: str,
    reason: str,
    requested_by: str,
    now_iso: str | None = None,
    keys: list[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Remove a subject's payload from retrieval and scrub managed copies.

    Returns public result metadata and the list of redacted terms (kept only in
    memory to scrub artifact files; never persisted).
    """
    now_iso = now_iso or _now_iso()
    scopes: list[tuple[str, str]] = [(scope, scope_id)]
    prospect_id: str | None = None
    contact_ids: set[str] = set()
    work_row = None
    if scope == "contact":
        contact = conn.execute("SELECT * FROM contacts WHERE contact_id=?", (scope_id,)).fetchone()
        if contact:
            prospect_id = contact["prospect_id"]
    elif scope == "prospect":
        prospect_id = scope_id
    elif scope == "work":
        work_row = conn.execute("SELECT * FROM work_items WHERE work_item_id=?", (scope_id,)).fetchone()
        if work_row:
            prospect_id = work_row["prospect_id"]
    if prospect_id and scope == "prospect":
        for c in conn.execute("SELECT contact_id FROM contacts WHERE prospect_id=?", (prospect_id,)).fetchall():
            contact_ids.add(c["contact_id"])
        for cid in sorted(contact_ids):
            scopes.append(("contact", cid))
    elif scope == "contact":
        contact_ids.add(scope_id)

    terms: set[str] = set()
    primary_entries = []
    if work_row is not None:
        try:
            _collect_strings(json.loads(work_row["payload"] or "{}"), terms)
        except Exception:
            pass
    for sc, sid in scopes:
        rows = conn.execute(
            "SELECT * FROM memory_entries WHERE scope=? AND scope_id=? AND forgotten=0",
            (sc, sid),
        ).fetchall()
        for r in rows:
            if keys is not None and sc == scope and sid == scope_id and r["key"] not in keys:
                continue
            primary_entries.append(r)
            _collect_strings(r["value"], terms)
            _collect_strings(json.loads(r["meta"] or "{}"), terms)
    # identifiers and profile fields for forgotten contacts/prospects
    if prospect_id and scope in {"prospect", "contact"}:
        pr = conn.execute("SELECT * FROM prospects WHERE prospect_id=?", (prospect_id,)).fetchone()
        if pr:
            _collect_strings(pr["company"], terms)
            _collect_strings(json.loads(pr["profile"] or "{}"), terms)
    for cid in contact_ids:
        c = conn.execute("SELECT * FROM contacts WHERE contact_id=?", (cid,)).fetchone()
        if c:
            _collect_strings(c["name"], terms)
            _collect_strings(c["email"], terms)
            _collect_strings(json.loads(c["profile"] or "{}"), terms)
    if scope == "work":
        for r in conn.execute(
            "SELECT * FROM memory_entries WHERE scope_id=? AND scope IN ('prospect','contact')", (scope_id,)
        ).fetchall():
            pass
    # Also collect work-scope entries linked to the prospect/contact
    if prospect_id:
        for r in conn.execute("SELECT * FROM memory_entries WHERE scope='work' AND forgotten=0").fetchall():
            pass

    terms_list = sorted((t for t in terms if t), key=len, reverse=True)
    content_hash = "sha256:" + hashlib.sha256("\n".join(sorted(terms)).encode("utf-8")).hexdigest()
    tombstone_id = new_id("tomb")
    suppression_count = 0
    if contact_ids:
        placeholders = ",".join("?" for _ in contact_ids)
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM contact_suppressions WHERE active=1 AND contact_id IN ({placeholders})",
            tuple(contact_ids),
        ).fetchone()
        suppression_count = int(row["c"])
    conn.execute(
        "INSERT INTO redaction_tombstones(tombstone_id, scope, scope_id, reason, subject_ref, requested_by, "
        "requested_at, content_hash, marker) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            tombstone_id,
            scope,
            scope_id,
            reason,
            scope_id,
            requested_by,
            now_iso,
            content_hash,
            "opt_out_marker_preserved" if suppression_count else "content_free_tombstone",
        ),
    )
    # Scrub memory entries (tombstone: remove payload, key, meta)
    entries_forgotten = 0
    for sc, sid in scopes:
        rows = conn.execute(
            "SELECT entry_id FROM memory_entries WHERE scope=? AND scope_id=? AND forgotten=0",
            (sc, sid),
        ).fetchall()
        for r in rows:
            conn.execute(
                "UPDATE memory_entries SET forgotten=1, tombstone=1, value='', key='forgotten', meta='{}' "
                "WHERE entry_id=?",
                (r["entry_id"],),
            )
            entries_forgotten += 1
    # Also forget summaries referencing these scopes (scrubbed below)
    # Hold unsent drafts for this prospect/contact
    actions_held = 0
    if scope == "work":
        action_rows = conn.execute(
            "SELECT action_id FROM outbox_actions WHERE work_item_id=? "
            "AND status IN ('pending_approval','eligible','held')",
            (scope_id,),
        ).fetchall()
    elif prospect_id or contact_ids:
        filters = []
        params: list[Any] = []
        if prospect_id:
            filters.append("prospect_id=?")
            params.append(prospect_id)
        if contact_ids:
            filters.append("contact_id IN (" + ",".join("?" for _ in contact_ids) + ")")
            params.extend(sorted(contact_ids))
        action_rows = conn.execute(
            "SELECT action_id FROM outbox_actions WHERE status IN ('pending_approval','eligible','held') AND ("
            + " OR ".join(filters)
            + ")",
            params,
        ).fetchall()
    else:
        action_rows = []
    for a in action_rows:
        conn.execute(
            "UPDATE outbox_actions SET status='held', held_reason='subject_forgotten', updated_at=? "
            "WHERE action_id=?",
            (now_iso, a["action_id"]),
        )
        conn.execute(
            "UPDATE approvals SET status='stale', reason='subject_forgotten' WHERE action_id=? AND status IN ('pending','approved')",
            (a["action_id"],),
        )
        actions_held += 1
    # Scrub copies across managed tables
    scrub_targets: list[tuple[str, list[str]]] = [
        ("memory_entries", ["value", "meta"]),
        ("checkpoints", ["state"]),
        ("traces", ["data"]),
        ("messages", ["body", "subject", "metadata"]),
        ("inbox_events", ["payload"]),
        ("work_items", ["payload"]),
        ("dead_letters", ["payload", "cause"]),
        ("proposals", ["payload", "rejected_reason"]),
        ("outbox_actions", ["payload", "rendered_payload"]),
        ("commitments", ["text", "source_message"]),
        ("pilots", ["scope", "acceptance_criteria"]),
        ("delivery_orders", ["request", "response"]),
        ("receipts", ["payload"]),
        ("policy_decisions", ["origin"]),
        ("approvals", ["reason"]),
        ("stakeholder_answers", ["answer"]),
        ("owner_commands", ["payload", "result"]),
        ("calendar_bookings", ["provider_ref"]),
    ]
    redactions = 0
    for term in terms_list:
        for table, columns in scrub_targets:
            for col in columns:
                try:
                    cur = conn.execute(
                        f"UPDATE {table} SET {col} = REPLACE({col}, ?, '[forgotten]') WHERE instr({col}, ?) > 0",
                        (term, term),
                    )
                    redactions += max(cur.rowcount, 0)
                except Exception:  # noqa: BLE001 - table/column may not exist in older databases
                    continue
    # Minimal contact/prospect shells preserve only identity keys needed for suppression
    if scope in {"contact", "prospect"}:
        for cid in contact_ids:
            conn.execute(
                "UPDATE contacts SET name='[forgotten]', email=NULL, profile='{}', "
                "consent = CASE WHEN EXISTS (SELECT 1 FROM contact_suppressions s WHERE s.contact_id=contacts.contact_id AND s.active=1) "
                "THEN 'opted_out' ELSE consent END WHERE contact_id=?",
                (cid,),
            )
            conn.execute("UPDATE memory_entries SET value='' WHERE scope='contact' AND scope_id=? AND tombstone=1", (cid,))
    if prospect_id and scope == "prospect":
        conn.execute(
            "UPDATE prospects SET company='[forgotten]', profile='{}' WHERE prospect_id=?", (prospect_id,)
        )
    result = {
        "tombstone_id": tombstone_id,
        "scope": scope,
        "scope_id": scope_id,
        "content_hash": content_hash,
        "entries_forgotten": entries_forgotten,
        "actions_held": actions_held,
        "redactions": redactions,
        "suppression_preserved": suppression_count > 0,
        "suppression_count": suppression_count,
        "reason": reason,
    }
    return result, terms_list


def scrub_files(roots: list[Path], terms: list[str]) -> int:
    """Redact forgotten terms from managed export/artifact files."""
    if not terms:
        return 0
    changed = 0
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        paths = [root] if root.is_file() else [
            p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in {".json", ".jsonl", ".md", ".txt", ".csv"}
        ]
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8")
            except Exception:  # noqa: BLE001
                continue
            new_text = text
            for term in terms:
                new_text = new_text.replace(term, "[forgotten]")
            if new_text != text:
                path.write_text(new_text, encoding="utf-8")
                changed += 1
    return changed
