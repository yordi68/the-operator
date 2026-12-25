"""Startup and smoke test through the documented CLI/HTTP entry point.

Starts ``uv run operator-agent serve --profile local --database <tmp>
--artifact-dir <tmp> --port <free>`` as a real subprocess, verifies
``/health`` and ``/ready``, posts a synthetic reply event against a seeded
synthetic prospect, confirms 202 and one mail effect via ``/local/actions``
and persisted rows, then terminates the server cleanly.
"""
import os
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from operator_agent.adapters.fakes import FakeServices
from operator_agent.config import Settings
from operator_agent.core.clock import DeterministicClock
from operator_agent.model.scripted import ScriptedModel
from operator_agent.persistence.db import Database
from operator_agent.worker.service import OperatorService

REPO_ROOT = Path(__file__).resolve().parents[2]


def _cli_env() -> dict[str, str]:
    env = os.environ.copy()
    src = str(REPO_ROOT / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src}{os.pathsep}{existing}" if existing else src
    return env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed_database(db_path: Path, artifact_dir: Path, seed_prospect) -> None:
    settings = Settings(db_path=db_path, artifact_dir=artifact_dir)
    settings.ensure_dirs()
    db = Database(db_path)
    clock = DeterministicClock("2026-01-05T08:00:00+00:00")
    service = OperatorService(
        db=db,
        services=FakeServices(clock),
        model=ScriptedModel(),
        settings=settings,
    )
    seed_prospect(
        service,
        prospect_id="smoke-team",
        contact_id="smoke-contact",
        company="Smoke Team",
    )
    db.close()


def test_cli_serve_startup_health_ready_event_and_one_mail_effect(tmp_path, seed_prospect):
    db_path = tmp_path / "smoke.sqlite"
    artifact_dir = tmp_path / "artifacts"
    _seed_database(db_path, artifact_dir, seed_prospect)
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    command = [
        "uv",
        "run",
        "operator-agent",
        "serve",
        "--profile",
        "local",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--database",
        str(db_path),
        "--artifact-dir",
        str(artifact_dir),
    ]
    process = subprocess.Popen(
        command,
        cwd=str(REPO_ROOT),
        env=_cli_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        healthy = False
        with httpx.Client(base_url=base_url, timeout=2.0) as client:
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    output = process.stdout.read() if process.stdout else ""
                    pytest.fail(f"operator-agent serve exited early ({process.returncode}):\n{output}")
                try:
                    health = client.get("/health")
                    if health.status_code == 200:
                        healthy = True
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            assert healthy, "operator-agent serve did not become healthy within 30s"

            assert health.json() == {"status": "ok", "profile": "local"}
            ready = client.get("/ready")
            assert ready.status_code == 200
            assert ready.json() == {"status": "ready", "schema_version": 4}

            event = {
                "external_event_id": "smoke-reply-1",
                "type": "reply",
                "received_at": "2026-01-05T08:00:00+00:00",
                "prospect_id": "smoke-team",
                "contact_id": "smoke-contact",
                "text": "Can you tell me more about the scope?",
                "metadata": {"product_id": "forge"},
            }
            accepted = client.post(
                "/local/events",
                headers={"Authorization": "Bearer local-market-token"},
                json=event,
            )
            assert accepted.status_code == 202
            body = accepted.json()
            assert body["status"] == "accepted"
            assert body["event_id"]
            assert body["work_item_id"]
            assert body["result"]["status"] == "accepted"
            assert body["processing"] is not None

            actions = client.get(
                "/local/actions",
                params={"prospect_id": "smoke-team"},
                headers={"Authorization": "Bearer owner-token-ada"},
            )
            assert actions.status_code == 200
            rows = actions.json()
            assert len(rows) == 1
            action = rows[0]
            assert action["action_type"] == "reply"
            assert action["status"] in {"sent", "reconciled"}
            assert action["receipt_id"]
            assert action["body"]
            assert action["prospect_id"] == "smoke-team"
            assert action["contact_id"] == "smoke-contact"
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()

    assert process.returncode in (0, -15, 143)

    db = Database(db_path)
    assert db.fetch_one("SELECT COUNT(*) AS c FROM inbox_events WHERE external_event_id=?", ("smoke-reply-1",))["c"] == 1
    assert db.fetch_one("SELECT COUNT(*) AS c FROM outbox_actions WHERE action_type='reply'")["c"] == 1
    assert db.fetch_one("SELECT COUNT(*) AS c FROM receipts")["c"] == 1
    assert db.fetch_one("SELECT COUNT(*) AS c FROM messages WHERE direction='outbound'")["c"] == 1
    receipt = db.fetch_one("SELECT * FROM receipts")
    assert receipt["source"] == "response"
    assert receipt["provider_ref"]


def test_cli_help_and_unknown_profile_exit_status():
    help_result = subprocess.run(
        ["uv", "run", "operator-agent", "serve", "--help"],
        cwd=str(REPO_ROOT),
        env=_cli_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert help_result.returncode == 0
    assert "--profile" in help_result.stdout
    assert "--database" in help_result.stdout

    bad_profile = subprocess.run(
        ["uv", "run", "operator-agent", "serve", "--profile", "unknown"],
        cwd=str(REPO_ROOT),
        env=_cli_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad_profile.returncode != 0
