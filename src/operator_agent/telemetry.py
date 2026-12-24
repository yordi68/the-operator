"""Langfuse tracing integration with local-audit-safe fallbacks.

The service must always run with the local SQLite audit even when Langfuse is
not configured or unreachable. This wrapper configures one Langfuse client per
telemetry configuration, creates LangChain callback handlers bound to a shared
trace id, and records explicit policy/receipt observations. Every network or
SDK failure is caught and surfaced as ``last_error`` rather than raised into the
business path.
"""
from __future__ import annotations

import os
import threading
from typing import Any


class Telemetry:
    def __init__(self, settings: Any | None = None) -> None:
        env = os.environ
        extra = getattr(settings, "extra", {}) or {}
        self.public_key = (
            getattr(settings, "langfuse_public_key", None)
            or extra.get("langfuse_public_key")
            or env.get("LANGFUSE_PUBLIC_KEY")
        )
        self.secret_key = (
            getattr(settings, "langfuse_secret_key", None)
            or extra.get("langfuse_secret_key")
            or env.get("LANGFUSE_SECRET_KEY")
        )
        self.base_url = (
            getattr(settings, "langfuse_base_url", None)
            or extra.get("langfuse_base_url")
            or env.get("LANGFUSE_BASE_URL")
            or env.get("LANGFUSE_HOST")
            or "https://cloud.langfuse.com"
        )
        enabled_setting = getattr(settings, "langfuse_enabled", None)
        if enabled_setting is None:
            enabled_env = env.get("LANGFUSE_TRACING_ENABLED")
            enabled_setting = False if str(enabled_env).lower() == "false" else True
        timeout = getattr(settings, "langfuse_timeout", None) or extra.get("langfuse_timeout")
        try:
            self.timeout = float(timeout) if timeout is not None else float(env.get("LANGFUSE_TIMEOUT", "2"))
        except (TypeError, ValueError):
            self.timeout = 2.0
        self.last_error: str | None = None
        self._lock = threading.RLock()
        self._client: Any | None = None
        self._callbacks_created = 0
        self.enabled = bool(enabled_setting and self.public_key and self.secret_key)
        if self.enabled:
            self._ensure_client()

    # ------------------------------------------------------------------ client
    @property
    def client(self) -> Any | None:
        return self._client

    def _ensure_client(self) -> Any | None:
        if self._client is not None:
            return self._client
        if not self.enabled:
            return None
        with self._lock:
            if self._client is not None:
                return self._client
            try:
                from langfuse import Langfuse

                self._client = Langfuse(
                    public_key=self.public_key,
                    secret_key=self.secret_key,
                    base_url=self.base_url,
                    timeout=self.timeout,
                    flush_at=1,
                    flush_interval=0.2,
                    tracing_enabled=True,
                )
            except Exception as exc:  # noqa: BLE001 - telemetry must never break work
                self.enabled = False
                self.last_error = f"init:{type(exc).__name__}:{str(exc)[:200]}"
                self._client = None
            return self._client

    # ------------------------------------------------------------------ LangChain
    def callback_handler(self, trace_id: str | None):
        """Return a LangChain callback handler bound to ``trace_id``."""
        if not self.enabled or not trace_id:
            return None
        if self._ensure_client() is None:
            return None
        try:
            from langfuse.langchain import CallbackHandler

            with self._lock:
                self._callbacks_created += 1
            return CallbackHandler(
                public_key=self.public_key,
                trace_context={"trace_id": trace_id},
            )
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"callback:{type(exc).__name__}:{str(exc)[:200]}"
            return None

    # ------------------------------------------------------------------ explicit spans
    def record_observation(
        self,
        *,
        trace_id: str | None,
        name: str,
        metadata: dict[str, Any] | None = None,
        input: Any = None,
        output: Any = None,
        as_type: str = "span",
    ) -> str | None:
        """Record one explicit observation on the shared trace, outage-safe.

        Returns the observation id when recorded, otherwise ``None``.
        """
        if not self.enabled or not trace_id:
            return None
        client = self._ensure_client()
        if client is None:
            return None
        try:
            with client.start_as_current_observation(
                trace_context={"trace_id": trace_id},
                name=name,
                as_type=as_type,
                input=input,
                output=output,
                metadata=metadata or {},
            ) as observation:
                obs_id = getattr(observation, "id", None)
            return str(obs_id) if obs_id else None
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"span:{type(exc).__name__}:{str(exc)[:200]}"
            return None

    def delete_traces(self, trace_ids: list[str] | set[str]) -> int:
        """Best-effort redaction of managed Langfuse traces for forgotten subjects."""
        ids = [str(item) for item in trace_ids if item]
        if not ids or not self.enabled:
            return 0
        client = self._ensure_client()
        if client is None:
            return 0
        try:
            self.flush()
            api = getattr(client, "api", None)
            trace_api = getattr(api, "trace", None) if api is not None else None
            if trace_api is None or not hasattr(trace_api, "delete_multiple"):
                return 0
            for start in range(0, len(ids), 50):
                trace_api.delete_multiple(trace_ids=ids[start : start + 50])
            return len(ids)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"delete_traces:{type(exc).__name__}:{str(exc)[:200]}"
            return 0

    def flush(self) -> None:
        if not self.enabled:
            return
        client = self._client
        if client is None:
            return
        try:
            client.flush()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"flush:{type(exc).__name__}:{str(exc)[:200]}"

    def close(self) -> None:
        self.flush()
