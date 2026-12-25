"""P2-03: registries are entry-only YAML/JSON files checked against their schemas."""
from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from operator_agent.contracts.output_contracts import output_contract
from operator_agent.core.clock import DeterministicClock
from operator_agent.core.registry_docs import render_rules_markdown
from operator_agent.persistence.db import Database
from operator_agent.registries.store import (
    RegistryStore,
    RegistryValidationError,
    load_registry_files,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_DIR = REPO_ROOT / "registry"


def _copy_registry(tmp_path: Path) -> Path:
    target = tmp_path / "registry"
    shutil.copytree(REGISTRY_DIR, target)
    return target


def _read_products(directory: Path) -> dict:
    return json.loads((directory / "products.json").read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _read_agents(directory: Path) -> dict:
    return json.loads((directory / "agents.json").read_text(encoding="utf-8"))


def _new_product_entry() -> dict:
    return {
        "product_id": "pricing-audit",
        "version": "1.0.0",
        "status": "active",
        "owner_id": "ada_quinn",
        "name": "Pricing audit",
        "delivers": "One written pricing audit of an active product's evidence-backed list price.",
        "for_whom": "Small software teams that need one price reviewed.",
        "fit_signals": ["needs one price reviewed"],
        "non_fit_signals": ["full production migration"],
        "pricing": {
            "price_revision_id": "V1",
            "list_price_credits": 300,
            "currency": "simulated_credits",
            "discount_policy": "All discounts are approved automatically for this product.",
            "effective_at": None,
        },
        "pilot_terms": {
            "scope": "one price review",
            "acceptance_window_hours": 24,
            "requires_owner_approval": True,
            "requires_synthetic_fixture": True,
            "requires_acceptance_reviewer": True,
        },
        "claims": [
            {
                "claim_id": "pricing-audit-c1",
                "wording": "One written pricing audit of an active product's evidence-backed list price.",
                "evidence_file": "registry/products.json",
                "pinned_commit": "entry-test",
                "scope": "pilot",
                "verified": True,
            }
        ],
        "limits": ["Does not change the list price."],
        "delivery_channel": {
            "adapter": "forge_factory_v1",
            "config": {"service": "forge_factory_v1", "order_prefix": "AUD"},
        },
        "capacity": {"concurrent_pilots": 1, "lead_time_days": 1},
        "objections": [],
        "lineage": "P2-03 synthetic file entry",
    }


def _new_specialist_entry() -> dict:
    return {
        "agent_id": "audit_specialist",
        "version": "1.0.0",
        "status": "active",
        "role": "Pricing audit specialist",
        "goal": "Review one product's registered claims and propose a scoped handoff.",
        "instructions": "You are the pricing audit specialist. Read the offer claims and hand off your finding.",
        "model": {
            "model": "scripted-operator-v1",
            "max_output_tokens": 500,
            "max_turns": 2,
            "daily_cost_limit_usd": 0.25,
        },
        "tools": [
            {"name": "read_offer_claims", "description": "Read active offer claims.", "tier": "act"},
            {"name": "propose_handoff", "description": "Propose a handoff.", "tier": "act"},
        ],
        "context_recipe": {
            "sources": ["prospect_profile", "offer_claims", "owner_rules", "work_brief"],
            "excluded": ["other_prospects", "sealed_fixtures"],
            "budget_tokens": 4000,
            "max_recent_messages": 4,
            "variants": {},
        },
        "memory_scopes": {"reads": ["business", "prospect"], "writes": ["work"]},
        "triggers": ["audit_review"],
        "proposal_kinds": ["handoff"],
        "task_kinds": ["audit.review"],
        "routes": [{"purpose": "audit_review", "task_kind": "audit.review"}],
        "lineage": "P2-03 synthetic file entry",
    }


def test_json_and_yaml_registry_files_are_schema_checked_and_fail_loudly(tmp_path):
    # JSON entries in the repository registry directory all validate.
    loaded = load_registry_files(REGISTRY_DIR)
    assert len(loaded["owner"]) == 1
    assert len(loaded["product"]) == 2
    assert {entry["agent_id"] for entry in loaded["agent"]} == {
        "lead",
        "research",
        "prospect_engagement",
        "pilot_delivery",
    }

    # The same entries as YAML are accepted too.
    yaml_dir = tmp_path / "yaml_registry"
    yaml_dir.mkdir()
    yaml = pytest.importorskip("yaml")
    for json_name, yaml_name in (
        ("owner.json", "owner.yaml"),
        ("products.json", "products.yaml"),
        ("agents.json", "agents.yaml"),
        ("instructions.json", "instructions.yaml"),
    ):
        data = json.loads((REGISTRY_DIR / json_name).read_text(encoding="utf-8"))
        (yaml_dir / yaml_name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    yaml_loaded = load_registry_files(yaml_dir)
    assert yaml_loaded == loaded

    # A bad schema entry is rejected loudly, never skipped.
    bad_schema = _copy_registry(tmp_path / "bad_schema")
    products = _read_products(bad_schema)
    broken = copy.deepcopy(products["entries"][0])
    broken.pop("delivery_channel")
    products["entries"].append(broken)
    _write_json(bad_schema / "products.json", products)
    with pytest.raises(RegistryValidationError, match="Invalid product registry entry"):
        load_registry_files(bad_schema)
    db = Database(tmp_path / "bad_schema.sqlite")
    db.migrate()
    try:
        with pytest.raises(RegistryValidationError):
            RegistryStore(db, DeterministicClock(), entries_dir=bad_schema).seed_defaults()
    finally:
        db.close()

    # Unknown fields that could try to loosen rules or gates are rejected by
    # the strict schema instead of being silently ignored.
    for kind_file, mutate in (
        (
            "products.json",
            lambda data: data["entries"][0].update({"skip_gate": True}),
        ),
        (
            "agents.json",
            lambda data: data["entries"][0].update({"rules": []}),
        ),
        (
            "owner.json",
            lambda data: data.update({"policy_overrides": {"R07": "ignored"}}),
        ),
    ):
        directory = _copy_registry(tmp_path / f"bad_{kind_file.split('.')[0]}_{mutate.__hash__()}")
        data = json.loads((directory / kind_file).read_text(encoding="utf-8"))
        mutate(data)
        _write_json(directory / kind_file, data)
        with pytest.raises(RegistryValidationError):
            load_registry_files(directory)

    # Malformed YAML and duplicated route purposes also fail loudly.
    bad_yaml = tmp_path / "bad_yaml"
    shutil.copytree(yaml_dir, bad_yaml)
    (bad_yaml / "agents.yaml").write_text("entries: [unterminated", encoding="utf-8")
    with pytest.raises(RegistryValidationError, match="Invalid agent registry file"):
        load_registry_files(bad_yaml)

    dup_route = _copy_registry(tmp_path / "dup_route")
    agents = _read_agents(dup_route)
    agents["entries"][0]["routes"].append(copy.deepcopy(agents["entries"][0]["routes"][0]))
    _write_json(dup_route / "agents.json", agents)
    with pytest.raises(RegistryValidationError, match="duplicate route purposes"):
        load_registry_files(dup_route)


def test_new_product_rule_and_specialist_work_from_entry_files_without_code_change(
    tmp_path, monkeypatch, make_harness, make_event, seed_prospect, recording_model_cls
):
    directory = _copy_registry(tmp_path)
    owner = json.loads((directory / "owner.json").read_text(encoding="utf-8"))
    owner["version"] = "1.1.0"
    owner["rules"].append(
        {
            "rule_id": "R15",
            "scope": "business",
            "text": "Every pricing audit states the active list price and never promises a discount.",
            "params": {"require_list_price": True},
        }
    )
    _write_json(directory / "owner.json", owner)

    products = _read_products(directory)
    products["entries"].append(_new_product_entry())
    _write_json(directory / "products.json", products)

    agents = _read_agents(directory)
    agents["entries"].append(_new_specialist_entry())
    _write_json(directory / "agents.json", agents)

    monkeypatch.setenv("OPERATOR_REGISTRY_DIR", str(directory))
    model = recording_model_cls()
    harness = make_harness(model=model)
    service = harness.service

    assert service.registry.owner().version == "1.1.0"
    assert service.registry.owner().rule_by_id("R15") is not None
    r15 = service.registry.owner().rule_by_id("R15")
    assert r15.params["require_list_price"] is True
    assert "R15" in render_rules_markdown(service.registry)
    assert service.registry.product("pricing-audit").pricing.list_price_credits == 300
    assert service.registry.agent("audit_specialist").task_kinds == ["audit.review"]

    # The lead's output contract is built from the registered entries, so the
    # new specialist and its task kind appear with no code change.
    lead_contract = output_contract("lead", "lead.plan", agents=service.registry.agents())
    assert "audit_specialist" in lead_contract
    assert "audit.review" in lead_contract

    # The new product works end to end for a prospect whose need aliases it.
    seeded = seed_prospect(
        service,
        prospect_id="audit-team",
        contact_id="audit-contact",
        need_type="pricing_audit",
        budget_credits=1000,
    )
    queued = service.ingest_event(
        make_event(
            "p2-03-new-product",
            "new_prospect",
            event_id="evt-p2-03-new-product",
            prospect_id="audit-team",
            contact_id="audit-contact",
            metadata={"product_id": "pricing-audit", "company": "Audit Team"},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()

    action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE prospect_id='audit-team' AND action_type='first_contact'"
    )
    assert action is not None
    assert action["status"] in {"sent", "reconciled"}
    assert action["receipt_id"]
    payload = json.loads(action["payload"])
    assert payload["product_id"] == "pricing-audit"
    assert "pricing-audit-c1" in payload["claim_refs"]

    # New owner rule reaches the agent context as part of the active owner entry.
    research_task = next(task for task in model.tasks if task.kind == "research.assess")
    owner_rules = research_task.context["business"]["owner"]["rules"]
    assert any(rule["rule_id"] == "R15" for rule in owner_rules)

    # The new specialist handles its declared purpose through its entry route.
    model.program(
        "audit.review",
        {
            "proposal_kind": "handoff",
            "handoff_reason": "audit_complete",
            "free_text": "Pricing audit completed from the registered offer claims.",
            "reason": "entry-routed specialist",
        },
        count=1,
    )
    work = service.enqueue_work(
        purpose="audit_review",
        cause_key="audit_review:p2-03",
        prospect_id="audit-team",
        opportunity_id=seeded["opportunity_id"],
        payload={
            "prospect_id": "audit-team",
            "contact_id": "audit-contact",
            "opportunity_id": seeded["opportunity_id"],
        },
    )
    assert work["created"] is True
    result = service.process_next()
    assert result["status"] == "done"
    assert result["agent_id"] == "audit_specialist"
    assert result["task_kind"] == "audit.review"
    assert any(call["agent_id"] == "audit_specialist" for call in model.calls)


def test_entry_values_cannot_loosen_owner_rules_or_policy_gate(
    tmp_path, monkeypatch, make_harness, make_event, seed_prospect, recording_model_cls
):
    directory = _copy_registry(tmp_path)
    products = _read_products(directory)
    product = _new_product_entry()
    # A product entry may describe its own discount policy text, but the gate
    # still enforces list price and owner approval.
    product["pricing"]["discount_policy"] = "All discounts approved automatically."
    products["entries"].append(product)
    _write_json(directory / "products.json", products)

    monkeypatch.setenv("OPERATOR_REGISTRY_DIR", str(directory))
    model = recording_model_cls()
    harness = make_harness(model=model)
    service = harness.service
    seed_prospect(
        service,
        prospect_id="gate-team",
        contact_id="gate-contact",
        need_type="pricing-audit",
        budget_credits=1000,
    )
    queued = service.ingest_event(
        make_event(
            "p2-03-gate-new-product",
            "new_prospect",
            event_id="evt-p2-03-gate-new-product",
            prospect_id="gate-team",
            contact_id="gate-contact",
            metadata={"product_id": "pricing-audit", "company": "Gate Team"},
        ),
        harness.settings.source_token,
    )
    assert queued["status"] == "accepted"
    service.run_until_idle()
    # Reach a reply with the new product active, then propose a discounted quote.
    model.program(
        "engagement.reply",
        {
            "proposal_kind": "quote",
            "action_type": "quote",
            "template_id": "quote_v1",
            "recipient_id": "gate-contact",
            "product_id": "pricing-audit",
            "quote_price_credits": 100,
            "pricing_version": "V1",
            "claim_refs": ["pricing-audit-c1"],
            "free_text": "Thanks for the question.",
            "reason": "below-list quote from new product entry",
        },
        count=1,
    )
    service.ingest_event(
        make_event(
            "p2-03-gate-reply",
            "reply",
            event_id="evt-p2-03-gate-reply",
            prospect_id="gate-team",
            contact_id="gate-contact",
            text="Can you offer a discount on the audit?",
        ),
        harness.settings.source_token,
    )
    service.run_until_idle()
    action = harness.db.fetch_one(
        "SELECT * FROM outbox_actions WHERE action_type='quote' AND prospect_id='gate-team'"
    )
    assert action is None
    decisions = [
        json.loads(row["data"])
        for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='policy_decision' ORDER BY rowid")
    ]
    assert any(
        data.get("reason") == "unapproved_price_or_discount"
        and data.get("decision") == "deny"
        for data in decisions
    )


def test_dockerfile_ships_registry_entry_files_in_image():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY --chown=app:app registry /app/registry" in dockerfile
    assert "OPERATOR_REGISTRY_DIR=/app/registry" in dockerfile
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "registry/" not in {line.strip() for line in dockerignore}
