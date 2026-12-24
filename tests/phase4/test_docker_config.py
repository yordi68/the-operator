"""Static and optional integration checks for the Phase 4 Docker packaging.

The static tests run without a Docker daemon. Set RUN_DOCKER_SMOKE=1 to run
the optional container smoke through ``scripts/container_smoke.sh`` (skipped
automatically if Docker or its daemon is unavailable).
"""
from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
COMPOSE_CANDIDATES = [ROOT / "docker-compose.yml", ROOT / "compose.yaml", ROOT / "compose.yml"]
SMOKE_SCRIPT = ROOT / "scripts" / "container_smoke.sh"
CONTRACT_SMOKE = ROOT / "scripts" / "contract_smoke.py"


def _dockerfile_text() -> str:
    assert DOCKERFILE.is_file(), "root Dockerfile is missing"
    return DOCKERFILE.read_text(encoding="utf-8")


def _compose_path() -> Path:
    for candidate in COMPOSE_CANDIDATES:
        if candidate.is_file():
            return candidate
    pytest.fail("docker-compose.yml (or compose.yaml) is missing")


def _dockerignore_patterns() -> list[str]:
    assert DOCKERIGNORE.is_file(), ".dockerignore is missing"
    return [
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_dockerfile_uses_uv_locked_install_and_copies_lockfile() -> None:
    text = _dockerfile_text()
    lowered = text.lower()
    assert "uv sync --locked --no-dev" in text
    assert re.search(r"^\s*COPY\s+.*uv\.lock", text, re.MULTILINE)
    assert re.search(r"^\s*COPY\s+.*pyproject\.toml", text, re.MULTILINE)
    assert re.search(r"^\s*COPY\s+.*src\b", text, re.MULTILINE)
    assert "ghcr.io/astral-sh/uv" in lowered or "uv sync" in text
    assert "hatchling" not in text  # build uses the locked project metadata
    assert "pip install" not in lowered


def test_dockerfile_runs_non_root_serve_with_persistent_data_paths() -> None:
    text = _dockerfile_text()
    assert re.search(r"^\s*EXPOSE\s+8000\b", text, re.MULTILINE)
    assert re.search(r"^\s*USER\s+(?!root\b|0\b)\S+", text, re.MULTILINE)
    assert "VOLUME" in text and "/data" in text
    assert "/data/operator.sqlite" in text
    assert "/data/artifacts" in text
    assert "scripts/contract_smoke.py" in text
    assert "serve" in text
    assert "--profile" in text and "local" in text
    assert "--host" in text and "0.0.0.0" in text
    entrypoint = re.search(r"^\s*ENTRYPOINT\s+(\[.*\])", text, re.MULTILINE)
    assert entrypoint is not None, "ENTRYPOINT must allow opt-in subcommands"
    assert json.loads(entrypoint.group(1)) == ["operator-agent"]
    commands = re.findall(r"^\s*CMD\s+(\[.*\])", text, re.MULTILINE)
    assert commands, "CMD must serve the supported local profile"
    # HEALTHCHECK also contains CMD; the service command is the last one.
    cmd_args = json.loads(commands[-1])
    assert cmd_args[:2] == ["serve", "--profile"]
    assert cmd_args[2] == "local"
    assert cmd_args[cmd_args.index("--database") + 1] == "/data/operator.sqlite"
    assert cmd_args[cmd_args.index("--artifact-dir") + 1] == "/data/artifacts"
    assert cmd_args[cmd_args.index("--host") + 1] == "0.0.0.0"


def test_persistent_volume_covers_langgraph_checkpoint_beside_database() -> None:
    from operator_agent.runtime.deep_agents_runtime import checkpoint_path_for

    checkpoint = checkpoint_path_for("/data/operator.sqlite", "/data/artifacts")
    assert checkpoint == Path("/data/operator.sqlite.langgraph.sqlite")
    assert checkpoint.parent == Path("/data")


def test_dockerfile_healthcheck_uses_readiness_endpoints() -> None:
    text = _dockerfile_text()
    match = re.search(r"^\s*HEALTHCHECK\b.*$", text, re.MULTILINE)
    assert match is not None, "Dockerfile must define a HEALTHCHECK"
    # HEALTHCHECK can be multi-line with continuation; collect its block.
    tail = text[match.start() :]
    block = tail.split("\n\n", 1)[0]
    assert "/health" in block
    assert "/ready" in block
    assert "urllib.request" in block


def test_dockerfile_does_not_bake_secrets() -> None:
    text = _dockerfile_text()
    forbidden = [
        "owner-token-ada",
        "local-market-token",
        "stakeholder-token-theo",
        "LANGFUSE_SECRET_KEY=",
        "SIMHOURS_API_KEY=",
        "FORGE_API_KEY=",
        "sk-lf-",
        "pk-lf-",
    ]
    for value in forbidden:
        assert value not in text, f"secret-like value {value!r} found in Dockerfile"
    assert ".env" not in text


def test_dockerignore_excludes_local_and_development_contexts() -> None:
    patterns = _dockerignore_patterns()

    def ignored(path: str) -> bool:
        parts = path.split("/")
        state = False
        for raw in patterns:
            pattern = raw
            negated = pattern.startswith("!")
            if negated:
                pattern = pattern[1:]
            pattern = pattern.strip("/")
            matched = (
                fnmatch.fnmatch(path, pattern)
                or fnmatch.fnmatch(path, f"{pattern}/**")
                or any(fnmatch.fnmatch(part, pattern) for part in parts)
            )
            if matched:
                state = not negated
        return state

    for excluded in [
        ".venv/bin/python",
        "artifacts/operator.sqlite",
        "plan/implementation-plan.md",
        "docs/The-Operator-Agentt.md",
        "tests/phase4/test_docker_config.py",
        "__pycache__/x.pyc",
        ".git/HEAD",
        ".env",
        ".env.local",
    ]:
        assert ignored(excluded), f"build context should exclude {excluded}"

    for required in ["src/operator_agent/api.py", "pyproject.toml", "uv.lock", "README.md"]:
        assert not ignored(required), f"build context must include {required}"


def test_compose_has_named_volume_readiness_and_opt_in_environment() -> None:
    yaml = pytest.importorskip("yaml")
    compose_path = _compose_path()
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    services = data.get("services")
    assert isinstance(services, dict)

    service = services.get("operator-agent")
    assert isinstance(service, dict), "compose must define the operator-agent service"
    assert service.get("restart") == "unless-stopped"
    assert "8000" in str(service.get("ports"))
    assert service.get("build"), "compose service should build the root Dockerfile"

    mounts = [str(item) for item in service.get("volumes", [])]
    assert any(mount.endswith(":/data") for mount in mounts), mounts
    volumes = data.get("volumes")
    assert isinstance(volumes, dict) and volumes, "compose must define a named volume"
    volume_name = next(iter(volumes))
    assert any(mount.startswith(f"{volume_name}:") for mount in mounts)

    env = service.get("environment")
    assert isinstance(env, dict)
    for key in [
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_BASE_URL",
        "SIMHOURS_BASE_URL",
        "SIMHOURS_API_KEY",
        "FORGE_BASE_URL",
        "FORGE_API_KEY",
    ]:
        assert key in env, f"compose environment should expose {key}"
        assert "${" in str(env[key]), f"{key} must be an env placeholder, not a value"
    assert "OPERATOR_DB_PATH" in env and env["OPERATOR_DB_PATH"] == "/data/operator.sqlite"
    assert "OPERATOR_ARTIFACT_DIR" in env and env["OPERATOR_ARTIFACT_DIR"] == "/data/artifacts"

    command = service.get("command")
    assert isinstance(command, list) and "serve" in command
    assert "/data/operator.sqlite" in command
    assert "/data/artifacts" in command
    assert "--profile" in command

    healthcheck = service.get("healthcheck")
    assert isinstance(healthcheck, dict)
    test = healthcheck.get("test")
    assert test
    healthcheck_text = " ".join(test) if isinstance(test, list) else str(test)
    assert "/health" in healthcheck_text
    assert "/ready" in healthcheck_text
    assert "urllib.request" in healthcheck_text

    # Opt-in contract smoke service is behind a compose profile and never starts
    # by default; it runs the CLI contract-smoke subcommand via the image entrypoint.
    smoke = services.get("contract-smoke")
    assert isinstance(smoke, dict), "compose must define the opt-in contract-smoke service"
    assert "contract-smoke" in smoke.get("profiles", [])
    assert smoke.get("build"), "contract-smoke service should build the root Dockerfile"
    smoke_command = smoke.get("command")
    assert isinstance(smoke_command, list)
    assert smoke_command[:1] == ["contract-smoke"]
    assert "--profile" in smoke_command
    assert "--artifact-dir" in smoke_command
    assert "/data/artifacts" in smoke_command
    smoke_mounts = [str(item) for item in smoke.get("volumes", [])]
    assert any(mount.endswith(":/data") for mount in smoke_mounts), smoke_mounts
    smoke_env = smoke.get("environment")
    assert isinstance(smoke_env, dict)
    for key in ["SIMHOURS_BASE_URL", "SIMHOURS_API_KEY", "FORGE_BASE_URL", "FORGE_API_KEY"]:
        assert key in smoke_env and "${" in str(smoke_env[key])

    # Comments/placeholders only: no known secret literals or values baked in.
    compose_text = compose_path.read_text(encoding="utf-8")
    for secret in [
        "owner-token-ada",
        "local-market-token",
        "stakeholder-token-theo",
        "sk-lf-",
        "pk-lf-",
    ]:
        assert secret not in compose_text


def test_smoke_scripts_are_valid_and_opt_in() -> None:
    assert SMOKE_SCRIPT.is_file(), "scripts/container_smoke.sh is missing"
    assert os.access(SMOKE_SCRIPT, os.X_OK), "container_smoke.sh must be executable"
    script = SMOKE_SCRIPT.read_text(encoding="utf-8")
    assert "docker info" in script, "smoke script should check daemon availability"
    assert "contract_smoke.py" in script
    assert "restart" in script
    assert "operator.sqlite.langgraph.sqlite" in script
    syntax = subprocess.run(["bash", "-n", str(SMOKE_SCRIPT)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    assert CONTRACT_SMOKE.is_file(), "scripts/contract_smoke.py is missing"
    source = CONTRACT_SMOKE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports = {
        node.names[0].name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert imports <= {
        "__future__",
        "argparse",
        "json",
        "os",
        "sys",
        "time",
        "urllib",
        "uuid",
        "typing",
    }, f"contract smoke should stay stdlib-only, got {sorted(imports)}"
    assert "--verify-only" in source
    assert "--base-url" in source


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=15, check=False
        )
    except Exception:
        return False
    return result.returncode == 0


@pytest.mark.skipif(
    os.environ.get("RUN_DOCKER_SMOKE") != "1",
    reason="set RUN_DOCKER_SMOKE=1 to run the Docker container smoke",
)
def test_container_smoke_optional() -> None:
    if not _docker_available():
        pytest.skip("Docker daemon is unavailable")
    result = subprocess.run(
        [str(SMOKE_SCRIPT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
