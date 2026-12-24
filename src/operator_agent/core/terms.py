"""Version-keyed terms cache with a 90-minute freshness boundary.

A registry version change invalidates cached terms immediately; a cached entry
is also refetched once it is older than the freshness window.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ..contracts.common import ensure_utc


@dataclass
class TermsSnapshot:
    product_id: str
    registry_version: str
    price_revision_id: str
    list_price_credits: int
    fetched_at: datetime
    source: str  # registry | cache

    def as_dict(self) -> dict:
        return {
            "product_id": self.product_id,
            "registry_version": self.registry_version,
            "price_revision_id": self.price_revision_id,
            "list_price_credits": self.list_price_credits,
            "fetched_at": self.fetched_at.isoformat(),
            "source": self.source,
        }


class TermsCache:
    def __init__(self, clock, registry, ttl_minutes: int = 90) -> None:
        self.clock = clock
        self.registry = registry
        self.ttl = timedelta(minutes=ttl_minutes)
        self._entries: dict[str, TermsSnapshot] = {}
        self.fetch_count = 0
        self.cache_hits = 0

    def get(self, product_id: str) -> TermsSnapshot:
        record = self.registry.get_record("product", product_id)
        product = self.registry.get("product", product_id)
        now = ensure_utc(self.clock.now())
        cached = self._entries.get(product_id)
        fresh = (
            cached is not None
            and cached.registry_version == record.version
            and cached.price_revision_id == product.pricing.price_revision_id
            and (now - cached.fetched_at) <= self.ttl
        )
        if fresh:
            self.cache_hits += 1
            return TermsSnapshot(
                product_id=cached.product_id,
                registry_version=cached.registry_version,
                price_revision_id=cached.price_revision_id,
                list_price_credits=cached.list_price_credits,
                fetched_at=cached.fetched_at,
                source="cache",
            )
        snapshot = TermsSnapshot(
            product_id=product_id,
            registry_version=record.version,
            price_revision_id=product.pricing.price_revision_id,
            list_price_credits=product.pricing.list_price_credits,
            fetched_at=now,
            source="registry",
        )
        self._entries[product_id] = snapshot
        self.fetch_count += 1
        return snapshot

    def invalidate(self, product_id: str | None = None) -> None:
        if product_id is None:
            self._entries.clear()
        else:
            self._entries.pop(product_id, None)

    def peek(self, product_id: str) -> TermsSnapshot | None:
        return self._entries.get(product_id)
