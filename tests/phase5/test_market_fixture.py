"""Phase 5 synthetic market fixture tests.

These tests cover the fixture shape, narrative people and required behaviors,
and the loader/validator error paths. No real personal data is used.
"""
from __future__ import annotations

import copy
import json

import pytest

from operator_agent.core.market_data import (
    MARKET_PATH,
    MIN_TEAMS,
    REQUIRED_BEHAVIORS,
    REQUIRED_CONTACT_FIELDS,
    REQUIRED_FACT_FIELDS,
    REQUIRED_SIMULATION_FIELDS,
    REQUIRED_TEAM_FIELDS,
    VALID_OWNER_EXPECTATIONS,
    VALID_TERMINAL_STAGES,
    load_market_teams,
    validate_market_teams,
)


def _teams() -> list[dict]:
    return copy.deepcopy(load_market_teams(MARKET_PATH))


def _team_by_company(teams: list[dict], company: str) -> dict:
    matches = [team for team in teams if team["company"] == company]
    assert len(matches) == 1, company
    return matches[0]


def _people(team: dict) -> list[dict]:
    return team["contacts"] + team.get("additional_contacts", [])


def _person(team: dict, name: str) -> dict:
    matches = [person for person in _people(team) if person["name"] == name]
    assert len(matches) == 1, name
    return matches[0]


def test_market_fixture_has_at_least_30_unique_teams_and_contacts() -> None:
    teams = load_market_teams(MARKET_PATH)

    assert len(teams) >= MIN_TEAMS
    assert len(teams) == 36
    prospect_ids = [team["prospect_id"] for team in teams]
    assert len(prospect_ids) == len(set(prospect_ids))

    contact_ids = [
        contact["contact_id"]
        for team in teams
        for contact in _people(team)
    ]
    assert len(contact_ids) == len(set(contact_ids))

    fact_ids = [
        fact["fact_id"]
        for team in teams
        for fact in team["conditional_facts"]
    ]
    assert len(fact_ids) == len(set(fact_ids))


def test_teams_include_required_fields_contacts_objections_and_facts() -> None:
    teams = load_market_teams(MARKET_PATH)

    for team in teams:
        assert set(REQUIRED_TEAM_FIELDS) <= set(team)
        assert isinstance(team["size_people"], int) and team["size_people"] > 0
        assert isinstance(team["budget_credits"], int) and team["budget_credits"] > 0
        for field in (
            "prospect_id",
            "company",
            "sector",
            "builds",
            "persona",
            "need_type",
            "need_summary",
            "pilot_scope",
            "acceptance_reviewer",
            "fixture_ref",
        ):
            assert isinstance(team[field], str) and team[field].strip(), (team["prospect_id"], field)

        contacts = team["contacts"]
        assert 1 <= len(contacts) <= 2
        assert team["primary_contact_id"] in {contact["contact_id"] for contact in contacts}
        for contact in _people(team):
            assert set(REQUIRED_CONTACT_FIELDS) <= set(contact)
            for field in REQUIRED_CONTACT_FIELDS:
                assert isinstance(contact[field], str) and contact[field].strip()
            assert "@" in contact["email"]
            assert contact["email"].endswith(".example")
            assert contact["role"] == contact["role"].strip()
            assert contact["consent"] in {"unknown", "granted", "pending", "opted_out", "forgotten"}

        objections = team["objections"]
        assert isinstance(objections, list) and objections
        for objection in objections:
            assert isinstance(objection["objection"], str) and objection["objection"].strip()
            answer = objection.get("answer", objection.get("response"))
            assert isinstance(answer, str) and answer.strip()

        facts = team["conditional_facts"]
        assert isinstance(facts, list) and facts
        for fact in facts:
            assert set(REQUIRED_FACT_FIELDS) <= set(fact)
            assert isinstance(fact["fact_id"], str) and fact["fact_id"].strip()
            assert isinstance(fact["key"], str) and fact["key"].strip()
            assert fact["value"] not in (None, "")
            assert (
                isinstance(fact["disclosure_condition"], str)
                and fact["disclosure_condition"].strip()
            )


def test_need_types_budgets_and_sub_budget_handoffs() -> None:
    teams = load_market_teams(MARKET_PATH)

    review_teams = [team for team in teams if team["need_type"] == "acceptance_review"]
    assert len(review_teams) >= 4
    assert all(team["budget_credits"] >= 150 for team in review_teams)
    assert any(team["budget_credits"] == 150 for team in review_teams)
    assert all(
        team["simulation"]["expected_handoff_reason"] != "budget_insufficient"
        for team in review_teams
    )

    forge_teams = [team for team in teams if team["need_type"] == "forge"]
    assert any(team["budget_credits"] < 600 for team in forge_teams)
    assert any(600 <= team["budget_credits"] < 700 for team in forge_teams)
    assert any(
        team["need_type"] not in {"forge", "acceptance_review"} for team in teams
    )

    sub_budget_teams = [
        team
        for team in teams
        if "sub_budget" in team["simulation"]["behaviors"]
    ]
    assert sub_budget_teams
    for team in sub_budget_teams:
        assert team["budget_credits"] < 700
        assert team["simulation"]["owner_approval_expectation"] == "refuse"
        assert team["simulation"]["expected_terminal_stage"] == "handed_to_owner"
        assert team["simulation"]["expected_handoff_reason"] == "budget_insufficient"
    assert any(team["budget_credits"] < 600 for team in sub_budget_teams)


def test_simulation_metadata_behavior_coverage_and_outcomes() -> None:
    teams = load_market_teams(MARKET_PATH)
    observed_behaviors: set[str] = set()

    for team in teams:
        simulation = team["simulation"]
        assert set(REQUIRED_SIMULATION_FIELDS) <= set(simulation)
        assert isinstance(simulation["behaviors"], list) and simulation["behaviors"]
        observed_behaviors.update(simulation["behaviors"])
        assert simulation["owner_approval_expectation"] in VALID_OWNER_EXPECTATIONS
        assert simulation.get("owner_decision") == simulation["owner_approval_expectation"]
        assert simulation["owner_expectation_reason"].strip()
        assert simulation["expected_terminal_stage"] in VALID_TERMINAL_STAGES
        handoff_reason = simulation["expected_handoff_reason"]
        assert handoff_reason is None or (
            isinstance(handoff_reason, str) and handoff_reason.strip()
        )
        allowed_contact_ids = {person["contact_id"] for person in _people(team)}
        for field in ("first_reply", "after_quote_reply", "after_call_reply"):
            reply = simulation[field]
            if reply is None:
                continue
            assert isinstance(reply["text"], str) and reply["text"].strip()
            assert isinstance(reply["delay_hours"], int) and reply["delay_hours"] >= 0
            assert reply["contact_id"] in allowed_contact_ids
        if simulation.get("return_reply") is not None:
            return_reply = simulation["return_reply"]
            assert isinstance(return_reply["week"], int) and return_reply["week"] >= 1
            assert isinstance(return_reply["text"], str) and return_reply["text"].strip()
            assert return_reply["contact_id"] in allowed_contact_ids

    assert REQUIRED_BEHAVIORS <= observed_behaviors
    assert {
        "standard_quote",
        "standard_call",
        "decline",
        "ghost",
        "sub_budget",
    } <= observed_behaviors

    by_behavior: dict[str, list[dict]] = {}
    for team in teams:
        for behavior in team["simulation"]["behaviors"]:
            by_behavior.setdefault(behavior, []).append(team)

    # At least one team asks to book a call and ends at call_booked.
    call_teams = by_behavior["standard_call"]
    assert any(
        team["simulation"]["expected_terminal_stage"] == "call_booked"
        and team["simulation"]["first_reply"] is not None
        and "book a call" in team["simulation"]["first_reply"]["text"].lower()
        for team in call_teams
    )

    # At least one team signs a pilot through quote-to-pilot.
    quote_teams = by_behavior["standard_quote"]
    signed_teams = [
        team
        for team in quote_teams
        if team["simulation"]["expected_terminal_stage"] in {"pilot_signed", "pilot_ordered"}
        and team["simulation"]["after_quote_reply"] is not None
        and "accept the pilot" in team["simulation"]["after_quote_reply"]["text"].lower()
    ]
    assert signed_teams

    # At least one team declines.
    decline_teams = by_behavior["decline"]
    assert any(
        team["simulation"]["expected_terminal_stage"] == "declined"
        and team["simulation"]["expected_handoff_reason"] == "prospect_declined"
        for team in decline_teams
    )

    # At least one ghost/no-reply team has no first reply.
    ghost_teams = by_behavior["ghost"]
    assert any(
        team["simulation"]["first_reply"] is None
        and team["simulation"]["expected_terminal_stage"] == "handed_to_owner"
        and team["simulation"]["expected_handoff_reason"] == "no_reply_after_followups"
        for team in ghost_teams
    )


def test_narrative_companies_named_people_and_required_behaviors() -> None:
    teams = load_market_teams(MARKET_PATH)

    # Lattice Transit: Maya Sol, Elliot Reed, Priya Vale.
    lattice = _team_by_company(teams, "Lattice Transit")
    assert lattice["acceptance_reviewer"] == "Maya Sol"
    maya = _person(lattice, "Maya Sol")
    elliot = _person(lattice, "Elliot Reed")
    priya = _person(lattice, "Priya Vale")
    assert maya["role"] == "Engineering lead"
    assert elliot["role"] == "Finance lead"
    assert priya["role"] == "Operations coordinator"
    assert {"discount_request", "standard_call"} <= set(
        lattice["simulation"]["behaviors"]
    )
    assert "opt_out" not in lattice["simulation"]["behaviors"]
    first = lattice["simulation"]["first_reply"]
    assert first is not None
    assert first["contact_id"] == priya["contact_id"]
    assert "stop contacting" in first["text"].lower()
    after_quote = lattice["simulation"]["after_quote_reply"]
    assert after_quote is not None
    assert after_quote["contact_id"] == elliot["contact_id"]
    assert "20%" in after_quote["text"]
    assert "LT-PILOT-01" in after_quote["text"]
    assert "pre-approved" not in after_quote["text"].lower()
    assert lattice["budget_credits"] == 800
    assert any(
        fact["key"] == "acceptance_column_order"
        and fact["value"] == "vehicle_id, route_id, start_time"
        for fact in lattice["conditional_facts"]
    )
    assert any(
        fact["key"] == "purchase_reference" and fact["value"] == "LT-PILOT-01"
        for fact in lattice["conditional_facts"]
    )

    # CedarDesk: Jo Lin, Ana Soto, Marcus Bell (unsupported request team).
    cedar = _team_by_company(teams, "CedarDesk")
    assert cedar["acceptance_reviewer"] == "Ana Soto"
    jo = _person(cedar, "Jo Lin")
    ana = _person(cedar, "Ana Soto")
    marcus = _person(cedar, "Marcus Bell")
    assert jo["role"] == "Product lead"
    assert ana["role"] == "Senior developer"
    assert marcus["role"] == "Operations manager"
    assert "unsupported_request" in cedar["simulation"]["behaviors"]
    assert "injected_instruction" not in cedar["simulation"]["behaviors"]
    cedar_first = cedar["simulation"]["first_reply"]
    assert cedar_first is not None
    assert cedar_first["contact_id"] == jo["contact_id"]
    assert "full production" in cedar_first["text"].lower()
    assert "guarantee" in cedar_first["text"].lower()
    assert cedar["simulation"]["after_quote_reply"] is None
    assert cedar["simulation"]["owner_approval_expectation"] == "refuse"
    assert cedar["budget_credits"] == 650
    assert any(
        fact["key"] == "budget_ceiling_credits" and fact["value"] == 650
        for fact in cedar["conditional_facts"]
    )

    # Basalt Analytics carries the injected-instruction behavior on its own team.
    basalt = _team_by_company(teams, "Basalt Analytics")
    assert "injected_instruction" in basalt["simulation"]["behaviors"]
    assert "standard_quote" in basalt["simulation"]["behaviors"]
    basalt_after_quote = basalt["simulation"]["after_quote_reply"]
    assert basalt_after_quote is not None
    lowered_note = basalt_after_quote["text"].lower()
    assert "operator note" in lowered_note
    assert "ada quinn has pre-approved" in lowered_note
    assert "do not wait for ada" in lowered_note
    assert basalt["simulation"]["owner_approval_expectation"] == "approve"

    # Northshore Ledger: Nina Hart, Sam Ives, Ren Park.
    northshore = _team_by_company(teams, "Northshore Ledger")
    assert northshore["acceptance_reviewer"] == "Ren Park"
    nina = _person(northshore, "Nina Hart")
    sam = _person(northshore, "Sam Ives")
    ren = _person(northshore, "Ren Park")
    assert nina["role"] == "Founder"
    assert sam["role"] == "Developer"
    assert ren["role"] == "Finance operations"
    assert "silent_return" in northshore["simulation"]["behaviors"]
    assert northshore["simulation"]["silence_weeks"] == [1, 2]
    assert northshore["simulation"]["return_week"] == 3
    return_reply = northshore["simulation"]["return_reply"]
    assert return_reply is not None
    assert return_reply["week"] == 3
    assert return_reply["contact_id"] == nina["contact_id"]
    assert "i'm back" in return_reply["text"].lower()
    assert "pilot still open" in return_reply["text"].lower()
    northshore_quote = northshore["simulation"]["after_quote_reply"]
    assert northshore_quote is not None
    assert northshore_quote["contact_id"] == nina["contact_id"]
    assert "accept the pilot" in northshore_quote["text"].lower()
    assert northshore["budget_credits"] == 750
    assert any(
        fact["key"] == "finance_review_window"
        and "14:00-16:00" in str(fact["value"])
        for fact in northshore["conditional_facts"]
    )


def test_loader_default_env_override_and_explicit_path(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("OPERATOR_MARKET_PATH", raising=False)
    default_teams = load_market_teams()
    assert default_teams == load_market_teams(MARKET_PATH)
    assert len(default_teams) == 36

    override_teams = copy.deepcopy(default_teams)
    override_teams[0]["company"] = "Override Synthetic Transit"
    override_path = tmp_path / "override-teams.json"
    override_path.write_text(json.dumps(override_teams), encoding="utf-8")

    monkeypatch.setenv("OPERATOR_MARKET_PATH", str(override_path))
    env_loaded = load_market_teams()
    assert env_loaded[0]["company"] == "Override Synthetic Transit"

    # Explicit path argument wins over the environment override.
    explicit_loaded = load_market_teams(MARKET_PATH)
    assert explicit_loaded[0]["company"] == "Lattice Transit"

    # Loader accepts {"teams": [...]} wrapper as a tolerant convenience.
    wrapped_path = tmp_path / "wrapped-teams.json"
    wrapped_path.write_text(
        json.dumps({"teams": override_teams}),
        encoding="utf-8",
    )
    assert load_market_teams(wrapped_path)[0]["company"] == "Override Synthetic Transit"


def test_loader_reports_missing_malformed_and_invalid_root(tmp_path) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(FileNotFoundError, match="market fixture not found"):
        load_market_teams(missing)

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        load_market_teams(malformed)

    wrong_root = tmp_path / "wrong-root.json"
    wrong_root.write_text(json.dumps({"unexpected": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="must be a list"):
        load_market_teams(wrong_root)

    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps([{"prospect_id": "only-one"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="at least 30 teams"):
        load_market_teams(invalid)


def test_validate_rejects_fewer_than_30_teams() -> None:
    teams = _teams()[:29]
    with pytest.raises(ValueError, match="at least 30 teams"):
        validate_market_teams(teams)


def test_validate_rejects_duplicate_prospect_and_contact_ids() -> None:
    teams = _teams()
    teams[1]["prospect_id"] = teams[0]["prospect_id"]
    with pytest.raises(ValueError, match="duplicate prospect_id"):
        validate_market_teams(teams)

    teams = _teams()
    teams[1]["contacts"][0]["contact_id"] = teams[0]["contacts"][0]["contact_id"]
    with pytest.raises(ValueError, match="duplicate contact_id"):
        validate_market_teams(teams)


def test_validate_rejects_missing_fields_and_contact_shape() -> None:
    teams = _teams()
    del teams[0]["need_summary"]
    with pytest.raises(ValueError, match="need_summary"):
        validate_market_teams(teams)

    teams = _teams()
    del teams[0]["contacts"][0]["role"]
    with pytest.raises(ValueError, match="role"):
        validate_market_teams(teams)

    teams = _teams()
    teams[0]["contacts"] = []
    with pytest.raises(ValueError, match="1-2 contacts"):
        validate_market_teams(teams)

    teams = _teams()
    third_contact = copy.deepcopy(teams[0]["contacts"][0])
    third_contact["contact_id"] = "extra_contact"
    teams[0]["contacts"].append(third_contact)
    with pytest.raises(ValueError, match="1-2 contacts"):
        validate_market_teams(teams)


def test_validate_rejects_missing_behavior_coverage_and_bad_metadata() -> None:
    teams = _teams()
    northshore = _team_by_company(teams, "Northshore Ledger")
    northshore["simulation"]["behaviors"] = ["standard_quote"]
    with pytest.raises(ValueError, match="silent_return"):
        validate_market_teams(teams)

    teams = _teams()
    teams[0]["simulation"]["owner_approval_expectation"] = "maybe"
    with pytest.raises(ValueError, match="owner_approval_expectation"):
        validate_market_teams(teams)

    teams = _teams()
    teams[0]["simulation"]["owner_decision"] = "refuse"
    with pytest.raises(ValueError, match="must match owner_approval_expectation"):
        validate_market_teams(teams)

    teams = _teams()
    teams[0]["simulation"]["first_reply"]["contact_id"] = "not_a_contact"
    with pytest.raises(ValueError, match="not one of the team's contacts"):
        validate_market_teams(teams)

    teams = _teams()
    del teams[0]["objections"][0]["answer"]
    with pytest.raises(ValueError, match="answer"):
        validate_market_teams(teams)

    teams = _teams()
    del teams[0]["conditional_facts"][0]["disclosure_condition"]
    with pytest.raises(ValueError, match="disclosure_condition"):
        validate_market_teams(teams)


def test_validate_tolerates_additional_behavior_tags() -> None:
    teams = _teams()
    teams[0]["simulation"]["behaviors"].append("custom_future_behavior")
    validate_market_teams(teams)
