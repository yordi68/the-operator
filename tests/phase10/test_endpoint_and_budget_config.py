"""Anthropic-compatible request shape, JSON extraction and configurable spend settings.

All model calls use in-memory fake transports; no network or real provider is touched.
"""
from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest

from operator_agent.adapters.fakes import FakeServices
from operator_agent.api import create_app
from operator_agent.config import ConfigError, Settings
from operator_agent.contracts.model import ModelResponse, ModelTask, ModelUsage
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.approved import ApprovedChatModel, FallbackChatModel
from operator_agent.model.scripted import INPUT_USD_PER_1K, OUTPUT_USD_PER_1K
from operator_agent.runtime.scripted_chat import PromptBudgetExceeded, ScriptedChatModel

BASE_ENV = {
    "SIMHOURS_BASE_URL": "https://simhours.invalid",
    "SIMHOURS_API_KEY": "simhours-key",
    "OPERATOR_MODEL_API_KEY": "model-key",
    "OPERATOR_SOURCE_TOKEN": "config-source-token",
    "OPERATOR_OWNER_TOKEN": "config-owner-token",
    "OPERATOR_STAKEHOLDER_TOKEN": "config-stakeholder-token",
}

PRICE_AND_LIMIT_ENV = {
    **BASE_ENV,
    "OPERATOR_MODEL_INPUT_USD_PER_1K": "0.002",
    "OPERATOR_MODEL_OUTPUT_USD_PER_1K": "0.010",
    "OPERATOR_SPEND_TOTAL_USD": "20",
    "OPERATOR_SPEND_DAILY_USD": "10",
    "OPERATOR_SPEND_AGENT_DAILY_USD": "5",
}


def _reply_proposal(contact_id: str = "synthetic-contact") -> dict:
    return {
        "proposal_kind": "message",
        "action_type": "reply",
        "template_id": "reply_v1",
        "recipient_id": contact_id,
        "claim_refs": ["forge-c1"],
        "free_text": "Thanks for the question. This reply is grounded in the registered evidence.",
        "reason": "fixture reply",
    }


def _completion(
    content: str, *, model: str = "claude-sonnet-5-6", prompt: int = 120, completion: int = 40
) -> dict:
    return {
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }


def _task(*, tool_schemas=None) -> ModelTask:
    return ModelTask(
        kind="engagement.reply",
        agent_id="prospect_engagement",
        model="claude-sonnet-5-6",
        instructions="system",
        tool_schemas=tool_schemas or [],
        max_output_tokens=128,
        task={"work_item_id": "work-1"},
    )


def _model(handler, *, model_name: str, **kwargs) -> ApprovedChatModel:
    return ApprovedChatModel(
        base_url="https://model.invalid/v1",
        api_key="test-key",
        model_name=model_name,
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def test_claude_requests_omit_unsupported_fields_and_parse_single_prose_object():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            content = 'Here is the JSON object you asked for:\n{"proposal_kind": "message"}\nThanks.'
        else:
            content = '{"proposal_kind": "message"}'
        return httpx.Response(200, json=_completion(content))

    model = _model(handler, model_name="claude-sonnet-5-6")
    try:
        prose = model.invoke(_task())
        plain = model.invoke(
            _task(
                tool_schemas=[
                    {
                        "name": "read_prospect_thread",
                        "description": "Read thread",
                        "parameters": {"type": "object", "properties": {}},
                    }
                ]
            )
        )
    finally:
        model.close()
    assert prose.output == {"proposal_kind": "message"}
    assert plain.output == {"proposal_kind": "message"}
    for body in requests:
        assert "temperature" not in body
        assert "top_p" not in body
        assert "response_format" not in body
    assert "tools" in requests[1]


def test_non_claude_requests_keep_temperature_response_format_and_prose_is_rejected():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json=_completion('Sure, here is the object: {"proposal_kind": "message"} done.'),
        )

    model = _model(handler, model_name="approved-test")
    try:
        response = model.invoke(_task())
    finally:
        model.close()
    assert requests[0]["temperature"] == 0
    assert requests[0]["response_format"] == {"type": "json_object"}
    assert "top_p" not in requests[0]
    assert "__non_object__" in response.output


def test_claude_refuses_to_guess_between_several_json_objects():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_completion('First {"a": 1} then {"b": 2} are both candidates.'),
        )

    model = _model(handler, model_name="claude-sonnet-5-6")
    try:
        response = model.invoke(_task())
    finally:
        model.close()
    assert "__non_object__" in response.output
    assert "choices" not in response.output


def test_fenced_json_still_parses_for_claude_and_other_models():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=_completion('```json\n{"proposal_kind": "message"}\n```')
        )

    for name in ("claude-sonnet-5-6", "approved-test"):
        model = _model(handler, model_name=name)
        try:
            assert model.invoke(_task()).output == {"proposal_kind": "message"}
        finally:
            model.close()


def test_fallback_applies_claude_request_shape_by_each_models_own_name():
    primary_requests: list[dict] = []
    backup_requests: list[dict] = []

    def primary_handler(request: httpx.Request) -> httpx.Response:
        primary_requests.append(json.loads(request.content))
        return httpx.Response(402, json={"error": "no credit"})

    def backup_handler(request: httpx.Request) -> httpx.Response:
        backup_requests.append(json.loads(request.content))
        return httpx.Response(200, json=_completion(json.dumps(_reply_proposal()), model="other"))

    primary = _model(primary_handler, model_name="claude-sonnet-5-6")
    backup = _model(backup_handler, model_name="gpt-4.1")
    model = FallbackChatModel(primary=primary, backup=backup)
    try:
        response = model.invoke(_task())
    finally:
        model.close()
    assert response.model == "other"
    assert "temperature" not in primary_requests[0]
    assert "response_format" not in primary_requests[0]
    assert backup_requests[0]["temperature"] == 0
    assert backup_requests[0]["response_format"] == {"type": "json_object"}

    primary_requests.clear()
    backup_requests.clear()

    def non_claude_primary(request: httpx.Request) -> httpx.Response:
        primary_requests.append(json.loads(request.content))
        return httpx.Response(402, json={"error": "no credit"})

    def claude_backup(request: httpx.Request) -> httpx.Response:
        backup_requests.append(json.loads(request.content))
        return httpx.Response(
            200, json=_completion(json.dumps(_reply_proposal()), model="claude-sonnet-5-6")
        )

    primary = _model(non_claude_primary, model_name="gpt-4.1")
    backup = _model(claude_backup, model_name="claude-haiku-4-5")
    model = FallbackChatModel(primary=primary, backup=backup)
    try:
        response = model.invoke(_task())
    finally:
        model.close()
    assert response.model == "claude-sonnet-5-6"
    assert "temperature" in primary_requests[0]
    assert "response_format" in primary_requests[0]
    assert "temperature" not in backup_requests[0]
    assert "response_format" not in backup_requests[0]


def test_settings_parse_overrides_and_reject_non_positive_or_non_numeric_values():
    configured = Settings.from_profile("simhours-sandbox", PRICE_AND_LIMIT_ENV)
    assert configured.model_input_usd_per_1k == 0.002
    assert configured.model_output_usd_per_1k == 0.010
    assert configured.spend_total_usd == 20.0
    assert configured.spend_daily_usd == 10.0
    assert configured.spend_agent_daily_usd == 5.0

    empty_env = {
        **BASE_ENV,
        "OPERATOR_MODEL_INPUT_USD_PER_1K": "",
        "OPERATOR_MODEL_OUTPUT_USD_PER_1K": "   ",
        "OPERATOR_SPEND_TOTAL_USD": "",
        "OPERATOR_SPEND_DAILY_USD": "",
        "OPERATOR_SPEND_AGENT_DAILY_USD": "",
    }
    defaults = Settings.from_profile("simhours-sandbox", empty_env)
    assert defaults.model_input_usd_per_1k == INPUT_USD_PER_1K
    assert defaults.model_output_usd_per_1k == OUTPUT_USD_PER_1K
    assert defaults.spend_total_usd is None
    assert defaults.spend_daily_usd is None
    assert defaults.spend_agent_daily_usd is None

    for env_name in (
        "OPERATOR_MODEL_INPUT_USD_PER_1K",
        "OPERATOR_MODEL_OUTPUT_USD_PER_1K",
        "OPERATOR_SPEND_TOTAL_USD",
        "OPERATOR_SPEND_DAILY_USD",
        "OPERATOR_SPEND_AGENT_DAILY_USD",
    ):
        for bad_value in ("0", "-1", "abc", "nan", "inf"):
            with pytest.raises(ConfigError, match=env_name):
                Settings.from_profile(
                    "simhours-sandbox", {**BASE_ENV, env_name: bad_value}
                )


def test_configured_prices_apply_to_model_cost_ledger_estimate_and_api_wiring(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_completion('{"ok": true}'))

    model = _model(
        handler,
        model_name="claude-sonnet-5-6",
        input_usd_per_1k=0.002,
        output_usd_per_1k=0.010,
    )
    try:
        response = model.invoke(_task())
    finally:
        model.close()
    expected_cost = round(120 / 1000.0 * 0.002 + 40 / 1000.0 * 0.010, 6)
    assert response.usage.cost_usd == expected_cost

    settings = replace(
        Settings.from_profile("simhours-sandbox", PRICE_AND_LIMIT_ENV),
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        model_base_url="https://model.invalid/v1",
        model_name="claude-sonnet-5-6",
        model_fallback_name="claude-haiku-4-5",
        offline=False,
        auto_process=False,
        allow_unsigned=True,
    )
    clock = DeterministicClock()
    app = create_app(settings, clock=clock, services=FakeServices(clock))
    try:
        app_model = app.state.model
        assert isinstance(app_model, FallbackChatModel)
        for approved in (app_model.primary, app_model.backup):
            assert approved.input_usd_per_1k == 0.002
            assert approved.output_usd_per_1k == 0.010
        service = app.state.service
        assert service.spend.input_usd_per_1k == 0.002
        assert service.spend.output_usd_per_1k == 0.010
        assert service.spend.limits.total_usd == 20.0
        assert service.spend.limits.daily_usd == 10.0
        assert service.spend.limits.per_agent_daily_usd == 5.0
        assert service.spend.estimate_cost_usd(1000, 1000) == round(0.002 + 0.010, 6)
    finally:
        app.state.model.close()
        app.state.db.close()


def test_three_turn_engagement_reserves_with_configured_prices_and_limits_without_deferral(
    tmp_path, make_harness, make_event, seed_prospect
):
    settings = replace(
        Settings.from_profile("simhours-sandbox", PRICE_AND_LIMIT_ENV),
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        auto_process=False,
    )
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=_completion(json.dumps(_reply_proposal())))

    model = _model(
        handler,
        model_name="claude-sonnet-5-6",
        input_usd_per_1k=settings.model_input_usd_per_1k,
        output_usd_per_1k=settings.model_output_usd_per_1k,
    )
    harness = make_harness(settings=settings, model=model)
    try:
        seed_prospect(harness.service)
        queued = harness.service.ingest_event(
            make_event(
                "configured-spend-run",
                "reply",
                event_id="evt-configured-spend-run",
                text="Can you tell me more about the scope?",
            ),
            harness.settings.source_token,
        )
        result = harness.service.run_until_idle()
        assert result["statuses"] == ["done"]
        work = harness.db.fetch_one(
            "SELECT * FROM work_items WHERE work_item_id=?", (queued["work_item_id"],)
        )
        assert work["status"] == "done"
        assert work["failure_cause"] is None

        reservations = harness.db.fetch_all("SELECT * FROM spend_reservations")
        assert len(reservations) == 1
        reservation = reservations[0]
        assert reservation["agent_id"] == "prospect_engagement"
        # Three turns at the 8192-token approved-model output floor cost more
        # than the registry's default 0.25 per-agent/day limit.
        assert reservation["amount_usd"] > 0.25
        assert reservation["amount_usd"] <= 5.0
        assert reservation["status"] == "settled"
        expected_cost = round(
            120 / 1000.0 * 0.002 + 40 / 1000.0 * 0.010, 6
        )
        assert reservation["actual_usd"] == expected_cost * len(requests)

        spend_traces = [
            json.loads(row["data"])
            for row in harness.db.fetch_all("SELECT data FROM traces WHERE kind='spend'")
        ]
        assert not any(item.get("event") == "spend_denied" for item in spend_traces)
        assert harness.db.fetch_one("SELECT COUNT(*) AS c FROM proposals")["c"] == 1
    finally:
        model.close()


@pytest.mark.parametrize(
    "model,reported,allowed",
    [
        ("claude-sonnet-5-6", 2500, True),
        ("claude-sonnet-5-6", 3500, False),
        ("other-model", 1500, False),
    ],
)
def test_provider_reported_prompt_allowance(model, reported, allowed):
    class Fake:
        def invoke(self, task):
            return ModelResponse(
                output={"kind": "x"},
                model=model,
                usage=ModelUsage(input_tokens=reported, output_tokens=1, cost_usd=0.0, latency_ms=1),
                text="{}",
                finish_reason="stop",
            )

    chat = ScriptedChatModel(
        scripted_model=Fake(),
        base_task=ModelTask(kind="lead.plan", agent_id="lead", model=model, instructions="short", max_output_tokens=100),
        budget_tokens=1000,
    )
    if allowed:
        chat.invoke("hello")
    else:
        with pytest.raises(PromptBudgetExceeded):
            chat.invoke("hello")
