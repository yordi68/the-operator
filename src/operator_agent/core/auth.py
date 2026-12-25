"""Principal authentication for owner commands and inbound event sources."""
from __future__ import annotations

import hmac
from dataclasses import dataclass, field


class UnauthorizedError(PermissionError):
    """Raised when a credential is missing, unknown or lacks scope."""


def tokens_equal(left: str, right: str) -> bool:
    """Compare two credentials in constant time."""
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


@dataclass(frozen=True)
class Principal:
    actor_id: str
    role: str
    channel: str
    scopes: frozenset[str] = field(default_factory=frozenset)

    def has(self, scope: str) -> bool:
        return "owner.all" in self.scopes or scope in self.scopes


class FakeAuthProvider:
    """Deterministic credential mapping for local tests and sandbox fixtures."""

    def __init__(self, owner_token: str, stakeholder_token: str, source_token: str) -> None:
        self.owner_token = owner_token
        self.stakeholder_token = stakeholder_token
        self.source_token = source_token
        self._owner = Principal(
            actor_id="ada_quinn",
            role="owner",
            channel="owner_channel",
            scopes=frozenset(
                {
                    "owner.all",
                    "prices",
                    "rules",
                    "approvals",
                    "control",
                    "forget",
                    "goal",
                    "candidates",
                    "templates",
                    "plans",
                }
            ),
        )
        self._stakeholder = Principal(
            actor_id="theo_grant",
            role="stakeholder",
            channel="stakeholder_channel",
            scopes=frozenset({"stakeholders.answer", "rules.operational"}),
        )

    @staticmethod
    def _normalize(credential: str | None) -> str:
        if not credential:
            raise UnauthorizedError("missing credential")
        token = credential.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return token

    def authenticate_command(self, credential: str | None) -> Principal:
        token = self._normalize(credential)
        if tokens_equal(token, self.owner_token):
            return self._owner
        if tokens_equal(token, self.stakeholder_token):
            return self._stakeholder
        raise UnauthorizedError("unknown or invalid credential")

    def verify_event_source(self, credential: str | None) -> bool:
        if not credential:
            return False
        try:
            token = self._normalize(credential)
        except UnauthorizedError:
            return False
        return tokens_equal(token, self.source_token)
