"""Runtime configuration and profiles.

The ``local`` profile runs fully offline with the scripted model and synthetic
service adapters. The ``simhours-*`` profiles point at an Operator contract
endpoint and are opt-in: they require explicit environment configuration and
never fall back to live endpoints silently.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .model.scripted import INPUT_USD_PER_1K, OUTPUT_USD_PER_1K

PROFILES: dict[str, dict[str, Any]] = {
    "local": {
        "offline": True,
        "model_provider": "scripted",
        "sandbox_only": True,
        "auto_process": True,
    },
    "simhours-sandbox": {
        "offline": False,
        "model_provider": "approved",
        "sandbox_only": True,
        "auto_process": False,
        "base_url_env": "SIMHOURS_BASE_URL",
        "api_key_env": "SIMHOURS_API_KEY",
        "model_key_env": "OPERATOR_MODEL_API_KEY",
        "model_url_env": "OPERATOR_MODEL_BASE_URL",
    },
    "simhours-practice": {
        "offline": False,
        "model_provider": "approved",
        "sandbox_only": True,
        "auto_process": False,
        "base_url_env": "SIMHOURS_BASE_URL",
        "api_key_env": "SIMHOURS_API_KEY",
        "model_key_env": "OPERATOR_MODEL_API_KEY",
        "model_url_env": "OPERATOR_MODEL_BASE_URL",
    },
    "simhours-graded": {
        "offline": False,
        "model_provider": "approved",
        "sandbox_only": True,
        "auto_process": False,
        "base_url_env": "SIMHOURS_BASE_URL",
        "api_key_env": "SIMHOURS_API_KEY",
        "model_key_env": "OPERATOR_MODEL_API_KEY",
        "model_url_env": "OPERATOR_MODEL_BASE_URL",
    },
}


class ConfigError(ValueError):
    """Raised for an invalid or incomplete runtime configuration."""


DEFAULT_SOURCE_TOKEN = "local-market-token"
DEFAULT_OWNER_TOKEN = "owner-token-ada"
DEFAULT_STAKEHOLDER_TOKEN = "stakeholder-token-theo"
TOKEN_ENV_NAMES = {
    "source_token": "OPERATOR_SOURCE_TOKEN",
    "owner_token": "OPERATOR_OWNER_TOKEN",
    "stakeholder_token": "OPERATOR_STAKEHOLDER_TOKEN",
}
DEFAULT_TOKENS = {
    "source_token": DEFAULT_SOURCE_TOKEN,
    "owner_token": DEFAULT_OWNER_TOKEN,
    "stakeholder_token": DEFAULT_STAKEHOLDER_TOKEN,
}


@dataclass(frozen=True)
class Settings:
    profile: str = "local"
    db_path: Path = Path("artifacts/operator.db")
    artifact_dir: Path = Path("artifacts")
    offline: bool = True
    sandbox_only: bool = True
    auto_process: bool = True
    model_provider: str = "scripted"
    model_name: str = "scripted-operator-v1"
    model_base_url: str | None = None
    model_api_key: str | None = None
    model_fallback_name: str | None = None
    model_fallback_base_url: str | None = None
    model_fallback_api_key: str | None = None
    model_timeout_seconds: float = 45.0
    model_retry_budget_seconds: float = 45.0
    model_input_usd_per_1k: float = INPUT_USD_PER_1K
    model_output_usd_per_1k: float = OUTPUT_USD_PER_1K
    spend_total_usd: float | None = None
    spend_daily_usd: float | None = None
    spend_agent_daily_usd: float | None = None
    simhours_base_url: str | None = None
    simhours_api_key: str | None = None
    forge_base_url: str | None = None
    forge_api_key: str | None = None
    source_token: str = DEFAULT_SOURCE_TOKEN
    owner_token: str = DEFAULT_OWNER_TOKEN
    stakeholder_token: str = DEFAULT_STAKEHOLDER_TOKEN
    lease_ttl_seconds: int = 300
    approval_ttl_seconds: int = 24 * 3600
    max_follow_ups: int = 3
    max_follow_ups_per_week: int = 2
    follow_up_delay_hours: int = 72
    weekly_report_interval_days: int = 7
    stale_opportunity_hours: int = 168
    delivery_status_check_interval_hours: int = 24
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_base_url: str | None = None
    langfuse_enabled: bool | None = None
    langfuse_timeout: float | None = None
    webhook_secret: str | None = None
    allow_unsigned: bool = False
    use_world_mcp: bool = False
    deliver_timeout_seconds: float = 60.0
    scheduler_enabled: bool | None = None
    heartbeat_interval_seconds: float = 30.0
    scheduler_max_steps: int = 50
    world_tools: Mapping[str, str] = field(default_factory=dict)
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.profile not in PROFILES:
            raise ConfigError(
                f"Unknown profile {self.profile!r}; expected one of {sorted(PROFILES)}"
            )
        if self.profile != "local":
            offending = [
                TOKEN_ENV_NAMES[field_name]
                for field_name, default in DEFAULT_TOKENS.items()
                if not isinstance(getattr(self, field_name), str)
                or not getattr(self, field_name).strip()
                or getattr(self, field_name) == default
            ]
            if offending:
                raise ConfigError(
                    f"Profile {self.profile!r} refuses to start with default or empty "
                    f"tokens ({', '.join(offending)}); set random non-default values "
                    "outside the local profile"
                )
        for name, env_name in (
            ("model_input_usd_per_1k", "OPERATOR_MODEL_INPUT_USD_PER_1K"),
            ("model_output_usd_per_1k", "OPERATOR_MODEL_OUTPUT_USD_PER_1K"),
        ):
            value = getattr(self, name)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise ConfigError(f"{env_name} must be a positive number")
        if (
            not isinstance(self.heartbeat_interval_seconds, (int, float))
            or isinstance(self.heartbeat_interval_seconds, bool)
            or not math.isfinite(float(self.heartbeat_interval_seconds))
            or float(self.heartbeat_interval_seconds) <= 0
        ):
            raise ConfigError("OPERATOR_HEARTBEAT_INTERVAL_SECONDS must be a positive number")
        if (
            not isinstance(self.scheduler_max_steps, int)
            or isinstance(self.scheduler_max_steps, bool)
            or self.scheduler_max_steps <= 0
        ):
            raise ConfigError("OPERATOR_SCHEDULER_MAX_STEPS must be a positive integer")
        for name, env_name in (
            ("spend_total_usd", "OPERATOR_SPEND_TOTAL_USD"),
            ("spend_daily_usd", "OPERATOR_SPEND_DAILY_USD"),
            ("spend_agent_daily_usd", "OPERATOR_SPEND_AGENT_DAILY_USD"),
        ):
            value = getattr(self, name)
            if value is None:
                continue
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise ConfigError(f"{env_name} must be a positive number")

    @classmethod
    def from_profile(cls, profile: str, env: Mapping[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        if profile not in PROFILES:
            raise ConfigError(f"Unknown profile {profile!r}; expected one of {sorted(PROFILES)}")
        spec = PROFILES[profile]
        db_path = Path(env.get("OPERATOR_DB_PATH", "artifacts/operator.db"))
        artifact_dir = Path(env.get("OPERATOR_ARTIFACT_DIR", "artifacts"))
        kwargs: dict[str, Any] = {
            "profile": profile,
            "db_path": db_path,
            "artifact_dir": artifact_dir,
            "offline": bool(spec["offline"]),
            "sandbox_only": bool(spec["sandbox_only"]),
            "auto_process": bool(spec["auto_process"]),
            "model_provider": env.get("OPERATOR_MODEL_PROVIDER")
            or spec["model_provider"],
            "model_name": env.get("OPERATOR_MODEL_NAME")
            or (
                "scripted-operator-v1"
                if spec["model_provider"] == "scripted"
                else "approved-operator-model"
            ),
        }
        if not spec["offline"]:
            base_url = env.get(spec["base_url_env"], "").strip()
            api_key = env.get(spec["api_key_env"], "").strip()
            if not base_url:
                raise ConfigError(
                    f"Profile {profile!r} requires {spec['base_url_env']} (sandbox Operator endpoint)"
                )
            if not base_url.startswith(("http://", "https://")):
                raise ConfigError(f"{spec['base_url_env']} must be an http(s) URL")
            if not api_key:
                raise ConfigError(f"Profile {profile!r} requires {spec['api_key_env']}")
            kwargs["simhours_base_url"] = base_url
            kwargs["simhours_api_key"] = api_key
            kwargs["model_base_url"] = env.get(spec["model_url_env"]) or None
            kwargs["model_api_key"] = env.get(spec["model_key_env"]) or None
            if kwargs["model_provider"] == "approved" and not kwargs["model_api_key"]:
                raise ConfigError(
                    f"Profile {profile!r} with approved model requires {spec['model_key_env']}"
                )
        langfuse_public_key = env.get("LANGFUSE_PUBLIC_KEY") or None
        langfuse_secret_key = env.get("LANGFUSE_SECRET_KEY") or None
        if langfuse_public_key:
            kwargs["langfuse_public_key"] = langfuse_public_key
        if langfuse_secret_key:
            kwargs["langfuse_secret_key"] = langfuse_secret_key
        langfuse_base_url = env.get("LANGFUSE_BASE_URL") or env.get("LANGFUSE_HOST") or None
        if langfuse_base_url:
            kwargs["langfuse_base_url"] = langfuse_base_url
        if env.get("LANGFUSE_TRACING_ENABLED") is not None:
            kwargs["langfuse_enabled"] = env["LANGFUSE_TRACING_ENABLED"].lower() != "false"
        if env.get("LANGFUSE_TIMEOUT"):
            try:
                kwargs["langfuse_timeout"] = float(env["LANGFUSE_TIMEOUT"])
            except ValueError:
                pass
        kwargs["forge_base_url"] = env.get("FORGE_BASE_URL") or None
        kwargs["forge_api_key"] = env.get("FORGE_API_KEY") or None
        webhook_secret = env.get("OPERATOR_WEBHOOK_SECRET", "").strip()
        if webhook_secret:
            kwargs["webhook_secret"] = webhook_secret
        kwargs["allow_unsigned"] = env.get("OPERATOR_ALLOW_UNSIGNED") == "1"
        world_mcp_env = env.get("OPERATOR_WORLD_MCP")
        if world_mcp_env is None:
            kwargs["use_world_mcp"] = not bool(spec["offline"])
        else:
            kwargs["use_world_mcp"] = world_mcp_env.strip().lower() not in {
                "0",
                "false",
                "no",
                "off",
            }
        scheduler_flag = env.get("OPERATOR_SCHEDULER_ENABLED")
        if scheduler_flag is not None and scheduler_flag.strip():
            kwargs["scheduler_enabled"] = scheduler_flag.strip().lower() not in {
                "0",
                "false",
                "no",
                "off",
            }
        if env.get("OPERATOR_HEARTBEAT_INTERVAL_SECONDS"):
            try:
                parsed_interval = float(str(env["OPERATOR_HEARTBEAT_INTERVAL_SECONDS"]).strip())
                if parsed_interval > 0:
                    kwargs["heartbeat_interval_seconds"] = parsed_interval
            except ValueError:
                pass
        if env.get("OPERATOR_SCHEDULER_MAX_STEPS"):
            try:
                parsed_steps = int(str(env["OPERATOR_SCHEDULER_MAX_STEPS"]).strip())
                if parsed_steps > 0:
                    kwargs["scheduler_max_steps"] = parsed_steps
            except ValueError:
                pass
        if env.get("OPERATOR_DELIVER_TIMEOUT_SECONDS"):
            try:
                kwargs["deliver_timeout_seconds"] = float(
                    env["OPERATOR_DELIVER_TIMEOUT_SECONDS"]
                )
            except ValueError:
                pass
        if env.get("SIMHOURS_WORLD_TOOLS_JSON"):
            try:
                parsed_tools = json.loads(env["SIMHOURS_WORLD_TOOLS_JSON"])
            except ValueError as exc:
                raise ConfigError(
                    "SIMHOURS_WORLD_TOOLS_JSON must be a JSON object"
                ) from exc
            if not isinstance(parsed_tools, dict):
                raise ConfigError("SIMHOURS_WORLD_TOOLS_JSON must be a JSON object")
            kwargs["world_tools"] = {
                str(key): str(value) for key, value in parsed_tools.items()
            }
        extra: dict[str, Any] = {}
        for env_name, extra_key in (
            ("SIMHOURS_PATHS_JSON", "simhours_paths"),
            ("FORGE_PATHS_JSON", "forge_paths"),
        ):
            raw_paths = env.get(env_name)
            if not raw_paths:
                continue
            try:
                parsed_paths = json.loads(raw_paths)
            except ValueError as exc:
                raise ConfigError(f"{env_name} must be a JSON object") from exc
            if not isinstance(parsed_paths, dict):
                raise ConfigError(f"{env_name} must be a JSON object")
            extra[extra_key] = {
                str(key): str(value) for key, value in parsed_paths.items()
            }
        if env.get("OPERATOR_HTTP_TIMEOUT_SECONDS"):
            try:
                extra["http_timeout_seconds"] = float(env["OPERATOR_HTTP_TIMEOUT_SECONDS"])
            except ValueError:
                pass
        for env_name, field_name in (
            ("OPERATOR_SOURCE_TOKEN", "source_token"),
            ("OPERATOR_OWNER_TOKEN", "owner_token"),
            ("OPERATOR_STAKEHOLDER_TOKEN", "stakeholder_token"),
        ):
            value = env.get(env_name)
            if value:
                kwargs[field_name] = value
        fallback_name = env.get("OPERATOR_MODEL_FALLBACK_NAME", "").strip()
        if fallback_name:
            kwargs["model_fallback_name"] = fallback_name
        fallback_base_url = env.get("OPERATOR_MODEL_FALLBACK_BASE_URL", "").strip()
        if fallback_base_url:
            if not fallback_base_url.startswith(("http://", "https://")):
                raise ConfigError("OPERATOR_MODEL_FALLBACK_BASE_URL must be an http(s) URL")
            kwargs["model_fallback_base_url"] = fallback_base_url
        fallback_api_key = env.get("OPERATOR_MODEL_FALLBACK_API_KEY", "").strip()
        if fallback_api_key:
            kwargs["model_fallback_api_key"] = fallback_api_key
        timeout_value = env.get("OPERATOR_MODEL_TIMEOUT_SECONDS")
        if timeout_value:
            try:
                parsed_timeout = float(timeout_value)
                if parsed_timeout > 0:
                    kwargs["model_timeout_seconds"] = parsed_timeout
                    kwargs["model_retry_budget_seconds"] = parsed_timeout
            except ValueError:
                pass
        retry_budget_value = env.get("OPERATOR_MODEL_RETRY_BUDGET_SECONDS")
        if retry_budget_value:
            try:
                parsed_budget = float(retry_budget_value)
                if parsed_budget > 0:
                    kwargs["model_retry_budget_seconds"] = parsed_budget
            except ValueError:
                pass

        def _positive_float_env(env_name: str) -> float | None:
            raw_value = env.get(env_name)
            if raw_value is None or not str(raw_value).strip():
                return None
            try:
                parsed_value = float(str(raw_value).strip())
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"{env_name} must be a positive number") from exc
            if not math.isfinite(parsed_value) or parsed_value <= 0:
                raise ConfigError(f"{env_name} must be a positive number")
            return parsed_value

        for env_name, field_name in (
            ("OPERATOR_MODEL_INPUT_USD_PER_1K", "model_input_usd_per_1k"),
            ("OPERATOR_MODEL_OUTPUT_USD_PER_1K", "model_output_usd_per_1k"),
            ("OPERATOR_SPEND_TOTAL_USD", "spend_total_usd"),
            ("OPERATOR_SPEND_DAILY_USD", "spend_daily_usd"),
            ("OPERATOR_SPEND_AGENT_DAILY_USD", "spend_agent_daily_usd"),
        ):
            parsed_value = _positive_float_env(env_name)
            if parsed_value is not None:
                kwargs[field_name] = parsed_value
        if extra:
            kwargs["extra"] = extra
        if not kwargs["sandbox_only"] and env.get("OPERATOR_ALLOW_LIVE") != "1":
            raise ConfigError("Live endpoints require OPERATOR_ALLOW_LIVE=1")
        return cls(**kwargs)

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
