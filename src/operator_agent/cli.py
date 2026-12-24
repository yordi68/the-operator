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
    parser.error(f"unknown command {args.command!r}")


if __name__ == "__main__":
    main()
