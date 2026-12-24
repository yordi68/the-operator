"""Model port wire contracts."""
from __future__ import annotations

from typing import Any

from pydantic import Field

from .common import ContractModel


class ModelTask(ContractModel):
    """One structured model invocation.

    ``sections`` is the rendered context that also appears in the context
    trace; ``context`` carries the same facts in structured form for the
    deterministic scripted model double.
    """

    kind: str
    agent_id: str
    model: str
    instructions: str
    tool_schemas: list[dict[str, Any]] = Field(default_factory=list)
    sections: list[dict[str, Any]] = Field(default_factory=list)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    context: dict[str, Any] = Field(default_factory=dict)
    task: dict[str, Any] = Field(default_factory=dict)
    max_output_tokens: int
    variant: str | None = None


class ModelUsage(ContractModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0


class ModelResponse(ContractModel):
    output: dict[str, Any]
    model: str
    usage: ModelUsage
    text: str = ""
    finish_reason: str = "stop"
    reasoning_content: str | None = None
