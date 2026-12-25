"""P1-07: every agent step records its trigger and recoverable context content."""
from __future__ import annotations

import json

from operator_agent.contracts import parse_owner_command


def _forget(service, *, scope: str, scope_id: str, command_id: str) -> dict:
    command = parse_owner_command(
        {
            "command_id": command_id,
            "type": "forget_subject",
            "issued_at": service._now().isoformat(),
            "scope": scope,
            "scope_id": scope_id,
            "reason": "verified_forget_request",
        }
    )
    return service.submit_owner_command(command, service.settings.owner_token)


def test_agent_steps_record_trigger_and_recoverable_context_content(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service, company="Trace Content Company")
    queued = service.ingest_event(
        make_event(
            "p1-07-new",
            "new_prospect",
            event_id="evt-p1-07-new",
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()

    context_rows = harness.db.fetch_all(
        "SELECT agent_id, data FROM traces WHERE kind='context_assembled' ORDER BY rowid"
    )
    assert context_rows
    all_section_text: list[str] = []
    for row in context_rows:
        data = json.loads(row["data"])
        assert data.get("trigger"), (row["agent_id"], data.get("task_kind"))
        assert data.get("trigger_detail"), (row["agent_id"], data.get("task_kind"))
        assert data["sections"]
        for section in data["sections"]:
            assert "text" in section, section.get("name")
            assert section["text"], section.get("name")
            all_section_text.append(section["text"])
    # The actual content that entered context is recoverable, not only names/tokens.
    assert "Trace Content Company" in "\n".join(all_section_text)

    agent_run_rows = harness.db.fetch_all(
        "SELECT data FROM traces WHERE kind='agent_run' ORDER BY rowid"
    )
    assert agent_run_rows
    for row in agent_run_rows:
        data = json.loads(row["data"])
        assert data.get("trigger")
        assert data.get("trigger_detail")

    # The inbound event is named as the trigger of the work it started.
    triggers = {
        json.loads(row["data"]).get("trigger")
        for row in context_rows
    }
    assert any("evt-p1-07-new" in str(trigger) for trigger in triggers)


def test_forget_prospect_scrubs_context_text_from_traces(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    marker = "TRACE_FORGET_MARKER_7A1"
    seed_prospect(service, company=marker)
    service.ingest_event(
        make_event("p1-07-forget", "new_prospect", event_id="evt-p1-07-forget"),
        harness.settings.source_token,
    )
    service.run_until_idle()

    before = "\n".join(
        row["data"]
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='context_assembled'"
        )
    )
    assert marker in before

    result = _forget(
        service,
        scope="prospect",
        scope_id="synthetic-team",
        command_id="p1-07-forget-prospect",
    )
    assert result["scrub_status"] == "complete"
    after = "\n".join(
        row["data"] for row in harness.db.fetch_all("SELECT data FROM traces")
    )
    assert marker not in after


def test_forget_contact_scrubs_context_text_that_mentions_contact(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    marker = "CONTACT_TRACE_MARKER_9B2"
    seed_prospect(
        service,
        contacts=[
            {
                "contact_id": "synthetic-contact",
                "name": f"{marker} Person",
                "role": "Lead",
                "email": "synthetic-contact@market.example",
                "consent": "unknown",
            }
        ],
    )
    service.ingest_event(
        make_event("p1-07-contact", "new_prospect", event_id="evt-p1-07-contact"),
        harness.settings.source_token,
    )
    service.run_until_idle()

    before = "\n".join(
        row["data"]
        for row in harness.db.fetch_all(
            "SELECT data FROM traces WHERE kind='context_assembled'"
        )
    )
    assert marker in before

    result = _forget(
        service,
        scope="contact",
        scope_id="synthetic-contact",
        command_id="p1-07-forget-contact",
    )
    assert result["scrub_status"] == "complete"
    after = "\n".join(
        row["data"] for row in harness.db.fetch_all("SELECT data FROM traces")
    )
    assert marker not in after


def test_traces_do_not_contain_configured_tokens(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    seed_prospect(service)
    service.ingest_event(
        make_event("p1-07-tokens", "new_prospect", event_id="evt-p1-07-tokens"),
        harness.settings.source_token,
    )
    service.run_until_idle()
    traces_text = "\n".join(
        row["data"] for row in harness.db.fetch_all("SELECT data FROM traces")
    )
    for token in (
        harness.settings.owner_token,
        harness.settings.source_token,
        harness.settings.stakeholder_token,
    ):
        assert token not in traces_text
