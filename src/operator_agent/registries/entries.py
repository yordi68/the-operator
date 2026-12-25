"""Read registry entry files (JSON or YAML) from a repository directory.

The files are the source of truth for the seeded registries. Parsing is kept
separate from schema validation in ``registries.store`` so both the exported
default constants and the validated store seed read the same files.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

KIND_FILENAMES: dict[str, str] = {
    "owner": "owner",
    "product": "products",
    "agent": "agents",
    "instruction": "instructions",
}
EXTENSIONS = (".json", ".yaml", ".yml")


class RegistryEntryFileError(ValueError):
    """Raised when an entry file is missing, ambiguous or cannot be parsed."""


def entry_file_for(directory: str | Path, kind: str) -> Path | None:
    """Return the single entry file for ``kind``, failing on ambiguous layouts."""
    base = KIND_FILENAMES[kind]
    folder = Path(directory)
    matches = [folder / f"{base}{ext}" for ext in EXTENSIONS if (folder / f"{base}{ext}").is_file()]
    if len(matches) > 1:
        names = ", ".join(path.name for path in matches)
        raise RegistryEntryFileError(
            f"Ambiguous {kind} registry files in {folder}: {names}; keep one JSON or YAML file"
        )
    return matches[0] if matches else None


def read_entry_file(path: str | Path) -> Any:
    """Parse one JSON or YAML file, wrapping parse errors with the path."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        try:
            return json.loads(text)
        except Exception as exc:  # noqa: BLE001 - report the file and error
            raise RegistryEntryFileError(f"Invalid JSON in registry file {path}: {exc}") from exc
    try:
        import yaml
    except Exception as exc:  # noqa: BLE001
        raise RegistryEntryFileError(
            f"YAML registry file {path} requires PyYAML, which is not installed"
        ) from exc
    try:
        return yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 - report the file and error
        raise RegistryEntryFileError(f"Invalid YAML in registry file {path}: {exc}") from exc


def normalize_entries(raw: Any, kind: str, path: str | Path) -> list[Any]:
    """Return the entries list from a file body.

    Collection files hold a list or an object with an ``entries`` list. A single
    owner file may also be the owner entry object itself.
    """
    if isinstance(raw, dict) and "entries" in raw:
        entries = raw["entries"]
    elif isinstance(raw, dict) and kind == "owner":
        entries = [raw]
    else:
        entries = raw
    if not isinstance(entries, list):
        raise RegistryEntryFileError(
            f"Registry file {path} must contain a list of entries or an object with an 'entries' list"
        )
    if not all(isinstance(entry, dict) for entry in entries):
        raise RegistryEntryFileError(f"Every entry in registry file {path} must be an object")
    return entries


def read_raw_entries(directory: str | Path, kind: str) -> list[dict[str, Any]]:
    """Read the raw entries list for one kind, without schema validation."""
    path = entry_file_for(directory, kind)
    if path is None:
        return []
    raw = read_entry_file(path)
    return normalize_entries(raw, kind, path)
