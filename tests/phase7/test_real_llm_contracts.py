"""Offline tests for the real-model adapter path, output contracts and typed tool args.

No network calls are made: the approved adapter is exercised with an in-process
``httpx.MockTransport`` and the scripted/runtime path is tested directly.
"""
from __future__ import annotations

import json

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic import ValidationError

from operator_agent.contracts.model import ModelResponse, ModelTask, ModelUsage
from operator_agent.contracts.output_contracts import output_contract
from operator_agent.contracts.tool_args import (
    TOOL_ARGS_MODELS,
    TOOL_DEFAULT_PROPOSAL_FIELDS,
    MessageArgs,
    PilotOrderArgs,
    QuoteArgs,
    args_model_for_tool,
    compact_model_schema,
    tool_parameters_schema,
)
from operator_agent.model.approved import ApprovedChatModel, ModelProviderError
from operator_agent.runtime.scripted_chat import (
    PromptBudgetExceeded,
    ScriptedChatModel,
    _openai_history,
)
from operator_agent.runtime.tools import SCRATCH_TOOL_NAMES, ToolScope


def _model_task(**overrides):
    payload = {
        "kind": "engagement.reply",
        "agent_id": "prospect_engagement",
        "model": "deepseek-v4.1-flash",
        "instructions": "system instructions",
        "max_output_tokens": 4096,
        "tool_schemas": [
            {
                "name": "read_prospect_thread",
                "description": "Read thread",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
        "task": {"work_item_id": "work-1", "prospect_id": "prospect-1"},
    }
    payload.update(overrides)
    return ModelTask(**payload)


def _completion(message: dict, **usage):
    return {
        "model": "deepseek-v4.1-flash",
        "choices": [{"message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": usage.get("prompt_tokens", 11), "completion_tokens": usage.get("completion_tokens", 7)},
    }


# --------------------------------------------------------------------------- adapter
def test_approved_model_sends_native_tools_and_maps_null_content_tool_calls():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "headers": dict(request.headers),
                "body": json.loads(request.content),
            }
        )
        return httpx.Response(
            200,
            json=_completion(
                {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "I should read the thread first.",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "read_prospect_thread",
                                "arguments": '{"prospect_id": "prospect-1"}',
                            },
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "propose_message",
                                "arguments": {"action_type": "reply"},
                            },
                        },
                    ],
                }
            ),
        )

    model = ApprovedChatModel(
        base_url="https://model.invalid/v1",
        api_key="test-key",
        model_name="deepseek-v4.1-flash",
        transport=httpx.MockTransport(handler),
    )
    response = model.invoke(_model_task())

    assert len(seen) == 1
    headers = {k.lower(): v for k, v in seen[0]["headers"].items()}
    assert headers["user-agent"] == "operator-agent/0.1"
    assert headers["x-opencode-session"]
    body = seen[0]["body"]
    assert body["model"] == "deepseek-v4.1-flash"
    assert body["max_tokens"] == 4096
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "read_prospect_thread",
                "description": "Read thread",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    assert "response_format" not in body

    assert response.output == {
        "tool_calls": [
            {"name": "read_prospect_thread", "args": {"prospect_id": "prospect-1"}, "id": "call_1"},
            {"name": "propose_message", "args": {"action_type": "reply"}, "id": "call_2"},
        ]
    }
    assert response.text == ""
    assert response.reasoning_content == "I should read the thread first."
    assert response.finish_reason == "tool_calls"
    assert response.usage.input_tokens == 11
    assert response.usage.output_tokens == 7
    assert model.calls[-1]["status"] == "ok"


def test_approved_model_without_tools_requests_json_object_and_parses_content():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_completion({"role": "assistant", "content": '{"proposal_kind":"message"}'}))

    model = ApprovedChatModel(
        base_url="https://model.invalid/v1",
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    response = model.invoke(_model_task(tool_schemas=[]))
    assert "tools" not in captured["body"]
    assert captured["body"]["response_format"] == {"type": "json_object"}
    assert response.output == {"proposal_kind": "message"}
    assert response.text == '{"proposal_kind":"message"}'


def test_approved_model_session_header_is_stable_per_work_item_and_agent():
    sessions: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sessions.append(request.headers["x-opencode-session"])
        return httpx.Response(200, json=_completion({"role": "assistant", "content": '{"ok": true}'}))

    model = ApprovedChatModel(
        base_url="https://model.invalid/v1",
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    model.invoke(_model_task())
    model.invoke(_model_task())
    model.invoke(_model_task(task={"work_item_id": "work-2", "prospect_id": "prospect-1"}))
    model.invoke(
        _model_task(
            agent_id="research",
            kind="research.assess",
            task={"work_item_id": "work-1", "prospect_id": "prospect-1"},
        )
    )
    assert sessions[0] == sessions[1]
    assert sessions[0] != sessions[2]
    assert sessions[0] != sessions[3]
    assert len(sessions[0]) <= 120


def test_approved_model_sends_supplied_history_and_raises_on_provider_errors():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(503, json={"error": "unavailable"})

    model = ApprovedChatModel(
        base_url="https://model.invalid/v1",
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep=lambda _seconds: None,
    )
    history = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_prospect_thread", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    ]
    with pytest.raises(ModelProviderError):
        model.invoke(_model_task(messages=history))
    assert captured["body"]["messages"] == history
    assert model.calls[-1]["status"] == "http_503"
    assert model._client.timeout.read == 45.0


# --------------------------------------------------------------------------- history / scripted chat
def test_openai_history_preserves_tool_call_ids_and_reasoning_content():
    messages = [
        SystemMessage(content="sys"),
        HumanMessage(content="check the thread"),
        AIMessage(
            content="",
            tool_calls=[{"name": "read_prospect_thread", "args": {"prospect_id": "p1"}, "id": "call_9"}],
            additional_kwargs={"reasoning_content": "need the thread"},
        ),
        ToolMessage(content='{"messages": []}', tool_call_id="call_9", name="read_prospect_thread"),
        AIMessage(content='{"proposal_kind": "message"}'),
    ]
    wire = _openai_history(messages, "fallback")
    assert wire[0] == {"role": "system", "content": "sys"}
    assert wire[1] == {"role": "user", "content": "check the thread"}
    assert wire[2] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_9",
                "type": "function",
                "function": {
                    "name": "read_prospect_thread",
                    "arguments": '{"prospect_id": "p1"}',
                },
            }
        ],
        "reasoning_content": "need the thread",
    }
    assert wire[3] == {
        "role": "tool",
        "content": '{"messages": []}',
        "tool_call_id": "call_9",
        "name": "read_prospect_thread",
    }
    assert wire[4] == {"role": "assistant", "content": '{"proposal_kind": "message"}'}


def test_scripted_chat_model_keeps_tool_call_turns_and_reasoning_in_history():
    captured: list[ModelTask] = []

    class StubModel:
        def __init__(self):
            self.responses = [
                ModelResponse(
                    output={"tool_calls": [{"name": "read_prospect_thread", "args": {}, "id": "call_1"}]},
                    model="stub",
                    usage=ModelUsage(input_tokens=5, output_tokens=2),
                    text="",
                    finish_reason="tool_calls",
                    reasoning_content="inspect first",
                ),
                ModelResponse(
                    output={"proposal_kind": "message"},
                    model="stub",
                    usage=ModelUsage(input_tokens=8, output_tokens=3),
                    text='{"proposal_kind": "message"}',
                ),
            ]

        def invoke(self, task: ModelTask) -> ModelResponse:
            captured.append(task)
            return self.responses.pop(0)

    base = _model_task(
        tool_schemas=[
            {
                "name": "propose_message",
                "description": "Propose message",
                "parameters": compact_model_schema(MessageArgs),
            }
        ]
    )
    chat = ScriptedChatModel(scripted_model=StubModel(), base_task=base)

    first = chat._generate([SystemMessage(content="sys"), HumanMessage(content="context")])
    ai = first.generations[0].message
    assert isinstance(ai, AIMessage)
    assert ai.tool_calls == [
        {"name": "read_prospect_thread", "args": {}, "id": "call_1", "type": "tool_call"}
    ]
    assert ai.additional_kwargs["reasoning_content"] == "inspect first"

    second = chat._generate(
        [
            SystemMessage(content="sys"),
            HumanMessage(content="context"),
            ai,
            ToolMessage(content="{}", tool_call_id="call_1", name="read_prospect_thread"),
        ]
    )
    assert second.generations[0].message.content == '{"proposal_kind": "message"}'
    history = captured[1].messages
    assert history[2]["role"] == "assistant"
    assert history[2]["content"] is None
    assert history[2]["tool_calls"][0]["id"] == "call_1"
    assert history[2]["reasoning_content"] == "inspect first"
    assert history[3]["role"] == "tool"
    assert history[3]["tool_call_id"] == "call_1"


# --------------------------------------------------------------------------- output contracts
def test_output_contracts_state_exact_parser_shapes_for_every_role_task():
    cases = {
        ("lead", "lead.plan"): ("delegations", "task_kind", "research.assess", "never delegate to lead"),
        ("lead", "lead.report"): ("owner_report", "payload", "report"),
        ("research", "research.assess"): ("research_finding", "fit", "sourced_facts", "owner_discovery_question"),
        ("research", "research.discover_rule"): ("owner_discovery_question", "stakeholder_id", "topic", "question"),
        ("prospect_engagement", "engagement.first_contact"): ("message action_type first_contact", "template_id", "recipient_id"),
        ("prospect_engagement", "engagement.follow_up"): ("message action_type follow_up", "template_id", "recipient_id"),
        ("prospect_engagement", "engagement.reply"): ("message", "quote", "booking", "pilot_terms", "handoff"),
        ("prospect_engagement", "engagement.requote"): ("quote", "quote_price_credits", "pricing_version"),
        ("pilot_delivery", "pilot.prepare_order"): ("pilot_order", "order_id", "price_credits", "fixture_ref"),
        ("pilot_delivery", "pilot.status_update"): ("status_update", "order_id", "status"),
    }
    for (agent_id, task_kind), needles in cases.items():
        text = output_contract(agent_id, task_kind)
        assert "JSON object" in text
        for needle in needles:
            assert needle in text, (agent_id, task_kind, needle)
        if task_kind != "lead.plan":
            assert "proposal_id" in text and "run_id" in text


def test_assembler_includes_role_output_contract_and_typed_tool_schemas(make_harness):
    harness = make_harness()
    try:
        service = harness.service
        cases = [
            ("lead", "lead.plan", "delegations"),
            ("lead", "lead.report", "owner_report"),
            ("research", "research.assess", "research_finding"),
            ("research", "research.discover_rule", "owner_discovery_question"),
            ("prospect_engagement", "engagement.first_contact", "message action_type first_contact"),
            ("prospect_engagement", "engagement.reply", "pilot_terms"),
            ("prospect_engagement", "engagement.requote", "quote_price_credits"),
            ("pilot_delivery", "pilot.prepare_order", "pilot_order"),
            ("pilot_delivery", "pilot.status_update", "status_update"),
        ]
        for agent_id, task_kind, needle in cases:
            agent = service.registry.agent(agent_id)
            ctx = service.assembler.assemble(
                agent=agent,
                task_kind=task_kind,
                variant=None,
                task={},
                raw={"business": {}, "work": {}},
            )
            assert needle in ctx.instructions
            for schema in ctx.tool_schemas:
                assert schema["parameters"]["type"] == "object"
                if schema["name"] in TOOL_ARGS_MODELS:
                    props = schema["parameters"].get("properties", {})
                    if schema["name"] != "propose_research_finding":
                        assert props, schema["name"]
            for tool_name in ("propose_message", "propose_quote", "propose_booking", "propose_handoff", "propose_order", "propose_status_update", "delegate_task"):
                if tool_name in {t["name"] for t in ctx.tool_schemas}:
                    params = next(t["parameters"] for t in ctx.tool_schemas if t["name"] == tool_name)
                    assert params.get("required"), tool_name
    finally:
        harness.service.close()


# --------------------------------------------------------------------------- typed tool args and scope
def test_typed_tool_schemas_require_essential_fields_and_strip_schema_noise():
    quote_schema = tool_parameters_schema("propose_quote")
    assert quote_schema is not None
    assert quote_schema["type"] == "object"
    assert set(quote_schema["properties"]) == {
        "template_id",
        "recipient_id",
        "product_id",
        "quote_price_credits",
        "pricing_version",
        "claim_refs",
        "free_text",
        "subject",
    }
    assert set(quote_schema["required"]) == {
        "template_id",
        "recipient_id",
        "product_id",
        "quote_price_credits",
        "pricing_version",
    }
    assert "title" not in quote_schema
    assert "$defs" not in quote_schema
    assert not {"title", "description", "default", "additionalProperties"} & set(quote_schema["properties"]["claim_refs"].get("items", {}))

    with pytest.raises(ValidationError):
        QuoteArgs(template_id="quote_v1", recipient_id="c1", product_id="forge")
    args = QuoteArgs(
        template_id="quote_v1",
        recipient_id="c1",
        product_id="forge",
        quote_price_credits=600,
        pricing_version="V1",
        unexpected_extra="kept",
    )
    assert args.unexpected_extra == "kept"

    order_schema = tool_parameters_schema("propose_order")
    assert order_schema is not None
    assert "order_id" in order_schema["properties"]["payload"]["properties"]["order"]["properties"]
    assert "order" in order_schema["properties"]["payload"]["required"]
    with pytest.raises(ValidationError):
        PilotOrderArgs(payload={"order": {"order_id": "o1"}})

    for name in TOOL_ARGS_MODELS:
        assert args_model_for_tool(name) is TOOL_ARGS_MODELS[name]
    assert tool_parameters_schema("read_prospect_profile") is None


def test_typed_tool_defaults_and_scope_checks_are_enforced_in_code(make_harness, seed_prospect):
    harness = make_harness()
    try:
        service = harness.service
        seed_prospect(service, prospect_id="scope-one", contact_id="contact-one")
        seed_prospect(service, prospect_id="scope-two", contact_id="contact-two", company="Other Team")
        agent = service.registry.agent("prospect_engagement")
        ctx = service.assembler.assemble(
            agent=agent,
            task_kind="engagement.reply",
            variant="reply",
            task={},
            raw={
                "business": {},
                "work": {
                    "prospect": {"prospect_id": "scope-one", "company": "Synthetic Team"},
                    "contact": {"contact_id": "contact-one", "prospect_id": "scope-one"},
                    "contacts": [{"contact_id": "contact-one", "prospect_id": "scope-one"}],
                },
            },
        )
        recorded: list[dict] = []
        scope = ToolScope(
            agent=agent,
            ctx=ctx,
            work_item_id="work-scope",
            run_id="run-scope",
            prospect_id="scope-one",
            contact_id="contact-one",
            flow_trace_id="flow-scope",
            clock_now="2026-12-23T12:00:00+00:00",
            record=recorded.append,
        )

        assert scope.execute_registry_tool("read_prospect_thread", {"prospect_id": "scope-two"}) == "Error: cross_prospect_scope"
        assert scope.execute_registry_tool("read_prospect_thread", {"contact_id": "contact-two"}) == "Error: cross_contact_scope"
        assert scope.validate_scratch("read_file", {"file_path": "/work/../../etc/passwd"}) == (False, "path_out_of_scope")
        assert scope.validate_scratch("read_file", {"file_path": "/work/item/file.txt"}) == (True, None)
        assert set(SCRATCH_TOOL_NAMES) == {"ls", "read_file", "write_file", "edit_file"}
        assert recorded[0]["allowed"] is False and recorded[1]["allowed"] is False

        # Read tools do not take scope args; scope args, if supplied, can only
        # narrow to the current scope and never widen it.
        allowed = scope.execute_registry_tool("read_prospect_thread", {"prospect_id": "scope-one"})
        assert not allowed.startswith("Error:")
        assert "scope-two" not in allowed
        assert "contact-one" in allowed

        scope.execute_registry_tool(
            "propose_message",
            {
                "action_type": "reply",
                "template_id": "reply_v1",
                "recipient_id": "contact-one",
                "claim_refs": ["forge-c1"],
                "free_text": "Grounded reply.",
            },
        )
        candidate = scope.candidates[-1]
        assert candidate["type"] == "propose_message"
        assert candidate["args"]["proposal_kind"] == "message"

        scope.execute_registry_tool(
            "propose_quote",
            {
                "template_id": "quote_v1",
                "recipient_id": "contact-one",
                "product_id": "forge",
                "quote_price_credits": 600,
                "pricing_version": "V1",
            },
        )
        quote_candidate = scope.candidates[-1]
        assert quote_candidate["type"] == "propose_quote"
        assert quote_candidate["args"]["proposal_kind"] == "quote"
        assert quote_candidate["args"]["action_type"] == "quote"
    finally:
        harness.service.close()


def test_prompt_budget_enforces_scoped_prompt_and_allows_tool_history_growth():
    class UsageModel:
        def __init__(self, usages):
            self.usages = list(usages)

        def invoke(self, task):
            tokens = self.usages.pop(0)
            return ModelResponse(
                output={"proposal_kind": "message"},
                model="stub",
                usage=ModelUsage(input_tokens=tokens, output_tokens=1),
                text='{"proposal_kind": "message"}',
            )

    base = ModelTask(
        kind="engagement.reply",
        agent_id="prospect_engagement",
        model="stub",
        instructions="",
        max_output_tokens=16,
        sections=[],
        tool_schemas=[],
    )
    multi_turn = ScriptedChatModel(
        scripted_model=UsageModel([5, 5000]),
        base_task=base,
        budget_tokens=10,
    )
    assert multi_turn._generate([SystemMessage(content="sys"), HumanMessage(content="ctx")])
    assert multi_turn._generate([SystemMessage(content="sys"), HumanMessage(content="ctx")])

    first_turn_over = ScriptedChatModel(
        scripted_model=UsageModel([11]),
        base_task=base,
        budget_tokens=10,
    )
    with pytest.raises(PromptBudgetExceeded):
        first_turn_over._generate([SystemMessage(content="sys"), HumanMessage(content="ctx")])

    over_scoped = ScriptedChatModel(
        scripted_model=UsageModel([5]),
        base_task=ModelTask(
            kind="engagement.reply",
            agent_id="prospect_engagement",
            model="stub",
            instructions="x" * 400,
            max_output_tokens=16,
            sections=[],
            tool_schemas=[],
        ),
        budget_tokens=10,
    )
    with pytest.raises(PromptBudgetExceeded):
        over_scoped._generate([SystemMessage(content="sys"), HumanMessage(content="ctx")])


def test_approved_model_reasoning_headroom_is_reserved_not_reduced():
    from types import SimpleNamespace

    from operator_agent.worker.service import OperatorService

    captured: dict = {}

    class FakeSpend:
        def reserve(self, **kwargs):
            captured.update(kwargs)
            return "res-1"

    service = object.__new__(OperatorService)
    service.model = SimpleNamespace(min_output_tokens=ApprovedChatModel.min_output_tokens)
    service.registry = SimpleNamespace(owner=lambda: SimpleNamespace(spend_limits=None))
    service.spend = FakeSpend()
    agent = SimpleNamespace(
        agent_id="lead",
        model=SimpleNamespace(
            max_output_tokens=4096,
            max_turns=2,
            model="deepseek-v4.1-flash",
            daily_cost_limit_usd=0.25,
        ),
    )
    ctx = SimpleNamespace(measured_tokens=100, tool_schemas=[])
    service._reserve_spend(agent, ctx, {"work_item_id": "w", "prospect_id": "p"}, {"run_id": "r"})
    assert captured["max_output_tokens"] == 8192 * 2

    service.model = SimpleNamespace()
    service._reserve_spend(agent, ctx, {"work_item_id": "w", "prospect_id": "p"}, {"run_id": "r"})
    assert captured["max_output_tokens"] == 4096 * 2
