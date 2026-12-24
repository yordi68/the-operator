"""Scoped read tools and virtual scratch enforcement for Deep Agents roles.

Registry entries declare each role's tools. Runtime code binds those names to
real LangChain tools whose implementations only read the already-assembled,
scope-filtered context for the current work item. Deep Agents' virtual
``StateBackend`` supplies a work-item scratch area; host filesystem, shell and
unrestricted subagent tools are excluded.
"""
from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass, field
from typing import Any, Callable

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict

from ..context.assembler import AssembledContext
from ..contracts.registry import AgentEntry
from ..contracts.tool_args import TOOL_DEFAULT_PROPOSAL_FIELDS, args_model_for_tool

SCRATCH_TOOL_NAMES = ("ls", "read_file", "write_file", "edit_file")
SCRATCH_TOOL_DESCRIPTIONS = {
    "ls": "List files in the virtual scratch workspace under /work/.",
    "read_file": "Read a file from the virtual scratch workspace under /work/.",
    "write_file": "Write a file in the virtual scratch workspace under /work/.",
    "edit_file": "Edit a file in the virtual scratch workspace under /work/.",
}
SCRATCH_WORK_ROOT = "/work"


def scratch_tool_schemas() -> list[dict[str, Any]]:
    """Scratch tool schemas included in role token budgets.

    The shapes mirror the bound Deep Agents virtual-filesystem tools so budget
    accounting covers the real prompt tool schemas, not only tool names.
    """
    return [
        {
            "name": "ls",
            "description": SCRATCH_TOOL_DESCRIPTIONS["ls"],
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path to the virtual directory to list under /work/.",
                    }
                },
                "required": ["path"],
            },
            "virtual_scratch": True,
        },
        {
            "name": "read_file",
            "description": SCRATCH_TOOL_DESCRIPTIONS["read_file"],
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Absolute path of the virtual scratch file under /work/.",
                    },
                    "offset": {"type": "integer", "description": "Zero-based line offset.", "default": 0},
                    "limit": {"type": "integer", "description": "Maximum lines to read.", "default": 2000},
                },
                "required": ["file_path"],
            },
            "virtual_scratch": True,
        },
        {
            "name": "write_file",
            "description": SCRATCH_TOOL_DESCRIPTIONS["write_file"],
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Absolute path of the virtual scratch file under /work/.",
                    },
                    "content": {"type": "string", "description": "Full text content to write."},
                },
                "required": ["file_path", "content"],
            },
            "virtual_scratch": True,
        },
        {
            "name": "edit_file",
            "description": SCRATCH_TOOL_DESCRIPTIONS["edit_file"],
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Absolute path of the virtual scratch file under /work/.",
                    },
                    "old_string": {
                        "type": "string",
                        "description": "Exact text to replace in the virtual scratch file.",
                    },
                    "new_string": {
                        "type": "string",
                        "description": "Replacement text for the matched span.",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace every occurrence instead of one.",
                        "default": False,
                    },
                },
                "required": ["file_path", "old_string", "new_string"],
            },
            "virtual_scratch": True,
        },
    ]


class ScopedToolArgs(BaseModel):
    """Minimal permissive tool argument schema (scope filters are validated in code)."""

    model_config = ConfigDict(extra="allow")


@dataclass
class ToolScope:
    """Per-invocation scope and audit sink for one agent run."""

    agent: AgentEntry
    ctx: AssembledContext
    work_item_id: str
    run_id: str
    prospect_id: str | None
    contact_id: str | None
    flow_trace_id: str
    clock_now: str
    record: Callable[[dict[str, Any]], None]
    candidates: list[dict[str, Any]] = field(default_factory=list)

    @property
    def registry_tool_names(self) -> set[str]:
        return {t.name for t in self.agent.tools}

    @property
    def allowed_tool_names(self) -> set[str]:
        return self.registry_tool_names | set(SCRATCH_TOOL_NAMES)

    @property
    def scope_label(self) -> str:
        return self.prospect_id or self.work_item_id

    def _scope_contact_ids(self) -> set[str]:
        data = self.ctx.data.get("work") or {}
        ids: set[str] = set()
        if isinstance(data.get("contact"), dict) and data["contact"].get("contact_id"):
            ids.add(str(data["contact"]["contact_id"]))
        for contact in data.get("contacts") or []:
            if isinstance(contact, dict) and contact.get("contact_id"):
                ids.add(str(contact["contact_id"]))
        if self.contact_id:
            ids.add(self.contact_id)
        return ids

    def validate_registry_args(self, name: str, args: dict[str, Any]) -> tuple[bool, str | None]:
        if name not in self.registry_tool_names:
            # Scratch tools are checked separately; other names are not declared for this role.
            if name not in SCRATCH_TOOL_NAMES:
                return False, "out_of_scope_tool"
            return True, None
        provided_prospect = args.get("prospect_id")
        if provided_prospect not in (None, ""):
            if self.prospect_id is None or str(provided_prospect) != str(self.prospect_id):
                return False, "cross_prospect_scope"
        provided_contact = args.get("contact_id")
        if provided_contact not in (None, ""):
            allowed_contacts = self._scope_contact_ids()
            if str(provided_contact) not in allowed_contacts:
                return False, "cross_contact_scope"
        path = args.get("path") or args.get("file_path")
        if path not in (None, "") and not self._is_scratch_path(str(path)):
            return False, "path_out_of_scope"
        return True, None

    @staticmethod
    def _normalize_scratch_path(path: str) -> str | None:
        if not path or "\x00" in path:
            return None
        if ".." in path.split("/"):
            return None
        if not path.startswith("/"):
            return None
        normalized = posixpath.normpath(path)
        return normalized

    def _is_scratch_path(self, path: str, *, allow_root: bool = False) -> bool:
        normalized = self._normalize_scratch_path(path)
        if normalized is None:
            return False
        if allow_root and normalized == SCRATCH_WORK_ROOT:
            return True
        return normalized.startswith(SCRATCH_WORK_ROOT + "/")

    def validate_scratch(self, name: str, args: dict[str, Any]) -> tuple[bool, str | None]:
        path = args.get("path") or args.get("file_path")
        if name == "ls":
            if path in (None, ""):
                path = SCRATCH_WORK_ROOT
            if not self._is_scratch_path(str(path), allow_root=True):
                return False, "path_out_of_scope"
            return True, None
        if not isinstance(path, str) or not path:
            return False, "missing_scratch_path"
        if not self._is_scratch_path(path):
            return False, "path_out_of_scope"
        return True, None

    # ------------------------------------------------------------------ reads
    @staticmethod
    def _compact(value: Any) -> str:
        text = json.dumps(value, sort_keys=True, default=str)
        if len(text) > 2000:
            return text[:1985] + "...(truncated)"
        return text

    def _read_payload(self, name: str) -> Any:
        work = self.ctx.data.get("work") or {}
        business = self.ctx.data.get("business") or {}
        lowered = name.lower()
        if lowered == "read_pipeline_metrics":
            return {
                "pipeline_aggregates": work.get("pipeline_aggregates"),
                "exceptions": work.get("exceptions"),
                "report_data": work.get("report_data"),
            }
        if lowered == "read_work_brief":
            return {
                key: work.get(key)
                for key in ("work_item", "work_brief", "owner_discovery", "requote")
                if work.get(key) is not None
            }
        if lowered == "read_prospect_profile":
            return {
                key: work.get(key)
                for key in ("prospect", "contacts", "contact", "memory_facts")
                if work.get(key) is not None
            }
        if lowered == "read_product_evidence":
            return {
                "products": [
                    {
                        key: product.get(key)
                        for key in (
                            "product_id",
                            "name",
                            "delivers",
                            "limits",
                            "claims",
                            "price_revision_id",
                            "list_price_credits",
                        )
                    }
                    for product in (business.get("products") or [])
                ],
                "owner_rules": [
                    {"rule_id": r.get("rule_id"), "scope": r.get("scope"), "text": r.get("text")}
                    for r in ((business.get("owner") or {}).get("rules") or [])
                ],
            }
        if lowered == "read_offer_claims":
            return {
                "products": [
                    {
                        key: product.get(key)
                        for key in (
                            "product_id",
                            "name",
                            "claims",
                            "limits",
                            "price_revision_id",
                            "list_price_credits",
                            "discount_policy",
                        )
                    }
                    for product in (business.get("products") or [])
                ],
                "templates": {
                    tid: {
                        "version": tpl.get("version"),
                        "status": tpl.get("status"),
                        "kind": tpl.get("kind"),
                    }
                    for tid, tpl in (business.get("templates") or {}).items()
                    if isinstance(tpl, dict)
                },
                "owner": {
                    "owner_id": (business.get("owner") or {}).get("owner_id"),
                    "version": (business.get("owner") or {}).get("version"),
                    "rules": (business.get("owner") or {}).get("rules"),
                    "discount_policy": (business.get("owner") or {}).get("discount_policy"),
                },
            }
        if lowered == "read_prospect_thread":
            return {
                key: work.get(key)
                for key in (
                    "contact",
                    "messages",
                    "latest_event",
                    "commitments",
                    "thread_summary",
                    "latest_quote",
                )
                if work.get(key) is not None
            }
        if lowered == "read_calendar_slots":
            return {"calendar_slots": work.get("calendar_slots") or []}
        if lowered == "read_signed_terms":
            return {
                key: work.get(key)
                for key in ("pilot", "prospect", "contact", "opportunity")
                if work.get(key) is not None
            }
        if lowered == "read_order_status":
            return {
                key: work.get(key)
                for key in ("order", "delivery_orders", "pilot", "opportunity")
                if work.get(key) is not None
            }
        # Generic registry read tools only receive this item's scoped context.
        return {"scoped_context": self.ctx.data}

    # ------------------------------------------------------------------ execution
    def execute_registry_tool(self, name: str, args: dict[str, Any]) -> str:
        allowed, reason = self.validate_registry_args(name, args)
        if not allowed:
            self.record(
                {
                    "tool_name": name,
                    "allowed": False,
                    "reason": reason,
                    "args": args,
                    "scope": self.scope_label,
                }
            )
            return f"Error: {reason}"
        lowered = name.lower()
        if lowered == "delegate_task":
            candidate = {
                "type": "delegation",
                "to_agent_id": args.get("to_agent_id"),
                "task_kind": args.get("task_kind"),
                "objective": args.get("objective", ""),
                "input_refs": args.get("input_refs") or [],
            }
            self.candidates.append(candidate)
            result: Any = {"status": "delegation_recorded", "to_agent_id": candidate["to_agent_id"]}
        elif lowered.startswith("propose_") or lowered.startswith("emit_") or lowered in {
            "ask_stakeholder_question",
            "record_finding",
        }:
            candidate_args = dict(args)
            candidate_args.update(TOOL_DEFAULT_PROPOSAL_FIELDS.get(lowered, {}))
            candidate = {"type": lowered, "args": candidate_args}
            self.candidates.append(candidate)
            result = {"status": "candidate_recorded", "tool": name}
        else:
            result = self._read_payload(name)
        summary = self._compact(result)
        self.record(
            {
                "tool_name": name,
                "allowed": True,
                "reason": "allowed",
                "args": args,
                "scope": self.scope_label,
                "result_preview": summary[:400],
            }
        )
        return summary

    def build_tools(self) -> list[StructuredTool]:
        tools: list[StructuredTool] = []
        for tool_entry in self.agent.tools:
            name = tool_entry.name
            description = tool_entry.description or f"Scoped operator tool {name}"

            def _make(tool_name: str, tool_description: str):
                def _runner(**kwargs: Any) -> str:
                    return self.execute_registry_tool(tool_name, kwargs)

                return StructuredTool.from_function(
                    func=_runner,
                    name=tool_name,
                    description=tool_description,
                    args_schema=args_model_for_tool(tool_name) or ScopedToolArgs,
                )

            tools.append(_make(name, description))
        return tools


class ToolAuditMiddleware(AgentMiddleware):
    """Enforce scope and record scratch/undeclared tool attempts."""

    def __init__(self, scope: ToolScope, control_check: Callable[[], None] | None = None) -> None:
        super().__init__()
        self.scope = scope
        self.control_check = control_check

    def _check_control(self) -> None:
        if self.control_check is not None:
            self.control_check()

    # ------------------------------------------------------------------ helpers
    def _deny(self, name: str, tool_call_id: str, reason: str) -> ToolMessage:
        return ToolMessage(
            content=f"Error: {reason}",
            tool_call_id=tool_call_id,
            name=name,
            status="error",
        )

    def _handle(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        self._check_control()
        tool_call = getattr(request, "tool_call", None) or {}
        name = str(tool_call.get("name") or "")
        args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
        tool_call_id = str(tool_call.get("id") or f"call-{name}")
        if name in self.scope.registry_tool_names:
            allowed, reason = self.scope.validate_registry_args(name, args)
            if not allowed:
                self.scope.record(
                    {
                        "tool_name": name,
                        "allowed": False,
                        "reason": reason,
                        "args": args,
                        "scope": self.scope.scope_label,
                    }
                )
                return self._deny(name, tool_call_id, reason or "out_of_scope_tool")
            try:
                result = handler(request)
            except Exception as exc:  # noqa: BLE001 - record failed tool and return error
                self._check_control()
                self.scope.record(
                    {
                        "tool_name": name,
                        "allowed": False,
                        "reason": f"tool_error:{type(exc).__name__}",
                        "args": args,
                        "scope": self.scope.scope_label,
                    }
                )
                return self._deny(name, tool_call_id, f"tool_error:{type(exc).__name__}")
            self._check_control()
            return result
        if name not in SCRATCH_TOOL_NAMES:
            reason = "out_of_scope_tool"
            self.scope.record(
                {
                    "tool_name": name,
                    "allowed": False,
                    "reason": reason,
                    "args": args,
                    "scope": self.scope.scope_label,
                }
            )
            return self._deny(name, tool_call_id, reason)
        allowed, reason = self.scope.validate_scratch(name, args)
        if not allowed:
            self.scope.record(
                {
                    "tool_name": name,
                    "allowed": False,
                    "reason": reason,
                    "args": args,
                    "scope": self.scope.scope_label,
                }
            )
            return self._deny(name, tool_call_id, reason or "path_out_of_scope")
        try:
            result = handler(request)
        except Exception as exc:  # noqa: BLE001
            self._check_control()
            self.scope.record(
                {
                    "tool_name": name,
                    "allowed": False,
                    "reason": f"tool_error:{type(exc).__name__}",
                    "args": args,
                    "scope": self.scope.scope_label,
                }
            )
            return self._deny(name, tool_call_id, f"tool_error:{type(exc).__name__}")
        self._check_control()
        content = ""
        status = "success"
        if isinstance(result, ToolMessage):
            content = str(result.content)
            status = result.status
        elif isinstance(result, str):
            content = result
        if status == "error" or content.startswith("Error:"):
            reason = content[:120] or "tool_error"
            self.scope.record(
                {
                    "tool_name": name,
                    "allowed": False,
                    "reason": reason,
                    "args": args,
                    "scope": self.scope.scope_label,
                }
            )
        else:
            self.scope.record(
                {
                    "tool_name": name,
                    "allowed": True,
                    "reason": "allowed",
                    "args": args,
                    "scope": self.scope.scope_label,
                    "result_preview": content[:400],
                }
            )
        return result

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        return self._handle(request, handler)

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        return self._handle(request, handler)

    # ------------------------------------------------------------------ model visibility
    @staticmethod
    def _name_of(tool: Any) -> str | None:
        if isinstance(tool, dict):
            name = tool.get("name")
            return str(name) if name else None
        name = getattr(tool, "name", None)
        return str(name) if name else None

    def _filter_request(self, request: Any) -> Any:
        allowed = self.scope.allowed_tool_names
        tools = [tool for tool in (getattr(request, "tools", None) or []) if self._name_of(tool) in allowed]
        override = getattr(request, "override", None)
        if override is not None:
            return override(tools=tools)
        return request

    def wrap_model_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        self._check_control()
        result = handler(self._filter_request(request))
        self._check_control()
        return result

    async def awrap_model_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        self._check_control()
        result = await handler(self._filter_request(request))
        self._check_control()
        return result
