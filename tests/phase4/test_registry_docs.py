"""Phase 4 registry-derived documentation tests."""
from __future__ import annotations

from operator_agent.contracts import parse_owner_command
from operator_agent.core.registry_docs import (
    generate_registry_docs,
    render_offer_markdown,
    render_rules_markdown,
)
from operator_agent.registries.store import next_version


def _owner_command(service, command_id, command_type, **fields):
    payload = {
        "command_id": command_id,
        "type": command_type,
        "issued_at": service._now().isoformat(),
    }
    payload.update(fields)
    return service.submit_owner_command(
        parse_owner_command(payload), service.settings.owner_token
    )


def test_offer_markdown_contains_both_products_claims_evidence_and_channels(make_harness):
    harness = make_harness()
    registry = harness.service.registry
    owner = registry.owner()
    products = registry.products()

    offer = render_offer_markdown(registry)

    assert "# Offer" in offer
    assert owner.display_name in offer
    assert owner.version in offer
    assert len(products) == 2
    assert "`forge@1.0.0`" in offer
    assert "`acceptance-review@1.0.0`" in offer

    for product in products:
        assert product.name in offer
        assert product.delivers in offer
        assert product.for_whom in offer
        assert f"{product.pricing.list_price_credits} {product.pricing.currency}" in offer
        assert f"`{product.pricing.price_revision_id}`" in offer
        assert f"`{product.pricing.currency}`" in offer
        assert f"`{product.delivery_channel.adapter}`" in offer
        assert str(product.delivery_channel.config["order_prefix"]) in offer
        for limit in product.limits:
            assert limit in offer
        for claim in product.claims:
            line = next(
                row for row in offer.splitlines() if f"`{claim.claim_id}`" in row
            )
            assert claim.wording in line
            assert f"`{claim.evidence_file}`" in line
            assert f"`{claim.pinned_commit}`" in line
            assert "VERIFIED (true)" in line


def test_rules_markdown_contains_all_seeded_rules_with_owner_scope_and_source(make_harness):
    harness = make_harness()
    registry = harness.service.registry
    owner = registry.owner()

    rules = render_rules_markdown(registry)

    assert "# Rules" in rules
    assert owner.display_name in rules
    assert f"Owner registry version: `{owner.version}`" in rules
    assert len(owner.rules) == 14
    assert f"Rule count: {len(owner.rules)}" in rules
    for number in range(1, 15):
        assert f"R{number:02d}" in rules
    for rule in owner.rules:
        line = next(row for row in rules.splitlines() if f"`{rule.rule_id}`" in row)
        assert rule.text in line
        assert f"`{rule.owner_id}`" in line
        assert f"`{rule.scope}`" in line
        assert f"`{rule.source}`" in line


def test_owner_approved_version_changes_regenerate_both_documents(make_harness, tmp_path):
    harness = make_harness()
    service = harness.service
    output = tmp_path / "docs"

    first_paths = generate_registry_docs(service.registry, output)
    first_offer = first_paths["offer"].read_text(encoding="utf-8")
    first_rules = first_paths["rules"].read_text(encoding="utf-8")
    assert first_paths["offer"] == output / "OFFER.md"
    assert first_paths["rules"] == output / "RULES.md"
    assert "600 simulated_credits" in first_offer
    assert "`V1`" in first_offer
    assert "`forge@1.0.0`" in first_offer
    assert "Owner registry version: `1.0.0`" in first_rules
    assert "No discounts unless the owner approves one in writing" in first_rules

    price_change = _owner_command(
        service,
        "phase4-price-change",
        "update_price",
        product_id="forge",
        price_credits=725,
        change_reason="owner approved updated terms",
    )
    assert price_change["status"] == "applied"
    assert price_change["registry_version"] == "1.1.0"
    assert price_change["price_revision_id"] == "V2"

    updated_rule_text = (
        "No discounts unless the owner approves one in writing for that specific "
        "team; promotional bundles are not approved."
    )
    rule_change = _owner_command(
        service,
        "phase4-rule-change",
        "update_rule",
        rule_id="R03",
        text=updated_rule_text,
        scope="business",
        rationale="owner clarified discount policy",
    )
    assert rule_change["status"] == "applied"
    assert rule_change["owner_registry_version"] == "1.1.0"

    second_paths = generate_registry_docs(service, output)
    second_offer = second_paths["offer"].read_text(encoding="utf-8")
    second_rules = second_paths["rules"].read_text(encoding="utf-8")

    assert second_offer != first_offer
    assert second_rules != first_rules
    assert "725 simulated_credits" in second_offer
    assert "600 simulated_credits" not in second_offer
    assert "`V2`" in second_offer
    assert "`forge@1.1.0`" in second_offer
    assert "Acceptance-criteria review" in second_offer
    assert updated_rule_text in second_rules
    assert "`owner_command:phase4-rule-change`" in second_rules
    assert "Owner registry version: `1.1.0`" in second_rules
    assert "Rule count: 14" in second_rules


def test_unverified_claim_is_flagged_in_offer_markdown(make_harness):
    harness = make_harness()
    registry = harness.service.registry
    product = registry.product("forge")
    data = product.model_dump(mode="json")
    data["version"] = next_version(product.version, "patch")
    data["claims"][0]["verified"] = False
    data["claims"][1]["verified"] = True
    registry.insert_entry("product", data, supersede=True)

    updated = registry.product("forge")
    offer = render_offer_markdown(registry)

    unverified = updated.claims[0]
    unverified_line = next(
        row for row in offer.splitlines() if f"`{unverified.claim_id}`" in row
    )
    assert "UNVERIFIED (false)" in unverified_line
    assert "not approved for prospect messaging" in unverified_line
    assert "VERIFIED (true)" not in unverified_line
    assert f"`{unverified.evidence_file}`" in unverified_line

    still_verified = updated.claims[1]
    verified_line = next(
        row for row in offer.splitlines() if f"`{still_verified.claim_id}`" in row
    )
    assert "VERIFIED (true)" in verified_line
    assert "UNVERIFIED" not in verified_line
    assert f"`{updated.version}`" in offer
