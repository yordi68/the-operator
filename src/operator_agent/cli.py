"""Command-line entry point."""
from __future__ import annotations

import argparse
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
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "serve":
        parser.error(f"unknown command {args.command!r}")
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


if __name__ == "__main__":
    main()
