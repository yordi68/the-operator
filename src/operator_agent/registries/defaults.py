"""Default versioned registry entries loaded from repository files.

The JSON entries under ``registry/`` are the source of truth. They are
schema-checked when validated or seeded by ``RegistryStore``; an invalid entry
fails loudly and is never used by an agent.

Forge evidence is pinned to the Week 2 harness commit; acceptance-review claims
are owner-authored service definitions, not demonstrated by any run.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .entries import read_raw_entries

_ENTRY_KINDS = ("owner", "product", "agent", "instruction")


def resolve_default_entries_dir() -> Path:
    """Locate the repository registry entry files for this checkout or image."""
    env = os.environ.get("OPERATOR_REGISTRY_DIR")
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env))
    candidates.extend(
        [
            Path(__file__).resolve().parents[3] / "registry",
            Path("/app/registry"),
            Path.cwd() / "registry",
        ]
    )
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve() if candidate.exists() else candidate
        if resolved in seen:
            continue
        seen.add(resolved)
        if candidate.is_dir() and any(
            (candidate / f"{base}{ext}").is_file()
            for base in ("owner", "products", "agents", "instructions")
            for ext in (".json", ".yaml", ".yml")
        ):
            return candidate
    raise FileNotFoundError(
        "Registry entry files not found; expected a directory with owner/products/"
        "agents/instructions .json or .yaml files (set OPERATOR_REGISTRY_DIR or "
        "keep the repository registry/ directory)"
    )


def _load_raw(kind: str) -> Any:
    return read_raw_entries(resolve_default_entries_dir(), kind)


_owner_entries = _load_raw("owner")
if len(_owner_entries) != 1:
    raise ValueError(
        "The default owner registry file must contain exactly one owner entry"
    )
OWNER_DEFAULT: dict[str, Any] = _owner_entries[0]
PRODUCTS_DEFAULT: list[dict[str, Any]] = _load_raw("product")
INSTRUCTIONS_DEFAULT: list[dict[str, Any]] = _load_raw("instruction")
AGENTS_DEFAULT: list[dict[str, Any]] = _load_raw("agent")

APPROVED_COURTESY_SENTENCES: list[str] = next(
    list(template.get("free_text_sentences") or [])
    for template in INSTRUCTIONS_DEFAULT
    if template.get("template_id") == "follow_up_v1"
)

# Discount refusals restate the owner's registered discount policy verbatim.
_DISCOUNT_POLICY = OWNER_DEFAULT["discount_policy"]
DISCOUNT_REFUSAL_SENTENCE = "I can't offer a discount: " + _DISCOUNT_POLICY[0].lower() + _DISCOUNT_POLICY[1:]
