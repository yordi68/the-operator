"""Phase 1 persistence, ingress, consent and transaction-boundary tests.

Ported from the prototype ``SQLiteStore`` tests onto the canonical
``OperatorService`` -> ``Database`` path. Canonical terms mapped:
duplicate key ``(source, external_event_id)``; explicit opt-out is a
model-free ingress path; outbox actions are ``outbox_actions`` rows.
"""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from operator_agent.api import create_app
from operator_agent.config import Settings
from operator_agent.adapters.fakes import FakeServices
from operator_agent.core.auth import UnauthorizedError
from operator_agent.core.clock import DeterministicClock
from operator_agent.persistence.db import Database


def test_migrations_001_002_reopen_with_schema_versions_and_data_intact(tmp_path):
    path = tmp_path / "operator.sqlite"
    db = Database(path)
    assert db.current_version() == 0

    applied = db.migrate()

    assert applied == [1, 2, 3, 4]
    versions = [row["version"] for row in db.fetch_all("SELECT version FROM schema_migrations ORDER BY version")]
    assert versions == [1, 2, 3, 4]
    tables = {
        row["name"]
        for row in db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "inbox_events",
        "work_items",
        "outbox_actions",
        "attempts",
        "receipts",
        "contact_suppressions",
        "contact_holds",
        "registry_entries",
        "memory_entries",
        "commitments",
        "checkpoints",
        "spend_ledger",
        "owner_commands",
        "messages",
        "calendar_bookings",
        "delivery_orders",
        "pilots",
        "dead_letters",
        "tool_invocations",
    } <= tables

    now = "2026-12-23T12:00:00+00:00"
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO prospects(prospect_id, company, profile, created_at, updated_at) VALUES(?,?,?,?,?)",
            ("reopen-team", "Reopen Co", "{}", now, now),
        )
        conn.execute(
            "INSERT INTO inbox_events(event_id, source, external_event_id, type, received_at, payload, status) "
            "VALUES(?,?,?,?,?,?,?)",
            ("evt-reopen", "local_market", "reopen-1", "reply", now, "{}", "processed"),
        )
        conn.execute(
            "INSERT INTO memory_entries(entry_id, scope, scope_id, key, value, source, observed_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("mem-reopen", "prospect", "reopen-team", "fact:note", "reopen marker", "test", now),
        )

    reopened = Database(path)
    assert reopened.migrate() == []
    assert reopened.current_version() == 4
    assert [
        row["version"] for row in reopened.fetch_all("SELECT version FROM schema_migrations ORDER BY version")
    ] == [1, 2, 3, 4]
    assert reopened.fetch_one("SELECT company FROM prospects WHERE prospect_id=?", ("reopen-team",))["company"] == "Reopen Co"
    assert reopened.fetch_one("SELECT value FROM memory_entries WHERE entry_id=?", ("mem-reopen",))["value"] == "reopen marker"
    assert reopened.fetch_one("SELECT status FROM inbox_events WHERE event_id=?", ("evt-reopen",))["status"] == "processed"


def test_duplicate_delivery_scope_is_the_verified_source(make_harness, make_event, seed_prospect):
    harness = make_harness()
    seed_prospect(harness.service)
    token = harness.settings.source_token

    first = harness.service.ingest_event(
        make_event("event-1", "reply", event_id="evt-1", text="First delivery"), token
    )
    duplicate = harness.service.ingest_event(
        make_event("event-1", "reply", event_id="evt-duplicate", text="Duplicate delivery"), token
    )
    distinct_source = harness.service.ingest_event(
        make_event("event-1", "reply", event_id="evt-sim", source="sim_hours", text="Same id, other source"),
        token,
    )

    assert first["status"] == "accepted"
    assert first["event_id"] == "evt-1"
    assert first["work_item_id"]
    assert duplicate["status"] == "deduplicated"
    assert duplicate["event_id"] == "evt-1"
    assert duplicate.get("work_item_id") is None
    assert distinct_source["status"] == "accepted"
    assert distinct_source["event_id"] == "evt-sim"
    assert distinct_source["work_item_id"] and distinct_source["work_item_id"] != first["work_item_id"]

    inbox = harness.db.fetch_all("SELECT source, external_event_id, event_id FROM inbox_events ORDER BY rowid")
    assert [(row["source"], row["external_event_id"]) for row in inbox] == [
        ("local_market", "event-1"),
        ("sim_hours", "event-1"),
    ]
    work_items = harness.db.fetch_all("SELECT work_item_id FROM work_items")
    assert len(work_items) == 2
    assert harness.model.calls == []


def test_bad_source_token_raises_unauthorized_with_zero_domain_writes(
    make_harness, make_event, seed_prospect, snapshot_business
):
    harness = make_harness()
    seed_prospect(harness.service)
    event = make_event("bad-token-event", "reply", event_id="evt-bad-token", text="Should not commit")
    before = snapshot_business(harness.db)

    with pytest.raises(UnauthorizedError):
        harness.service.ingest_event(event, "not-the-source-token")

    assert snapshot_business(harness.db) == before
    assert harness.model.calls == []
    assert all(count == 0 for count in harness.services.effect_counts().values())

    accepted = harness.service.ingest_event(event, harness.settings.source_token)
    assert accepted["status"] == "accepted"
    assert accepted["event_id"] == "evt-bad-token"


def test_work_item_insert_failure_rolls_back_inbox_message_and_work_then_retry_succeeds(
    make_harness, make_event, seed_prospect, snapshot_business
):
    harness = make_harness()
    seed_prospect(harness.service)
    event = make_event(
        "rollback-reply", "reply", event_id="evt-rollback", text="Does the rollback cover my message?"
    )
    before = snapshot_business(harness.db)
    with sqlite3.connect(harness.path) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_work BEFORE INSERT ON work_items
            BEGIN
                SELECT RAISE(ABORT, 'injected transaction failure');
            END
            """
        )

    with pytest.raises(sqlite3.DatabaseError, match="injected transaction failure"):
        harness.service.ingest_event(event, harness.settings.source_token)

    assert snapshot_business(harness.db) == before
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM inbox_events")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages")["c"] == 0
    assert harness.model.calls == []
    assert all(count == 0 for count in harness.services.effect_counts().values())

    with sqlite3.connect(harness.path) as connection:
        connection.execute("DROP TRIGGER reject_work")

    retried = harness.service.ingest_event(event, harness.settings.source_token)
    assert retried["status"] == "accepted"
    assert retried["event_id"] == "evt-rollback"
    assert harness.db.fetch_one("SELECT status FROM inbox_events WHERE event_id=?", ("evt-rollback",))["status"] == "processed"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE event_id=?", ("evt-rollback",))["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 1

    harness.service.run_until_idle()
    assert len(harness.model.calls) == 1
    assert harness.services.effect_counts()["mail"] == 1


def test_suppression_write_failure_rolls_back_consent_inbox_and_message_then_retry_succeeds(
    make_harness, make_event, seed_prospect, snapshot_business
):
    harness = make_harness()
    seed_prospect(harness.service)
    event = make_event(
        "optout-rollback", "opt_out", event_id="evt-optout-rollback", text="Stop contacting me"
    )
    before = snapshot_business(harness.db)
    with sqlite3.connect(harness.path) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_suppression BEFORE INSERT ON contact_suppressions
            BEGIN
                SELECT RAISE(ABORT, 'injected suppression failure');
            END
            """
        )

    with pytest.raises(sqlite3.DatabaseError, match="injected suppression failure"):
        harness.service.ingest_event(event, harness.settings.source_token)

    assert snapshot_business(harness.db) == before
    assert harness.db.fetch_one("SELECT consent FROM contacts WHERE contact_id=?", ("synthetic-contact",))["consent"] == "unknown"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM inbox_events")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM contact_suppressions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages")["c"] == 0
    assert harness.model.calls == []

    with sqlite3.connect(harness.path) as connection:
        connection.execute("DROP TRIGGER reject_suppression")

    accepted = harness.service.ingest_event(event, harness.settings.source_token)
    assert accepted["status"] == "accepted"
    assert accepted["suppression_id"]
    suppression = harness.db.fetch_one(
        "SELECT * FROM contact_suppressions WHERE contact_id=?", ("synthetic-contact",)
    )
    assert suppression["active"] == 1
    assert suppression["source_event_id"] == "evt-optout-rollback"
    assert suppression["reason"] == "explicit_opt_out"
    assert harness.db.fetch_one("SELECT consent FROM contacts WHERE contact_id=?", ("synthetic-contact",))["consent"] == "opted_out"
    assert harness.db.fetch_one("SELECT status FROM inbox_events WHERE event_id=?", ("evt-optout-rollback",))["status"] == "processed"
    assert harness.model.calls == []
    assert all(count == 0 for count in harness.services.effect_counts().values())


def test_explicit_opt_out_commits_before_acceptance_skips_model_and_blocks_pending_actions(
    tmp_path, constants, event_payload, seed_prospect
):
    settings = Settings(
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        owner_token=constants.owner_token,
        source_token=constants.source_token,
    )
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    app = create_app(settings, clock=clock, services=services)
    source_headers = {"Authorization": f"Bearer {constants.source_token}"}

    with TestClient(app) as client:
        seed_prospect(app.state.service)
        quote = client.post(
            "/local/events",
            headers=source_headers,
            json=event_payload("quote-1", "reply", text="How much does the pilot cost?"),
        )
        assert quote.status_code == 202
        assert len(app.state.model.calls) == 1
        approval = app.state.db.fetch_one("SELECT * FROM approvals")
        action = app.state.db.fetch_one(
            "SELECT * FROM outbox_actions WHERE action_type='quote'"
        )
        assert approval is not None and approval["status"] == "pending"
        assert action is not None and action["status"] == "pending_approval"

        opt_out = client.post(
            "/local/events",
            headers=source_headers,
            json=event_payload("optout-1", "opt_out", text="Stop contacting me"),
        )

        assert opt_out.status_code == 202
        result = opt_out.json()
        assert result["status"] == "accepted"
        assert result["work_item_id"] is None
        assert result["result"]["model_calls"] == 0
        assert len(app.state.model.calls) == 1  # zero new model calls

        suppression = app.state.db.fetch_one(
            "SELECT * FROM contact_suppressions WHERE contact_id=?", ("synthetic-contact",)
        )
        assert suppression is not None
        assert suppression["active"] == 1
        assert suppression["source_event_id"] == result["event_id"]
        assert suppression["reason"] == "explicit_opt_out"
        assert app.state.db.fetch_one(
            "SELECT consent FROM contacts WHERE contact_id=?", ("synthetic-contact",)
        )["consent"] == "opted_out"
        assert app.state.db.fetch_one(
            "SELECT status FROM inbox_events WHERE event_id=?", (result["event_id"],)
        )["status"] == "processed"

        blocked = app.state.db.fetch_one(
            "SELECT * FROM outbox_actions WHERE action_type='quote'"
        )
        assert blocked["status"] == "blocked"
        assert blocked["held_reason"] == "contact_opted_out"
        assert blocked["receipt_id"] is None
        blocked_approval = app.state.db.fetch_one(
            "SELECT status FROM approvals WHERE approval_id=?", (approval["approval_id"],)
        )
        assert blocked_approval["status"] in {"stale", "rejected", "expired"}
        assert services.effect_counts()["mail"] == 0
        assert services.effect_counts()["calendar"] == 0
        assert services.effect_counts()["delivery"] == 0

        later = client.post(
            "/local/events",
            headers=source_headers,
            json=event_payload("later-1", "reply", text="Actually can you tell me more?"),
        )

        assert later.status_code == 202
        assert later.json()["status"] == "accepted"
        assert later.json()["work_item_id"] is None
        assert len(app.state.model.calls) == 1
        assert app.state.db.fetch_one(
            "SELECT consent FROM contacts WHERE contact_id=?", ("synthetic-contact",)
        )["consent"] == "opted_out"
        assert app.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM contact_suppressions WHERE contact_id=? AND active=1",
            ("synthetic-contact",),
        )["c"] == 1
        assert app.state.db.fetch_one(
            "SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='reply'"
        )["c"] == 0
        assert services.effect_counts()["mail"] == 0
        assert services.effect_counts()["calendar"] == 0
        assert services.effect_counts()["delivery"] == 0


def test_ambiguous_opt_out_places_contact_hold_and_blocks_dispatch(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    seed_prospect(harness.service)
    token = harness.settings.source_token
    queued = harness.service.ingest_event(
        make_event("reply-queued", "reply", event_id="evt-reply-queued", text="Can you tell me more about scope?"),
        token,
    )
    assert queued["status"] == "accepted"
    processed = harness.service.process_next()
    assert processed["status"] == "done"
    action_before = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action_before["status"] == "eligible"
    assert len(harness.model.calls) == 1

    ambiguous = harness.service.ingest_event(
        make_event("ambiguous-1", "ambiguous_opt_out", event_id="evt-ambiguous", text="Maybe unsubscribe?"),
        token,
    )

    assert ambiguous["status"] == "accepted"
    assert ambiguous["model_calls"] == 0
    assert len(harness.model.calls) == 1
    hold = harness.db.fetch_one(
        "SELECT * FROM contact_holds WHERE contact_id=? AND status='active'", ("synthetic-contact",)
    )
    assert hold is not None
    assert hold["reason"] == "ambiguous_opt_out"
    assert hold["source_event_id"] == "evt-ambiguous"
    action_after = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action_before["action_id"],))
    assert action_after["status"] == "blocked"
    assert action_after["held_reason"] == "contact_on_hold"
    assert action_after["receipt_id"] is None

    harness.service.dispatch_tick()

    action_final = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action_before["action_id"],))
    assert action_final["status"] == "blocked"
    assert action_final["receipt_id"] is None
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.services.effect_counts()["calendar"] == 0
    assert harness.services.effect_counts()["delivery"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0


@pytest.mark.parametrize("block", ["contact_hold", "opted_out"])
def test_dispatcher_rechecks_contact_hold_and_opt_out_before_release(
    make_harness, make_event, seed_prospect, block
):
    harness = make_harness()
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event("release-race", "reply", event_id="evt-release-race", text="Can you tell me more about scope?"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    assert harness.service.process_next()["status"] == "done"
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action["status"] == "eligible"
    now_iso = "2026-12-23T12:00:00+00:00"

    with harness.db.transaction() as conn:
        if block == "contact_hold":
            conn.execute(
                "INSERT INTO contact_holds(hold_id, contact_id, reason, source_event_id, created_at, status) "
                "VALUES(?,?,?,?,?,'active')",
                ("hold-race", "synthetic-contact", "manual_review", "evt-hold-race", now_iso),
            )
        else:
            conn.execute(
                "INSERT INTO contact_suppressions(suppression_id, contact_id, scope, reason, source_event_id, "
                "committed_at, active, evidence) VALUES(?,?,?,?,?,?,1,?)",
                ("sup-race", "synthetic-contact", "contact", "explicit_opt_out", "evt-opt-race", now_iso, ""),
            )
            conn.execute(
                "UPDATE contacts SET consent='opted_out', updated_at=? WHERE contact_id=?",
                (now_iso, "synthetic-contact"),
            )

    report = harness.service.dispatch_tick()

    expected_reason = "contact_on_hold" if block == "contact_hold" else "contact_opted_out"
    assert report["dispatched"] == 0
    blocked = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_id=?", (action["action_id"],))
    assert blocked["status"] == "blocked"
    assert blocked["held_reason"] == expected_reason
    assert blocked["receipt_id"] is None
    assert harness.services.effect_counts()["mail"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM attempts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0


def test_proposal_commit_and_outbox_action_share_one_transaction(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    seed_prospect(harness.service)
    queued = harness.service.ingest_event(
        make_event("atomic-reply", "reply", event_id="evt-atomic", text="Can you tell me more about scope?"),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    with sqlite3.connect(harness.path) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_outbox BEFORE INSERT ON outbox_actions
            BEGIN
                INSERT INTO injected_outbox_failure VALUES (1);
            END
            """
        )

    failed = harness.service.process_next()

    assert failed["status"] == "error"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM policy_decisions")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 0
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 0
    assert harness.services.effect_counts()["mail"] == 0
    work = harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (queued["work_item_id"],))
    assert work["status"] == "processing"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM leases WHERE status='active'")["c"] == 1

    with sqlite3.connect(harness.path) as connection:
        connection.execute("DROP TRIGGER reject_outbox")
    harness.clock.advance(seconds=harness.settings.lease_ttl_seconds + 1)
    harness.service.run_until_idle()

    assert len(harness.model.calls) == 2
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='reply'")
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
