"""Scoped memory writes, sourced replacement and authorized forgetting."""
from __future__ import annotations

import hashlib
import json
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
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None
        if isinstance(parsed, (dict, list)):
            _collect_strings(parsed, out)
    elif isinstance(value, dict):
        for v in value.values():
            _collect_strings(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _collect_strings(v, out)


def _collect_identifier_terms(value: str | None, out: set[str]) -> None:
    """Collect a person's/company's exact rendering forms (full name and first name)."""
    if not value:
        return
    stripped = str(value).strip()
    if len(stripped) >= 4:
        out.add(stripped)
    name_parts = stripped.split()
    if name_parts:
        first = name_parts[0].strip(".,")
        if len(first) >= 3:
            out.add(first)
    if "@" in stripped:
        local = stripped.split("@", 1)[0].strip(".,")
        if len(local) >= 3:
            out.add(local)


def _collect_rows(conn, table: str, columns: list[str], where: str, params: tuple[Any, ...], terms: set[str]) -> None:
    try:
        rows = conn.execute(f"SELECT {', '.join(columns)} FROM {table} WHERE {where}", params).fetchall()
    except Exception:
        return
    for row in rows:
        for col in columns:
            value = row[col] if isinstance(row, dict) or hasattr(row, "keys") else None
            if isinstance(value, str) and value:
                _collect_strings(value, terms)


_TEXT_PAYLOAD_KEYS = {
    "text",
    "subject",
    "body",
    "question",
    "answer",
    "topic",
    "note",
    "free_text",
    "reason",
    "handoff_reason",
    "scope",
    "value",
    "summary",
    "message",
}


def _collect_payload_text(value: Any, terms: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in _TEXT_PAYLOAD_KEYS:
                _collect_strings(item, terms)
            elif isinstance(item, (dict, list)):
                _collect_payload_text(item, terms)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                _collect_payload_text(item, terms)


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

    Rows are redacted by their durable foreign keys (prospect/contact/work/action)
    rather than by blanket substring replacement, so unrelated prospects/contacts
    are not rewritten. Returns public result metadata and redaction terms for
    artifact/checkpoint-file scrubbing.
    """
    now_iso = now_iso or _now_iso()
    scopes: list[tuple[str, str]] = [(scope, scope_id)]
    prospect_id: str | None = None
    contact_ids: set[str] = set()
    work_row = None
    target_work_ids: set[str] = set()
    if scope == "contact":
        contact = conn.execute("SELECT * FROM contacts WHERE contact_id=?", (scope_id,)).fetchone()
        contact_ids.add(scope_id)
        if contact:
            prospect_id = contact["prospect_id"]
    elif scope == "prospect":
        prospect_id = scope_id
    elif scope == "work":
        work_row = conn.execute("SELECT * FROM work_items WHERE work_item_id=?", (scope_id,)).fetchone()
        if work_row:
            prospect_id = work_row["prospect_id"]
            target_work_ids.add(scope_id)
    elif scope == "business":
        target_work_ids.update(
            r["work_item_id"]
            for r in conn.execute(
                "SELECT work_item_id FROM work_items WHERE prospect_id IS NULL"
            ).fetchall()
        )
    if scope == "prospect" and prospect_id:
        for c in conn.execute("SELECT contact_id FROM contacts WHERE prospect_id=?", (prospect_id,)).fetchall():
            contact_ids.add(c["contact_id"])
        for cid in sorted(contact_ids):
            scopes.append(("contact", cid))
        target_work_ids.update(
            r["work_item_id"]
            for r in conn.execute("SELECT work_item_id FROM work_items WHERE prospect_id=?", (prospect_id,)).fetchall()
        )
    elif scope == "contact" and prospect_id:
        event_ids = {
            r["event_id"]
            for r in conn.execute(
                "SELECT event_id FROM inbox_events WHERE contact_id=?", (scope_id,)
            ).fetchall()
        }
        for wi in conn.execute(
            "SELECT work_item_id, payload, inbound_event_id FROM work_items WHERE prospect_id=?",
            (prospect_id,),
        ).fetchall():
            try:
                payload = json.loads(wi["payload"] or "{}")
            except Exception:
                payload = {}
            event = payload.get("latest_event") or {}
            if (
                payload.get("contact_id") == scope_id
                or event.get("contact_id") == scope_id
                or (wi["inbound_event_id"] and wi["inbound_event_id"] in event_ids)
            ):
                target_work_ids.add(wi["work_item_id"])

    terms: set[str] = set()
    primary_entries = []
    if work_row is not None:
        try:
            _collect_payload_text(json.loads(work_row["payload"] or "{}"), terms)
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
            _collect_strings(r["meta"], terms)
    for wid in sorted(target_work_ids):
        rows = conn.execute(
            "SELECT * FROM memory_entries WHERE scope='work' AND scope_id=? AND forgotten=0",
            (wid,),
        ).fetchall()
        for r in rows:
            primary_entries.append(r)
            _collect_strings(r["value"], terms)
            _collect_strings(r["meta"], terms)
    if prospect_id and scope in {"prospect", "contact"}:
        pr = conn.execute("SELECT * FROM prospects WHERE prospect_id=?", (prospect_id,)).fetchone()
        if pr:
            _collect_identifier_terms(pr["company"], terms)
    for cid in contact_ids:
        c = conn.execute("SELECT * FROM contacts WHERE contact_id=?", (cid,)).fetchone()
        if c:
            _collect_identifier_terms(c["name"], terms)
            _collect_identifier_terms(c["email"], terms)

    # Collect terms from every target-linked copy for artifact/checkpoint scrubbing.
    work_list = sorted(target_work_ids)
    def _collect_proposal_terms(where: str, params: tuple[Any, ...]) -> None:
        try:
            rows = conn.execute(
                f"SELECT payload FROM proposals WHERE {where}", params
            ).fetchall()
        except Exception:
            return
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = None
            if isinstance(payload, dict):
                for key in ("free_text", "subject"):
                    value = payload.get(key)
                    if isinstance(value, str) and len(value) >= 4:
                        terms.add(value)

    def _collect_inbox_terms(where: str, params: tuple[Any, ...]) -> None:
        try:
            rows = conn.execute(f"SELECT payload FROM inbox_events WHERE {where}", params).fetchall()
        except Exception:
            return
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                continue
            for key in ("text", "subject"):
                value = payload.get(key)
                if isinstance(value, str) and len(value) >= 4:
                    terms.add(value)

    if scope == "work":
        _collect_rows(conn, "commitments", ["text", "source_message"], "work_item_id=?", (scope_id,), terms)
        _collect_proposal_terms("work_item_id=?", (scope_id,))
        _collect_rows(conn, "outbox_actions", ["rendered_payload"], "work_item_id=?", (scope_id,), terms)
        _collect_rows(
            conn,
            "approval_requests",
            ["payload"],
            "action_id IN (SELECT action_id FROM outbox_actions WHERE work_item_id=?)",
            (scope_id,),
            terms,
        )
        event_ids = set()
        if work_row is not None:
            try:
                payload = json.loads(work_row["payload"] or "{}")
                ev = (payload.get("latest_event") or {}).get("event_id")
                if ev:
                    event_ids.add(ev)
            except Exception:
                pass
            if work_row["inbound_event_id"]:
                event_ids.add(work_row["inbound_event_id"])
        if event_ids:
            ph = ",".join("?" for _ in event_ids)
            _collect_rows(conn, "messages", ["body", "subject"], f"event_id IN ({ph})", tuple(event_ids), terms)
            _collect_inbox_terms(f"event_id IN ({ph})", tuple(event_ids))
    elif scope in {"prospect", "contact"}:
        if scope == "prospect" and prospect_id:
            _collect_rows(conn, "messages", ["body", "subject"], "prospect_id=?", (prospect_id,), terms)
            _collect_inbox_terms("prospect_id=?", (prospect_id,))
            _collect_proposal_terms("prospect_id=?", (prospect_id,))
            _collect_rows(conn, "outbox_actions", ["rendered_payload"], "prospect_id=?", (prospect_id,), terms)
            _collect_rows(
                conn,
                "approval_requests",
                ["payload"],
                "action_id IN (SELECT action_id FROM outbox_actions WHERE prospect_id=?)",
                (prospect_id,),
                terms,
            )
            _collect_rows(conn, "commitments", ["text", "source_message"], "prospect_id=?", (prospect_id,), terms)
            _collect_rows(conn, "pilots", ["scope", "acceptance_criteria"], "prospect_id=?", (prospect_id,), terms)
            _collect_rows(conn, "calendar_bookings", ["provider_ref"], "prospect_id=?", (prospect_id,), terms)
        else:
            _collect_rows(conn, "messages", ["body", "subject"], "contact_id=?", (scope_id,), terms)
            _collect_rows(conn, "outbox_actions", ["rendered_payload"], "contact_id=?", (scope_id,), terms)
            _collect_rows(
                conn,
                "approval_requests",
                ["payload"],
                "action_id IN (SELECT action_id FROM outbox_actions WHERE contact_id=? OR recipient=?)",
                (scope_id, scope_id),
                terms,
            )
            _collect_inbox_terms("contact_id=?", (scope_id,))
            if work_list:
                phw = ",".join("?" for _ in work_list)
                _collect_proposal_terms(f"work_item_id IN ({phw})", tuple(work_list))
                _collect_rows(conn, "outbox_actions", ["rendered_payload"],
                              f"work_item_id IN ({phw})", tuple(work_list), terms)
        if contact_ids:
            phc = ",".join("?" for _ in contact_ids)
            _collect_rows(
                conn,
                "contact_suppressions",
                ["evidence"],
                f"contact_id IN ({phc})",
                tuple(sorted(contact_ids)),
                terms,
            )

    terms_list = sorted((t for t in terms if t), key=len, reverse=True)
    content_hash = "sha256:" + hashlib.sha256("\n".join(sorted(terms)).encode("utf-8")).hexdigest()
    tombstone_id = new_id("tomb")
    suppression_count = 0
    if contact_ids:
        placeholders = ",".join("?" for _ in contact_ids)
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM contact_suppressions WHERE active=1 AND contact_id IN ({placeholders})",
            tuple(sorted(contact_ids)),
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
    # Tombstone scoped memory entries.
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
    for wid in sorted(target_work_ids):
        rows = conn.execute(
            "SELECT entry_id FROM memory_entries WHERE scope='work' AND scope_id=? AND forgotten=0",
            (wid,),
        ).fetchall()
        for r in rows:
            conn.execute(
                "UPDATE memory_entries SET forgotten=1, tombstone=1, value='', key='forgotten', meta='{}' "
                "WHERE entry_id=?",
                (r["entry_id"],),
            )
            entries_forgotten += 1

    # Hold unsent drafts/actions for this subject.
    if scope == "work":
        action_where = "work_item_id=?"
        action_params: tuple[Any, ...] = (scope_id,)
    elif scope == "prospect" and prospect_id:
        action_where = "prospect_id=?"
        action_params = (prospect_id,)
    elif scope == "contact":
        action_where = "contact_id=?"
        action_params = (scope_id,)
    else:
        action_where = "1=0"
        action_params = ()
    action_rows = conn.execute(
        f"SELECT action_id FROM outbox_actions WHERE {action_where} "
        "AND status IN ('pending_approval','eligible','held')",
        action_params,
    ).fetchall()
    action_ids = [a["action_id"] for a in action_rows]
    if scope == "work":
        linked_where = "work_item_id=?"
        linked_params: tuple[Any, ...] = (scope_id,)
    elif scope == "prospect" and prospect_id:
        linked_where = "prospect_id=?"
        linked_params = (prospect_id,)
    elif scope == "contact":
        linked_where = "(contact_id=? OR recipient=?)"
        linked_params = (scope_id, scope_id)
    elif scope == "business":
        linked_where = (
            "work_item_id IN (SELECT work_item_id FROM work_items WHERE prospect_id IS NULL)"
        )
        linked_params = ()
    else:
        linked_where = "1=0"
        linked_params = ()
    linked_action_rows = conn.execute(
        f"SELECT action_id, receipt_id FROM outbox_actions WHERE {linked_where}",
        linked_params,
    ).fetchall()
    linked_action_ids = [row["action_id"] for row in linked_action_rows]
    linked_receipt_ids = {
        row["receipt_id"] for row in linked_action_rows if row["receipt_id"]
    }
    actions_held = len(action_ids)
    for action_id in action_ids:
        conn.execute(
            "UPDATE outbox_actions SET status='held', held_reason='subject_forgotten', updated_at=? WHERE action_id=?",
            (now_iso, action_id),
        )
        conn.execute(
            "UPDATE approvals SET status='stale', reason='subject_forgotten' "
            "WHERE action_id=? AND status IN ('pending','approved')",
            (action_id,),
        )

    # Cancel queued/deferred work for the forgotten subject and redact its checkpoints.
    cancelled_work = 0
    if work_list:
        phw = ",".join("?" for _ in work_list)
        cur = conn.execute(
            f"UPDATE work_items SET status='done', failure_cause='subject_forgotten', updated_at=? "
            f"WHERE work_item_id IN ({phw}) AND status IN ('queued','deferred')",
            (now_iso, *work_list),
        )
        cancelled_work += max(cur.rowcount or 0, 0)
        conn.execute(
            f"UPDATE checkpoints SET state=?, redacted=1 WHERE work_item_id IN ({phw})",
            (json.dumps({"redacted": True, "event": "subject_forgotten"}), *work_list),
        )

    # Targeted row redaction (preserves identifiers/status while removing payloads).
    redactions = 0

    def redact(sql: str, params: tuple[Any, ...] = ()) -> None:
        nonlocal redactions
        cur = conn.execute(sql, params)
        redactions += max(cur.rowcount or 0, 0)

    forgotten_json = json.dumps({"forgotten": True})
    redacted_origin = json.dumps({"redacted": True, "event": "subject_forgotten"})
    target_event_ids: set[str] = set()
    if scope == "work" and work_row is not None:
        try:
            payload = json.loads(work_row["payload"] or "{}")
            ev = (payload.get("latest_event") or {}).get("event_id")
            if ev:
                target_event_ids.add(str(ev))
        except Exception:
            pass
        if work_row["inbound_event_id"]:
            target_event_ids.add(str(work_row["inbound_event_id"]))
    elif scope == "prospect" and prospect_id:
        target_event_ids.update(
            r["event_id"]
            for r in conn.execute(
                "SELECT event_id FROM inbox_events WHERE prospect_id=?", (prospect_id,)
            ).fetchall()
        )
    elif scope == "contact":
        target_event_ids.update(
            r["event_id"]
            for r in conn.execute(
                "SELECT event_id FROM inbox_events WHERE contact_id=?", (scope_id,)
            ).fetchall()
        )
    elif scope == "business":
        target_event_ids.update(
            r["event_id"]
            for r in conn.execute(
                "SELECT event_id FROM inbox_events WHERE prospect_id IS NULL"
            ).fetchall()
        )

    # Every action for the subject (including already-dispatched ones) has
    # receipts, approvals, policy decisions, messages and runs tied to it.
    if linked_action_ids:
        pha = ",".join("?" for _ in linked_action_ids)
        redact(
            f"UPDATE approval_requests SET payload=?, last_error=NULL, updated_at=? "
            f"WHERE action_id IN ({pha})",
            (forgotten_json, now_iso, *linked_action_ids),
        )
        redact(
            f"UPDATE receipts SET payload=?, recipient=? WHERE action_id IN ({pha})",
            (forgotten_json, "[forgotten]", *linked_action_ids),
        )
        redact(
            f"UPDATE approvals SET reason=? WHERE action_id IN ({pha})",
            ("[forgotten]", *linked_action_ids),
        )
        redact(
            f"UPDATE policy_decisions SET origin=? WHERE action_id IN ({pha})",
            (redacted_origin, *linked_action_ids),
        )
        redact(
            f"UPDATE traces SET data=? WHERE action_id IN ({pha})",
            (redacted_origin, *linked_action_ids),
        )
    if linked_receipt_ids:
        phr = ",".join("?" for _ in linked_receipt_ids)
        redact(
            f"UPDATE messages SET body=?, subject=?, metadata=? WHERE receipt_id IN ({phr})",
            ("[forgotten]", "[forgotten]", "{}", *sorted(linked_receipt_ids)),
        )
        redact(
            f"UPDATE calendar_bookings SET provider_ref=? WHERE receipt_id IN ({phr})",
            ("[forgotten]", *sorted(linked_receipt_ids)),
        )
    target_ids = {
        scope_id,
        *work_list,
        *linked_action_ids,
        *target_event_ids,
        *sorted(contact_ids),
    }
    if prospect_id:
        target_ids.add(prospect_id)
    if work_list:
        phw_ids = ",".join("?" for _ in work_list)
        redact(
            f"UPDATE policy_decisions SET origin=? WHERE work_item_id IN ({phw_ids})",
            (redacted_origin, *work_list),
        )
        redact(
            f"UPDATE runs SET payload=? WHERE work_item_id IN ({phw_ids})",
            ("{}", *work_list),
        )
        redact(
            f"UPDATE dead_letters SET payload=?, cause=? WHERE source_id IN ({phw_ids})",
            (forgotten_json, "[forgotten]", *work_list),
        )
    if prospect_id:
        redact(
            "UPDATE policy_decisions SET origin=? WHERE prospect_id=?",
            (redacted_origin, prospect_id),
        )
        redact(
            "UPDATE runs SET payload=? WHERE prospect_id=?",
            ("{}", prospect_id),
        )
    for row in conn.execute("SELECT letter_id, source_id FROM dead_letters").fetchall():
        if row["source_id"] and str(row["source_id"]) in target_ids:
            redact(
                "UPDATE dead_letters SET payload=?, cause=? WHERE letter_id=?",
                (forgotten_json, "[forgotten]", row["letter_id"]),
            )
    for row in conn.execute("SELECT command_id, payload, result FROM owner_commands").fetchall():
        text = f"{row['payload'] or ''}\n{row['result'] or ''}"
        if not any(ident and str(ident) in text for ident in target_ids):
            continue
        payload_text = row["payload"]
        result_text = row["result"]
        for term in terms_list:
            if payload_text:
                payload_text = payload_text.replace(term, "[forgotten]")
            if result_text:
                result_text = result_text.replace(term, "[forgotten]")
        if payload_text != row["payload"] or result_text != row["result"]:
            redact(
                "UPDATE owner_commands SET payload=?, result=? WHERE command_id=?",
                (payload_text, result_text, row["command_id"]),
            )
    strong_terms = [term for term in terms_list if "@" in term or len(term) >= 8]
    if strong_terms:
        for row in conn.execute("SELECT answer_id, answer FROM stakeholder_answers").fetchall():
            answer = row["answer"]
            new_answer = answer
            for term in strong_terms:
                new_answer = new_answer.replace(term, "[forgotten]")
            if new_answer != answer:
                redact(
                    "UPDATE stakeholder_answers SET answer=? WHERE answer_id=?",
                    (new_answer, row["answer_id"]),
                )

    if scope == "work":
        redact("UPDATE work_items SET payload=? WHERE work_item_id=?", (json.dumps({"forgotten": True}), scope_id))
        redact("UPDATE proposals SET payload=?, rejected_reason=? WHERE work_item_id=?",
               (json.dumps({"forgotten": True}), "[forgotten]", scope_id))
        redact("UPDATE outbox_actions SET payload=?, rendered_payload=? WHERE work_item_id=?",
               (json.dumps({"forgotten": True}), "[forgotten]", scope_id))
        redact("UPDATE commitments SET text=?, source_message=? WHERE work_item_id=?",
               ("[forgotten]", "[forgotten]", scope_id))
        redact("UPDATE traces SET data=? WHERE work_item_id=?",
               (json.dumps({"event": "subject_forgotten", "redacted": True}), scope_id))
        # event-linked messages/inbox payloads for this work item
        event_ids = set()
        if work_row is not None:
            try:
                payload = json.loads(work_row["payload"] or "{}")
                ev = (payload.get("latest_event") or {}).get("event_id")
                if ev:
                    event_ids.add(ev)
            except Exception:
                pass
            if work_row["inbound_event_id"]:
                event_ids.add(work_row["inbound_event_id"])
        for ev in event_ids:
            redact("UPDATE messages SET body=?, subject=?, metadata=? WHERE event_id=?",
                   ("[forgotten]", "[forgotten]", "{}", ev))
            redact("UPDATE inbox_events SET payload=? WHERE event_id=?", (json.dumps({"forgotten": True}), ev))
    elif scope == "prospect" and prospect_id:
        phw = ",".join("?" for _ in work_list) if work_list else None
        redact("UPDATE work_items SET payload=? WHERE prospect_id=?", (json.dumps({"forgotten": True}), prospect_id))
        redact("UPDATE messages SET body=?, subject=?, metadata=? WHERE prospect_id=?",
               ("[forgotten]", "[forgotten]", "{}", prospect_id))
        redact("UPDATE inbox_events SET payload=? WHERE prospect_id=?", (json.dumps({"forgotten": True}), prospect_id))
        redact("UPDATE proposals SET payload=?, rejected_reason=? WHERE prospect_id=?",
               (json.dumps({"forgotten": True}), "[forgotten]", prospect_id))
        redact("UPDATE outbox_actions SET payload=?, rendered_payload=? WHERE prospect_id=?",
               (json.dumps({"forgotten": True}), "[forgotten]", prospect_id))
        redact("UPDATE commitments SET text=?, source_message=? WHERE prospect_id=?",
               ("[forgotten]", "[forgotten]", prospect_id))
        redact("UPDATE opportunities SET fields=?, handoff_reason=? WHERE prospect_id=?",
               (json.dumps({"forgotten": True}), "[forgotten]", prospect_id))
        redact("UPDATE pilots SET scope=?, acceptance_criteria=?, fixture_ref=? WHERE prospect_id=?",
               ("[forgotten]", "[forgotten]", "[forgotten]", prospect_id))
        redact("UPDATE delivery_orders SET request=?, response=? WHERE prospect_id=?",
               (json.dumps({"forgotten": True}), json.dumps({"forgotten": True}), prospect_id))
        redact("UPDATE calendar_bookings SET provider_ref=? WHERE prospect_id=?", ("[forgotten]", prospect_id))
        redact("UPDATE traces SET data=? WHERE prospect_id=?",
               (json.dumps({"event": "subject_forgotten", "redacted": True}), prospect_id))
        if action_ids:
            pha = ",".join("?" for _ in action_ids)
            redact(f"UPDATE receipts SET payload=? WHERE action_id IN ({pha})",
                   (json.dumps({"forgotten": True}), *action_ids))
    elif scope == "contact":
        redact("UPDATE messages SET body=?, subject=?, metadata=? WHERE contact_id=?",
               ("[forgotten]", "[forgotten]", "{}", scope_id))
        redact("UPDATE inbox_events SET payload=? WHERE contact_id=?", (json.dumps({"forgotten": True}), scope_id))
        redact("UPDATE outbox_actions SET payload=?, rendered_payload=? WHERE contact_id=? OR recipient=?",
               (json.dumps({"forgotten": True}), "[forgotten]", scope_id, scope_id))
        redact("UPDATE contact_suppressions SET evidence=? WHERE contact_id=?", ("[forgotten]", scope_id))
        redact("UPDATE calendar_bookings SET provider_ref=? WHERE contact_id=?", ("[forgotten]", scope_id))
        if action_ids:
            pha = ",".join("?" for _ in action_ids)
            redact(f"UPDATE receipts SET payload=? WHERE action_id IN ({pha})",
                   (json.dumps({"forgotten": True}), *action_ids))
        if work_list:
            phw = ",".join("?" for _ in work_list)
            redact(f"UPDATE work_items SET payload=? WHERE work_item_id IN ({phw})",
                   (json.dumps({"forgotten": True}), *work_list))
            redact(f"UPDATE proposals SET payload=?, rejected_reason=? WHERE work_item_id IN ({phw})",
                   (json.dumps({"forgotten": True}), "[forgotten]", *work_list))
            redact(f"UPDATE traces SET data=? WHERE work_item_id IN ({phw})",
                   (json.dumps({"event": "subject_forgotten", "redacted": True}), *work_list))
            redact(f"UPDATE checkpoints SET state=?, redacted=1 WHERE work_item_id IN ({phw})",
                   (json.dumps({"redacted": True, "event": "subject_forgotten"}), *work_list))
            # Messages explicitly linked to work item events for this contact.
            for ev_row in conn.execute(
                "SELECT event_id FROM inbox_events WHERE contact_id=?", (scope_id,)
            ).fetchall():
                redact("UPDATE messages SET body=?, subject=?, metadata=? WHERE event_id=?",
                       ("[forgotten]", "[forgotten]", "{}", ev_row["event_id"]))
    elif scope == "business":
        redact("UPDATE work_items SET payload=? WHERE prospect_id IS NULL", (forgotten_json,))
        redact(
            "UPDATE proposals SET payload=?, rejected_reason=? WHERE prospect_id IS NULL",
            (forgotten_json, "[forgotten]"),
        )
        redact(
            "UPDATE outbox_actions SET payload=?, rendered_payload=? WHERE "
            "work_item_id IN (SELECT work_item_id FROM work_items WHERE prospect_id IS NULL)",
            (forgotten_json, "[forgotten]"),
        )
        redact(
            "UPDATE messages SET body=?, subject=?, metadata=? WHERE prospect_id IS NULL",
            ("[forgotten]", "[forgotten]", "{}"),
        )
        redact(
            "UPDATE inbox_events SET payload=? WHERE prospect_id IS NULL", (forgotten_json,)
        )
        redact(
            "UPDATE traces SET data=? WHERE prospect_id IS NULL",
            (redacted_origin,),
        )

    # Context traces now carry the text that entered each agent's context.
    # Scrub any trace row that still contains the forgotten subject's terms
    # outside the rows already redacted by prospect/work foreign key.
    if terms_list:
        if scope == "contact" and prospect_id:
            trace_rows = conn.execute(
                "SELECT trace_id, data FROM traces WHERE prospect_id=?",
                (prospect_id,),
            ).fetchall()
        elif scope == "business":
            trace_rows = conn.execute("SELECT trace_id, data FROM traces").fetchall()
        else:
            trace_rows = []
        for row in trace_rows:
            data_text = row["data"] or ""
            if any(term in data_text for term in terms_list):
                redact(
                    "UPDATE traces SET data=? WHERE trace_id=?",
                    (redacted_origin, row["trace_id"]),
                )

    # Linked prospect-scope memory entries may carry a forgotten contact's
    # renderings; scrub only within that same prospect, never across subjects.
    if scope == "contact" and prospect_id:
        for term in terms_list:
            conn.execute(
                "UPDATE memory_entries SET forgotten=1, tombstone=1, value='', key='forgotten', meta='{}' "
                "WHERE forgotten=0 AND scope='prospect' AND scope_id=? "
                "AND (instr(value, ?) > 0 OR instr(meta, ?) > 0)",
                (prospect_id, term, term),
            )
            conn.execute(
                "UPDATE memory_entries SET forgotten=1, tombstone=1, value='', key='forgotten', meta='{}' "
                "WHERE forgotten=0 AND scope='work' AND scope_id IN "
                "(SELECT work_item_id FROM work_items WHERE prospect_id=?) "
                "AND (instr(value, ?) > 0 OR instr(meta, ?) > 0)",
                (prospect_id, term, term),
            )

    # Minimal contact/prospect shells preserve only identity keys needed for suppression.
    if scope in {"contact", "prospect"}:
        for cid in sorted(contact_ids):
            conn.execute(
                "UPDATE contacts SET name='[forgotten]', email=NULL, profile='{}', "
                "consent = CASE WHEN EXISTS (SELECT 1 FROM contact_suppressions s WHERE s.contact_id=contacts.contact_id AND s.active=1) "
                "THEN 'opted_out' ELSE 'forgotten' END WHERE contact_id=?",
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
        "work_cancelled": cancelled_work,
        "redactions": redactions,
        "suppression_preserved": suppression_count > 0,
        "suppression_count": suppression_count,
        "reason": reason,
        "target_work_ids": work_list,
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
