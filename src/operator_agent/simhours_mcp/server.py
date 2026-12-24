"""MCP server exposing the five Operator contract tools over streamable HTTP."""
from __future__ import annotations

import asyncio
from typing import Any

from mcp.server import MCPServer

from .frontdoor import DELIVERY_KINDS, SimHoursFrontDoor


def build_mcp_server(frontdoor: SimHoursFrontDoor) -> MCPServer:
    server = MCPServer(
        name="operator",
        instructions=(
            "Sim Hours Operator contract v1 front door. Call describe, "
            "start_session once, then deliver events, status and stop."
        ),
        version="1.0.0",
    )

    @server.tool(
        name="describe",
        description=(
            "Return the operator contract identity and capabilities. "
            "contract is 'operator' and contract_version is '1'."
        ),
        structured_output=True,
    )
    async def describe() -> dict[str, Any]:
        return await asyncio.to_thread(frontdoor.describe)

    @server.tool(
        name="start_session",
        description=(
            "Open a Sim Hours run (called once on Day 0). Same run_id returns "
            "the first answer and does nothing new."
        ),
        structured_output=True,
    )
    async def start_session(
        run_id: str,
        client_name: str,
        brief: str,
        goal: dict[str, Any],
        world: dict[str, Any],
        virtual_now: str,
        owner_brief_id: str | None = None,
        products: Any = None,
        deadline_at: str | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            frontdoor.start_session,
            run_id=run_id,
            client_name=client_name,
            brief=brief,
            goal=goal,
            world=world,
            virtual_now=virtual_now,
            owner_brief_id=owner_brief_id,
            products=products,
            deadline_at=deadline_at,
        )

    @server.tool(
        name="deliver",
        description=(
            "Deliver one event (tick, mail.received, approval.decided, "
            "owner.changed, call.updated, delivery.updated). Same event_id "
            "returns the first answer and never acts twice."
        ),
        structured_output=True,
    )
    async def deliver(
        event_id: str,
        kind: str,
        virtual_now: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            frontdoor.deliver,
            event_id=event_id,
            kind=kind,
            virtual_now=virtual_now,
            payload=payload if payload is not None else {},
        )

    @server.tool(
        name="status",
        description="Report current operator state without blocking on worker work.",
        structured_output=True,
    )
    async def status() -> dict[str, Any]:
        return await asyncio.to_thread(frontdoor.status)

    @server.tool(
        name="stop",
        description=(
            "Stop the operator: existing stop control plus a hard block on all "
            "world writes. Same stop_id returns the first answer."
        ),
        structured_output=True,
    )
    async def stop(
        stop_id: str,
        reason: str,
        virtual_now: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            frontdoor.stop,
            stop_id=stop_id,
            reason=reason,
            virtual_now=virtual_now,
        )

    # Reference DELIVERY_KINDS in description construction to keep the list
    # documented next to the tool surface.
    _ = DELIVERY_KINDS
    return server
