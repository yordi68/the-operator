"""Shared constants, opt-out detectors and service exceptions."""
from __future__ import annotations

import re
from typing import Any


EXPLICIT_OPTOUT_RE = re.compile(
    r"(?:"
    r"\bstop\s+(?:contacting|emailing|e-mailing|messaging|texting|calling|writing\s+to|"
    r"sending|reaching\s+out(?:\s+to)?)\b"
    r"|\bstop\s+(?:all\s+)?(?:e-?mails?|messages?|texts?|calls?|contact|outreach|writing|these|those)\b"
    r"|\b(?:do\s+not|don't|dont|never)\s+(?:e-?mail|message|text|call|contact|write\s+to)\b"
    r"|\b(?:do\s+not|don't|dont|never)\s+send\s+(?:me\s+)?(?:any\s+)?(?:more\s+)?(?:e-?mails?|messages?)\b"
    r"|\bno\s+more\s+(?:e-?mails?|messages?|texts?|calls?|contact|outreach)\b"
    r"|\b(?:unsubscribe|opt\s+me\s+out|opt\s+out|leave\s+(?:me|us)\s+alone|remove\s+(?:me|us)|"
    r"take\s+(?:me|us)\s+off)\b"
    r"|\b(?:rather|prefer(?:\s+it)?(?:\s+if)?)\s+(?:that\s+)?you\s+(?:didn't|don't|did\s+not|do\s+not|not)\s+"
    r"(?:e-?mail|message|text|call|contact|write\s+to)\b"
    r"|(?:^|[.!?\n])\s*(?:ok(?:ay)?[,\s]+)?(?:please\s+|just\s+)?stop\s*[.!?]*\s*$"
    r")",
    re.I,
)

AMBIGUOUS_OPTOUT_RE = re.compile(
    r"(?:"
    r"\b(?:stop|quit|cease)\s+(?:it|that|this)\b"
    r"|\b(?:stop|quit|cease)\s+(?:asking|following\s+up|chasing|nagging)\b"
    r"|\b(?:maybe|might|perhaps|possibly|not\s+sure|thinking\s+about|considering|wondering)\b"
    r"[^.!?\n]*\b(?:stop|unsubscribe|opt\s+out|e-?mails?|messages?|contact)\b"
    r"|\b(?:fewer|less|reduce|slow\s+down|pause|hold\s+off|take\s+a\s+break\s+from)\b"
    r"[^.!?\n]*\b(?:e-?mails?|messages?|contact|outreach)\b"
    r"|\b(?:e-?mails?|messages?|contact|outreach)\b[^.!?\n]*\b(?:too\s+many|too\s+frequent|overwhelming)\b"
    r"|\b(?:stop|unsubscribe|opt\s+out)\s*\?\s*$"
    r")",
    re.I,
)

def _is_explicit_opt_out(text: str | None) -> bool:
    value = (text or "").replace("\u2019", "'")
    return bool(EXPLICIT_OPTOUT_RE.search(value))

def _is_ambiguous_opt_out(text: str | None) -> bool:
    value = (text or "").replace("\u2019", "'")
    if _is_explicit_opt_out(value):
        return False
    return bool(AMBIGUOUS_OPTOUT_RE.search(value))

TOOL_KIND_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("research_finding", "finding"), "research_finding"),
    (("stakeholder", "owner_question"), "owner_discovery_question"),
    (("pilot_order", "order"), "pilot_order"),
    (("status_update", "status"), "status_update"),
    (("pilot_terms", "terms"), "pilot_terms"),
    (("booking", "book_call"), "booking"),
    (("quote",), "quote"),
    (("message",), "message"),
    (("handoff",), "handoff"),
    (("report",), "owner_report"),
)

PROPOSAL_KINDS_WITH_CONTACT = {
    "message", "quote", "booking", "status_update", "pilot_order",
}

MODEL_RETRY_DELAY_SECONDS = (60, 300, 900, 3600)

MODEL_PROVIDER_BLOCKED_RETRY_SECONDS = 900

REJECTED_REPLY_MAX_RETRIES = 2

REJECTED_REPLY_TERMINAL_REASONS = {
    "duplicate_active_operation",
    "contact_opted_out",
    "contact_on_hold",
    "unverified_origin",
    "provenance_mismatch",
    "stale_lease",
    "control_version_changed",
}

class WorkItemInvalid(ValueError):
    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause

class WorkDeferred(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason

class FencedRun(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason

class CommandRejected(ValueError):
    """An owner command was authenticated but rejected by state/binding checks."""

def opp_id_from_work(work_payload: dict[str, Any]) -> str | None:
    return work_payload.get("opportunity_id")
