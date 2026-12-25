"""Effective follow-up limits: owner rule R11 params, tightened by settings.

Rule R11 in the owner registry carries machine-readable follow-up caps. The
rule entry is the source of truth. Runtime settings may only tighten a cap
(take the stricter value), never loosen it. Missing params keep the strict
defaults; invalid params fail loudly instead of disabling a cap.
"""
from __future__ import annotations

from typing import Any

from ..config import ConfigError
from ..contracts.registry import (
    FOLLOW_UP_RULE_ID,
    FOLLOW_UP_RULE_PARAM_DEFAULTS,
    OwnerEntry,
)
from ..registries.store import RegistryValidationError


def rule_follow_up_params(owner: OwnerEntry | None) -> dict[str, int]:
    """Read R11's follow-up caps from the active owner entry.

    Missing params fall back to the strict defaults. Present but invalid values
    raise so a broken rule entry cannot silently remove a follow-up cap.
    """
    params = dict(FOLLOW_UP_RULE_PARAM_DEFAULTS)
    if owner is None:
        return params
    rule = owner.rule_by_id(FOLLOW_UP_RULE_ID)
    if rule is None:
        return params
    raw = rule.params or {}
    for key in FOLLOW_UP_RULE_PARAM_DEFAULTS:
        if key not in raw or raw[key] is None:
            continue
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise RegistryValidationError(
                f"Owner rule {FOLLOW_UP_RULE_ID} param {key!r} must be a positive integer, "
                f"got {value!r}"
            )
        params[key] = value
    return params


def effective_follow_up_limits(
    owner: OwnerEntry | None,
    *,
    max_follow_ups: Any = None,
    max_follow_ups_per_week: Any = None,
) -> dict[str, int]:
    """Return the stricter of the R11 params and runtime settings."""
    limits = rule_follow_up_params(owner)
    for key, setting_value in (
        ("max_follow_ups", max_follow_ups),
        ("max_follow_ups_per_week", max_follow_ups_per_week),
    ):
        if setting_value is None:
            continue
        if (
            isinstance(setting_value, bool)
            or not isinstance(setting_value, int)
            or setting_value <= 0
        ):
            raise ConfigError(
                f"settings.{key} must be a positive integer, got {setting_value!r}"
            )
        limits[key] = min(limits[key], int(setting_value))
    return limits
