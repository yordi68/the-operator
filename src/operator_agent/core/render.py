"""Deterministic rendering of approved templates, claims and commercial terms."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from ..contracts.registry import InstructionTemplate, ProductEntry, EvidenceClaim


class ClaimBlocked(ValueError):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


_NEGATIONS = ("not ", "no ", "never ", "cannot ", "can't ", "doesn't ", "does not ", "isn't ", "without ", "won't ")

_FORBIDDEN_FREE_CLAIM_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bguarantee(?:s|d)?\b", re.I), "delivery guarantee claim"),
    (re.compile(r"\bfull production migration\b", re.I), "full production migration claim"),
    (re.compile(r"\bmigrate (?:your|the) full (?:production )?workspace\b", re.I), "full production migration claim"),
    (re.compile(r"\bmigrate full (?:production )?\b", re.I), "full production migration claim"),
    (re.compile(r"\b(?:100%|fully) migrat", re.I), "full production migration claim"),
    (re.compile(r"\b\d{1,2}\s*%\s*off\b", re.I), "discount claim"),
    (re.compile(r"\bdelivery date (?:is )?(?:guaranteed|promised)\b", re.I), "delivery guarantee claim"),
]


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")


def _sentence_key(text: str) -> str:
    return " ".join(str(text or "").split()).strip().casefold()


def split_sentences(text: str | None) -> list[str]:
    """Split free text into non-empty sentences, preserving their wording."""
    return [part.strip() for part in _SENTENCE_SPLIT_RE.split(str(text or "").strip()) if part.strip()]


def _template_literal_sentences(template: InstructionTemplate | None) -> list[str]:
    if template is None or template.status != "approved":
        return []
    raw = f"{template.subject_template or ''}\n{template.body_template or ''}"
    raw = _PLACEHOLDER_RE.sub("\n", raw)
    return split_sentences(raw)


def approved_free_text_sentences(
    product: ProductEntry | None,
    template: InstructionTemplate | None = None,
    extra_template_sentences: list[str] | None = None,
) -> set[str]:
    """Sentences that may be sent without per-action approval.

    Only verified registered claim wording and approved template text count.
    """
    allowed: set[str] = set()
    if product is not None:
        for claim in product.claims:
            if claim.verified:
                for sentence in split_sentences(claim.wording):
                    allowed.add(_sentence_key(sentence))
    if template is not None and template.status == "approved":
        for sentence in template.free_text_sentences:
            for part in split_sentences(sentence):
                allowed.add(_sentence_key(part))
        for sentence in _template_literal_sentences(template):
            allowed.add(_sentence_key(sentence))
    for sentence in extra_template_sentences or []:
        for part in split_sentences(sentence):
            allowed.add(_sentence_key(part))
    return allowed


def unapproved_free_text_sentences(
    free_text: str | None,
    product: ProductEntry | None,
    template: InstructionTemplate | None = None,
    extra_template_sentences: list[str] | None = None,
) -> list[str]:
    allowed = approved_free_text_sentences(product, template, extra_template_sentences)
    return [
        sentence
        for sentence in split_sentences(free_text)
        if _sentence_key(sentence) not in allowed
    ]


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def payload_hash(payload: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# "does not include a full production migration or a guaranteed delivery date":
# the negation also covers the second limit. Deliberately limited to these two.
_NEGATED_LIMIT_PAIR = re.compile(
    r"\b(?:not|no|never)\s+(?:(?:include|offer|promise|cover|provide)s?\s+)?(?:an?\s+|any\s+)?"
    r"(?:full production migration|(?:guaranteed delivery date|delivery[- ]date guarantee))"
    r"\s+(?:or|nor)\s+(?:an?\s+|any\s+)?(?:delivery[- ]date\s+)?$"
)


def _negated(text: str, start: int) -> bool:
    window = text[max(0, start - 32):start].lower()
    if any(neg in window for neg in _NEGATIONS):
        return True
    return bool(_NEGATED_LIMIT_PAIR.search(text[max(0, start - 100):start].lower()))


def validate_free_text_claims(free_text: str) -> None:
    for pattern, label in _FORBIDDEN_FREE_CLAIM_PATTERNS:
        for match in pattern.finditer(free_text or ""):
            if not _negated(free_text, match.start()):
                raise ClaimBlocked("unsupported_claim_in_free_text", f"{label}: {match.group(0)!r}")
    lowered = (free_text or "").lower()
    if re.search(r"\bwe (?:can|will) (?:do|offer) (?:a )?discount\b", lowered):
        raise ClaimBlocked("unsupported_discount_claim", "free text promises a discount")


def claim_block(product: ProductEntry | None, claim_refs: list[str]) -> tuple[str, list[EvidenceClaim]]:
    if not claim_refs:
        return "", []
    if product is None:
        raise ClaimBlocked("unknown_product", "claim references require an active product")
    claims: list[EvidenceClaim] = []
    for ref in claim_refs:
        claim = product.claim(ref)
        if claim is None:
            raise ClaimBlocked("unknown_claim_ref", f"claim {ref!r} is not registered for {product.product_id}")
        if not claim.verified:
            raise ClaimBlocked("unverified_claim", f"claim {ref!r} has no verified evidence")
        if claim.scope not in {"pilot", "offer", "review"}:
            raise ClaimBlocked("claim_scope_mismatch", f"claim {ref!r} scope {claim.scope!r} not applicable")
        claims.append(claim)
    return "\n".join(f"- {c.wording}" for c in claims), claims


def render_message(
    *,
    template: InstructionTemplate,
    product: ProductEntry | None,
    contact_name: str,
    company: str,
    free_text: str,
    claim_refs: list[str],
    price_credits: int | None = None,
    price_revision_id: str | None = None,
    order_id: str | None = None,
    status: str | None = None,
    subject_context: str | None = None,
) -> dict[str, Any]:
    if template.status != "approved":
        raise ClaimBlocked("template_not_approved", f"template {template.template_id} is {template.status}")
    validate_free_text_claims(free_text)
    block, claims = claim_block(product, claim_refs)
    limits_block = "\n".join(f"- {limit}" for limit in (product.limits if product else []))
    price_line = ""
    if price_credits is not None:
        price_line = (
            f"Price: {price_credits} simulated credits "
            f"(price revision {price_revision_id or 'current'}, list price; no discount applied)."
        )
    first_name = (contact_name or "there").split()[0]
    fields = {
        "first_name": first_name,
        "company": company,
        "free_text": free_text or "",
        "claim_block": block,
        "limits_block": limits_block,
        "price_line": price_line,
        "price_credits": str(price_credits or ""),
        "price_revision_id": price_revision_id or "",
        "order_id": order_id or "",
        "status": status or "",
        "subject": subject_context or "your note",
        "product_name": product.name if product else "",
    }
    try:
        subject = template.subject_template.format(**fields)
        body = template.body_template.format(**fields)
    except KeyError as exc:  # pragma: no cover - template validation protection
        raise ClaimBlocked("template_slot_error", f"template uses unknown slot {exc}") from exc
    return {
        "subject": subject.strip(),
        "body": body.strip(),
        "claim_ids": [c.claim_id for c in claims],
        "claim_wording": [c.wording for c in claims],
        "evidence_files": [c.evidence_file for c in claims],
    }


def render_payload_for_action(
    action_type: str,
    *,
    template: InstructionTemplate | None,
    product: ProductEntry | None,
    contact_name: str,
    company: str,
    free_text: str,
    claim_refs: list[str],
    price_credits: int | None,
    price_revision_id: str | None,
    order_id: str | None,
    status: str | None,
    subject_context: str | None,
) -> dict[str, Any]:
    if template is not None:
        return render_message(
            template=template,
            product=product,
            contact_name=contact_name,
            company=company,
            free_text=free_text,
            claim_refs=claim_refs,
            price_credits=price_credits,
            price_revision_id=price_revision_id,
            order_id=order_id,
            status=status,
            subject_context=subject_context,
        )
    return {
        "subject": "",
        "body": (free_text or "").strip(),
        "claim_ids": list(claim_refs),
        "claim_wording": [],
        "evidence_files": [],
    }
