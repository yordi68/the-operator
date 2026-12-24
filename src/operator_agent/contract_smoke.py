"""Opt-in external contract smoke checks.

The command is read-only and safe to run against an assigned sandbox: it
synchronises the market clock, reads optional contract metadata, lists at most
one event, and performs confirmed-absence lookups across every configured
service adapter using the real HTTP transport. No outbound message, booking,
pipeline update, owner notice, question or delivery order is created.

Results are sanitized JSON written to the artifact directory (and stdout) so
credentials never appear in evidence.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .adapters.external import build_external_services
from .config import Settings

ABSENT_LOOKUP_KEY = "operator-contract-smoke-absent-key"
ABSENT_ORDER_ID = "FRG-CONTRACT-SMOKE-ABSENT"


def _run_check(name: str, fn: Callable[[], Any], *, optional: bool = False) -> dict[str, Any]:
    try:
        detail = fn()
        status = "passed"
        if isinstance(detail, dict) and detail.get("status"):
            status = str(detail["status"])
            detail = {k: v for k, v in detail.items() if k != "status"}
        return {"check": name, "status": status, "optional": optional, "detail": detail}
    except Exception as exc:  # noqa: BLE001 - smoke records failures
        return {
            "check": name,
            "status": "failed",
            "optional": optional,
            "error_type": type(exc).__name__,
            "error": str(exc)[:240],
        }


def run_contract_smoke(
    settings: Settings,
    *,
    timeout: float | None = None,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    services = build_external_services(settings, timeout=timeout)
    checks: list[dict[str, Any]] = []
    try:
        def _clock():
            if hasattr(services.clock, "sync"):
                now = services.clock.sync()
                return {"now": now.isoformat()}
            return {"now": services.clock.now().isoformat()}

        checks.append(_run_check("clock", _clock))

        def _contract_info():
            info = services.contract_smoke.contract_info()
            if not info.get("supported"):
                return {"status": "optional_unsupported", "supported": False}
            contract = info.get("contract") or {}
            return {
                "supported": True,
                "contract_keys": sorted(str(k) for k in contract.keys())[:20],
            }

        checks.append(
            _run_check("contract_info", _contract_info, optional=True)
        )

        def _events():
            events = services.events.list_events(limit=1)
            return {"events_returned": len(events), "parsed": True}

        checks.append(_run_check("events_list", _events))

        checks.append(
            _run_check(
                "mail_lookup_confirmed_absent",
                lambda: {
                    "absent": services.mail.lookup(ABSENT_LOOKUP_KEY) is None
                },
            )
        )
        checks.append(
            _run_check(
                "calendar_lookup_confirmed_absent",
                lambda: {
                    "absent": services.calendar.lookup(ABSENT_LOOKUP_KEY) is None
                },
            )
        )
        checks.append(
            _run_check(
                "pipeline_lookup_confirmed_absent",
                lambda: {
                    "absent": services.pipeline.lookup(ABSENT_LOOKUP_KEY) is None
                },
            )
        )
        checks.append(
            _run_check(
                "approvals_lookup_confirmed_absent",
                lambda: {
                    "absent": services.approvals.lookup(ABSENT_LOOKUP_KEY) is None
                },
            )
        )
        checks.append(
            _run_check(
                "stakeholders_lookup_confirmed_absent",
                lambda: {
                    "absent": services.stakeholders.lookup(ABSENT_LOOKUP_KEY) is None
                },
            )
        )
        checks.append(
            _run_check(
                "forge_order_status_confirmed_absent",
                lambda: {
                    "absent": services.forge is None
                    or services.forge.order_status(ABSENT_ORDER_ID) is None
                },
            )
        )
        checks.append(
            _run_check(
                "market_delivery_status_confirmed_absent",
                lambda: {
                    "absent": services.delivery_channels[
                        "simhours_market_v1"
                    ].order_status(ABSENT_ORDER_ID)
                    is None
                },
            )
        )
    finally:
        services.close()

    passed = all(
        item["status"] in {"passed", "optional_unsupported"} for item in checks
    )
    summary = {
        "profile": settings.profile,
        "simhours_base_url": settings.simhours_base_url,
        "forge_base_url": settings.forge_base_url or settings.simhours_base_url,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "read_only": True,
        "passed": passed,
        "checks": checks,
    }
    destination = (
        Path(output_path)
        if output_path is not None
        else settings.artifact_dir / "contract-smoke.json"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    summary["evidence_path"] = str(destination)
    return summary
