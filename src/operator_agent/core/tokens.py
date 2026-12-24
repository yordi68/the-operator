"""Deterministic token estimation shared by context assembly, budgets and traces."""

from __future__ import annotations

import json
import math
from typing import Any


def estimate_tokens(text: str) -> int:
    """Approximate model tokens deterministically (~4 characters per token)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def estimate_json_tokens(value: Any) -> int:
    if isinstance(value, str):
        return estimate_tokens(value)
    return estimate_tokens(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str))
