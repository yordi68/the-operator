"""P2-03: owner rule R11 params drive follow-up caps and settings may only tighten them."""
from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from operator_agent.persistence.db import parse_iso
from operator_agent.registries.store import RegistryValidationError, load_registry_files

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_DIR = REPO_ROOT / "registry"


def _copy_registry(tmp_path: Path, name: str = "registry") -> Path:
    target = tmp_path / name
    shutil.copytree(REGISTRY_DIR, target)
    return target


def _write_r11_params(directory: Path, params: dict) -> None:
    path = directory / "owner.json"
    owner = json.loads(path.read_text(encoding="utf-8"))
    for rule in owner["rules"]:
        if rule["rule_id"] == "R11":
            if params is None:
                rule.pop("params", None)
            else:
                rule["params"] = params
            break
    path.write_text(json.dumps(owner, indent=2), encoding="utf-8")


def _start_sequence(harness, make_event, seed_prospect):
    service = harness.service
    seed_prospect(service)
    service.ingest_event(
        make_event("r11-new", "new_prospect", event_id="evt-r11-new"),
        harness.settings.source_token,
    )
    service.run_until_idle()
    assert harness.services.effect_counts()["mail"] == 1


def test_changing_r11_max_follow_ups_entry_alone_changes_behaviour(
    tmp_path, monkeypatch, make_harness, make_event, seed_prospect
):
    directory = _copy_registry(tmp_path)
    _write_r11_params(
        directory,
        {"max_follow_ups": 1, "max_follow_ups_per_week": 2, "window_days": 7, "span_days": 14},
    )
    monkeypatch.setenv("OPERATOR_REGISTRY_DIR", str(directory))
    harness = make_harness(
        settings_overrides={"follow_up_delay_hours": 1, "weekly_report_interval_days": 30}
    )
    service = harness.service
    assert service.registry.owner().rule_by_id("R11").params["max_follow_ups"] == 1
    _start_sequence(harness, make_event, seed_prospect)

    harness.clock.advance(hours=1)
    first = service.heartbeat_tick()
    assert first["follow_ups"] == 1
    service.run_until_idle()
    assert harness.services.effect_counts()["mail"] == 2

    opp = harness.db.fetch_one("SELECT * FROM opportunities WHERE prospect_id='synthetic-team'")
    fields = json.loads(opp["fields"])
    assert int(fields["follow_up_count"]) == 1
    assert fields.get("cadence_exhausted") is True
    assert opp["next_follow_up_at"] is None
    assert opp["stage"] == "handed_to_owner"

    # A second follow-up is never scheduled once the rule's total cap is 1.
    harness.clock.advance(hours=1)
    second = service.heartbeat_tick()
    service.run_until_idle()
    assert not second.get("follow_ups")
    assert harness.services.effect_counts()["mail"] == 2


def test_changing_r11_weekly_limit_and_window_entry_alone_changes_behaviour(
    tmp_path, monkeypatch, make_harness, make_event, seed_prospect
):
    directory = _copy_registry(tmp_path)
    _write_r11_params(
        directory,
        {"max_follow_ups": 3, "max_follow_ups_per_week": 1, "window_days": 2, "span_days": 14},
    )
    monkeypatch.setenv("OPERATOR_REGISTRY_DIR", str(directory))
    harness = make_harness(
        settings_overrides={"follow_up_delay_hours": 1, "weekly_report_interval_days": 30}
    )
    service = harness.service
    _start_sequence(harness, make_event, seed_prospect)

    harness.clock.advance(hours=1)
    first = service.heartbeat_tick()
    assert first["follow_ups"] == 1
    service.run_until_idle()
    assert harness.services.effect_counts()["mail"] == 2
    receipts = harness.db.fetch_all(
        "SELECT r.received_at FROM receipts r JOIN outbox_actions o ON o.action_id=r.action_id "
        "WHERE o.action_type='follow_up' ORDER BY r.received_at, r.rowid"
    )
    assert len(receipts) == 1
    first_follow_up_at = parse_iso(receipts[0]["received_at"])

    # The entry allows only one follow-up per rolling window_days=2, so the
    # second is deferred until two days after the first.
    harness.clock.advance(hours=1)
    blocked = service.heartbeat_tick()
    service.run_until_idle()
    assert not blocked.get("follow_ups")
    assert harness.services.effect_counts()["mail"] == 2
    opp = harness.db.fetch_one("SELECT * FROM opportunities WHERE prospect_id='synthetic-team'")
    assert parse_iso(opp["next_follow_up_at"]) == first_follow_up_at + timedelta(days=2)

    harness.clock.set(first_follow_up_at + timedelta(days=2))
    opened = service.heartbeat_tick()
    service.run_until_idle()
    assert opened["follow_ups"] == 1
    assert harness.services.effect_counts()["mail"] == 3


def test_settings_can_only_tighten_r11_and_missing_params_keep_strict_defaults(
    tmp_path, monkeypatch, make_harness, make_event, seed_prospect
):
    # Looser settings (99/99) cannot loosen the rule's 3 total / 2 per week.
    directory = _copy_registry(tmp_path, "registry_loose_settings")
    monkeypatch.setenv("OPERATOR_REGISTRY_DIR", str(directory))
    harness = make_harness(
        db_name="loose.sqlite",
        settings_overrides={
            "follow_up_delay_hours": 1,
            "weekly_report_interval_days": 30,
            "max_follow_ups": 99,
            "max_follow_ups_per_week": 99,
        },
    )
    service = harness.service
    _start_sequence(harness, make_event, seed_prospect)
    for _ in range(2):
        harness.clock.advance(hours=1)
        assert service.heartbeat_tick()["follow_ups"] == 1
        service.run_until_idle()
    assert harness.services.effect_counts()["mail"] == 3
    harness.clock.advance(hours=1)
    assert not service.heartbeat_tick().get("follow_ups")
    service.run_until_idle()
    assert harness.services.effect_counts()["mail"] == 3

    # Stricter settings (1) tighten the rule's 3 total.
    directory2 = _copy_registry(tmp_path, "registry_tight_settings")
    monkeypatch.setenv("OPERATOR_REGISTRY_DIR", str(directory2))
    harness2 = make_harness(
        db_name="tight.sqlite",
        settings_overrides={
            "follow_up_delay_hours": 1,
            "weekly_report_interval_days": 30,
            "max_follow_ups": 1,
        },
    )
    _start_sequence(harness2, make_event, seed_prospect)
    harness2.clock.advance(hours=1)
    assert harness2.service.heartbeat_tick()["follow_ups"] == 1
    harness2.service.run_until_idle()
    assert harness2.services.effect_counts()["mail"] == 2
    harness2.clock.advance(hours=1)
    assert not harness2.service.heartbeat_tick().get("follow_ups")
    harness2.service.run_until_idle()
    assert harness2.services.effect_counts()["mail"] == 2

    # Missing params keep strict defaults (3 total, 2 per rolling week).
    directory3 = _copy_registry(tmp_path, "registry_missing")
    _write_r11_params(directory3, {})
    monkeypatch.setenv("OPERATOR_REGISTRY_DIR", str(directory3))
    harness3 = make_harness(
        db_name="missing.sqlite",
        settings_overrides={"follow_up_delay_hours": 1, "weekly_report_interval_days": 30},
    )
    service3 = harness3.service
    _start_sequence(harness3, make_event, seed_prospect)
    for _ in range(2):
        harness3.clock.advance(hours=1)
        assert service3.heartbeat_tick()["follow_ups"] == 1
        service3.run_until_idle()
    assert harness3.services.effect_counts()["mail"] == 3
    harness3.clock.advance(hours=1)
    assert not service3.heartbeat_tick().get("follow_ups")
    service3.run_until_idle()
    assert harness3.services.effect_counts()["mail"] == 3


@pytest.mark.parametrize("bad_value", [0, -1, "three", True])
def test_invalid_r11_params_fail_loudly_instead_of_loosening_caps(tmp_path, bad_value):
    directory = _copy_registry(tmp_path, f"registry_bad_{str(bad_value).replace('-', 'neg')}")
    _write_r11_params(
        directory,
        {
            "max_follow_ups": bad_value,
            "max_follow_ups_per_week": 2,
            "window_days": 7,
            "span_days": 14,
        },
    )
    with pytest.raises(RegistryValidationError, match="R11"):
        load_registry_files(directory)
