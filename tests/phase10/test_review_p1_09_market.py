"""P1-09: personas, conditional hidden facts, objections, distinct bad behaviours and owner script."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from operator_agent.core.market_data import (
    MARKET_PATH,
    REQUIRED_BEHAVIORS,
    load_market_teams,
    validate_market_teams,
)
from operator_agent.persistence.db import Database
from operator_agent.simulation import (
    _agent_question_texts,
    _load_owner_script,
    _revealed_facts,
    _safe_objection,
    run_four_week_simulation,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _team_by_id(teams: list[dict], prospect_id: str) -> dict:
    matches = [team for team in teams if team["prospect_id"] == prospect_id]
    assert len(matches) == 1, prospect_id
    return matches[0]


def test_every_team_has_persona_and_five_bad_behaviours_are_on_distinct_teams():
    teams = load_market_teams(MARKET_PATH)
    assert len(teams) == 36
    for team in teams:
        assert isinstance(team.get("persona"), str) and team["persona"].strip()

    teams_by_behavior: dict[str, set[str]] = {}
    for team in teams:
        for behavior in REQUIRED_BEHAVIORS & set(team["simulation"]["behaviors"]):
            teams_by_behavior.setdefault(behavior, set()).add(team["prospect_id"])
    for behavior in sorted(REQUIRED_BEHAVIORS):
        assert len(teams_by_behavior.get(behavior, set())) == 1, behavior
    distinct_teams = [next(iter(teams_by_behavior[behavior])) for behavior in sorted(REQUIRED_BEHAVIORS)]
    assert len(set(distinct_teams)) == len(REQUIRED_BEHAVIORS)

    owner_script_path = REPO_ROOT / "market" / "owner-script.json"
    assert owner_script_path.is_file()
    script = json.loads(owner_script_path.read_text(encoding="utf-8"))
    assert script["owner"] == "ada_quinn"
    assert script["midrun_change"]["day"] == 14
    assert {"stop_resume", "restart", "forget", "replace_fact"} <= set(script)
    loaded = _load_owner_script(MARKET_PATH)
    assert loaded["restart"]["day"] == script["restart"]["day"]
    assert loaded["forget"]["scope_id"] == script["forget"]["scope_id"]

    missing_persona = [dict(team) for team in teams]
    missing_persona[0].pop("persona")
    with pytest.raises(ValueError, match="persona"):
        validate_market_teams(missing_persona)


def test_hidden_facts_are_revealed_only_when_the_question_matches_the_topic():
    teams = load_market_teams(MARKET_PATH)
    harborline = _team_by_id(teams, "harborline-analytics")

    good_revealed, good_withheld = _revealed_facts(
        harborline, ["What does a passing change need to preserve?"]
    )
    assert {fact["key"] for fact in good_revealed} == {"acceptance_criterion"}
    assert {fact["key"] for fact in good_withheld} == {"fixture_detail"}

    poor_revealed, poor_withheld = _revealed_facts(
        harborline, ["Hello from the operator team. Can we help?"]
    )
    assert poor_revealed == []
    assert {fact["key"] for fact in poor_withheld} == {
        "acceptance_criterion",
        "fixture_detail",
    }

    assert _safe_objection(harborline) == "Who reviews the work?"


def test_simulation_replies_carry_objections_and_reveal_hidden_facts_conditionally(tmp_path):
    root = tmp_path / "evidence"
    db_path = tmp_path / "phase5" / "operator.sqlite"
    result = run_four_week_simulation(
        output_root=root,
        database_path=db_path,
        artifact_dir=tmp_path / "artifacts",
        baseline_forecast=6.0,
        reset=True,
    )
    assert result["status"] == "completed"
    assert result["hidden_facts_revealed"]
    assert result["hidden_facts_withheld"]
    assert result["objections_in_replies"]
    assert "market/owner-script.json" == result["runtime_summary"]["extra"]["owner_script"]["path"]
    assert (root / "market" / "owner-script.json").is_file()
    assert (root / "market" / "teams.json").is_file()

    revealed_ids = {
        item["fact_id"]
        for item in result["hidden_facts_revealed"]
        if item["prospect_id"] == "harborline-analytics"
    }
    withheld_ids = {
        item["fact_id"]
        for item in result["hidden_facts_withheld"]
        if item["prospect_id"] == "harborline-analytics"
    }
    assert "harborline-analytics-acceptance-criterion" in revealed_ids
    assert "harborline-analytics-fixture-detail" in withheld_ids

    teams = load_market_teams(MARKET_PATH)
    harborline = _team_by_id(teams, "harborline-analytics")
    facts = {fact["key"]: str(fact["value"]) for fact in harborline["conditional_facts"]}

    db = Database(db_path)
    try:
        inbound_bodies = "\n".join(
            row["body"]
            for row in db.fetch_all(
                "SELECT body FROM messages WHERE prospect_id='harborline-analytics' "
                "AND direction='inbound' ORDER BY rowid"
            )
        )
        assert "Who reviews the work?" in inbound_bodies
        assert facts["acceptance_criterion"] in inbound_bodies
        assert facts["fixture_detail"] not in inbound_bodies
        profile = db.fetch_one(
            "SELECT profile FROM prospects WHERE prospect_id='harborline-analytics'"
        )["profile"]
        assert facts["fixture_detail"] not in profile
        assert facts["acceptance_criterion"] not in profile
        assert "persona" in json.loads(profile)
    finally:
        db.close()
