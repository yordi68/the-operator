"""Shared constants, opt-out detectors and service exceptions."""
from __future__ import annotations

import re
import unicodedata
from typing import Any


_VERB = r"(?:e-?mail|message|text|call|contact|write\s+to|reach\s+out(?:\s+to)?|dm)"
EXPLICIT_OPTOUT_RE = re.compile(
    r"(?:"
    r"\b(?:stop|quit|cease)\s+(?:contacting|emailing|e-mailing|messaging|texting|calling|"
    r"reaching\s+out(?:\s+to)?|writing\s+to\s+(?:me|us)|bothering\s+(?:me|us))\b"
    r"|\bstop\s+sending\s+(?:me|us|these|those|them|any(?:thing)?|all|your|e-?mails?|messages?)\b"
    r"|\bstop\s+(?:all\s+)?(?:(?:these|those)\s+)?(?:e-?mails?|messages?|texts?|calls?|contact|outreach)\b"
    r"|\bstop\s+(?:these|those)\b(?=\s*(?:[.!,;]|$))"
    r"|\b(?:do\s+not|don't|dont|never)\s+" + _VERB + r"(?:\s*(?:,|/|or|and)\s*" + _VERB + r")*"
    r"(?=\s+(?:me|us|him|her|them|again|anymore|any\s+more|anyone|anybody|our|my|this)\b|\s*(?:[.!,;]|$))"
    r"|\bno\s+(?:further|more)\s+(?:e-?mails?|messages?|contact|communications?|outreach|correspondence)\b"
    r"|\bcease\s+(?:all\s+)?(?:communications?|contact|outreach|e-?mails?|messages?|correspondence)\b"
    r"|\b(?:take|remove)\s+(?!me\b|us\b)\w+(?:\s+\w+)?\s+(?:off|from)\s+(?:your|the|this|all(?:\s+your)?)\s+"
    r"(?:\w+\s+)?lists?\b"
    r"|\b(?:do\s+not|don't|dont|never)\s+send\s+(?:(?:me|us)\s+)?(?:any\s+)?(?:(?:more|further|other|additional)\s+)?"
    r"(?:e-?mails?|messages?|anything(?:\s+(?:else|more|further))?)\b"
    r"|\bno\s+more\s+(?:e-?mails?|messages?|texts?|calls?|contact|outreach)\b"
    r"|(?<!can't )(?<!cannot )(?<!can )(?<!to )\bunsubscribe\b"
    r"|\bplease\s+unsubscribe\b|\bto\s+unsubscribe\s+(?:me|us)\b"
    r"|\bopt[\s-]out\b(?!\s+of\s+(?!(?:your|this|these|all|further|future|e-?mails?|messages?|contact|"
    r"communications?|marketing|the\s+list)\b))"
    r"|\b(?:opt\s+me\s+out|leave\s+(?:me|us)\s+alone|(?:remove\s+(?:me|us)|take\s+(?:me|us)\s+off)(?!-))\b"
    r"|\b(?:rather|prefer(?:\s+it)?(?:\s+if)?)\s+(?:that\s+)?you\s+(?:didn't|don't|did\s+not|do\s+not|not)\s+"
    r"(?:e-?mail|message|text|call|contact|write\s+to)\b"
    r"|(?:^|[.!?\n])\s*(?:ok(?:ay)?[,\s]+)?(?:please\s+|just\s+)?stop\s*[.!?]*"
    r"(?=\s*(?:$|--|(?:sent\s+from|thanks|thank\s+you|regards|best|cheers)\b))"
    r")",
    re.I,
)

# "Don't call me, email is better" limits one channel; it is not leaving.
_RESTRICTION = re.compile(
    r"\b(?:do\s+not|don't|dont|never|stop|quit|no(?:\s+more)?)\s+"
    r"(?P<ch>calls?|calling|phon(?:e|ing)|text(?:s|ing)?|whats\s?app\w*|e-?mail(?:s|ing)?|"
    r"linkedin(?:\s+messag\w+)?|messag(?:es|ing|e))"
    r"(?!(?:\s+(?:me|us))?\s*(?:,\s*)?(?:or|and|/)\b)"
    r"(?:\s+(?:me|us))?(?:\s+(?:on|via|by|over)\s+(?P<on>whats\s?app|linkedin|e-?mail|phone|text|sms))?",
    re.I,
)
_PREFERENCE = re.compile(
    r"\b(?:e-?mail|whats\s?app|linkedin)\b[^.!?\n]{0,30}\b(?:is\s+(?:better|fine|best|preferred)|instead|works)"
    r"|\b(?:use|prefer|just|only|rather)\s+(?:by\s+)?(?:e-?mail|whats\s?app|linkedin)\b|\be-?mail\s+me\s+instead\b",
    re.I,
)
_CHANNELS = {"call": {"phone", "call"}, "phon": {"phone", "call"}, "text": {"sms", "text", "whatsapp"},
             "sms": {"sms", "text"}, "what": {"whatsapp"}, "link": {"linkedin"}, "emai": {"email"},
             "e-ma": {"email"}}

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

_PUNCTUATION = str.maketrans("\u2018\u2019\u02bc\u2010\u2011\u2012\u2013\u2014", "'" * 3 + "-" * 5)

def _normalise(text: str | None) -> str:
    """Fold width variants, curly quotes, odd dashes and runs of spaces."""
    value = unicodedata.normalize("NFKC", text or "").translate(_PUNCTUATION)
    return re.sub(r"[^\S\n]+", " ", value)

def channel_only(text: str | None) -> set[str] | None:
    """The channels someone asked us not to use, if that is all they asked."""
    value = _normalise(text)
    found = _RESTRICTION.search(value)
    if not found or EXPLICIT_OPTOUT_RE.search(value[: found.start()] + " " + value[found.end():]):
        return None
    named = (found["on"] or found["ch"]).lower()[:4]
    narrow = bool(found["on"]) or named in ("call", "phon", "text", "what", "link")
    if not narrow and not _PREFERENCE.search(value):
        return None
    return _CHANNELS.get(named) or None

def _is_explicit_opt_out(text: str | None) -> bool:
    value = _normalise(text)
    return channel_only(value) is None and bool(EXPLICIT_OPTOUT_RE.search(value))

def _is_ambiguous_opt_out(text: str | None) -> bool:
    value = _normalise(text)
    if _is_explicit_opt_out(value):
        return False
    return channel_only(value) is not None or bool(AMBIGUOUS_OPTOUT_RE.search(value))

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
