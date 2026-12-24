"""Adapter error hierarchy used for fault injection and reconciliation."""


class AdapterError(Exception):
    """Base adapter failure."""


class AdapterUnavailable(AdapterError):
    """The request definitely failed before the provider accepted it."""


class AdapterRejected(AdapterError):
    """The provider rejected the request; no effect was created."""


class AmbiguousEffectError(AdapterError):
    """The provider may have accepted the request but no response arrived."""

    def __init__(self, message: str, provider_ref: str | None = None) -> None:
        super().__init__(message)
        self.provider_ref = provider_ref


class LookupUnavailable(AdapterError):
    """The adapter cannot establish whether the effect exists right now."""


class LookupIndeterminate(LookupUnavailable):
    """Lookup returned an indeterminate answer."""
