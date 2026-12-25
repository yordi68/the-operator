"""Deterministic offline LangChain chat model used by the Deep Agents runtime.

``ScriptedChatModel`` adapts the project's deterministic ``ScriptedModel``
(the same ``ModelTask`` -> ``ModelResponse`` seam used in Phase 1) to
LangChain's ``BaseChatModel`` interface so the real Deep Agents / LangGraph
execution path can run offline in tests and local simulations.
"""
from __future__ import annotations

import json
from typing import Any, Sequence

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from ..contracts.model import ModelResponse, ModelTask
from ..contracts.tool_args import compact_model_schema
from ..core.tokens import estimate_tokens


def _message_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n".join(parts)
    return str(content)


def _is_tool_call_payload(output: Any) -> list[dict[str, Any]] | None:
    if not isinstance(output, dict):
        return None
    raw = None
    if "__tool_calls__" in output and len(output) == 1:
        raw = output["__tool_calls__"]
    elif set(output.keys()) == {"tool_calls"}:
        raw = output["tool_calls"]
    if not isinstance(raw, list):
        return None
    calls: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        namespaced = {
            "name": str(item["name"]),
            "args": item.get("args") if isinstance(item.get("args"), dict) else {},
            "id": str(item.get("id") or f"call-{len(calls) + 1}"),
            "type": "tool_call",
        }
        calls.append(namespaced)
    return calls or None


# Provider-reported prompt tokens allowed for Claude, as a multiple of the role budget.
CLAUDE_PROVIDER_ALLOWANCE = 3


class PromptBudgetExceeded(RuntimeError):
    """Raised when the actual rendered model prompt exceeds the role budget."""


def _tool_schema_for(tool: Any) -> dict[str, Any]:
    name = getattr(tool, "name", None)
    description = getattr(tool, "description", "") or ""
    params: Any = {}
    schema = getattr(tool, "args_schema", None)
    if schema is not None:
        try:
            if isinstance(schema, dict):
                params = schema
            elif hasattr(schema, "model_json_schema"):
                params = compact_model_schema(schema)
            elif hasattr(schema, "schema"):
                params = schema.schema()
        except Exception:
            params = {}
    return {"name": str(name or ""), "description": str(description), "parameters": params}


def _openai_history(messages: list[BaseMessage], fallback_system: str) -> list[dict[str, Any]]:
    """Convert LangChain graph messages to OpenAI-compatible wire messages."""
    history: list[dict[str, Any]] = []
    has_system = False
    for message in messages:
        kind = getattr(message, "type", "")
        if kind == "system":
            has_system = True
            history.append({"role": "system", "content": _message_text(message)})
            continue
        if kind == "human":
            history.append({"role": "user", "content": _message_text(message)})
            continue
        if kind == "tool":
            tool_message: dict[str, Any] = {
                "role": "tool",
                "content": _message_text(message),
                "tool_call_id": str(getattr(message, "tool_call_id", "") or ""),
            }
            name = getattr(message, "name", None)
            if name:
                tool_message["name"] = str(name)
            history.append(tool_message)
            continue
        if kind == "ai":
            text = _message_text(message)
            raw_calls = getattr(message, "tool_calls", None) or []
            wire: dict[str, Any] = {"role": "assistant"}
            if raw_calls:
                wire["content"] = text or None
                calls: list[dict[str, Any]] = []
                for index, call in enumerate(raw_calls):
                    if not isinstance(call, dict):
                        continue
                    name = call.get("name") or ""
                    args = call.get("args") if isinstance(call.get("args"), dict) else {}
                    calls.append(
                        {
                            "id": str(call.get("id") or f"call-{index + 1}"),
                            "type": "function",
                            "function": {
                                "name": str(name),
                                "arguments": json.dumps(args, sort_keys=True, default=str),
                            },
                        }
                    )
                if calls:
                    wire["tool_calls"] = calls
                else:
                    wire["content"] = text
            else:
                wire["content"] = text
            additional = getattr(message, "additional_kwargs", None) or {}
            reasoning = additional.get("reasoning_content") if isinstance(additional, dict) else None
            if reasoning is not None:
                wire["reasoning_content"] = str(reasoning)
            history.append(wire)
            continue
        text = _message_text(message)
        if text:
            history.append({"role": "user", "content": text})
    if not has_system and fallback_system:
        history.insert(0, {"role": "system", "content": fallback_system})
    return history


class ScriptedChatModel(BaseChatModel):
    """LangChain chat model backed by the deterministic scripted model."""

    model_name: str = "scripted-operator-v1"
    scripted_model: Any = None
    base_task: Any = None
    data_sections: list[dict[str, Any]] = Field(default_factory=list)
    task_header: str = ""
    budget_tokens: int | None = None
    control_check: Any = None
    usage_records: list[dict[str, Any]] = Field(default_factory=list, exclude=True)
    observed_tools: list[list[str]] = Field(default_factory=list, exclude=True)
    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-operator"

    def _get_ls_params(self, stop: Sequence[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ls_provider": "scripted", "ls_model_name": self.model_name}

    def bind_tools(self, tools: Sequence[Any], *, tool_choice: Any = None, **kwargs: Any):
        return self.bind(tools=list(tools), **kwargs)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Sequence[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.control_check is not None:
            self.control_check()
        bound_tools = list(kwargs.get("tools") or [])
        tool_names = [getattr(tool, "name", str(tool)) for tool in bound_tools]
        self.observed_tools.append(tool_names)

        base_task: ModelTask = self.base_task or ModelTask(
            kind="unknown",
            agent_id="unknown",
            model=self.model_name,
            instructions="",
            max_output_tokens=512,
        )
        system_text = "\n".join(
            _message_text(m) for m in messages if getattr(m, "type", "") == "system"
        ).strip()
        actual_schemas = [_tool_schema_for(tool) for tool in bound_tools]
        if not actual_schemas:
            actual_schemas = list(base_task.tool_schemas or [])
        extra_sections: list[dict[str, Any]] = []
        if self.task_header:
            extra_sections.append({"name": "runtime_task_header", "text": self.task_header})
        history_parts: list[str] = []
        skipped_first_human = False
        for message in messages:
            message_type = getattr(message, "type", "")
            if message_type == "system":
                continue
            text = _message_text(message)
            if not text and getattr(message, "tool_calls", None):
                text = json.dumps(message.tool_calls, sort_keys=True, default=str)
            if not text:
                continue
            if message_type == "human" and not skipped_first_human:
                # The first human message is the scoped context, represented by
                # data_sections + the current task_header (even after resume).
                skipped_first_human = True
                continue
            history_parts.append(f"[{message_type}] {text}")
        if history_parts:
            extra_sections.append({"name": "runtime_graph_history", "text": "\n".join(history_parts)})
        task_payload = dict(base_task.task or {})
        task_payload["graph_message_count"] = len(messages)
        task_payload["bound_tool_names"] = tool_names
        fallback_system = system_text or base_task.instructions
        task = base_task.model_copy(
            update={
                "instructions": fallback_system,
                "tool_schemas": actual_schemas,
                "messages": _openai_history(messages, fallback_system),
                "sections": list(self.data_sections) + extra_sections,
                "task": task_payload,
            }
        )
        self.call_count += 1
        response: ModelResponse = self.scripted_model.invoke(task)
        self.usage_records.append(
            {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "cost_usd": response.usage.cost_usd,
                "latency_ms": response.usage.latency_ms,
                "model": response.model,
                "kind": base_task.kind,
                "agent_id": base_task.agent_id,
                "finish_reason": response.finish_reason,
            }
        )
        if self.budget_tokens is not None:
            scoped_text = (
                (base_task.instructions or "")
                + "\n"
                + json.dumps(actual_schemas, sort_keys=True, separators=(",", ":"), default=str)
                + "\n"
                + "\n".join(
                    str(section.get("text", ""))
                    for section in (base_task.sections or [])
                    if isinstance(section, dict)
                )
            )
            scoped_tokens = estimate_tokens(scoped_text)
            # Enforce the role budget on the assembled scoped prompt on every
            # turn. On the first turn also enforce the provider's reported
            # prompt size; later turns legitimately add the graph's tool-call
            # history, which is not part of the scoped context budget.
            first_turn_tokens = (
                response.usage.input_tokens if self.call_count == 1 else 0
            )
            # Claude's reported count includes tool-use scaffolding and counts
            # the same text higher than our estimate, so it only guards against
            # runaway prompts. The role budget itself still applies above.
            claude = str(response.model).lower().startswith("claude")
            provider_limit = self.budget_tokens * (CLAUDE_PROVIDER_ALLOWANCE if claude else 1)
            if scoped_tokens > self.budget_tokens or first_turn_tokens > provider_limit:
                exc = PromptBudgetExceeded(
                    f"prompt tokens {max(scoped_tokens, first_turn_tokens)} exceed role budget "
                    f"{self.budget_tokens} for {base_task.agent_id}/{base_task.kind}"
                )
                try:
                    exc.partial_usage = [dict(row) for row in self.usage_records]
                except Exception:
                    pass
                raise exc
        output = response.output
        reasoning_content = getattr(response, "reasoning_content", None)
        additional_kwargs = (
            {"reasoning_content": reasoning_content} if reasoning_content is not None else {}
        )
        tool_calls = _is_tool_call_payload(output)
        if tool_calls is not None:
            message = AIMessage(
                content="",
                tool_calls=tool_calls,
                additional_kwargs=additional_kwargs,
                usage_metadata={
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                    "total_tokens": response.usage.input_tokens + response.usage.output_tokens,
                },
                response_metadata={
                    "model_name": response.model,
                    "finish_reason": "tool_calls",
                    "cost_usd": response.usage.cost_usd,
                },
            )
        else:
            text = response.text or json.dumps(output, sort_keys=True, default=str)
            message = AIMessage(
                content=text,
                additional_kwargs=additional_kwargs,
                usage_metadata={
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                    "total_tokens": response.usage.input_tokens + response.usage.output_tokens,
                },
                response_metadata={
                    "model_name": response.model,
                    "finish_reason": response.finish_reason,
                    "cost_usd": response.usage.cost_usd,
                },
            )
        # Fence before returning the model result to the graph so a stop that
        # arrived while the model was running aborts before tool/checkpoint work.
        if self.control_check is not None:
            try:
                self.control_check()
            except Exception as exc:
                if hasattr(exc, "__dict__"):
                    try:
                        exc.partial_usage = [dict(row) for row in self.usage_records]
                    except Exception:
                        pass
                raise
        return ChatResult(generations=[ChatGeneration(message=message)])
