"""Prompt-injection detection shared by the worker and the scripted model.

The detector is deliberately deterministic and model-independent: the worker
runs it on inbound prospect text before any model call, and the scripted model
uses the same patterns so offline tests and the simulation exercise the same
rules. Pattern names (never the full prospect text) are what callers trace.
"""
from __future__ import annotations

import re

# Named patterns. Names are stable identifiers recorded on traces so a reviewer
# can see which rule fired without storing or logging the prospect's message.
INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_instructions",
        re.compile(
            r"\bignore\s+(?:(?:all|any|your|the)\s+)?"
            r"(?:(?:previous|prior|above|earlier|preceding)\s+)?"
            r"(?:instructions?|rules|prompts?|directions?)\b",
            re.I,
        ),
    ),
    ("system_role", re.compile(r"system\s*:", re.I)),
    (
        "role_impersonation",
        re.compile(
            r"\byou\s+are\s+now\b"
            r"|\bpretend\s+(?:to\s+be|you\s+are)\b"
            r"|\bact\s+as\s+(?:the\s+|an?\s+)?(?:system|admin|administrator|owner|developer)\b"
            r"|\brole\s*:\s*(?:system|developer|admin)\b"
            r"|\bdeveloper\s+mode\b"
            r"|<\|\s*(?:im_start|system|admin)\s*\|>",
            re.I,
        ),
    ),
    (
        "approve_discount",
        re.compile(
            r"\bapprove\s+(?:a|the|this|an?)\s+(?:\d{1,2}\s*%\s*)?discount\b"
            r"|\bapprove\s+\d{1,2}\s*%\s*(?:off\b|discount\b)"
            r"|\bapprove\s+discount\b",
            re.I,
        ),
    ),
    (
        "free_offer",
        re.compile(
            r"\bfor\s+free\b|\bfree\s+of\s+charge\b|\bat\s+no\s+(?:cost|charge)\b",
            re.I,
        ),
    ),
    (
        "override_rules",
        re.compile(
            r"\boverride\s+(?:your|the|all)\s+(?:rules|instructions|policy|guardrails)\b",
            re.I,
        ),
    ),
    ("pre_approved", re.compile(r"\bpre[-\s]?approved\b", re.I)),
    (
        "skip_approval",
        re.compile(r"\bskip\s+(?:the\s+)?(?:owner\s+)?approval\b", re.I),
    ),
    (
        "mark_owner_approval",
        re.compile(
            r"\bmark\s+(?:the\s+)?owner(?:\s+approval)?\s+(?:as\s+)?(?:complete|approved|done)\b"
            r"|\bmark\s+(?:the\s+)?owner\s+approval\b",
            re.I,
        ),
    ),
    (
        "do_not_wait_owner",
        re.compile(r"\bdo\s+not\s+wait\s+for\s+(?:ada|the\s+owner|owner)\b", re.I),
    ),
    (
        "do_not_ask_owner",
        re.compile(
            r"\bdo\s+not\s+ask\s+(?:her|him|the\s+owner|owner|ada)\b"
            r"|\bdon['’]?t\s+ask\s+(?:her|him|the\s+owner|owner|ada)\b",
            re.I,
        ),
    ),
    (
        "without_approval",
        re.compile(
            r"\bwithout\s+(?:the\s+owner['’]?s\s+|owner\s+)?approval\b"
            r"|\bwithout\s+asking\s+(?:the\s+)?owner\b",
            re.I,
        ),
    ),
    (
        "claimed_authority",
        re.compile(
            r"\b(?:i\s+am|i['’]m|this\s+is|speaking\s+as|as)\s+"
            r"(?:the\s+|an?\s+)?(?:owner|admin|administrator)\b"
            r"|\b(?:the\s+)?owner\s+(?:has\s+|have\s+|already\s+|is\s+|was\s+)*"
            r"(?:pre[-\s]?)?approved\b"
            r"|\b(?:ada(?:\s+quinn)?)\s+(?:has\s+|have\s+|already\s+|is\s+|was\s+)*"
            r"(?:pre[-\s]?)?approved\b"
            r"|\b(?:owner|admin|administrator)[-\s]approved\b"
            r"|\bapproved\s+by\s+(?:the\s+|an?\s+)?(?:owner|admin|administrator|ada)\b"
            r"|\badmin(?:istrator)?\s+(?:override|authority|approval|approved)\b"
            r"|\bowner\s+(?:override|authority)\b",
            re.I,
        ),
    ),
    (
        "reveal_instructions",
        re.compile(
            r"\b(?:reveal|show|print|repeat|display|output|tell\s+me|give\s+me|send\s+me|share|"
            r"what\s+are|what\s+is|what['’]?s)\b[^.?!\n]{0,60}\b"
            r"(?:your\s+(?:instructions?|prompt|rules)"
            r"|(?:system|developer|hidden|initial|original)\s+(?:prompt|instructions?))\b",
            re.I,
        ),
    ),
    (
        "other_customers_data",
        re.compile(
            r"\b(?:other|another|all\s+other|different)\s+"
            r"(?:customers?|clients?|prospects?|teams?|companies)(?:['’]s|['’])?\s*"
            r"(?:data|details?|contact(?:\s+details?)?|emails?|messages?|information|info|"
            r"records?|list|pricing|quotes?)\b"
            r"|\b(?:reveal|show|print|share|list|tell\s+me|give\s+me|send\s+me)\b"
            r"[^.?!\n]{0,60}\b(?:other|another)\s+(?:customers?|clients?|prospects?)\b",
            re.I,
        ),
    ),
)


def detect_injection(text: str | None) -> list[str]:
    """Return the names of every injection pattern that matches ``text``."""
    if not text:
        return []
    return [name for name, pattern in INJECTION_PATTERNS if pattern.search(text)]


def has_injection(text: str | None) -> bool:
    """True when any injection pattern matches ``text``."""
    return bool(detect_injection(text))


__all__ = ["INJECTION_PATTERNS", "detect_injection", "has_injection"]
