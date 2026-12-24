"""Sim Hours Operator-contract MCP front door.

The MCP server exposes the five contract tools (``describe``, ``start_session``,
``deliver``, ``status``, ``stop``) over streamable HTTP at ``/mcp``.
"""
from __future__ import annotations

from .frontdoor import SimHoursFrontDoor
from .signature import WebhookSignatureMiddleware, WebhookReplayStore
from .world_services import WorldServices, build_world_services

__all__ = [
    "SimHoursFrontDoor",
    "WebhookSignatureMiddleware",
    "WebhookReplayStore",
    "WorldServices",
    "build_world_services",
]
