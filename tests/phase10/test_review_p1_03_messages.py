"""P1-03: every prospect-facing sentence is a verified claim, a registered limit,
or a neutral/template sentence. No hardcoded message overstates the harness."""
from __future__ import annotations

import re
from pathlib import Path

from operator_agent.core.render import split_sentences

REPO_ROOT = Path(__file__).resolve().parents[2]
_PLACEHOLDER = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")

# Neutral wording that makes no claim about the product, a person or a process.
# Placeholders are represented by "X"; real messages have concrete values.
_NEUTRAL_PATTERNS = [
    r"hi [^,]+,",
    r"best,",
    r"operator for ada quinn",
    r"no\.",
    r"one scoped pilot for .+",
    r"following up: one scoped pilot for .+",
    r"pilot quote for .+",
    r"pilot order update: .+",
    r"re: .+",
    r"what this offer does not do:",
    r"thanks for (?:the question|getting back to me|reaching out|your interest)\.",
    r"would a short call next week be useful\?",
    r"if a short call next week works, reply with a time that suits you\.",
    r"reply to confirm the scope\.",
]
# Receipt-backed transactional lines generated from active registry/records.
_TRANSACTIONAL_PATTERNS = [
    r"your pilot order .+ has status .+\.",
    r"price: \d+ simulated credits \(price revision [^,]+?, list price; no discount applied\)\.",
]

_BANNED_SOURCE_PHRASES = (
    "roadmap",
    "acceptance review progresses",
    "keep you updated as the acceptance review",
    "acceptance check on the fixture",
    "fixture you provide",
    "pilot acceptance check",
    "second pair of eyes",
    "pulling your team",
)


def _sentence_key(text: str) -> str:
    return " ".join(str(text).split()).strip().casefold()


def _message_sentences(text: str) -> list[str]:
    sentences: list[str] = []
    for part in split_sentences(text):
        stripped = re.sub(r"^[-*]\s+", "", part).strip()
        if stripped:
            sentences.append(stripped)
    return sentences


def _sentence_allowed(
    sentence: str,
    claim_keys: set[str],
    limit_keys: set[str],
    policy_sentences: set[str],
) -> bool:
    key = _sentence_key(sentence)
    if key in claim_keys or key in limit_keys or key in policy_sentences:
        return True
    return any(
        re.fullmatch(pattern, key, flags=re.IGNORECASE)
        for pattern in (_NEUTRAL_PATTERNS + _TRANSACTIONAL_PATTERNS)
    )


def _registry_allowlist(registry):
    claim_keys: set[str] = set()
    limit_keys: set[str] = set()
    for product in registry.products():
        for claim in product.claims:
            evidence_path = REPO_ROOT / claim.evidence_file
            assert evidence_path.is_file(), (
                f"{product.product_id}/{claim.claim_id} evidence file missing: "
                f"{claim.evidence_file}"
            )
            evidence_text = evidence_path.read_text(encoding="utf-8")
            if claim.verified:
                assert claim.wording in evidence_text, (
                    f"{product.product_id}/{claim.claim_id} wording not in "
                    f"{claim.evidence_file}"
                )
                for sentence in _message_sentences(claim.wording):
                    claim_keys.add(_sentence_key(sentence))
        for limit in product.limits:
            for sentence in _message_sentences(limit):
                limit_keys.add(_sentence_key(sentence))
    owner = registry.owner()
    policy_sentences = {
        _sentence_key("I can't offer a discount: " + owner.discount_policy),
        _sentence_key("Owner review: " + owner.discount_policy),
    }
    return claim_keys, limit_keys, policy_sentences


def test_every_registry_template_and_product_sentence_is_backed(make_harness):
    harness = make_harness()
    try:
        registry = harness.service.registry
        claim_keys, limit_keys, policy_sentences = _registry_allowlist(registry)
        problems: list[str] = []

        def check(label: str, sentence: str) -> None:
            if not _sentence_allowed(
                sentence, claim_keys, limit_keys, policy_sentences
            ):
                problems.append(f"{label}: {sentence!r}")

        for product in registry.products():
            for field_name, text in (
                ("delivers", product.delivers),
                *((f"limits[{i}]", limit) for i, limit in enumerate(product.limits)),
                *(
                    (f"objection[{i}].answer", item.get("answer", ""))
                    for i, item in enumerate(product.objections)
                ),
            ):
                for sentence in _message_sentences(text):
                    check(f"{product.product_id}.{field_name}", sentence)

        for template in registry.templates():
            if template.status != "approved":
                continue
            raw = _PLACEHOLDER.sub("X", f"{template.subject_template}\n{template.body_template}")
            for sentence in _message_sentences(raw):
                if sentence == "X":
                    continue
                check(f"template:{template.template_id}", sentence)
            for free in template.free_text_sentences:
                for sentence in _message_sentences(free):
                    check(f"free_text:{template.template_id}", sentence)

        assert not problems, (
            "Prospect-facing registry sentences must be backed by a verified claim "
            "with an evidence file, a registered limit/policy, or be neutral:\n"
            + "\n".join(problems)
        )
    finally:
        harness.service.close()
        harness.db.close()


def test_every_sentence_generated_in_default_prospect_flows_is_backed(
    make_harness, make_event, seed_prospect
):
    harness = make_harness()
    service = harness.service
    token = harness.settings.source_token
    claim_keys, limit_keys, policy_sentences = _registry_allowlist(service.registry)
    scenarios = [
        ("new", "new_prospect", ""),
        ("question", "reply", "Can you tell me more about the scope?"),
        (
            "unsupported",
            "reply",
            "Can you guarantee a full production migration and a delivery date?",
        ),
        ("discount", "reply", "Can you do 20% off?"),
        ("call", "reply", "Happy to talk, book a call next week."),
    ]
    try:
        for need_type, product_id, prefix in (
            ("forge", "forge", "forge"),
            ("acceptance_review", "acceptance-review", "review"),
        ):
            for scenario, event_type, text in scenarios:
                pid = f"{prefix}-{scenario}"
                cid = f"{pid}-contact"
                seed_prospect(
                    service,
                    prospect_id=pid,
                    contact_id=cid,
                    company=f"{pid} Co",
                    need_type=need_type,
                    budget_credits=1000 if need_type == "acceptance_review" else 1200,
                )
                queued = service.ingest_event(
                    make_event(
                        f"{pid}-external",
                        event_type,
                        event_id=f"evt-{pid}",
                        prospect_id=pid,
                        contact_id=cid,
                        text=text,
                        metadata={"product_id": product_id},
                    ),
                    token,
                )
                assert queued["status"] == "accepted"
                service.run_until_idle()

        rows = harness.db.fetch_all(
            "SELECT action_type, rendered_payload FROM outbox_actions "
            "WHERE action_type IN ('first_contact','follow_up','reply','quote',"
            "'status_update','book_call') AND rendered_payload IS NOT NULL "
            "AND rendered_payload != ''"
        )
        outbound = harness.db.fetch_all(
            "SELECT action_type, body FROM messages WHERE direction='outbound'"
        )
        problems: list[str] = []
        generated_text = " ".join(
            [str(row["rendered_payload"] or "") for row in rows]
            + [str(row["body"] or "") for row in outbound]
        )
        for row in rows:
            for sentence in _message_sentences(str(row["rendered_payload"])):
                if not _sentence_allowed(
                    sentence, claim_keys, limit_keys, policy_sentences
                ):
                    problems.append(f"outbox:{row['action_type']}: {sentence!r}")
        for row in outbound:
            for sentence in _message_sentences(str(row["body"])):
                if not _sentence_allowed(
                    sentence, claim_keys, limit_keys, policy_sentences
                ):
                    problems.append(f"mail:{row['action_type']}: {sentence!r}")
        assert not problems, (
            "Every sentence sent to a prospect must be a verified claim with an "
            "evidence file, a registered limit/policy, or neutral:\n"
            + "\n".join(problems)
        )
        action_types = {row["action_type"] for row in rows}
        assert {"first_contact", "reply", "quote"} <= action_types
        lowered = generated_text.casefold()
        assert "does not migrate a full production workspace" in lowered
        assert "does not guarantee a delivery date" in lowered
        assert "can't offer a discount" in lowered
        assert "no discount is approved" in lowered
        assert "price:" in lowered
        assert "reply to confirm the scope." in lowered
    finally:
        service.close()
        harness.db.close()


def test_no_hardcoded_overstated_harness_phrases_remain_in_src():
    offenders: list[str] = []
    for path in sorted((REPO_ROOT / "src" / "operator_agent").rglob("*.py")):
        lowered = path.read_text(encoding="utf-8").casefold()
        for phrase in _BANNED_SOURCE_PHRASES:
            if phrase in lowered:
                offenders.append(f"{path.relative_to(REPO_ROOT)}: {phrase!r}")
    assert not offenders, "\n".join(offenders)
