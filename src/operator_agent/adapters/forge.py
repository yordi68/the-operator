"""Forge Factory contract v1 HTTP delivery adapter.

The adapter implements ``submit_order`` and ``order_status`` with a stable
Factory ``order_id``. Paths are configurable because the deployed sandbox
revision is authoritative; defaults match the sanitized local contract
fixtures. Submission retries must reuse the same order id, and duplicate
submissions return the original accepted order while lookup by order id
confirms acceptance after a lost response.
"""
from __future__ import annotations

from typing import Any, Mapping

from ..contracts.adapters import OrderRequest, OrderResult, OrderStatus
from .errors import AdapterRejected, AmbiguousEffectError, LookupIndeterminate
from .http_client import JsonHttpClient

DEFAULT_FORGE_PATHS: dict[str, str] = {
    "submit_order": "/v1/factory/orders",
    "order_status": "/v1/factory/orders/{order_id}",
}


class ForgeFactoryHttpClient:
    adapter_name = "forge_factory_v1"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 10.0,
        transport: Any = None,
        paths: Mapping[str, str] | None = None,
        client: JsonHttpClient | None = None,
    ) -> None:
        if client is None:
            if not base_url or not api_key:
                raise ValueError("Forge adapter requires base_url and api_key")
            merged = dict(DEFAULT_FORGE_PATHS)
            if paths:
                merged.update(paths)
            client = JsonHttpClient(
                base_url=base_url,
                api_key=api_key,
                timeout=timeout,
                transport=transport,
                paths=merged,
                source="forge_factory_v1",
            )
        self.client = client
        self.effect_count = 0

    def submit_order(self, request: OrderRequest) -> OrderResult:
        if request.delivery_channel != self.adapter_name:
            raise AdapterRejected(
                f"delivery_channel_mismatch:{request.delivery_channel}!={self.adapter_name}"
            )
        data = self.client.request(
            "POST",
            self.client.path("submit_order"),
            json_body=request.model_dump(mode="json"),
            idempotency_key=request.order_id,
            mode="mutation",
        )
        try:
            result = OrderResult.model_validate(data)
        except Exception as exc:  # noqa: BLE001 - provider accepted but malformed reply
            raise AmbiguousEffectError("invalid_forge_submit_order_response") from exc
        if not result.duplicate:
            self.effect_count += 1
        return result

    def order_status(self, order_id: str) -> OrderStatus | None:
        data = self.client.request(
            "GET",
            self.client.path("order_status", order_id=order_id),
            mode="lookup",
            allow_404=True,
        )
        if data is None:
            return None
        if isinstance(data, dict) and "updated_at" not in data and "accepted_at" in data:
            data = {**data, "updated_at": data["accepted_at"]}
        try:
            return OrderStatus.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise LookupIndeterminate("invalid_forge_order_status_response") from exc
