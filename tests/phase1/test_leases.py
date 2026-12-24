"""Phase 1 lease fencing, checkpoint recovery, heartbeat and dead-letter tests.

Ported from the prototype ``SQLiteStore`` lease/quarantine tests and extended
to the canonical ``process_next`` lease recovery and owner ``redrive_dead_letter``
command path.
"""
import json
import threading

from operator_agent.contracts import ActionType, Proposal, ProposalKind, parse_owner_command
from operator_agent.model.scripted import ScriptedModel


def test_one_active_lease_per_prospect_under_concurrent_claims(
    make_harness, make_event, seed_prospect, pausing_model_cls
):
    model = pausing_model_cls()
    harness = make_harness(model=model)
    seed_prospect(harness.service)
    token = harness.settings.source_token
    first = harness.service.ingest_event(
        make_event("lease-1", "reply", event_id="evt-lease-1", text="Can you tell me more about scope?"), token
    )
    second = harness.service.ingest_event(
        make_event("lease-2", "reply", event_id="evt-lease-2", text="And what does the pilot include?"), token
    )
    assert first["status"] == second["status"] == "accepted"

    barrier = threading.Barrier(2)
    results = []
    lock = threading.Lock()

    def claim_worker():
        barrier.wait(timeout=5)
        result = harness.service.process_next()
        with lock:
            results.append(result)

    threads = [threading.Thread(target=claim_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert model.entered.wait(timeout=5)

    active = harness.db.fetch_all("SELECT * FROM leases WHERE status='active'")
    assert len(active) == 1
    assert active[0]["prospect_id"] == "synthetic-team"
    assert len(model.started) == 1

    model.release.set()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    statuses = sorted(result["status"] for result in results)
    assert statuses == ["done", "skipped_active_lease"]
    assert len(model.started) == 1
    assert len(model.calls) == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM leases WHERE status='active'")["c"] == 0

    remaining = harness.service.process_next()
    assert remaining["status"] == "done"
    assert len(model.started) == 2


def test_heartbeat_tick_expires_approval_and_recovers_expired_lease_with_zero_model_calls(
    make_harness, make_event, seed_prospect
):
    model = ScriptedModel()
    harness = make_harness(
        model=model,
        faults={"crash_after_lead"},
        settings_overrides={"lease_ttl_seconds": 30, "approval_ttl_seconds": 20},
    )
    seed_prospect(harness.service, prospect_id="team-a", contact_id="contact-a")
    seed_prospect(harness.service, prospect_id="team-b", contact_id="contact-b")
    token = harness.settings.source_token

    quote = harness.service.ingest_event(
        make_event(
            "quote-b",
            "reply",
            event_id="evt-quote-b",
            text="How much does the pilot cost?",
            prospect_id="team-b",
            contact_id="contact-b",
        ),
        token,
    )
    assert quote["status"] == "accepted"
    assert harness.service.process_next()["status"] == "done"
    approval = harness.db.fetch_one("SELECT * FROM approvals")
    assert approval is not None and approval["status"] == "pending"

    new_work = harness.service.ingest_event(
        make_event(
            "new-a",
            "new_prospect",
            event_id="evt-new-a",
            prospect_id="team-a",
            contact_id="contact-a",
        ),
        token,
    )
    crashed = harness.service.process_next()
    assert crashed["status"] == "error"
    assert [call["kind"] for call in model.calls] == ["engagement.reply", "lead.plan"]
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM leases WHERE prospect_id='team-a' AND status='active'"
    )["c"] == 1

    harness.clock.advance(seconds=31)
    calls_before = len(model.calls)

    tick = harness.service.heartbeat_tick()

    assert tick == {
        "expired_approvals": 1,
        "expired_leases": 1,
        "fenced_runs": 1,
        "requeued_work_items": 1,
        "model_calls": 0,
    }
    assert len(model.calls) == calls_before

    expired_approval = harness.db.fetch_one(
        "SELECT * FROM approvals WHERE approval_id=?", (approval["approval_id"],)
    )
    assert expired_approval["status"] == "expired"
    quote_action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='quote'")
    assert quote_action["status"] == "expired"
    assert quote_action["held_reason"] == "approval_expired"

    lease = harness.db.fetch_one(
        "SELECT * FROM leases WHERE prospect_id='team-a' ORDER BY rowid DESC LIMIT 1"
    )
    assert lease["status"] == "expired"
    run = harness.db.fetch_one("SELECT * FROM runs WHERE work_item_id=?", (new_work["work_item_id"],))
    assert run["status"] == "fenced"
    work = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (new_work["work_item_id"],))
    assert work["status"] == "queued"
    checkpoint = harness.db.fetch_one(
        "SELECT * FROM checkpoints WHERE work_item_id=? ORDER BY step DESC LIMIT 1",
        (new_work["work_item_id"],),
    )
    assert checkpoint is not None
    state = json.loads(checkpoint["state"])
    assert state["stage"] == "awaiting_specialist"
    assert state["delegation"]["to_agent_id"] == "research"

    second = harness.service.heartbeat_tick()
    assert second == {
        "expired_approvals": 0,
        "expired_leases": 0,
        "fenced_runs": 0,
        "requeued_work_items": 0,
        "model_calls": 0,
    }
    assert len(model.calls) == calls_before


def test_expired_lease_recovery_resumes_crashed_run_from_checkpoint_without_repeating_lead(
    make_harness, make_event, seed_prospect
):
    model = ScriptedModel()
    harness = make_harness(
        model=model,
        faults={"crash_after_lead"},
        settings_overrides={"lease_ttl_seconds": 30},
    )
    seed_prospect(harness.service)
    token = harness.settings.source_token
    new_event = harness.service.ingest_event(
        make_event("resume-new", "new_prospect", event_id="evt-resume-new"),
        token,
    )
    work_id = new_event["work_item_id"]

    crashed = harness.service.process_next()

    assert crashed["status"] == "error"
    assert [call["kind"] for call in model.calls] == ["lead.plan"]
    old_lease = harness.db.fetch_one(
        "SELECT * FROM leases WHERE prospect_id='synthetic-team' ORDER BY rowid DESC LIMIT 1"
    )
    assert old_lease["status"] == "active"
    old_run = harness.db.fetch_one("SELECT * FROM runs WHERE lease_id=?", (old_lease["lease_id"],))
    assert old_run["status"] == "running"
    work = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (work_id,))
    assert work["status"] == "processing"
    checkpoint = harness.db.fetch_one(
        "SELECT * FROM checkpoints WHERE work_item_id=? ORDER BY step DESC LIMIT 1", (work_id,)
    )
    state = json.loads(checkpoint["state"])
    assert state["stage"] == "awaiting_specialist"
    assert state["delegation"]["to_agent_id"] == "research"

    harness.clock.advance(seconds=31)
    model2 = ScriptedModel()
    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=model2,
    )

    resumed = restarted.service.process_next()

    assert resumed["status"] == "done"
    assert [call["kind"] for call in model2.calls] == ["research.assess"]
    old_lease_after = harness.db.fetch_one("SELECT * FROM leases WHERE lease_id=?", (old_lease["lease_id"],))
    assert old_lease_after["status"] == "expired"
    old_run_after = harness.db.fetch_one("SELECT * FROM runs WHERE run_id=?", (old_run["run_id"],))
    assert old_run_after["status"] == "fenced"
    leases = harness.db.fetch_all(
        "SELECT * FROM leases WHERE prospect_id='synthetic-team' ORDER BY rowid"
    )
    assert len(leases) == 2
    assert leases[-1]["version"] > old_lease["version"]
    assert leases[-1]["status"] == "released"

    restarted.service.run_until_idle()

    assert [call["kind"] for call in model2.calls] == ["research.assess", "engagement.first_contact"]
    assert [call["kind"] for call in model.calls] == ["lead.plan"]
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='first_contact'")
    assert action["status"] in {"sent", "reconciled"}
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_id,))["status"] == "done"


def test_stale_old_lease_cannot_commit_proposal_and_restart_resumes(
    make_harness, make_event, seed_prospect
):
    harness = make_harness(
        faults={"crash_after_lead"},
        settings_overrides={"lease_ttl_seconds": 30},
    )
    seed_prospect(harness.service)
    token = harness.settings.source_token
    new_event = harness.service.ingest_event(
        make_event("stale-new", "new_prospect", event_id="evt-stale-new"), token
    )
    work_id = new_event["work_item_id"]
    assert harness.service.process_next()["status"] == "error"
    old_lease = harness.db.fetch_one(
        "SELECT * FROM leases WHERE prospect_id='synthetic-team' ORDER BY rowid DESC LIMIT 1"
    )
    old_run = harness.db.fetch_one("SELECT * FROM runs WHERE lease_id=?", (old_lease["lease_id"],))
    harness.clock.advance(seconds=31)

    stale_proposal = Proposal(
        proposal_id="prop-stale",
        kind=ProposalKind.MESSAGE,
        agent_id="prospect_engagement",
        work_item_id=work_id,
        prospect_id="synthetic-team",
        template_id="reply_v1",
        recipient_id="synthetic-contact",
        action_type=ActionType.REPLY,
        claim_refs=["forge-c1"],
        free_text="Late stale output from an expired lease.",
    )

    rejected = harness.service.commit_proposal(old_run["run_id"], stale_proposal)

    assert rejected["status"] == "rejected"
    assert rejected["reason"] == "stale_lease"
    saved = harness.db.fetch_one("SELECT * FROM proposals WHERE proposal_id='prop-stale'")
    assert saved is not None
    assert saved["status"] == "rejected"
    assert saved["rejected_reason"] == "stale_lease"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
    assert harness.db.fetch_one("SELECT status FROM runs WHERE run_id=?", (old_run["run_id"],))["status"] == "fenced"

    model2 = ScriptedModel()
    restarted = make_harness(
        settings=harness.settings,
        clock=harness.clock,
        services=harness.services,
        model=model2,
    )
    restarted.service.run_until_idle()

    assert [call["kind"] for call in model2.calls] == ["research.assess", "engagement.first_contact"]
    assert harness.services.effect_counts()["mail"] == 1
    assert harness.db.fetch_one("SELECT status FROM leases WHERE lease_id=?", (old_lease["lease_id"],))["status"] == "expired"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='first_contact'")["c"] == 1


def test_queued_work_for_another_prospect_progresses_while_first_lease_is_active(
    make_harness, make_event, seed_prospect, pausing_model_cls
):
    model = pausing_model_cls()
    harness = make_harness(model=model)
    seed_prospect(harness.service, prospect_id="team-a", contact_id="contact-a")
    seed_prospect(harness.service, prospect_id="team-b", contact_id="contact-b")
    token = harness.settings.source_token
    first = harness.service.ingest_event(
        make_event(
            "reply-a",
            "reply",
            event_id="evt-reply-a",
            text="Can you tell me more about scope?",
            prospect_id="team-a",
            contact_id="contact-a",
        ),
        token,
    )
    second = harness.service.ingest_event(
        make_event(
            "reply-b",
            "reply",
            event_id="evt-reply-b",
            text="Can you tell me more about scope?",
            prospect_id="team-b",
            contact_id="contact-b",
        ),
        token,
    )
    work_a = first["work_item_id"]
    work_b = second["work_item_id"]
    model.pause_work_item_id = work_a

    results = {}

    def run_first():
        results["first"] = harness.service.process_next()

    thread = threading.Thread(target=run_first)
    thread.start()
    assert model.entered.wait(timeout=5)

    active = harness.db.fetch_all("SELECT * FROM leases WHERE status='active'")
    assert len(active) == 1
    assert active[0]["prospect_id"] == "team-a"
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_a,))["status"] == "processing"

    other = harness.service.process_next()

    assert other is not None
    assert other["status"] == "done"
    assert other["work_item_id"] == work_b
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_b,))["status"] == "done"
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_a,))["status"] == "processing"
    active_after = harness.db.fetch_all("SELECT * FROM leases WHERE status='active'")
    assert len(active_after) == 1
    assert active_after[0]["prospect_id"] == "team-a"
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE prospect_id='team-b' AND action_type='reply'"
    )["c"] == 1
    assert harness.db.fetch_one(
        "SELECT COUNT(*) AS c FROM outbox_actions WHERE prospect_id='team-a' AND action_type='reply'"
    )["c"] == 0
    assert [call["work_item_id"] for call in model.calls] == [work_b]
    assert model.started and len(model.started) == 2

    model.release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert results["first"]["status"] == "done"
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_a,))["status"] == "done"

    harness.service.dispatch_tick()
    assert harness.services.effect_counts()["mail"] == 2


def test_invalid_work_payload_is_quarantined_and_owner_redrive_reuses_work_id(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    seeded = seed_prospect(harness.service)
    token = harness.settings.source_token
    poison = harness.service.ingest_event(
        make_event("poison", "reply", event_id="evt-poison", text="Poison payload reply"), token
    )
    healthy = harness.service.ingest_event(
        make_event("healthy", "reply", event_id="evt-healthy", text="Healthy reply asking about scope?"), token
    )
    poison_id = poison["work_item_id"]
    healthy_id = healthy["work_item_id"]
    harness.db.execute("UPDATE work_items SET payload=? WHERE work_item_id=?", ("not-json", poison_id))

    quarantined = harness.service.process_next()

    assert quarantined["status"] == "quarantined"
    assert quarantined["work_item_id"] == poison_id
    assert quarantined["cause"] == "malformed_work_payload"
    assert quarantined["letter_id"]
    assert harness.model.calls == []
    letter = harness.db.fetch_one("SELECT * FROM dead_letters WHERE letter_id=?", (quarantined["letter_id"],))
    assert letter["source_table"] == "work_items"
    assert letter["source_id"] == poison_id
    assert letter["cause"] == "malformed_work_payload"
    assert letter["status"] == "quarantined"
    poison_work = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (poison_id,))
    assert poison_work["status"] == "dead_letter"
    assert poison_work["failure_cause"] == "malformed_work_payload"

    healthy_result = harness.service.process_next()
    assert healthy_result["status"] == "done"
    assert healthy_result["work_item_id"] == healthy_id
    assert len(harness.model.calls) == 1

    repaired_payload = {
        "prospect_id": "synthetic-team",
        "contact_id": "synthetic-contact",
        "opportunity_id": seeded["opportunity_id"],
        "latest_event": {
            "event_id": "evt-poison",
            "text": "Repaired reply asking about scope?",
            "subject": "Repaired",
            "metadata": {"product_id": "forge"},
            "type": "reply",
            "received_at": "2026-12-23T12:00:00+00:00",
        },
        "reply_purpose": "reply",
    }
    command = parse_owner_command(
        {
            "command_id": "redrive-poison",
            "type": "redrive_dead_letter",
            "issued_at": "2026-12-23T12:00:00+00:00",
            "letter_id": quarantined["letter_id"],
            "repair": repaired_payload,
        }
    )
    redrive = harness.service.submit_owner_command(command, harness.settings.owner_token)

    assert redrive["status"] == "applied"
    assert redrive["work_item_id"] == poison_id
    assert redrive["original_cause"] == "malformed_work_payload"
    assert redrive["requeued"] is True
    dead = harness.db.fetch_one("SELECT * FROM dead_letters WHERE letter_id=?", (quarantined["letter_id"],))
    assert dead["status"] == "redriven"
    assert dead["source_id"] == poison_id
    assert dead["original_cause"] == "malformed_work_payload"
    assert poison_id in dead["resolution"]
    requeued = harness.db.fetch_one("SELECT * FROM work_items WHERE work_item_id=?", (poison_id,))
    assert requeued["status"] == "queued"
    assert requeued["failure_cause"] is None
    assert requeued["retry_count"] >= 1
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 2
    assert json.loads(requeued["payload"])["latest_event"]["event_id"] == "evt-poison"

    repaired = harness.service.process_next()

    assert repaired["status"] == "done"
    assert repaired["work_item_id"] == poison_id
    assert len(harness.model.calls) == 2
    assert harness.model.calls[-1]["work_item_id"] == poison_id
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (poison_id,))["status"] == "done"

    harness.service.dispatch_tick()
    assert harness.services.effect_counts()["mail"] == 2
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='reply'")["c"] == 2
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 2
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 2


def test_legacy_outreach_missing_quote_hash_quarantines_then_redrive_processes_same_work_id(
    make_harness, seed_prospect
):
    harness = make_harness()
    seed_prospect(harness.service)
    enqueued = harness.service.enqueue_work(
        purpose="outreach_legacy",
        cause_key="legacy:evt-legacy",
        prospect_id="synthetic-team",
        payload={"prospect_id": "synthetic-team", "contact_id": "synthetic-contact"},
    )
    work_id = enqueued["work_item_id"]
    assert enqueued["created"] is True

    quarantined = harness.service.process_next()

    assert quarantined["status"] == "quarantined"
    assert quarantined["work_item_id"] == work_id
    assert quarantined["cause"] == "missing_quote_hash"
    assert harness.model.calls == []
    letter = harness.db.fetch_one("SELECT * FROM dead_letters WHERE letter_id=?", (quarantined["letter_id"],))
    assert letter["source_table"] == "work_items"
    assert letter["source_id"] == work_id
    assert letter["cause"] == "missing_quote_hash"
    assert json.loads(letter["payload"])["contact_id"] == "synthetic-contact"

    command = parse_owner_command(
        {
            "command_id": "redrive-legacy",
            "type": "redrive_dead_letter",
            "issued_at": "2026-12-23T12:00:00+00:00",
            "letter_id": quarantined["letter_id"],
            "repair": {"quote_hash": "sha256:synthetic-fixture"},
        }
    )
    redrive = harness.service.submit_owner_command(command, harness.settings.owner_token)

    assert redrive["status"] == "applied"
    assert redrive["work_item_id"] == work_id
    assert redrive["original_cause"] == "missing_quote_hash"
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM work_items")["c"] == 1

    repaired = harness.service.process_next()

    assert repaired["status"] == "done"
    assert repaired["work_item_id"] == work_id
    assert len(harness.model.calls) == 1
    assert harness.model.calls[0]["kind"] == "engagement.follow_up"
    assert harness.model.calls[0]["work_item_id"] == work_id

    harness.service.dispatch_tick()
    assert harness.services.effect_counts()["mail"] == 1
    action = harness.db.fetch_one("SELECT * FROM outbox_actions WHERE action_type='follow_up'")
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    assert harness.db.fetch_one("SELECT status FROM work_items WHERE work_item_id=?", (work_id,))["status"] == "done"
