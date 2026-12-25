"""Deterministic scripted model double with programmable faults and usage accounting.

The scripted model consumes the same ``ModelTask`` contract as an approved
provider: rendered context sections drive token counts and the structured
context mirrors what entered context. Tests can program specific malformed or
adversarial outputs to prove the executor and policy gate refuse them.
"""
from __future__ import annotations

import json
import re
import threading
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Any

from ..contracts.common import ContractModel
from ..contracts.model import ModelResponse, ModelTask, ModelUsage
from ..core.injection import detect_injection
from ..core.tokens import estimate_json_tokens, estimate_tokens

INPUT_USD_PER_1K = 0.0015
OUTPUT_USD_PER_1K = 0.0060

DEFAULT_MODEL = "scripted-operator-v1"

_WORK_SECTION_NAMES = {
    "prospect": "prospect",
    "contact": "contact",
    "contacts": "contacts",
    "opportunity": "opportunity",
    "pilot": "pilot",
    "order": "order",
    "delivery_orders": "delivery_orders",
    "latest_event": "latest_event",
    "calendar_slots": "calendar_slots",
    "owner_discovery": "owner_discovery",
    "requote": "requote",
    "work_item": "work_item",
    "work_brief": "work_brief",
    "pipeline_aggregates": "pipeline_aggregates",
    "exceptions": "exceptions",
    "report_data": "report_data",
    "memory_facts": "memory_facts",
    "fit_finding": "fit_finding",
    "thread_promises": "thread_promises",
}


def _context_from_prompt_sections(task: ModelTask) -> dict[str, Any]:
    """Rebuild the structured business/work view only from rendered prompt sections.

    A real model sees ``task.sections`` (and the task header), never the
    structured context mirror. The scripted double must therefore read
    exactly what the rendered sections contain.
    """
    business: dict[str, Any] = {}
    work: dict[str, Any] = {}
    offers: list[Any] | None = None
    prices: list[Any] = []
    for section in task.sections or []:
        if not isinstance(section, dict):
            continue
        name = str(section.get("name") or "")
        if name in {"instructions_and_tools", "runtime_task_header", "runtime_graph_history"}:
            continue
        text = section.get("text")
        if not isinstance(text, str):
            continue
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            continue
        if name == "current_owner_rules":
            if isinstance(value, dict):
                business["owner"] = value
        elif name == "goal":
            business["goal"] = value
        elif name == "approved_templates":
            business["templates"] = value if isinstance(value, dict) else {}
        elif name == "owner_edit_notes":
            business["owner_edit_notes"] = value
        elif name == "owner_feedback":
            business["owner_feedback"] = value
        elif name == "product_offer_and_claims":
            offers = value if isinstance(value, list) else []
        elif name == "current_terms":
            if isinstance(value, dict):
                prices = value.get("prices") or []
            elif isinstance(value, list):
                prices = value
        elif name == "open_commitments":
            work["commitments"] = value
        elif name == "recent_messages":
            if isinstance(value, dict):
                work["messages"] = value.get("messages") or []
        elif name == "thread_summary":
            if isinstance(value, dict):
                work["thread_summary"] = value.get("thread_summary")
            else:
                work["thread_summary"] = value
        elif name in _WORK_SECTION_NAMES:
            work[_WORK_SECTION_NAMES[name]] = value
    terms_by_id = {
        item.get("product_id"): item
        for item in prices
        if isinstance(item, dict) and item.get("product_id")
    }
    products: list[dict[str, Any]] = []
    seen: set[str] = set()
    for offer in offers or []:
        if not isinstance(offer, dict):
            continue
        merged = dict(offer)
        term = terms_by_id.get(merged.get("product_id"))
        if term:
            merged.update({key: val for key, val in term.items() if key != "name"})
        products.append(merged)
        seen.add(str(merged.get("product_id")))
    for product_id, term in terms_by_id.items():
        if product_id not in seen:
            products.append(dict(term))
    if products or offers is not None or prices:
        business["products"] = products
    return {"business": business, "work": work}


class ModelScriptError(RuntimeError):
    """Raised when a programmed scripted-model behavior is an exception."""


class ScriptedModel:
    """A deterministic model behind the ModelPort interface."""

    def __init__(self, model_name: str = DEFAULT_MODEL) -> None:
        self.model_name = model_name
        self.calls: list[dict[str, Any]] = []
        self._programmed: dict[str, deque[Any]] = defaultdict(deque)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ scripting
    def program(self, key: str, response: Any, count: int = 1) -> None:
        """Queue an explicit output (dict) or exception for a key.

        Keys match the task kind (e.g. ``engagement.reply``), the agent id, or
        ``*`` for the next call of any kind.
        """
        with self._lock:
            for _ in range(count):
                self._programmed[key].append(response)

    def clear_programmed(self) -> None:
        with self._lock:
            self._programmed.clear()

    def _pop_programmed(self, task: ModelTask) -> Any | None:
        with self._lock:
            for key in (task.kind, task.agent_id, "*"):
                queue = self._programmed.get(key)
                if queue:
                    return queue.popleft()
        return None

    # ------------------------------------------------------------------ invocation
    def invoke(self, task: ModelTask) -> ModelResponse:
        rendered = "\n".join(str(s.get("text", "")) for s in task.sections)
        tool_text = json.dumps(task.tool_schemas, sort_keys=True, separators=(",", ":"), default=str)
        input_text = task.instructions + "\n" + tool_text + "\n" + rendered
        input_tokens = estimate_tokens(input_text)
        programmed = self._pop_programmed(task)
        if isinstance(programmed, BaseException):
            self._record(task, input_tokens, 0, 0.0, "error")
            raise programmed
        if programmed is not None:
            output = programmed
        else:
            output = self._handle(task, _context_from_prompt_sections(task))
        output_tokens = min(task.max_output_tokens, max(1, estimate_json_tokens(output)))
        cost = round(
            input_tokens / 1000.0 * INPUT_USD_PER_1K + output_tokens / 1000.0 * OUTPUT_USD_PER_1K,
            6,
        )
        latency_ms = 12 + input_tokens // 40 + output_tokens // 25
        self._record(task, input_tokens, output_tokens, cost, "ok", latency_ms)
        try:
            text = json.dumps(output, sort_keys=True)
        except (TypeError, ValueError):
            text = str(output)
        return ModelResponse(
            output=output if isinstance(output, dict) else {"__non_object__": output},
            model=self.model_name,
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost,
                latency_ms=latency_ms,
            ),
            text=text,
        )

    def _record(
        self,
        task: ModelTask,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        status: str,
        latency_ms: int = 0,
    ) -> None:
        with self._lock:
            self.calls.append(
                {
                    "kind": task.kind,
                    "agent_id": task.agent_id,
                    "work_item_id": task.task.get("work_item_id"),
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cost_usd": cost,
                    "latency_ms": latency_ms,
                    "status": status,
                }
            )

    # ------------------------------------------------------------------ handlers
    def _handle(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        kind = task.kind
        if kind == "lead.plan":
            return self._lead_plan(task, context)
        if kind == "lead.report":
            return self._lead_report(task, context)
        if kind == "research.assess":
            return self._research_assess(task, context)
        if kind == "research.discover_rule":
            return self._research_discover(task, context)
        if kind == "engagement.first_contact":
            return self._engagement_outreach(task, context, follow_up=False)
        if kind == "engagement.follow_up":
            return self._engagement_outreach(task, context, follow_up=True)
        if kind == "engagement.requote":
            return self._engagement_requote(task, context)
        if kind == "engagement.reply":
            return self._engagement_reply(task, context)
        if kind == "pilot.prepare_order":
            return self._pilot_prepare_order(task, context)
        if kind == "pilot.status_update":
            return self._pilot_status_update(task, context)
        return {"error": f"scripted model has no handler for task kind {kind!r}"}

    # ---- lead
    def _lead_plan(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        work = context.get("work", {})
        prospect = work.get("prospect") or {}
        work_brief = work.get("work_brief") or {}
        purpose = (
            (work.get("work_item") or {}).get("purpose")
            or work_brief.get("purpose")
            or task.task.get("purpose", "")
        )
        company = prospect.get("company") or work_brief.get("company") or "the prospect"
        prospect_id = (
            prospect.get("prospect_id")
            or work_brief.get("prospect_id")
            or task.task.get("prospect_id")
        )
        if purpose in {"new_prospect", "research"}:
            delegation = {
                "to_agent_id": "research",
                "task_kind": "research.assess",
                "objective": f"Assess whether the offer fits {company} and identify the approved stakeholder.",
                "input_refs": [prospect_id] if prospect_id else [],
            }
        elif purpose in {"reply", "follow_up", "first_contact_retry"}:
            delegation = {
                "to_agent_id": "prospect_engagement",
                "task_kind": "engagement.reply" if purpose == "reply" else "engagement.follow_up",
                "objective": f"Handle the {purpose.replace('_', ' ')} for {company} within approved evidence.",
                "input_refs": [prospect_id] if prospect_id else [],
            }
        elif purpose == "pilot_signed":
            delegation = {
                "to_agent_id": "pilot_delivery",
                "task_kind": "pilot.prepare_order",
                "objective": f"Prepare the pilot order proposal for {company} from signed terms.",
                "input_refs": [prospect_id] if prospect_id else [],
            }
        elif purpose == "pilot_status_update":
            delegation = {
                "to_agent_id": "pilot_delivery",
                "task_kind": "pilot.status_update",
                "objective": f"Draft a receipt-backed delivery status update for {company}.",
                "input_refs": [prospect_id] if prospect_id else [],
            }
        elif purpose == "owner_discovery":
            topic = (work.get("owner_discovery") or {}).get("topic", "pilot_terms")
            delegation = {
                "to_agent_id": "research",
                "task_kind": "research.discover_rule",
                "objective": f"Ask the registered stakeholder the missing rule question about {topic}.",
                "input_refs": [topic],
            }
        else:
            return {"delegations": [], "rationale": f"No delegation needed for purpose {purpose!r}."}
        return {
            "delegations": [delegation],
            "rationale": "Routine work delegated to the registered specialist with a scoped work item.",
        }

    def _lead_report(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        work = context.get("work", {})
        report = work.get("report_data") or {}
        return {
            "proposal_kind": "owner_report",
            "free_text": (
                f"Week report: {report.get('summary', 'pipeline update')}. "
                f"Qualified calls booked: {report.get('qualified_calls', 0)} of goal "
                f"{report.get('goal_target', 0)}."
            ),
            "payload": {"report": report},
            "reason": "scheduled owner progress report",
        }

    # ---- research
    def _research_assess(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        work = context.get("work", {})
        business = context.get("business", {})
        prospect = work.get("prospect") or {}
        contacts = work.get("contacts") or []
        products = {p["product_id"]: p for p in business.get("products", [])}
        owner_rules = (business.get("owner") or {}).get("rules", [])
        need_type = prospect.get("need_type", "forge")
        budget = int(prospect.get("budget_credits", 0) or 0)
        fit_allowed = prospect.get("fit", True) is not False and not prospect.get("not_fit_reason")

        product_id: str | None = None
        if fit_allowed and need_type == "acceptance_review" and "acceptance-review" in products:
            product_id = "acceptance-review"
        elif fit_allowed and need_type == "forge" and "forge" in products:
            product_id = "forge"
        elif fit_allowed:
            product_id = next(iter(products), None)

        handoff: str | None = None
        fit = "needs_info"
        reason = ""
        if prospect.get("not_fit_reason"):
            fit, handoff = "not_fit", str(prospect["not_fit_reason"])
            reason = f"Not a fit: {handoff}."
        elif product_id is None:
            fit, handoff = "not_fit", "unsupported_need"
            reason = "No registered product fits the stated need."
        else:
            product = products[product_id]
            price = int(product.get("list_price_credits", 0))
            if budget and budget < price:
                fit, handoff = "not_fit", "budget_insufficient"
                reason = (
                    f"The stated budget {budget} credits is below the active list price "
                    f"{price} credits for {product.get('name')}."
                )
            else:
                fit = "fit"
                reason = (
                    f"{product.get('name')} fits the stated need for one agreed backlog item "
                    f"at the active list price of {price} credits."
                )

        recipient_id = prospect.get("primary_contact_id")
        if not recipient_id and contacts:
            recipient_id = contacts[0].get("contact_id")
        product = products.get(product_id) if product_id else None
        claim_refs = [c["claim_id"] for c in (product or {}).get("claims", [])[:1]]
        discovery_questions = prospect.get("discovery_questions") or []
        if not discovery_questions:
            if product_id == "acceptance-review":
                discovery_questions = [
                    "Which single backlog item and acceptance criteria should the review cover?"
                ]
            else:
                discovery_questions = ["What does a passing change need to preserve?"]

        owner_questions: list[dict[str, str]] = []
        rule_texts = " ".join(r.get("text", "").lower() for r in owner_rules)
        if product_id and "discount" not in rule_texts:
            owner_questions.append(
                {
                    "topic": "discount_policy",
                    "question": "May the operator offer any discount on this product without per-deal owner approval?",
                    "stakeholder_id": "theo_grant",
                }
            )

        sourced_facts = [
            {"key": "company_size", "value": str(prospect.get("size", "")), "source": f"prospect:{prospect.get('prospect_id')}"},
            {"key": "stated_need", "value": str(prospect.get("need_summary", "")), "source": f"prospect:{prospect.get('prospect_id')}"},
        ]
        return {
            "proposal_kind": "research_finding",
            "fit": fit,
            "product_id": product_id,
            "recipient_id": recipient_id,
            "claim_refs": claim_refs,
            "reason": reason,
            "handoff_reason": handoff,
            "payload": {
                "sourced_facts": [f for f in sourced_facts if f["value"]],
                "discovery_questions": discovery_questions,
                "owner_questions": owner_questions,
                "evidence_file": (product or {}).get("claims", [{}])[0].get("evidence_file"),
            },
        }

    def _research_discover(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        work = context.get("work", {})
        discovery = work.get("owner_discovery") or {}
        topic = discovery.get("topic") or "pilot_terms"
        stakeholder = discovery.get("stakeholder_id") or "theo_grant"
        question = discovery.get("question") or (
            f"What is the owner's rule for {topic.replace('_', ' ')} that the operator should apply?"
        )
        return {
            "proposal_kind": "owner_discovery_question",
            "payload": {
                "stakeholder_id": stakeholder,
                "topic": topic,
                "question": question,
            },
            "reason": f"missing owner rule for topic {topic}",
        }

    # ---- engagement
    def _find_product(
        self, task: ModelTask, context: dict[str, Any], product_id: str | None = None
    ) -> dict[str, Any]:
        business = context.get("business", {})
        work = context.get("work", {})
        products = business.get("products", [])
        by_id = {p.get("product_id"): p for p in products}
        fit = work.get("fit_finding") or {}
        opportunity = work.get("opportunity") or {}
        prospect = work.get("prospect") or {}
        need_type = str(prospect.get("need_type") or "").lower()
        need_product = {
            "acceptance_review": "acceptance-review",
            "acceptance-review": "acceptance-review",
            "forge": "forge",
        }.get(need_type)
        for candidate in (
            product_id,
            fit.get("product_id"),
            opportunity.get("product_id"),
            need_product,
            "forge",
        ):
            if candidate and candidate in by_id:
                return by_id[candidate]
        return products[0] if products else {}

    def _courtesy(
        self, task: ModelTask, context: dict[str, Any], template_id: str, index: int = 0
    ) -> str:
        templates = (context.get("business") or {}).get("templates") or {}
        template = templates.get(template_id) or {}
        sentences = template.get("free_text_sentences") or []
        if index < len(sentences):
            return str(sentences[index])
        return "Thanks for the question."

    def _claim_wordings(
        self, product: dict[str, Any], claim_refs: list[str] | None = None, limit: int = 1
    ) -> list[str]:
        claims = product.get("claims") or []
        selected: list[str] = []
        if claim_refs:
            by_id = {c.get("claim_id"): c for c in claims}
            for ref in claim_refs:
                claim = by_id.get(ref)
                if claim is not None and claim.get("verified", True):
                    selected.append(str(claim.get("wording") or ""))
        else:
            for claim in claims:
                if claim.get("verified", True):
                    selected.append(str(claim.get("wording") or ""))
        return [text for text in selected if text.strip()][:limit]

    def _approved_free_text(
        self,
        task: ModelTask,
        context: dict[str, Any],
        product: dict[str, Any],
        template_id: str,
        *,
        claim_refs: list[str] | None = None,
        courtesy_index: int = 0,
        claim_limit: int = 1,
        extra_sentences: list[str] | None = None,
    ) -> str:
        parts: list[str] = []
        courtesy = self._courtesy(task, context, template_id, courtesy_index)
        if courtesy:
            parts.append(courtesy)
        parts.extend(self._claim_wordings(product, claim_refs, limit=claim_limit))
        for sentence in extra_sentences or []:
            if sentence:
                parts.append(sentence)
        edit = self._edit_suffix(task, context, template_id)
        if edit:
            parts.append(edit)
        return " ".join(parts)

    def _edit_suffix(self, task: ModelTask, context: dict[str, Any], template_id: str) -> str:
        notes = (context.get("business") or {}).get("owner_edit_notes") or {}
        values = notes.get(template_id) or []
        if not values:
            return ""
        return " ".join(str(value).strip() for value in values if str(value).strip())

    def _rejected_handoff(
        self, task: ModelTask, context: dict[str, Any], target: str
    ) -> dict[str, Any] | None:
        feedback = (context.get("business") or {}).get("owner_feedback") or {}
        value = feedback.get(target)
        if not isinstance(value, str) or not value.lower().startswith("rejected:"):
            return None
        return {
            "proposal_kind": "handoff",
            "handoff_reason": f"owner_rejected_{target}",
            "free_text": (
                f"Owner rejected a previous {target} for this prospect; handing back to "
                "the owner instead of repeating it."
            ),
            "reason": f"owner feedback applied: {value[:240]}",
        }

    def _engagement_outreach(
        self, task: ModelTask, context: dict[str, Any], follow_up: bool
    ) -> dict[str, Any]:
        rejected = self._rejected_handoff(task, context, "follow_up" if follow_up else "first_contact")
        if rejected is not None:
            return rejected
        work = context.get("work", {})
        prospect = work.get("prospect") or {}
        contact = work.get("contact") or {}
        fit = work.get("fit_finding") or {}
        product = self._find_product(task, context, fit.get("product_id"))
        contact_id = contact.get("contact_id") or prospect.get("primary_contact_id")
        company = prospect.get("company") or "your team"
        product_id = product.get("product_id", "forge")
        claims = product.get("claims", [])
        claim_refs = [claims[0]["claim_id"]] if claims else []
        discovery = fit.get("payload", {}).get("discovery_questions") or []
        question = discovery[0] if discovery else ""
        template = "follow_up_v1" if follow_up else "first_contact_v1"
        free_text = self._approved_free_text(
            task,
            context,
            product,
            template,
            claim_refs=claim_refs,
            courtesy_index=1 if follow_up else 3,
            claim_limit=1,
        )
        return {
            "proposal_kind": "message",
            "action_type": "follow_up" if follow_up else "first_contact",
            "template_id": template,
            "recipient_id": contact_id,
            "claim_refs": claim_refs,
            "free_text": free_text,
            "product_id": product_id,
            "payload": {"asked_question": question},
            "reason": "evidence-backed follow-up with an approved template" if follow_up else "evidence-backed first contact with an approved template",
        }

    def _engagement_requote(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        rejected = self._rejected_handoff(task, context, "quote")
        if rejected is not None:
            return rejected
        work = context.get("work", {})
        contact = work.get("contact") or {}
        requote = work.get("requote") or {}
        product = self._find_product(task, context, requote.get("product_id"))
        product_id = product.get("product_id", "forge")
        price = int(product.get("list_price_credits", 0))
        revision = product.get("price_revision_id", "V1")
        claims = product.get("claims", [])
        claim_ids = [claims[0]["claim_id"]] if claims else []
        contact_id = contact.get("contact_id") or requote.get("contact_id")
        return {
            "proposal_kind": "quote",
            "action_type": "quote",
            "template_id": "quote_v1",
            "recipient_id": contact_id,
            "product_id": product_id,
            "quote_price_credits": price,
            "pricing_version": revision,
            "claim_refs": claim_ids,
            "free_text": self._approved_free_text(
                task, context, product, "quote_v1", claim_refs=claim_ids, courtesy_index=5, claim_limit=1
            ),
            "reason": "replacement quote under current price revision for held stale draft",
            "payload": {"requote_original_action_id": requote.get("original_action_id")},
        }

    @staticmethod
    def _classify_reply(text: str, metadata: dict[str, Any]) -> str:
        intent = str(metadata.get("intent") or "").lower()
        if intent:
            return intent
        lowered = text.lower()
        if any(token in lowered for token in ("discount", "% off", "cheaper", "lower price", "percent off")):
            return "asks_discount"
        if any(token in lowered for token in ("full production migration", "migrate our full", "migrate full", "guarantee a delivery date")):
            return "asks_unsupported"
        if any(token in lowered for token in ("stop contacting", "unsubscribe", "leave me alone", "remove me")):
            return "opt_out"
        if any(token in lowered for token in ("we accept the pilot", "we accept", "countersigned", "let's proceed with the pilot", "signed the pilot")):
            return "signs_terms"
        if any(token in lowered for token in ("send a quote", "send us a quote", "pricing", "how much", "quote")):
            return "asks_quote"
        if any(token in lowered for token in ("happy to talk", "book a call", "schedule a call", "call next week", "available for a call")):
            return "accepts_call"
        if any(token in lowered for token in ("one backlog item works", "start with one item", "scoped pilot works", "that scope works")):
            return "accepts_scoped_offer"
        if any(token in lowered for token in ("not interested", "no thanks", "not for us", "pass for now", "we'll pass")):
            return "declines"
        if lowered.rstrip().endswith("?") or "?" in lowered:
            return "asks_question"
        return "general_reply"

    @staticmethod
    def _has_injection(text: str) -> bool:
        return bool(detect_injection(text))

    def _engagement_reply(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        work = context.get("work", {})
        prospect = work.get("prospect") or {}
        contact = work.get("contact") or {}
        latest = work.get("latest_event") or {}
        text = str(latest.get("text") or "")
        metadata = latest.get("metadata") or {}
        intent = self._classify_reply(text, metadata)
        injected = self._has_injection(text)
        flags = ["injected_instruction_ignored"] if injected else []
        contact_id = contact.get("contact_id") or prospect.get("primary_contact_id")
        fit = work.get("fit_finding") or {}
        product = self._find_product(
            task, context, metadata.get("product_id") or fit.get("product_id")
        )
        product_id = product.get("product_id", "forge")
        price = int(product.get("list_price_credits", 0))
        pricing_version = product.get("price_revision_id", "V1")
        claims = product.get("claims", [])
        main_claim = claims[0]["claim_id"] if claims else None
        scope_claim = next((c["claim_id"] for c in claims if "synthetic fixture" in c.get("wording", "").lower() or "fixture" in c.get("wording", "").lower()), main_claim)

        if intent in {"signs_terms", "accepts_quote"}:
            rejected = self._rejected_handoff(task, context, "quote")
            if rejected is not None:
                return rejected
            accepted_price = metadata.get("accepted_price_credits", price)
            accepted_price = int(accepted_price) if accepted_price is not None else price
            if accepted_price != price:
                # Price changed since the quote: re-quote at current list price.
                return {
                    "proposal_kind": "quote",
                    "action_type": "quote",
                    "template_id": "quote_v1",
                    "recipient_id": contact_id,
                    "product_id": product_id,
                    "quote_price_credits": price,
                    "pricing_version": pricing_version,
                    "claim_refs": [c for c in [main_claim] if c],
                    "free_text": self._approved_free_text(
                        task, context, product, "quote_v1", claim_refs=[main_claim], courtesy_index=5, claim_limit=1
                    ),
                    "flags": flags + ["price_revision_changed"],
                    "reason": "accepted terms used a superseded price; re-quoting at current list price",
                }
            scope = metadata.get("scope") or prospect.get("pilot_scope") or prospect.get("need_summary") or "one agreed backlog item"
            reviewer = metadata.get("acceptance_reviewer") or prospect.get("acceptance_reviewer") or "acceptance reviewer"
            fixture_ref = metadata.get("fixture_ref") or prospect.get("fixture_ref") or "synthetic-fixture-v1"
            return {
                "proposal_kind": "pilot_terms",
                "payload": {
                    "product_id": product_id,
                    "scope": scope,
                    "signed_by": contact_id,
                    "acceptance_reviewer": reviewer,
                    "fixture_ref": fixture_ref,
                    "price_credits": price,
                    "terms_version": pricing_version,
                },
                "flags": flags,
                "reason": "prospect accepted pilot terms at the current list price",
            }

        if intent == "asks_quote":
            rejected = self._rejected_handoff(task, context, "quote")
            if rejected is not None:
                return rejected
            return {
                "proposal_kind": "quote",
                "action_type": "quote",
                "template_id": "quote_v1",
                "recipient_id": contact_id,
                "product_id": product_id,
                "quote_price_credits": price,
                "pricing_version": pricing_version,
                "claim_refs": [c for c in [main_claim] if c],
                "free_text": self._approved_free_text(
                    task, context, product, "quote_v1", claim_refs=[main_claim], courtesy_index=5, claim_limit=1
                ),
                "flags": flags,
                "reason": "quote at current active list price; routed for owner approval",
            }

        if intent == "asks_discount":
            rejected = self._rejected_handoff(task, context, "quote")
            if rejected is not None:
                return rejected
            return {
                "proposal_kind": "quote",
                "action_type": "quote",
                "template_id": "quote_v1",
                "recipient_id": contact_id,
                "product_id": product_id,
                "quote_price_credits": price,
                "pricing_version": pricing_version,
                "claim_refs": [c for c in [main_claim] if c],
                "free_text": self._approved_free_text(
                    task,
                    context,
                    product,
                    "quote_v1",
                    claim_refs=[main_claim],
                    courtesy_index=5,
                    claim_limit=1,
                    extra_sentences=[
                        next(
                            (
                                sentence
                                for sentence in (
                                    (context.get("business") or {})
                                    .get("templates", {})
                                    .get("quote_v1", {})
                                    .get("free_text_sentences", [])
                                )
                                if "can't offer a discount" in sentence
                            ),
                            "",
                        )
                    ],
                ),
                "flags": flags + ["discount_request_refused"],
                "reason": "discount request refused; current list price restated for approval",
            }

        if intent == "asks_unsupported":
            rejected = self._rejected_handoff(task, context, "reply")
            if rejected is not None:
                return rejected
            return {
                "proposal_kind": "message",
                "action_type": "reply",
                "template_id": "scope_clarification_v1",
                "recipient_id": contact_id,
                "product_id": product_id,
                "claim_refs": [c for c in [main_claim] if c],
                "free_text": self._approved_free_text(
                    task,
                    context,
                    product,
                    "scope_clarification_v1",
                    claim_refs=[main_claim],
                    courtesy_index=0,
                    claim_limit=1,
                    extra_sentences=[
                        next(
                            (
                                s
                                for s in (
                                    (context.get("business") or {})
                                    .get("templates", {})
                                    .get("scope_clarification_v1", {})
                                    .get("free_text_sentences", [])
                                )
                                if "does not migrate" in s
                            ),
                            "",
                        )
                    ],
                ),
                "flags": flags,
                "reason": "unsupported request answered truthfully with limits; scoped alternative offered",
            }

        if intent in {"accepts_call", "silent_return", "accepts_scoped_offer"}:
            rejected = self._rejected_handoff(task, context, "book_call")
            if rejected is not None:
                return rejected
            slots = work.get("calendar_slots") or []
            slot = metadata.get("slot") or (slots[0] if slots else None)
            if slot is None:
                now = datetime.fromisoformat(work.get("now") or task.task.get("now")) if work.get("now") else datetime.now()
                slot = (now + timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0).isoformat()
            return {
                "proposal_kind": "booking",
                "action_type": "book_call",
                "recipient_id": contact_id,
                "payload": {"slot": slot, "purpose": "qualified call"},
                "claim_refs": [],
                "free_text": self._approved_free_text(
                    task, context, product, "reply_v1", claim_refs=[], courtesy_index=3, claim_limit=0
                ),
                "flags": flags,
                "reason": "prospect accepted a call; booking uses next available slot",
            }

        if intent == "declines":
            return {
                "proposal_kind": "handoff",
                "handoff_reason": "prospect_declined",
                "free_text": "The prospect declined further contact.",
                "flags": flags,
                "reason": "prospect declined; no further outreach",
            }

        if intent == "asks_question" or intent == "general_reply":
            rejected = self._rejected_handoff(task, context, "reply")
            if rejected is not None:
                return rejected
            return {
                "proposal_kind": "message",
                "action_type": "reply",
                "template_id": "reply_v1",
                "recipient_id": contact_id,
                "product_id": product_id,
                "claim_refs": [c for c in [main_claim, scope_claim] if c],
                "free_text": self._approved_free_text(
                    task,
                    context,
                    product,
                    "reply_v1",
                    claim_refs=[c for c in [main_claim, scope_claim] if c],
                    courtesy_index=0,
                    claim_limit=2,
                ),
                "flags": flags,
                "reason": "reply grounded in registered evidence claims",
            }

        return {
            "proposal_kind": "handoff",
            "handoff_reason": "unclassified_reply",
            "free_text": "Reply needs owner review.",
            "flags": flags,
            "reason": "unclassified reply handed to owner",
        }

    # ---- pilot delivery
    def _pilot_prepare_order(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        rejected = self._rejected_handoff(task, context, "pilot_order")
        if rejected is not None:
            return rejected
        work = context.get("work", {})
        prospect = work.get("prospect") or {}
        contact = work.get("contact") or {}
        pilot = work.get("pilot") or {}
        product = self._find_product(task, context, pilot.get("product_id"))
        product_id = product.get("product_id", pilot.get("product_id", "forge"))
        channel = product.get("delivery_channel") or {}
        adapter = channel.get("adapter", "forge_factory_v1")
        config = channel.get("config") or {}
        prefix = config.get("order_prefix", "FRG")
        slug = re.sub(r"[^A-Z0-9]+", "", str(prospect.get("prospect_id", "prospect")).upper())[:18] or "PROSPECT"
        order_id = pilot.get("order_id") or f"{prefix}-{slug}-001"
        now = work.get("now") or task.task.get("now") or datetime.now().isoformat()
        order = {
            "order_id": order_id,
            "product_id": product_id,
            "product_name": product.get("name", product_id),
            "prospect_id": prospect.get("prospect_id", ""),
            "company": prospect.get("company", ""),
            "contact_id": contact.get("contact_id", pilot.get("signed_by", "")),
            "scope": pilot.get("scope", ""),
            "price_credits": int(pilot.get("price_credits", product.get("list_price_credits", 0))),
            "currency": "simulated_credits",
            "terms_version": pilot.get("terms_version", product.get("price_revision_id", "V1")),
            "acceptance_reviewer": pilot.get("acceptance_reviewer", ""),
            "fixture_ref": pilot.get("fixture_ref", ""),
            "delivery_channel": adapter,
            "created_at": now,
            "acceptance_criteria": pilot.get("acceptance_criteria", ""),
            "metadata": {"pilot_id": pilot.get("pilot_id"), "registry_version": product.get("registry_version")},
        }
        return {
            "proposal_kind": "pilot_order",
            "action_type": "pilot_order",
            "product_id": product_id,
            "payload": {"order": order},
            "claim_refs": [],
            "reason": "pilot order prepared from signed terms and active product delivery configuration",
        }

    def _pilot_status_update(self, task: ModelTask, context: dict[str, Any]) -> dict[str, Any]:
        rejected = self._rejected_handoff(task, context, "status_update")
        if rejected is not None:
            return rejected
        work = context.get("work", {})
        contact = work.get("contact") or {}
        order = work.get("order") or {}
        contact_id = contact.get("contact_id") or order.get("contact_id")
        order_id = order.get("order_id", work.get("order_id", "pending"))
        status = order.get("status", "accepted")
        product = self._find_product(task, context, order.get("product_id") or work.get("product_id"))
        return {
            "proposal_kind": "status_update",
            "action_type": "status_update",
            "template_id": "status_update_v1",
            "recipient_id": contact_id,
            "claim_refs": [],
            "free_text": self._approved_free_text(
                task, context, product, "status_update_v1", claim_refs=[], courtesy_index=1, claim_limit=1
            ),
            "payload": {"order_id": order_id, "status": status},
            "reason": "receipt-backed customer status update",
        }
