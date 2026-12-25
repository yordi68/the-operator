"""P0-10: authenticated local routes, non-local token refusal, constant-time token checks."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from operator_agent.adapters.fakes import FakeServices
from operator_agent.api import create_app
from operator_agent.config import ConfigError, Settings
from operator_agent.core.auth import FakeAuthProvider, UnauthorizedError
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel


def _local_app(tmp_path, constants):
    settings = Settings(
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
        owner_token=constants.owner_token,
        source_token=constants.source_token,
        stakeholder_token=constants.stakeholder_token,
    )
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    app = create_app(
        settings,
        clock=clock,
        services=services,
        model=ScriptedModel(),
    )
    return app, services


@pytest.mark.parametrize(
    "field,env_name,default",
    [
        ("owner_token", "OPERATOR_OWNER_TOKEN", "owner-token-ada"),
        ("source_token", "OPERATOR_SOURCE_TOKEN", "local-market-token"),
        ("stakeholder_token", "OPERATOR_STAKEHOLDER_TOKEN", "stakeholder-token-theo"),
    ],
)
def test_non_local_profile_refuses_each_default_token(field, env_name, default):
    values = {
        "profile": "simhours-practice",
        "offline": False,
        "owner_token": "random-owner-token",
        "source_token": "random-source-token",
        "stakeholder_token": "random-stakeholder-token",
    }
    values[field] = default
    with pytest.raises(ConfigError) as excinfo:
        Settings(**values)
    message = str(excinfo.value)
    assert env_name in message
    assert "default" in message.lower()


@pytest.mark.parametrize(
    "profile", ["simhours-sandbox", "simhours-practice", "simhours-graded"]
)
@pytest.mark.parametrize(
    "missing_env",
    ["OPERATOR_SOURCE_TOKEN", "OPERATOR_OWNER_TOKEN", "OPERATOR_STAKEHOLDER_TOKEN"],
)
def test_from_profile_refuses_missing_or_default_tokens_outside_local(profile, missing_env):
    env = {
        "SIMHOURS_BASE_URL": "https://simhours.invalid",
        "SIMHOURS_API_KEY": "sandbox-key",
        "OPERATOR_MODEL_API_KEY": "model-key",
        "OPERATOR_WEBHOOK_SECRET": "whsec_test_secret",
        "OPERATOR_SOURCE_TOKEN": "random-source-token",
        "OPERATOR_OWNER_TOKEN": "random-owner-token",
        "OPERATOR_STAKEHOLDER_TOKEN": "random-stakeholder-token",
    }
    env.pop(missing_env)
    with pytest.raises(ConfigError, match=missing_env):
        Settings.from_profile(profile, env)


def test_local_profile_accepts_its_default_tokens(tmp_path, constants):
    settings = Settings(
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
    )
    assert settings.profile == "local"
    assert settings.owner_token == "owner-token-ada"
    assert settings.source_token == "local-market-token"
    assert settings.stakeholder_token == "stakeholder-token-theo"
    clock = DeterministicClock(constants.start)
    app = create_app(settings, clock=clock, services=FakeServices(clock), model=ScriptedModel())
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/local/approvals").status_code == 401
        assert (
            client.get(
                "/local/approvals", headers={"Authorization": "Bearer owner-token-ada"}
            ).status_code
            == 200
        )


def test_local_routes_require_credentials_and_reject_other_tokens(
    tmp_path, constants, event_payload, seed_prospect
):
    app, services = _local_app(tmp_path, constants)
    with TestClient(app) as client:
        seed_prospect(app.state.service)
        payload = event_payload(
            "unauth-event", "reply", text="Can you tell me more about the scope?"
        )
        no_auth = client.post("/local/events", json=payload)
        wrong_token = client.post(
            "/local/events",
            json=payload,
            headers={"Authorization": "Bearer not-the-source-token"},
        )
        owner_token = client.post(
            "/local/events",
            json=payload,
            headers={"Authorization": f"Bearer {constants.owner_token}"},
        )
        assert no_auth.status_code == 401
        assert wrong_token.status_code == 401
        assert owner_token.status_code == 401
        assert client.post("/local/events").status_code == 401
        assert app.state.model.calls == []
        assert services.effect_counts()["mail"] == 0
        assert app.state.db.fetch_one("SELECT COUNT(*) AS c FROM inbox_events")["c"] == 0

        for path in ("/local/approvals", "/local/actions"):
            assert client.get(path).status_code == 401
            assert (
                client.get(path, headers={"Authorization": "Bearer wrong-token"}).status_code
                == 401
            )
            assert (
                client.get(
                    path,
                    headers={"Authorization": f"Bearer {constants.owner_token}"},
                ).status_code
                == 200
            )

        accepted = client.post(
            "/local/events",
            json=payload,
            headers={"Authorization": f"Bearer {constants.source_token}"},
        )
        assert accepted.status_code == 202
        assert accepted.json()["status"] == "accepted"


def test_non_local_profile_disables_local_routes_and_keeps_health_public(
    tmp_path, constants, event_payload
):
    settings = Settings(
        profile="simhours-practice",
        offline=False,
        sandbox_only=True,
        auto_process=False,
        model_provider="scripted",
        webhook_secret="whsec_test_secret",
        owner_token="random-owner-token",
        source_token="random-source-token",
        stakeholder_token="random-stakeholder-token",
        db_path=tmp_path / "operator.sqlite",
        artifact_dir=tmp_path / "artifacts",
    )
    clock = DeterministicClock(constants.start)
    services = FakeServices(clock)
    app = create_app(
        settings,
        clock=clock,
        services=services,
        model=ScriptedModel(),
    )
    owner_headers = {"Authorization": "Bearer random-owner-token"}
    source_headers = {"Authorization": "Bearer random-source-token"}
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        assert client.post(
            "/local/events", headers=source_headers, json=event_payload()
        ).status_code == 404
        assert client.post(
            "/local/events", json=event_payload()
        ).status_code == 404
        assert client.get("/local/approvals", headers=owner_headers).status_code == 404
        assert client.get("/local/approvals").status_code == 404
        assert client.post("/local/events").status_code == 404
        assert client.get("/local/actions", headers=owner_headers).status_code == 404
        assert client.post(
            "/local/owner/commands",
            headers=owner_headers,
            json={
                "command_id": "disabled-1",
                "type": "stop",
                "issued_at": constants.start.isoformat(),
            },
        ).status_code == 404
    assert app.state.model.calls == []
    assert all(count == 0 for count in services.effect_counts().values())


def test_auth_token_checks_use_constant_time_compare(monkeypatch):
    import operator_agent.core.auth as auth_module

    calls: list[tuple[object, object]] = []
    original = auth_module.hmac.compare_digest

    def spy(left, right):
        calls.append((left, right))
        return original(left, right)

    monkeypatch.setattr(auth_module.hmac, "compare_digest", spy)
    provider = FakeAuthProvider("owner-x", "stakeholder-x", "source-x")
    assert provider.authenticate_command("Bearer owner-x").role == "owner"
    assert provider.authenticate_command("stakeholder-x").role == "stakeholder"
    assert provider.verify_event_source("source-x") is True
    with pytest.raises(UnauthorizedError):
        provider.authenticate_command("wrong")
    assert provider.verify_event_source("wrong") is False
    assert len(calls) >= 5
