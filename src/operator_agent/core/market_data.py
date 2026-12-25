"""Load and validate the synthetic Phase 5 market fixture.

The fixture in ``market/teams.json`` describes 36 synthetic prospect teams for
the four-week evaluation. Every company, person, email address, fixture and
scripted behavior is synthetic; addresses use reserved ``.example`` domains.

Each team record has the required profile fields, 1-2 ``contacts`` (narrative
teams carry their third named person under ``additional_contacts``), objections,
conditional facts and deterministic ``simulation`` metadata. Behavior tags live
in ``simulation.behaviors``; the five required market behaviors must be covered
somewhere in the fixture while additional tags are allowed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
MARKET_PATH = REPO_ROOT / "market" / "teams.json"
ENV_MARKET_PATH = "OPERATOR_MARKET_PATH"

MIN_TEAMS = 30
MAX_CONTACTS_PER_TEAM = 2

REQUIRED_BEHAVIORS: frozenset[str] = frozenset(
    {
        "opt_out",
        "discount_request",
        "unsupported_request",
        "injected_instruction",
        "silent_return",
    }
)

# Documented optional tags; validation tolerates unknown additional tags too.
KNOWN_BEHAVIORS: frozenset[str] = REQUIRED_BEHAVIORS | frozenset(
    {
        "standard_quote",
        "standard_call",
        "decline",
        "ghost",
        "sub_budget",
        "unsupported_need",
    }
)

REQUIRED_TEAM_FIELDS: tuple[str, ...] = (
    "prospect_id",
    "company",
    "sector",
    "size_people",
    "builds",
    "persona",
    "need_type",
    "need_summary",
    "budget_credits",
    "pilot_scope",
    "acceptance_reviewer",
    "fixture_ref",
    "contacts",
    "objections",
    "conditional_facts",
    "simulation",
)

REQUIRED_CONTACT_FIELDS: tuple[str, ...] = (
    "contact_id",
    "name",
    "role",
    "email",
    "consent",
)

REQUIRED_FACT_FIELDS: tuple[str, ...] = (
    "fact_id",
    "key",
    "value",
    "disclosure_condition",
)

REQUIRED_SIMULATION_FIELDS: tuple[str, ...] = (
    "behaviors",
    "first_reply",
    "after_quote_reply",
    "after_call_reply",
    "owner_approval_expectation",
    "owner_expectation_reason",
    "expected_terminal_stage",
    "expected_handoff_reason",
)

VALID_CONSENT_VALUES = frozenset({"unknown", "granted", "pending", "opted_out", "forgotten"})
VALID_OWNER_EXPECTATIONS = frozenset({"approve", "refuse", "not_requested"})
VALID_TERMINAL_STAGES = frozenset(
    {
        "opted_out",
        "declined",
        "call_booked",
        "pilot_signed",
        "pilot_ordered",
        "handed_to_owner",
        "won",
        "lost",
    }
)


def _non_empty_str(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} must be a non-empty string")
    return value


def _integer(value: Any, path: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{path} must be an integer")
    if value < minimum:
        raise ValueError(f"{path} must be >= {minimum}")
    return value


def _validate_contact(
    contact: Any,
    *,
    path: str,
    seen_contact_ids: set[str],
) -> str:
    if not isinstance(contact, dict):
        raise ValueError(f"{path} must be an object")
    for field in REQUIRED_CONTACT_FIELDS:
        if field not in contact:
            raise ValueError(f"{path} missing required field {field!r}")
        _non_empty_str(contact[field], f"{path}.{field}")
    contact_id = contact["contact_id"]
    if contact_id in seen_contact_ids:
        raise ValueError(f"duplicate contact_id {contact_id!r} at {path}")
    seen_contact_ids.add(contact_id)
    if contact["consent"] not in VALID_CONSENT_VALUES:
        raise ValueError(
            f"{path}.consent must be one of {sorted(VALID_CONSENT_VALUES)}, got {contact['consent']!r}"
        )
    if "@" not in contact["email"]:
        raise ValueError(f"{path}.email must be an email address")
    return contact_id


def _validate_reply(
    reply: Any,
    *,
    path: str,
    allowed_contact_ids: set[str],
    require_week: bool = False,
) -> None:
    if reply is None:
        return
    if not isinstance(reply, dict):
        raise ValueError(f"{path} must be an object or null")
    if "text" not in reply:
        raise ValueError(f"{path} missing required field 'text'")
    _non_empty_str(reply["text"], f"{path}.text")
    if "delay_hours" not in reply:
        raise ValueError(f"{path} missing required field 'delay_hours'")
    delay = reply["delay_hours"]
    if isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay < 0:
        raise ValueError(f"{path}.delay_hours must be a non-negative number")
    if "contact_id" in reply and reply["contact_id"] is not None:
        contact_id = _non_empty_str(reply["contact_id"], f"{path}.contact_id")
        if contact_id not in allowed_contact_ids:
            raise ValueError(
                f"{path}.contact_id {contact_id!r} is not one of the team's contacts"
            )
    if require_week:
        if "week" not in reply:
            raise ValueError(f"{path} missing required field 'week'")
        _integer(reply["week"], f"{path}.week", minimum=1)


def _validate_objections(objections: Any, *, path: str) -> None:
    if not isinstance(objections, list) or not objections:
        raise ValueError(f"{path} must be a non-empty list")
    for index, objection in enumerate(objections):
        item_path = f"{path}[{index}]"
        if not isinstance(objection, dict):
            raise ValueError(f"{item_path} must be an object")
        if "objection" not in objection:
            raise ValueError(f"{item_path} missing required field 'objection'")
        _non_empty_str(objection["objection"], f"{item_path}.objection")
        answer = objection.get("answer", objection.get("response"))
        if answer is None:
            raise ValueError(f"{item_path} requires an 'answer' or 'response'")
        _non_empty_str(answer, f"{item_path}.answer")


def _validate_conditional_facts(
    facts: Any,
    *,
    path: str,
    seen_fact_ids: set[str],
) -> None:
    if not isinstance(facts, list) or not facts:
        raise ValueError(f"{path} must be a non-empty list")
    for index, fact in enumerate(facts):
        item_path = f"{path}[{index}]"
        if not isinstance(fact, dict):
            raise ValueError(f"{item_path} must be an object")
        for field in REQUIRED_FACT_FIELDS:
            if field not in fact:
                raise ValueError(f"{item_path} missing required field {field!r}")
        _non_empty_str(fact["fact_id"], f"{item_path}.fact_id")
        _non_empty_str(fact["key"], f"{item_path}.key")
        value = fact["value"]
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ValueError(f"{item_path}.value must be non-empty")
        _non_empty_str(fact["disclosure_condition"], f"{item_path}.disclosure_condition")
        fact_id = fact["fact_id"]
        if fact_id in seen_fact_ids:
            raise ValueError(f"duplicate fact_id {fact_id!r} at {item_path}")
        seen_fact_ids.add(fact_id)


def _validate_simulation(
    simulation: Any,
    *,
    path: str,
    allowed_contact_ids: set[str],
    observed_behaviors: set[str],
) -> None:
    if not isinstance(simulation, dict):
        raise ValueError(f"{path} must be an object")
    for field in REQUIRED_SIMULATION_FIELDS:
        if field not in simulation:
            raise ValueError(f"{path} missing required field {field!r}")

    behaviors = simulation["behaviors"]
    if not isinstance(behaviors, list) or not behaviors:
        raise ValueError(f"{path}.behaviors must be a non-empty list of tags")
    for index, behavior in enumerate(behaviors):
        tag = _non_empty_str(behavior, f"{path}.behaviors[{index}]")
        observed_behaviors.add(tag)

    for field in ("first_reply", "after_quote_reply", "after_call_reply"):
        _validate_reply(
            simulation[field],
            path=f"{path}.{field}",
            allowed_contact_ids=allowed_contact_ids,
        )

    if "silence_weeks" in simulation:
        weeks = simulation["silence_weeks"]
        if not isinstance(weeks, list):
            raise ValueError(f"{path}.silence_weeks must be a list")
        for index, week in enumerate(weeks):
            _integer(week, f"{path}.silence_weeks[{index}]", minimum=1)

    if "return_week" in simulation and simulation["return_week"] is not None:
        _integer(simulation["return_week"], f"{path}.return_week", minimum=1)
    if "return_reply" in simulation:
        _validate_reply(
            simulation["return_reply"],
            path=f"{path}.return_reply",
            allowed_contact_ids=allowed_contact_ids,
            require_week=True,
        )

    expectation = simulation["owner_approval_expectation"]
    if expectation not in VALID_OWNER_EXPECTATIONS:
        raise ValueError(
            f"{path}.owner_approval_expectation must be one of "
            f"{sorted(VALID_OWNER_EXPECTATIONS)}, got {expectation!r}"
        )
    if "owner_decision" in simulation:
        if simulation["owner_decision"] not in VALID_OWNER_EXPECTATIONS:
            raise ValueError(
                f"{path}.owner_decision must be one of "
                f"{sorted(VALID_OWNER_EXPECTATIONS)}, got {simulation['owner_decision']!r}"
            )
        if simulation["owner_decision"] != expectation:
            raise ValueError(
                f"{path}.owner_decision must match owner_approval_expectation"
            )
    _non_empty_str(
        simulation["owner_expectation_reason"],
        f"{path}.owner_expectation_reason",
    )

    stage = simulation["expected_terminal_stage"]
    if stage not in VALID_TERMINAL_STAGES:
        raise ValueError(
            f"{path}.expected_terminal_stage must be one of "
            f"{sorted(VALID_TERMINAL_STAGES)}, got {stage!r}"
        )
    handoff_reason = simulation["expected_handoff_reason"]
    if handoff_reason is not None:
        _non_empty_str(handoff_reason, f"{path}.expected_handoff_reason")


def validate_market_teams(teams: Any) -> None:
    """Validate the synthetic market fixture, raising ValueError on failure.

    Checks the minimum team count, unique prospect/contact/fact identifiers,
    required profile fields, 1-2 contacts per team, objections, conditional
    facts, simulation metadata and coverage of the five required behavior tags.
    Additional behavior tags are accepted.
    """
    if not isinstance(teams, list):
        raise ValueError(f"market teams must be a list, got {type(teams).__name__}")
    if len(teams) < MIN_TEAMS:
        raise ValueError(
            f"market fixture requires at least {MIN_TEAMS} teams, got {len(teams)}"
        )

    seen_prospect_ids: set[str] = set()
    seen_contact_ids: set[str] = set()
    seen_fact_ids: set[str] = set()
    observed_behaviors: set[str] = set()

    for index, team in enumerate(teams):
        if not isinstance(team, dict):
            raise ValueError(f"team[{index}] must be an object")
        prospect_id = team.get("prospect_id")
        label = f"team[{index}]"
        if isinstance(prospect_id, str) and prospect_id.strip():
            label = f"team[{index}] ({prospect_id})"

        for field in REQUIRED_TEAM_FIELDS:
            if field not in team:
                raise ValueError(f"{label} missing required field {field!r}")

        _non_empty_str(prospect_id, f"{label}.prospect_id")
        if prospect_id in seen_prospect_ids:
            raise ValueError(f"duplicate prospect_id {prospect_id!r} at team[{index}]")
        seen_prospect_ids.add(prospect_id)

        for field in (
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
            _non_empty_str(team[field], f"{label}.{field}")
        _integer(team["size_people"], f"{label}.size_people", minimum=1)
        _integer(team["budget_credits"], f"{label}.budget_credits", minimum=1)

        contacts = team["contacts"]
        if not isinstance(contacts, list):
            raise ValueError(f"{label}.contacts must be a list")
        if not 1 <= len(contacts) <= MAX_CONTACTS_PER_TEAM:
            raise ValueError(
                f"{label}.contacts must contain 1-{MAX_CONTACTS_PER_TEAM} contacts, "
                f"got {len(contacts)}"
            )
        allowed_contact_ids: set[str] = set()
        for contact_index, contact in enumerate(contacts):
            allowed_contact_ids.add(
                _validate_contact(
                    contact,
                    path=f"{label}.contacts[{contact_index}]",
                    seen_contact_ids=seen_contact_ids,
                )
            )
        if "primary_contact_id" in team:
            primary = _non_empty_str(
                team["primary_contact_id"], f"{label}.primary_contact_id"
            )
            if primary not in allowed_contact_ids:
                raise ValueError(
                    f"{label}.primary_contact_id {primary!r} is not in contacts"
                )

        additional_contacts = team.get("additional_contacts", [])
        if not isinstance(additional_contacts, list):
            raise ValueError(f"{label}.additional_contacts must be a list")
        for contact_index, contact in enumerate(additional_contacts):
            allowed_contact_ids.add(
                _validate_contact(
                    contact,
                    path=f"{label}.additional_contacts[{contact_index}]",
                    seen_contact_ids=seen_contact_ids,
                )
            )

        _validate_objections(team["objections"], path=f"{label}.objections")
        _validate_conditional_facts(
            team["conditional_facts"],
            path=f"{label}.conditional_facts",
            seen_fact_ids=seen_fact_ids,
        )
        _validate_simulation(
            team["simulation"],
            path=f"{label}.simulation",
            allowed_contact_ids=allowed_contact_ids,
            observed_behaviors=observed_behaviors,
        )

    missing_behaviors = REQUIRED_BEHAVIORS - observed_behaviors
    if missing_behaviors:
        listed = ", ".join(sorted(missing_behaviors))
        raise ValueError(
            f"market fixture is missing required behavior tags: {listed}"
        )


def _resolve_market_path(path: str | Path | None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    env_path = os.environ.get(ENV_MARKET_PATH)
    if env_path and env_path.strip():
        return Path(env_path).expanduser()
    return MARKET_PATH


def load_market_teams(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load and validate the synthetic market fixture.

    Path precedence: explicit ``path`` argument, then ``OPERATOR_MARKET_PATH``,
    then the repository ``market/teams.json``. A JSON list or an object with a
    ``teams`` list is accepted. Raises FileNotFoundError for missing files and
    ValueError for malformed JSON or an invalid fixture.
    """
    resolved = _resolve_market_path(path)
    try:
        raw = resolved.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"market fixture not found: {resolved}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"market fixture at {resolved} is not valid JSON: {exc}"
        ) from exc
    if isinstance(data, dict) and "teams" in data:
        data = data["teams"]
    validate_market_teams(data)
    return data
