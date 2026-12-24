"""Shared JSON-over-HTTP transport with typed adapter error mapping.

The transport is deliberately thin: contract adapters own request/response
schemas, while this class centralises authentication headers, configurable
path templates, request logging (without credentials), 404-as-absence for
lookups, and conservative mapping of transport/HTTP failures.

Idempotency and recovery rules:
- Connection failures before a request can reach the provider map to
  ``AdapterUnavailable``.
- Mutating requests that may have reached the provider without a usable
  response (timeout/read loss/invalid JSON/5xx) map to
  ``AmbiguousEffectError`` so the dispatcher reconciles instead of blindly
  resubmitting with a new effect.
- Lookup transport failures map to ``LookupUnavailable`` /
  ``LookupIndeterminate`` so the action stays held for reconciliation.
"""
from __future__ import annotations

import threading
from typing import Any, Mapping

import httpx

from .errors import (
    AdapterRejected,
    AdapterUnavailable,
    AmbiguousEffectError,
    LookupIndeterminate,
    LookupUnavailable,
)


class JsonHttpClient:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
        paths: Mapping[str, str] | None = None,
        source: str = "operator_agent",
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        if not base_url or not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must be an http(s) URL")
        if not api_key:
            raise ValueError("api_key is required")
        self.base_url = base_url.rstrip("/")
        self.source = source
        self.paths = dict(paths or {})
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "operator-agent/0.1",
            "X-Operator-Source": source,
        }
        if extra_headers:
            headers.update({str(k): str(v) for k, v in extra_headers.items()})
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            transport=transport,
            headers=headers,
        )
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def path(self, name: str, **params: Any) -> str:
        if name not in self.paths:
            raise KeyError(f"unknown HTTP contract path {name!r}")
        template = self.paths[name]
        if params:
            from urllib.parse import quote

            safe = {key: quote(str(value), safe="") for key, value in params.items()}
            return template.format(**safe)
        return template

    def _record(self, method: str, path: str, status: int | None, **extra: Any) -> None:
        with self._lock:
            self.calls.append(
                {
                    "method": method,
                    "path": path,
                    "status": status,
                    **extra,
                }
            )

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        if not isinstance(payload, dict):
            return payload
        for key in ("data", "result"):
            inner = payload.get(key)
            if isinstance(inner, (dict, list)):
                other = set(payload) - {key, "ok", "meta", "request_id", "status"}
                if not other:
                    return inner
        return payload

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        idempotency_key: str | None = None,
        mode: str = "mutation",
        allow_404: bool = False,
    ) -> Any:
        """Perform one HTTP request and return decoded JSON (or ``None`` for 404).

        ``mode`` is one of ``mutation``, ``lookup`` or ``read`` and determines
        how ambiguous transport failures are classified.
        """
        if mode not in {"mutation", "lookup", "read"}:
            raise ValueError(f"invalid request mode {mode!r}")
        headers: dict[str, str] = {}
        if idempotency_key:
            headers["Idempotency-Key"] = str(idempotency_key)
            headers["X-Idempotency-Key"] = str(idempotency_key)
        try:
            response = self._client.request(
                method.upper(),
                path,
                params=dict(params or {}),
                json=json_body,
                headers=headers,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            self._record(method, path, None, error=type(exc).__name__)
            if mode == "lookup":
                raise LookupUnavailable(f"provider_connect_failed:{type(exc).__name__}") from exc
            raise AdapterUnavailable(f"provider_connect_failed:{type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            self._record(method, path, None, error=type(exc).__name__)
            if mode == "lookup":
                raise LookupIndeterminate(f"provider_lookup_transport_error:{type(exc).__name__}") from exc
            if mode == "mutation":
                raise AmbiguousEffectError(
                    f"provider_response_lost_after_send:{type(exc).__name__}"
                ) from exc
            raise AdapterUnavailable(f"provider_transport_error:{type(exc).__name__}") from exc

        self._record(
            method,
            path,
            response.status_code,
            idempotency_key=idempotency_key,
        )
        status = response.status_code
        if status == 404 and allow_404:
            return None
        if 200 <= status < 300:
            if not response.content:
                return {}
            try:
                return self._unwrap(response.json())
            except Exception as exc:  # noqa: BLE001 - malformed provider body
                if mode == "mutation":
                    raise AmbiguousEffectError("invalid_json_response_after_accept") from exc
                if mode == "lookup":
                    raise LookupIndeterminate("invalid_json_lookup_response") from exc
                raise AdapterUnavailable("invalid_json_response") from exc
        detail = (response.text or "")[:240].replace("\n", " ")
        if status in (401, 403):
            raise AdapterRejected(f"provider_auth_failed:{status}")
        if status in (400, 409, 422):
            raise AdapterRejected(f"provider_rejected_{status}:{detail}")
        if status == 429:
            raise AdapterUnavailable("provider_rate_limited")
        if status >= 500:
            if mode == "lookup":
                raise LookupUnavailable(f"provider_http_{status}")
            if mode == "mutation":
                raise AmbiguousEffectError(f"provider_http_{status}_after_send")
            raise AdapterUnavailable(f"provider_http_{status}")
        raise AdapterRejected(f"provider_http_{status}:{detail}")
