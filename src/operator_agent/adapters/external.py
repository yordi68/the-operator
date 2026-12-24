"""External service container and product-registry delivery routing."""
from __future__ import annotations

from typing import Any, Mapping

from ..config import ConfigError, Settings
from ..contracts.adapters import OrderRequest, OrderResult, OrderStatus
from .errors import AdapterRejected, LookupUnavailable
from .forge import ForgeFactoryHttpClient
from .http_client import JsonHttpClient
from .simhours import (
    RemoteClock,
    SimHoursApprovalsAdapter,
    SimHoursCalendarAdapter,
    SimHoursContractSmoke,
    SimHoursEventsAdapter,
    SimHoursMailAdapter,
    SimHoursMarketDeliveryAdapter,
    SimHoursPipelineAdapter,
    SimHoursStakeholderAdapter,
    build_simhours_client,
)


class DeliveryRouter:
    """Route order operations through the active product's delivery channel."""

    def __init__(
        self,
        channels: Mapping[str, Any],
        *,
        default_channel: str | None = None,
    ) -> None:
        self.channels = dict(channels)
        if default_channel is None and len(self.channels) == 1:
            default_channel = next(iter(self.channels))
        self.default_channel = default_channel

    def _channel(self, name: str | None, *, lookup: bool = False) -> Any:
        selected = name or self.default_channel
        if not selected:
            if lookup:
                raise LookupUnavailable("delivery_channel_not_known")
            raise AdapterRejected("delivery_channel_missing")
        port = self.channels.get(selected)
        if port is None:
            if lookup:
                raise LookupUnavailable(f"delivery_channel_unavailable:{selected}")
            raise AdapterRejected(f"delivery_channel_unavailable:{selected}")
        return port

    def submit_order(self, request: OrderRequest) -> OrderResult:
        return self._channel(request.delivery_channel).submit_order(request)

    def order_status(
        self, order_id: str, *, delivery_channel: str | None = None
    ) -> OrderStatus | None:
        return self._channel(delivery_channel, lookup=True).order_status(order_id)


class ExternalServices:
    """Container matching ``FakeServices`` attributes for external profiles."""

    def __init__(
        self,
        *,
        http: JsonHttpClient,
        events: SimHoursEventsAdapter,
        mail: SimHoursMailAdapter,
        calendar: SimHoursCalendarAdapter,
        pipeline: SimHoursPipelineAdapter,
        approvals: SimHoursApprovalsAdapter,
        stakeholders: SimHoursStakeholderAdapter,
        clock: Any,
        delivery_channels: Mapping[str, Any],
        forge: ForgeFactoryHttpClient | None = None,
    ) -> None:
        self.http = http
        self.events = events
        self.mail = mail
        self.calendar = calendar
        self.pipeline = pipeline
        self.approvals = approvals
        self.stakeholders = stakeholders
        self.clock = clock
        self.forge = forge
        self.delivery_channels: dict[str, Any] = dict(delivery_channels)
        self.delivery = DeliveryRouter(self.delivery_channels)
        self.contract_smoke = SimHoursContractSmoke(http)

    def sync_clock(self) -> None:
        if isinstance(self.clock, RemoteClock):
            self.clock.sync()

    def effect_counts(self) -> dict[str, int]:
        return {
            "mail": int(getattr(self.mail, "effect_count", 0)),
            "calendar": int(getattr(self.calendar, "effect_count", 0)),
            "pipeline": int(getattr(self.pipeline, "effect_count", 0)),
            "approvals": int(getattr(self.approvals, "effect_count", 0)),
            "stakeholders": int(getattr(self.stakeholders, "effect_count", 0)),
            "delivery": sum(
                int(getattr(port, "effect_count", 0))
                for port in self.delivery_channels.values()
            ),
        }

    def close(self) -> None:
        self.http.close()
        if self.forge is not None and getattr(self.forge, "client", None) is not self.http:
            self.forge.client.close()


def build_external_services(
    settings: Settings,
    *,
    clock: Any = None,
    transport: Any = None,
    timeout: float | None = None,
) -> ExternalServices:
    if not settings.simhours_base_url:
        raise ConfigError("external profile requires SIMHOURS_BASE_URL")
    if not settings.simhours_api_key:
        raise ConfigError("external profile requires SIMHOURS_API_KEY")
    extra_timeout = settings.extra.get("http_timeout_seconds") if settings.extra else None
    effective_timeout = float(
        timeout if timeout is not None else (extra_timeout if extra_timeout is not None else 10.0)
    )
    simhours_paths = settings.extra.get("simhours_paths") if settings.extra else None
    forge_paths = settings.extra.get("forge_paths") if settings.extra else None
    http = build_simhours_client(
        base_url=settings.simhours_base_url,
        api_key=settings.simhours_api_key,
        timeout=effective_timeout,
        transport=transport,
        paths=simhours_paths,
    )
    forge: ForgeFactoryHttpClient | None = None
    if settings.forge_base_url:
        if not settings.forge_api_key:
            raise ConfigError("FORGE_API_KEY is required when FORGE_BASE_URL is set")
        forge = ForgeFactoryHttpClient(
            base_url=settings.forge_base_url,
            api_key=settings.forge_api_key,
            timeout=effective_timeout,
            transport=transport,
            paths=forge_paths,
        )
    else:
        # Default Forge deployments to the assigned sandbox endpoint/key when
        # no separate Factory URL is supplied; explicit FORGE_* overrides win.
        forge = ForgeFactoryHttpClient(
            base_url=settings.simhours_base_url,
            api_key=settings.simhours_api_key,
            timeout=effective_timeout,
            transport=transport,
            paths=forge_paths,
        )
    delivery_channels: dict[str, Any] = {
        SimHoursMarketDeliveryAdapter.adapter_name: SimHoursMarketDeliveryAdapter(http),
        ForgeFactoryHttpClient.adapter_name: forge,
    }
    return ExternalServices(
        http=http,
        events=SimHoursEventsAdapter(http),
        mail=SimHoursMailAdapter(http),
        calendar=SimHoursCalendarAdapter(http),
        pipeline=SimHoursPipelineAdapter(http),
        approvals=SimHoursApprovalsAdapter(http),
        stakeholders=SimHoursStakeholderAdapter(http),
        clock=clock or RemoteClock(http),
        delivery_channels=delivery_channels,
        forge=forge,
    )
