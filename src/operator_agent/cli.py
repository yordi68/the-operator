"""Command-line entry point."""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import replace
from pathlib import Path

import uvicorn

from operator_agent.config import PROFILES, ConfigError, Settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="operator-agent")
    subcommands = parser.add_subparsers(dest="command", required=True)
    serve = subcommands.add_parser("serve", help="Run the Operator HTTP service")
    serve.add_argument("--profile", choices=sorted(PROFILES), default="local")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--database", type=Path, default=Path("artifacts/operator.sqlite"))
    serve.add_argument("--artifact-dir", type=Path, default=Path("artifacts"))
    serve.add_argument(
        "--no-auto-process",
        action="store_true",
        help="Accept events without automatically running the worker",
    )

    smoke = subcommands.add_parser(
        "contract-smoke",
        help="Run opt-in read-only external contract probes against the configured sandbox",
    )
    smoke.add_argument("--profile", choices=sorted(PROFILES), default="simhours-sandbox")
    smoke.add_argument("--artifact-dir", type=Path, default=Path("artifacts"))
    smoke.add_argument("--output", type=Path, default=None)
    smoke.add_argument("--timeout", type=float, default=None)

    docs = subcommands.add_parser(
        "generate-docs",
        help="Generate OFFER.md and RULES.md from the active registry revision",
    )
    docs.add_argument("--database", type=Path, default=Path("artifacts/operator.sqlite"))
    docs.add_argument("--output-dir", type=Path, default=Path("."))
    docs.add_argument(
        "--from-defaults",
        action="store_true",
        help="Generate from fresh in-memory seeded defaults instead of a database",
    )

    simulation = subcommands.add_parser(
        "simulate",
        help="Run the deterministic four-week local market simulation and export evidence",
    )
    simulation.add_argument("--output-root", type=Path, default=Path("."))
    simulation.add_argument(
        "--database", type=Path, default=Path("artifacts/phase5/operator.sqlite")
    )
    simulation.add_argument(
        "--artifact-dir", type=Path, default=Path("artifacts/phase5")
    )
    simulation.add_argument("--market-path", type=Path, default=None)
    simulation.add_argument("--baseline-forecast", type=float, default=6.0)
    simulation.add_argument(
        "--reset",
        action="store_true",
        help="Remove an existing simulation database/checkpoints before running",
    )

    verify = subcommands.add_parser(
        "verify-evidence",
        help="Verify and reconcile exported Phase 5 evidence to SQLite",
    )
    verify.add_argument("--root", type=Path, default=Path("."))
    verify.add_argument(
        "--database", type=Path, default=Path("artifacts/phase5/operator.sqlite")
    )

    forget = subcommands.add_parser(
        "forget-market", help="Delete one person's records from the market agent and suppress them"
    )
    forget.add_argument("--database", type=Path, required=True)
    forget.add_argument("--run-id", required=True)
    forget.add_argument("--person", required=True)

    release_docs = subcommands.add_parser(
        "release-docs",
        help="Generate final release documents from raw evidence",
    )
    release_docs.add_argument("--root", type=Path, default=Path("."))
    release_docs.add_argument(
        "--database", type=Path, default=Path("artifacts/phase5/operator.sqlite")
    )
    release_docs.add_argument("--output-dir", type=Path, default=None)

    evals = subcommands.add_parser(
        "run-evals",
        help="Run required eval cases on both versions for three trials (pass^3)",
    )
    evals.add_argument(
        "--output", type=Path, default=Path("evals/eval-results.json")
    )
    evals.add_argument(
        "--database", type=Path, default=Path("artifacts/phase5/eval-trials.sqlite")
    )
    evals.add_argument("--trials", type=int, default=3)
    evals.add_argument("--work-dir", type=Path, default=None)

    activate = subcommands.add_parser(
        "activate-evaluated-candidate",
        help="Register an evaluated version candidate and optionally activate it",
    )
    activate.add_argument(
        "--database", type=Path, default=Path("artifacts/phase5/operator.sqlite")
    )
    activate.add_argument(
        "--results", type=Path, default=Path("evals/eval-results.json")
    )
    activate.add_argument("--candidate-id", default="operator-evaluated-candidate")
    activate.add_argument("--version", default="v1.2.0")
    activate.add_argument("--activate", action="store_true")
    activate.add_argument("--artifact-dir", type=Path, default=Path("artifacts/phase5"))
    return parser


def _run_serve(parser: argparse.ArgumentParser, args) -> None:
    try:
        settings = Settings.from_profile(args.profile)
    except ConfigError as exc:
        parser.error(str(exc))
    settings = replace(
        settings,
        db_path=args.database,
        artifact_dir=args.artifact_dir,
        auto_process=False if args.no_auto_process else settings.auto_process,
        scheduler_enabled=True,
    )
    settings.ensure_dirs()

    from operator_agent.api import create_app

    app = create_app(settings)
    uvicorn.run(app, host=args.host, port=args.port)


def _run_contract_smoke(parser: argparse.ArgumentParser, args) -> None:
    if args.profile == "local":
        parser.error("contract-smoke requires a non-local simhours-* profile")
    env = dict(os.environ)
    if not env.get("OPERATOR_MODEL_API_KEY"):
        # Read-only contract probes do not invoke the model provider.
        env["OPERATOR_MODEL_PROVIDER"] = "scripted"
    try:
        settings = Settings.from_profile(args.profile, env=env)
    except ConfigError as exc:
        parser.error(str(exc))
    settings = replace(settings, artifact_dir=args.artifact_dir)
    settings.ensure_dirs()
    from operator_agent.contract_smoke import run_contract_smoke

    try:
        summary = run_contract_smoke(
            settings, timeout=args.timeout, output_path=args.output
        )
    except ConfigError as exc:
        parser.error(str(exc))
    print(json.dumps(summary, indent=2, sort_keys=True))
    if not summary.get("passed"):
        raise SystemExit(1)


def _run_simulate(args) -> None:
    from operator_agent.simulation import run_four_week_simulation

    result = run_four_week_simulation(
        output_root=args.output_root,
        database_path=args.database,
        artifact_dir=args.artifact_dir,
        market_path=args.market_path,
        baseline_forecast=args.baseline_forecast,
        reset=args.reset,
    )
    summary = {key: value for key, value in result.items() if key != "evidence"}
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))


def _run_verify_evidence(args) -> None:
    from operator_agent.evidence import verify_evidence_bundle
    from operator_agent.persistence.db import Database

    db = None
    if args.database.is_file():
        db = Database(args.database)
    try:
        result = verify_evidence_bundle(args.root, db=db)
    finally:
        if db is not None:
            db.close()
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    if not result.get("passed"):
        raise SystemExit(1)


def _run_forget_market(args) -> None:
    from datetime import datetime, timezone

    from operator_agent.core.clock import DeterministicClock
    from operator_agent.persistence.db import Database
    from operator_agent.simhours_mcp.market_agent import MarketAgent

    if not args.database.is_file():
        raise SystemExit(f"no database at {args.database}")
    db = Database(args.database)
    try:
        agent = MarketAgent(
            db=db, clock=DeterministicClock(datetime.now(timezone.utc)), transport=None, tools=[], model=None, is_stopped=lambda: False,
            trace=lambda kind, data: None, limits=(0.0, 0.0, 0.0), prices_per_1k=(0.0, 0.0),
            run_id=args.run_id, client_name="", brief="", goal="",
        )
        print(json.dumps({"removed": agent.forget(args.person)}))
    finally:
        db.close()


def _run_release_docs(args) -> None:
    from operator_agent.release_docs import generate_release_docs

    database = args.database if args.database.is_file() else None
    paths = generate_release_docs(
        args.root, database_path=database, output_dir=args.output_dir
    )
    for name, path in paths.items():
        print(f"{name}: {path}")


def _run_evals(args) -> None:
    from operator_agent.evaluation import run_required_evals

    results = run_required_evals(
        output_path=args.output,
        db_path=args.database,
        work_dir=args.work_dir,
        trials=args.trials,
    )
    summary = {
        "output": str(args.output),
        "pass_power_3": results.get("pass_power_3"),
        "versions": {
            name: {
                "pass_power_3": data.get("pass_power_3"),
                "pass_power_3_fraction": data.get("pass_power_3_fraction"),
                "all_required_passed": data.get("all_required_passed"),
            }
            for name, data in (results.get("versions") or {}).items()
        },
        "comparison": results.get("comparison_metrics"),
        "faulty_fixture": results.get("faulty_fixture_disclosure"),
    }
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))


def _run_activate_evaluated_candidate(args) -> None:
    from operator_agent.adapters.fakes import FakeServices
    from operator_agent.core.clock import DeterministicClock
    from operator_agent.evaluation import register_eval_candidate
    from operator_agent.model.scripted import ScriptedModel
    from operator_agent.persistence.db import Database
    from operator_agent.worker.service import OperatorService

    results = json.loads(args.results.read_text(encoding="utf-8"))
    args.database.parent.mkdir(parents=True, exist_ok=True)
    args.artifact_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(db_path=args.database, artifact_dir=args.artifact_dir)
    clock = DeterministicClock()
    services = FakeServices(clock)
    db = Database(args.database)
    service = OperatorService(
        db=db, services=services, model=ScriptedModel(), settings=settings
    )
    try:
        response = register_eval_candidate(
            service,
            results,
            candidate_id=args.candidate_id,
            version=args.version,
            activate=args.activate,
        )
    finally:
        service.close()
        db.close()
    print(json.dumps(response, indent=2, sort_keys=True, default=str))


def _run_generate_docs(args) -> None:
    from operator_agent.core.clock import DeterministicClock
    from operator_agent.core.registry_docs import generate_registry_docs
    from operator_agent.persistence.db import Database
    from operator_agent.registries.store import RegistryStore

    if args.from_defaults:
        db = Database(":memory:")
    else:
        args.database.parent.mkdir(parents=True, exist_ok=True)
        db = Database(args.database)
    try:
        db.migrate()
        registry = RegistryStore(db, DeterministicClock())
        registry.seed_defaults()
        paths = generate_registry_docs(registry, args.output_dir)
    finally:
        db.close()
    for label, path in paths.items():
        print(f"{label}: {path}")


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "serve":
        _run_serve(parser, args)
        return
    if args.command == "contract-smoke":
        _run_contract_smoke(parser, args)
        return
    if args.command == "generate-docs":
        _run_generate_docs(args)
        return
    if args.command == "simulate":
        _run_simulate(args)
        return
    if args.command == "verify-evidence":
        _run_verify_evidence(args)
        return
    if args.command == "forget-market":
        _run_forget_market(args)
        return
    if args.command == "release-docs":
        _run_release_docs(args)
        return
    if args.command == "run-evals":
        _run_evals(args)
        return
    if args.command == "activate-evaluated-candidate":
        _run_activate_evaluated_candidate(args)
        return
    parser.error(f"unknown command {args.command!r}")


if __name__ == "__main__":
    main()
