"""P0-04: required offer/claim/template context is protected, scoped and visible when missing."""
from __future__ import annotations

import copy
import json

import pytest

from operator_agent.registries.defaults import PRODUCTS_DEFAULT


def _add_extra_products(service, count: int) -> list[str]:
    template = copy.deepcopy(PRODUCTS_DEFAULT[1])
    added: list[str] = []
    for index in range(count):
        product_id = f"extra-product-{index}"
        data = copy.deepcopy(template)
        data["product_id"] = product_id
        data["name"] = f"Extra product {index}"
        data["claims"] = [
            {
                **claim,
                "claim_id": f"{product_id}-{claim['claim_id']}",
            }
            for claim in data["claims"]
        ]
        service.registry.insert_entry(
            "product",
            data,
            status="active",
            change_reason="p0-04 test catalogue entry",
        )
        added.append(product_id)
    return added


def test_ten_products_still_produce_outreach_with_protected_scoped_offer_and_templates(
    make_harness, make_event, seed_prospect, recording_model_cls
):
    harness = make_harness(model=recording_model_cls())
    service = harness.service
    extra_ids = _add_extra_products(service, 8)
    assert len(service.registry.products()) == 10
    seed_prospect(service)

    queued = service.ingest_event(
        make_event(
            "ten-products-new",
            "new_prospect",
            event_id="evt-ten-products-new",
            metadata={},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()

    action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='first_contact'"
    )
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    assert harness.services.effect_counts()["mail"] == 1

    engagement_tasks = [
        task for task in harness.model.tasks if task.kind == "engagement.first_contact"
    ]
    assert engagement_tasks, "first-contact model call did not happen with ten products"
    task = engagement_tasks[-1]
    product_ids = [p["product_id"] for p in task.context["business"]["products"]]
    assert product_ids == ["forge"]
    assert not (set(product_ids) & set(extra_ids))
    assert task.context["business"]["templates"]

    trace_row = harness.db.fetch_one(
        "SELECT data FROM traces WHERE kind='context_assembled' "
        "AND agent_id='prospect_engagement' ORDER BY rowid DESC LIMIT 1"
    )
    trace = json.loads(trace_row["data"])
    sections = {section["name"]: section for section in trace["sections"]}
    assert sections["product_offer_and_claims"]["protected"] is True
    assert sections["approved_templates"]["protected"] is True
    rendered = "\n".join(section["text"] for section in task.sections)
    assert "forge" in rendered
    assert all(extra_id not in rendered for extra_id in extra_ids)


@pytest.mark.parametrize(
    ("kind", "missing_section"),
    [("instruction", "approved_templates"), ("product", "product_offer_and_claims")],
)
def test_missing_required_context_fails_work_visibly_instead_of_done(
    make_harness, seed_prospect, kind, missing_section
):
    harness = make_harness()
    service = harness.service
    seeded = seed_prospect(service)
    with harness.db.transaction() as conn:
        conn.execute(
            "UPDATE registry_entries SET status='superseded' WHERE kind=? AND status='active'",
            (kind,),
        )
    work = service.enqueue_work(
        purpose="first_contact",
        cause_key=f"first_contact:p0-04:{kind}",
        prospect_id=seeded["prospect_id"],
        opportunity_id=seeded["opportunity_id"],
        payload={
            "prospect_id": seeded["prospect_id"],
            "contact_id": "synthetic-contact",
            "opportunity_id": seeded["opportunity_id"],
        },
    )
    assert work["created"] is True

    result = service.process_next()

    assert result["status"] == "quarantined"
    assert result["cause"].startswith("missing_required_context:")
    assert missing_section in result["cause"]
    work_row = harness.db.fetch_one(
        "SELECT * FROM work_items WHERE work_item_id=?", (work["work_item_id"],)
    )
    assert work_row["status"] == "dead_letter"
    assert missing_section in work_row["failure_cause"]
    letter = harness.db.fetch_one("SELECT * FROM dead_letters WHERE source_id=?", (work["work_item_id"],))
    assert letter is not None and letter["status"] == "quarantined"
    assert harness.model.calls == []
    assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions")["c"] == 0
