"""Versioned registry loader and active-registry access with validation."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from ..contracts.common import ensure_utc
from ..contracts.registry import (
    AgentEntry,
    InstructionTemplate,
    OwnerEntry,
    ProductEntry,
    RegistryEntryRecord,
)
from ..persistence.db import Database, iso, parse_iso
from .defaults import resolve_default_entries_dir
from .entries import (
    RegistryEntryFileError,
    entry_file_for,
    normalize_entries,
    read_entry_file,
)

T = TypeVar("T")

ID_FIELD = {
    "owner": "owner_id",
    "product": "product_id",
    "agent": "agent_id",
    "instruction": "template_id",
}

MODEL_CLASS = {
    "owner": OwnerEntry,
    "product": ProductEntry,
    "agent": AgentEntry,
    "instruction": InstructionTemplate,
}


class RegistryValidationError(ValueError):
    """Raised when a registry entry or file fails schema validation."""


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def content_hash(data: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def next_version(version: str, level: str = "minor") -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    if level == "major":
        return f"{major + 1}.0.0"
    if level == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def validate_entry(kind: str, data: dict[str, Any]):
    cls = MODEL_CLASS[kind]
    try:
        return cls.model_validate(data)
    except Exception as exc:  # noqa: BLE001 - rewrap with registry context
        raise RegistryValidationError(f"Invalid {kind} registry entry: {exc}") from exc


def load_registry_files(directory: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Load and validate repository registry files; reject the whole file if invalid.

    Each kind may be supplied as ``.json``, ``.yaml`` or ``.yml``. Parse errors,
    ambiguous layouts, non-object entries and schema failures all raise
    ``RegistryValidationError`` so an invalid entry is never silently skipped.
    """
    directory = Path(directory)
    result: dict[str, list[dict[str, Any]]] = {}
    for kind in ("owner", "product", "agent", "instruction"):
        try:
            path = entry_file_for(directory, kind)
            if path is None:
                continue
            raw = read_entry_file(path)
            entries = normalize_entries(raw, kind, path)
        except (RegistryEntryFileError, OSError) as exc:
            raise RegistryValidationError(f"Invalid {kind} registry file: {exc}") from exc
        validated: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in entries:
            model = validate_entry(kind, entry)
            entry_id = getattr(model, ID_FIELD[kind])
            key = f"{entry_id}@{model.version}"
            if key in seen:
                raise RegistryValidationError(f"Duplicate {kind} registry entry {key}")
            seen.add(key)
            validated.append(model.model_dump(mode="json"))
        if kind == "owner" and len(validated) != 1:
            raise RegistryValidationError(
                f"Owner registry file {path} must contain exactly one owner entry"
            )
        if kind == "product":
            defaults = [
                entry["product_id"] for entry in validated if entry.get("is_default")
            ]
            if len(defaults) > 1:
                raise RegistryValidationError(
                    f"Multiple default products in {path}: {defaults}"
                )
        result[kind] = validated
    return result


class RegistryStore:
    """Database-backed active registry built from validated versioned entries."""

    def __init__(
        self, db: Database, clock, entries_dir: str | Path | None = None
    ) -> None:
        self.db = db
        self.clock = clock
        self.entries_dir = Path(entries_dir) if entries_dir is not None else None

    # ------------------------------------------------------------------ seeding
    def defaults(self) -> dict[str, list[dict[str, Any]]]:
        directory = self.entries_dir or resolve_default_entries_dir()
        loaded = load_registry_files(directory)
        return {
            "owner": loaded.get("owner", []),
            "product": loaded.get("product", []),
            "agent": loaded.get("agent", []),
            "instruction": loaded.get("instruction", []),
        }

    def seed_defaults(self) -> None:
        now = self.clock.now()
        defaults = self.defaults()
        if not defaults.get("owner"):
            raise RegistryValidationError(
                f"No owner registry entry found in {self.entries_dir or resolve_default_entries_dir()}"
            )
        for kind, entries in defaults.items():
            for entry in entries:
                entry_id = entry[ID_FIELD[kind]]
                existing = self.db.fetch_one(
                    "SELECT 1 FROM registry_entries WHERE kind=? AND entry_id=? AND version=?",
                    (kind, entry_id, entry["version"]),
                )
                if existing:
                    continue
                self.insert_entry(kind, entry, status="active", effective_at=now, created_at=now)

    # ------------------------------------------------------------------ queries
    def _row_to_record(self, row) -> RegistryEntryRecord:
        return RegistryEntryRecord(
            kind=row["kind"],
            entry_id=row["entry_id"],
            version=row["version"],
            status=row["status"],
            data=json.loads(row["data"]),
            content_hash=row["content_hash"],
            created_at=parse_iso(row["created_at"]),
            activated_at=parse_iso(row["activated_at"]),
            effective_at=parse_iso(row["effective_at"]),
            previous_version=row["previous_version"],
            change_reason=row["change_reason"],
        )

    def get_record(self, kind: str, entry_id: str, version: str | None = None) -> RegistryEntryRecord:
        if version is None:
            row = self.db.fetch_one(
                "SELECT * FROM registry_entries WHERE kind=? AND entry_id=? AND status='active' "
                "ORDER BY effective_at DESC, rowid DESC LIMIT 1",
                (kind, entry_id),
            )
        else:
            row = self.db.fetch_one(
                "SELECT * FROM registry_entries WHERE kind=? AND entry_id=? AND version=?",
                (kind, entry_id, version),
            )
        if row is None:
            raise RegistryValidationError(f"Registry entry not found: {kind}/{entry_id}@{version or 'active'}")
        return self._row_to_record(row)

    def get(self, kind: str, entry_id: str, version: str | None = None) -> Any:
        record = self.get_record(kind, entry_id, version)
        return validate_entry(kind, record.data)

    def get_optional(self, kind: str, entry_id: str, version: str | None = None):
        try:
            return self.get(kind, entry_id, version)
        except RegistryValidationError:
            return None

    def list_records(self, kind: str) -> list[RegistryEntryRecord]:
        rows = self.db.fetch_all(
            "SELECT * FROM registry_entries WHERE kind=? AND status='active' "
            "ORDER BY entry_id, effective_at DESC, rowid DESC",
            (kind,),
        )
        latest: dict[str, RegistryEntryRecord] = {}
        for row in rows:
            record = self._row_to_record(row)
            latest.setdefault(record.entry_id, record)
        return list(latest.values())

    def list_active(self, kind: str) -> list[Any]:
        return [validate_entry(kind, r.data) for r in self.list_records(kind)]

    def list_all_versions(self, kind: str, entry_id: str) -> list[RegistryEntryRecord]:
        rows = self.db.fetch_all(
            "SELECT * FROM registry_entries WHERE kind=? AND entry_id=? ORDER BY rowid",
            (kind, entry_id),
        )
        return [self._row_to_record(r) for r in rows]

    def version_snapshot(self) -> dict[str, str]:
        snapshot: dict[str, str] = {}
        for kind in ("owner", "product", "agent", "instruction"):
            for record in self.list_records(kind):
                snapshot[f"{kind}:{record.entry_id}"] = record.version
        return snapshot

    # ------------------------------------------------------------------ writes
    def insert_entry(
        self,
        kind: str,
        data: dict[str, Any],
        *,
        status: str = "active",
        effective_at: datetime | None = None,
        created_at: datetime | None = None,
        change_reason: str | None = None,
        supersede: bool = False,
        conn=None,
    ) -> RegistryEntryRecord:
        model = validate_entry(kind, data)
        data = model.model_dump(mode="json")
        entry_id = getattr(model, ID_FIELD[kind])
        effective_at = ensure_utc(effective_at or self.clock.now())
        created_at = ensure_utc(created_at or self.clock.now())
        chash = content_hash(data)
        previous = None
        row = self.db.fetch_one(
            "SELECT * FROM registry_entries WHERE kind=? AND entry_id=? AND status='active' "
            "ORDER BY effective_at DESC, rowid DESC LIMIT 1",
            (kind, entry_id),
        )
        if row is not None:
            previous = row["version"]

        def _write(c) -> None:
            if supersede:
                c.execute(
                    "UPDATE registry_entries SET status='superseded' WHERE kind=? AND entry_id=? AND status='active'",
                    (kind, entry_id),
                )
            c.execute(
                "INSERT INTO registry_entries(kind, entry_id, version, status, data, content_hash, created_at, "
                "activated_at, effective_at, previous_version, change_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    kind,
                    entry_id,
                    model.version,
                    status,
                    canonical_json(data),
                    chash,
                    iso(created_at),
                    iso(effective_at) if status == "active" else None,
                    iso(effective_at),
                    previous,
                    change_reason,
                ),
            )

        if conn is not None:
            _write(conn)
        else:
            with self.db.transaction() as c:
                _write(c)
        return RegistryEntryRecord(
            kind=kind,
            entry_id=entry_id,
            version=model.version,
            status=status,
            data=data,
            content_hash=chash,
            created_at=created_at,
            activated_at=effective_at if status == "active" else None,
            effective_at=effective_at,
            previous_version=previous,
            change_reason=change_reason,
        )

    # ------------------------------------------------------------------ helpers
    def owner(self) -> OwnerEntry:
        records = self.list_records("owner")
        if not records:
            raise RegistryValidationError("No active owner registry entry")
        return validate_entry("owner", records[0].data)

    def product(self, product_id: str, version: str | None = None) -> ProductEntry:
        return self.get("product", product_id, version)

    def products(self) -> list[ProductEntry]:
        return self.list_active("product")

    def agents(self) -> list[AgentEntry]:
        return self.list_active("agent")

    def agent(self, agent_id: str, version: str | None = None) -> AgentEntry:
        return self.get("agent", agent_id, version)

    def template(self, template_id: str) -> InstructionTemplate | None:
        return self.get_optional("instruction", template_id)

    def templates(self) -> list[InstructionTemplate]:
        return self.list_active("instruction")

    def next_version_for(self, kind: str, entry_id: str, level: str = "minor") -> str:
        record = self.get_record(kind, entry_id)
        return next_version(record.version, level)
