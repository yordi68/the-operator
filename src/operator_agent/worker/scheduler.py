"""Internal scheduler for ``serve``: startup recovery and periodic heartbeat.

The scheduler is model-free at the heartbeat step and only processes work that
needs it. In Sim Hours profiles it refuses to act without an open session or
while the kill switch is set, and it never advances the market clock: time
comes only from the world's ``virtual_now`` or a remote clock sync.
"""
from __future__ import annotations

import threading
from typing import Any

from ..contracts.common import TraceKind


class InternalScheduler:
    def __init__(self, *, service: Any, frontdoor: Any | None, settings: Any) -> None:
        self.service = service
        self.frontdoor = frontdoor
        self.settings = settings
        self.interval = max(0.01, float(getattr(settings, "heartbeat_interval_seconds", 30.0)))
        self.max_steps = max(1, int(getattr(settings, "scheduler_max_steps", 50)))
        profile = str(getattr(settings, "profile", "local") or "local")
        self.requires_session = profile.startswith("simhours")
        configured = getattr(settings, "scheduler_enabled", None)
        self.enabled = bool(configured) if configured is not None else profile != "local"
        self._stop = threading.Event()

    def close(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------ gates
    def _open_session(self) -> bool:
        if not self.requires_session:
            return True
        try:
            row = self.service.db.fetch_one(
                "SELECT run_id FROM simhours_sessions WHERE status='open' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1"
            )
        except Exception:  # noqa: BLE001 - an unreadable session table acts as no session
            return False
        return row is not None

    def _refusal_reason(self) -> str | None:
        if self._stop.is_set():
            return "closed"
        try:
            if self.service.is_stopped():
                return "stopped"
        except Exception:  # noqa: BLE001 - fail closed while control is unreadable
            return "control_unavailable"
        if not self._open_session():
            return "no_session"
        return None

    # ------------------------------------------------------------------ cycles
    def startup_recovery(self) -> dict[str, Any]:
        return self._cycle(startup=True)

    def run_once(self) -> dict[str, Any]:
        return self._cycle(startup=False)

    def _cycle(self, *, startup: bool) -> dict[str, Any]:
        reason = self._refusal_reason()
        if reason is not None:
            return {
                "status": "skipped",
                "reason": reason,
                "startup": startup,
                "model_calls": 0,
            }
        lock = getattr(self.service, "_lock", None)
        if lock is not None:
            with lock:
                return self._run_locked(startup=startup)
        return self._run_locked(startup=startup)

    def _run_locked(self, *, startup: bool) -> dict[str, Any]:
        reason = self._refusal_reason()
        if reason is not None:
            return {
                "status": "skipped",
                "reason": reason,
                "startup": startup,
                "model_calls": 0,
            }
        recovered: list[dict[str, Any]] = []
        if self.frontdoor is not None and hasattr(self.frontdoor, "recover_unfinished_events"):
            try:
                recovered = self.frontdoor.recover_unfinished_events()
            except Exception as exc:  # noqa: BLE001 - keep scheduler alive
                recovered = []
                try:
                    self.service._trace_now(
                        TraceKind.HEARTBEAT,
                        data={
                            "event": "scheduler_recovery_error",
                            "error_type": type(exc).__name__,
                            "model_calls": 0,
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass
        heartbeat: dict[str, Any] = {}
        processing: dict[str, Any] = {"processed": 0, "dispatched": 0}
        try:
            heartbeat = self.service.heartbeat_tick()
        except Exception as exc:  # noqa: BLE001 - keep scheduler alive
            heartbeat = {"error": type(exc).__name__}
        if not heartbeat.get("stopped"):
            try:
                if not self.service.is_stopped():
                    processing = self.service.run_until_idle(
                        max_steps=self.max_steps, dispatch=True
                    )
            except Exception as exc:  # noqa: BLE001 - keep scheduler alive
                processing = {"processed": 0, "dispatched": 0, "error": type(exc).__name__}
        result: dict[str, Any] = {
            "status": "stopped" if heartbeat.get("stopped") else "ran",
            "startup": startup,
            "recovered_deliveries": len(recovered),
            "heartbeat": heartbeat,
            "processing": processing,
        }
        if startup or recovered or processing.get("processed") or processing.get("dispatched"):
            try:
                self.service._trace_now(
                    TraceKind.HEARTBEAT,
                    data={
                        "event": "scheduler_startup_recovery" if startup else "scheduler_tick",
                        "recovered_deliveries": len(recovered),
                        "heartbeat": heartbeat,
                        "processed": processing.get("processed", 0),
                        "dispatched": processing.get("dispatched", 0),
                        "model_calls": 0,
                    },
                )
            except Exception:  # noqa: BLE001
                pass
        return result
