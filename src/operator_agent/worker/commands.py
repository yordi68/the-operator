"""Owner command mixin: authorization, approvals, control, forgetting and candidates."""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from ..contracts.common import (
    ActionType,
    InboundEventType,
    OwnerCommandType,
    PolicyTier,
    ProposalKind,
    ProposalStatus,
    TraceKind,
    WorkStatus,
)
from ..contracts.events import (
    ActivateCandidateCommand,
    AdjustPlanCommand,
    ApproveActionCommand,
    ApproveTemplateCommand,
    EditDraftCommand,
    ForgetSubjectCommand,
    InboundEvent,
    RejectApprovalCommand,
    RejectDraftCommand,
    ReplaceFactCommand,
    ResumeCommand,
    SetGoalCommand,
    StakeholderAnswerCommand,
    StopCommand,
    UpdatePriceCommand,
    UpdateRuleCommand,
    RedriveDeadLetterCommand,
)
from ..contracts.registry import InstructionTemplate, OwnerEntry, OwnerGoal, OwnerRule, SpendLimits
from ..core.auth import FakeAuthProvider, Principal, UnauthorizedError
from ..core.memory_ops import active_facts, forget_in_transaction, new_id as mem_new_id, remember, scrub_files
from ..core.render import ClaimBlocked, payload_hash, render_message, validate_free_text_claims
from ..persistence.db import Database, iso, parse_iso
from ..registries.store import ID_FIELD, RegistryStore, RegistryValidationError, next_version, validate_entry

from .common import (
    CommandRejected,
)


class OwnerCommandsMixin:
    def apply_session_brief(
        self,
        run_id: str,
        brief: Any,
        goal: Any = None,
        products: Any = None,
        owner_brief_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and load the owner's session brief into the registries.

        The Sim Hours brief format is not confirmed, so structured values are
        mapped onto the registry schemas and validated there.  Anything that
        cannot be validated is returned in ``issues``, traced and sent to the
        owner through the owner notice queue; it is never applied partially or
        silently.  Existing owner rules are never removed and spend limits are
        never raised by brief input.
        """
        run_id = str(run_id or "").strip()
        if not run_id:
            return {"run_id": run_id, "issues": [{"field": "run_id", "reason": "missing"}]}
        existing_state = self.db.fetch_one(
            "SELECT result FROM session_brief_applications WHERE run_id=?", (run_id,)
        )
        if existing_state is not None:
            return self._safe_json(existing_state["result"])

        now = self._now()
        now_iso = iso(now)
        issues: list[dict[str, Any]] = []

        def issue(field: str, reason: str, **extra: Any) -> None:
            entry: dict[str, Any] = {"field": field, "reason": reason}
            entry.update(extra)
            issues.append(entry)

        brief_json: Any = None
        if isinstance(brief, str):
            stripped = brief.strip()
            if stripped[:1] in {"{", "["}:
                try:
                    brief_json = json.loads(stripped)
                except Exception as exc:  # noqa: BLE001
                    issue("brief", "json_unparseable", error_type=type(exc).__name__)
            elif stripped:
                # Prose is kept with the session but nothing in it is applied.
                issue("brief", "prose_not_loaded_review_prices_rules_and_goal")
        elif isinstance(brief, (dict, list)):
            brief_json = brief
        products_value = products
        if isinstance(products_value, str):
            stripped_products = products_value.strip()
            if stripped_products:
                try:
                    products_value = json.loads(stripped_products)
                except Exception as exc:  # noqa: BLE001
                    issue("products", "json_unparseable", error_type=type(exc).__name__)
                    products_value = None
            else:
                products_value = None

        owner = self.registry.owner()
        owner_data = owner.model_dump(mode="json")
        owner_changed = False

        # ---------- products
        product_aliases = {
            "product_id": "product_id", "productId": "product_id", "id": "product_id",
            "version": "version", "status": "status",
            "owner_id": "owner_id", "ownerId": "owner_id",
            "name": "name", "title": "name", "display_name": "name",
            "delivers": "delivers", "description": "delivers", "offer": "delivers",
            "for_whom": "for_whom", "forWhom": "for_whom",
            "fit_signals": "fit_signals", "fitSignals": "fit_signals",
            "non_fit_signals": "non_fit_signals", "nonFitSignals": "non_fit_signals",
            "pricing": "pricing",
            "price_credits": "price_credits", "price": "price_credits",
            "list_price_credits": "price_credits", "new_price_credits": "price_credits",
            "price_revision_id": "price_revision_id",
            "priceRevisionId": "price_revision_id", "price_revision": "price_revision_id",
            "currency": "currency",
            "discount_policy": "discount_policy", "discountPolicy": "discount_policy",
            "effective_at": "effective_at", "effectiveAt": "effective_at",
            "pilot_terms": "pilot_terms", "pilotTerms": "pilot_terms",
            "claims": "claims", "limits": "limits",
            "delivery_channel": "delivery_channel", "deliveryChannel": "delivery_channel",
            "capacity": "capacity", "objections": "objections", "lineage": "lineage",
        }
        pricing_aliases = {
            "list_price_credits": "list_price_credits", "price_credits": "list_price_credits",
            "price": "list_price_credits", "new_price_credits": "list_price_credits",
            "price_revision_id": "price_revision_id", "priceRevisionId": "price_revision_id",
            "price_revision": "price_revision_id", "revision": "price_revision_id",
            "currency": "currency",
            "discount_policy": "discount_policy", "discountPolicy": "discount_policy",
            "effective_at": "effective_at", "effectiveAt": "effective_at",
        }

        def _extract_products(value: Any, field: str) -> list[tuple[Any, dict[str, Any]]]:
            found: list[tuple[Any, dict[str, Any]]] = []
            if value is None:
                return found
            if isinstance(value, list):
                for index, item in enumerate(value):
                    if isinstance(item, dict):
                        wrapper_keys = [k for k in ("products", "items", "entries", "offers") if k in item]
                        if len(item) == 1 and wrapper_keys and isinstance(item[wrapper_keys[0]], (list, dict)):
                            found.extend(_extract_products(item[wrapper_keys[0]], field))
                        else:
                            found.append((index, item))
                    else:
                        issue(field, "product_entry_not_object", index=index)
                return found
            if isinstance(value, dict):
                for key in ("products", "items", "entries", "offers"):
                    if key in value and isinstance(value[key], (list, dict)):
                        return _extract_products(value[key], field)
                if any(
                    key in value
                    for key in ("product_id", "productId", "id", "pricing", "price", "price_credits", "list_price_credits")
                ):
                    return [(None, value)]
                if any(
                    key in value
                    for key in (
                        "rules", "owner_rules", "ownerRules", "prices", "product_prices",
                        "price_changes", "goal", "goals", "spend_limits", "spendLimits",
                        "owner", "discount_policy", "discountPolicy",
                    )
                ):
                    return found
                for key, item in value.items():
                    if isinstance(item, dict):
                        entry = dict(item)
                        entry.setdefault("product_id", key)
                        found.append((str(key), entry))
                    elif field == "products":
                        issue(field, "product_entry_not_object", product_id=str(key))
                return found
            if field == "products":
                issue(field, "invalid_shape", value_type=type(value).__name__)
            return found

        product_layers: list[tuple[str, Any]] = []
        if brief_json is not None:
            product_layers.append(("brief", brief_json))
        if products_value is not None:
            product_layers.append(("products", products_value))
        for source_field, source_value in (("brief", brief_json), ("products", products_value)):
            if not isinstance(source_value, dict):
                continue
            for price_key in ("prices", "product_prices", "price_changes"):
                if price_key not in source_value or source_value.get(price_key) is None:
                    continue
                raw_prices = source_value[price_key]
                price_entries: list[dict[str, Any]] = []
                if isinstance(raw_prices, dict):
                    for pid, pval in raw_prices.items():
                        if isinstance(pval, dict):
                            entry = dict(pval)
                            entry.setdefault("product_id", pid)
                            price_entries.append(entry)
                        elif isinstance(pval, (int, float, str)) and not isinstance(pval, bool):
                            price_entries.append({"product_id": pid, "price_credits": pval})
                        else:
                            issue(source_field, "invalid_price_entry", product_id=str(pid))
                elif isinstance(raw_prices, list):
                    for price_index, pval in enumerate(raw_prices):
                        if isinstance(pval, dict):
                            price_entries.append(pval)
                        else:
                            issue(source_field, "invalid_price_entry", index=price_index)
                else:
                    issue(source_field, "invalid_prices", value_type=type(raw_prices).__name__)
                if price_entries:
                    product_layers.append((f"{source_field}:{price_key}", {"products": price_entries}))

        existing_products: dict[str, Any] = {}
        for record in self.registry.list_records("product"):
            try:
                existing_products[record.entry_id] = validate_entry("product", record.data)
            except Exception:  # noqa: BLE001
                continue

        pending_products: dict[str, dict[str, Any]] = {}
        product_actions: dict[str, str] = {}
        for layer_field, layer_value in product_layers:
            for index, raw in _extract_products(layer_value, layer_field):
                normalized: dict[str, Any] = {}
                unknown_keys: list[str] = []
                for raw_key, raw_value in raw.items():
                    mapped = product_aliases.get(str(raw_key))
                    if mapped is None:
                        unknown_keys.append(str(raw_key))
                        continue
                    if mapped in normalized and normalized[mapped] != raw_value:
                        unknown_keys.append(f"conflicting:{raw_key}")
                        continue
                    normalized[mapped] = raw_value
                product_id_raw = normalized.get("product_id")
                product_id = str(product_id_raw).strip() if product_id_raw is not None else ""
                if unknown_keys:
                    issue(layer_field, "unknown_product_fields", product_id=product_id or None,
                          index=index, fields=sorted(unknown_keys)[:10])
                    continue
                if not product_id:
                    issue(layer_field, "product_id_missing", index=index)
                    continue
                pricing_input: dict[str, Any] = {}
                pricing_raw = normalized.get("pricing")
                if pricing_raw is not None:
                    if not isinstance(pricing_raw, dict):
                        issue(layer_field, "invalid_pricing", product_id=product_id, index=index)
                        continue
                    bad_pricing = []
                    for pk, pv in pricing_raw.items():
                        mapped_pk = pricing_aliases.get(str(pk))
                        if mapped_pk is None:
                            bad_pricing.append(str(pk))
                        else:
                            pricing_input[mapped_pk] = pv
                    if bad_pricing:
                        issue(layer_field, "unknown_pricing_fields", product_id=product_id,
                              index=index, fields=sorted(bad_pricing)[:10])
                        continue
                for pk in ("price_credits", "price_revision_id", "currency", "discount_policy", "effective_at"):
                    if pk in normalized:
                        target_key = "list_price_credits" if pk == "price_credits" else pk
                        pricing_input[target_key] = normalized[pk]

                current = pending_products.get(product_id) or existing_products.get(product_id)
                is_new = current is None
                if is_new and (":prices" in layer_field or ":price_changes" in layer_field or ":product_prices" in layer_field):
                    issue(layer_field, "unknown_product_for_price", product_id=product_id, index=index)
                    continue
                if is_new:
                    data: dict[str, Any] = {
                        "product_id": product_id,
                        "version": str(normalized.get("version") or "1.0.0"),
                        "status": str(normalized.get("status") or "active"),
                        "owner_id": str(normalized.get("owner_id") or owner.owner_id),
                        "name": str(normalized.get("name") or product_id),
                        "delivers": str(normalized.get("delivers") or ""),
                        "for_whom": str(normalized.get("for_whom") or ""),
                        "fit_signals": list(normalized.get("fit_signals") or []),
                        "non_fit_signals": list(normalized.get("non_fit_signals") or []),
                        "pricing": {
                            "price_revision_id": "V1",
                            "list_price_credits": None,
                            "currency": "simulated_credits",
                            "discount_policy": "list price only; no discounts",
                            "effective_at": None,
                        },
                        "pilot_terms": dict(normalized.get("pilot_terms") or {}),
                        "claims": list(normalized.get("claims") or []),
                        "limits": list(normalized.get("limits") or []),
                        "delivery_channel": dict(
                            normalized.get("delivery_channel") or {"adapter": "simhours_market_v1", "config": {}}
                        ),
                        "capacity": dict(normalized.get("capacity") or {}),
                        "objections": list(normalized.get("objections") or []),
                        "lineage": str(
                            normalized.get("lineage")
                            or f"Registered from the Sim Hours session brief for run {run_id}"
                        ),
                    }
                    previous_data = None
                    previous_version = None
                    if "pricing" in normalized:
                        pass
                else:
                    data = current.model_dump(mode="json") if hasattr(current, "model_dump") else dict(current)
                    previous_data = json.loads(json.dumps(data, sort_keys=True, default=str))
                    previous_version = str(data.get("version") or "1.0.0")
                for key in (
                    "name", "delivers", "for_whom", "fit_signals", "non_fit_signals",
                    "pilot_terms", "claims", "limits", "delivery_channel", "capacity",
                    "objections", "lineage", "status", "owner_id",
                ):
                    if key in normalized:
                        data[key] = normalized[key]
                if is_new:
                    if "version" in normalized:
                        data["version"] = normalized["version"]
                elif "version" in normalized and normalized["version"] != data.get("version"):
                    data["version"] = normalized["version"]
                pricing_updated = bool(pricing_input)
                if pricing_input:
                    pricing = data.setdefault("pricing", {})
                    if "list_price_credits" in pricing_input:
                        raw_price = pricing_input["list_price_credits"]
                        if isinstance(raw_price, bool):
                            issue(layer_field, "invalid_price", product_id=product_id, index=index)
                            continue
                        try:
                            price_int = int(raw_price)
                        except (TypeError, ValueError):
                            issue(layer_field, "invalid_price", product_id=product_id, index=index)
                            continue
                        if price_int <= 0 or price_int != raw_price:
                            issue(layer_field, "invalid_price", product_id=product_id, index=index)
                            continue
                        if pricing.get("list_price_credits") != price_int:
                            pricing["list_price_credits"] = price_int
                            if is_new:
                                pricing.setdefault("price_revision_id", "V1")
                            elif "price_revision_id" not in pricing_input:
                                rev_match = re.match(r"^V(\d+)$", str(pricing.get("price_revision_id") or "V1"))
                                pricing["price_revision_id"] = f"V{(int(rev_match.group(1)) + 1) if rev_match else 2}"
                            if "effective_at" not in pricing_input:
                                pricing["effective_at"] = now_iso
                        pricing_updated = True
                    for pk in ("price_revision_id", "currency", "discount_policy", "effective_at"):
                        if pk in pricing_input:
                            pricing[pk] = pricing_input[pk]
                if is_new and data.get("pricing", {}).get("list_price_credits") is None:
                    issue(layer_field, "product_price_missing", product_id=product_id, index=index)
                    continue
                if (
                    not is_new
                    and previous_data is not None
                    and json.loads(json.dumps(data, sort_keys=True, default=str)) == previous_data
                ):
                    continue
                if not is_new:
                    if "version" not in normalized:
                        data["version"] = next_version(previous_version or "1.0.0", "minor")
                    if "lineage" not in normalized and pricing_updated:
                        old_price = (previous_data or {}).get("pricing", {}).get("list_price_credits")
                        new_price = data.get("pricing", {}).get("list_price_credits")
                        suffix = f" | brief update {now_iso}: price {old_price} -> {new_price}"
                        data["lineage"] = str(data.get("lineage") or "") + suffix
                try:
                    validated = validate_entry("product", data)
                    data = validated.model_dump(mode="json")
                except Exception as exc:  # noqa: BLE001
                    issue(layer_field, "product_validation_failed", product_id=product_id,
                          index=index, error=str(exc)[:240])
                    continue
                pending_products[product_id] = validated
                product_actions[product_id] = "created" if is_new else "updated"

        # ---------- owner rules, limits, discount policy and goals
        owner_sources: list[dict[str, Any]] = []
        for candidate in (brief_json, products_value):
            if isinstance(candidate, dict):
                if id(candidate) not in {id(src) for src in owner_sources}:
                    owner_sources.append(candidate)
                nested_owner = candidate.get("owner")
                if isinstance(nested_owner, dict) and id(nested_owner) not in {id(src) for src in owner_sources}:
                    owner_sources.append(nested_owner)

        rule_aliases = {
            "rule_id": "rule_id", "ruleId": "rule_id", "id": "rule_id",
            "text": "text", "rule": "text", "rule_text": "text",
            "description": "text", "value": "text",
            "scope": "scope", "owner_id": "owner_id", "ownerId": "owner_id",
            "source": "source", "created_at": "created_at", "createdAt": "created_at",
        }
        rule_inputs: list[Any] = []
        for src in owner_sources:
            for key in ("rules", "owner_rules", "ownerRules"):
                if key not in src or src.get(key) is None:
                    continue
                value = src.get(key)
                if isinstance(value, list):
                    rule_inputs.extend(value)
                elif isinstance(value, dict):
                    for rule_key, rule_value in value.items():
                        if isinstance(rule_value, dict):
                            entry = dict(rule_value)
                            entry.setdefault("rule_id", rule_key)
                            rule_inputs.append(entry)
                        else:
                            rule_inputs.append({"rule_id": rule_key, "text": str(rule_value)})
                else:
                    issue("rules", "invalid_rule_list", value_type=type(value).__name__)

        rules_by_id: dict[str, dict[str, Any]] = {
            str(rule.get("rule_id")): dict(rule) for rule in owner_data.get("rules") or []
        }
        rules_applied: list[str] = []
        for rule_index, raw_rule in enumerate(rule_inputs):
            if isinstance(raw_rule, str):
                if not raw_rule.strip():
                    issue("rules", "empty_rule", index=rule_index)
                    continue
                candidate = {
                    "rule_id": f"brief-rule-{rule_index + 1:02d}",
                    "text": raw_rule.strip(),
                    "scope": "business",
                }
            elif isinstance(raw_rule, dict):
                candidate = {"scope": "business", "owner_id": owner.owner_id}
                bad_rule_keys: list[str] = []
                for rk, rv in raw_rule.items():
                    mapped = rule_aliases.get(str(rk))
                    if mapped is None:
                        bad_rule_keys.append(str(rk))
                        continue
                    candidate[mapped] = rv
                if bad_rule_keys:
                    issue("rules", "unknown_rule_fields", index=rule_index,
                          fields=sorted(bad_rule_keys)[:10])
                    continue
                if not candidate.get("rule_id"):
                    candidate["rule_id"] = f"brief-rule-{rule_index + 1:02d}"
                candidate["rule_id"] = str(candidate["rule_id"])
                candidate.setdefault("owner_id", owner.owner_id)
            else:
                issue("rules", "rule_not_object", index=rule_index)
                continue
            try:
                validated_rule = OwnerRule.model_validate(candidate).model_dump(mode="json")
            except Exception as exc:  # noqa: BLE001
                issue("rules", "invalid_rule", index=rule_index, error=str(exc)[:240])
                continue
            previous_rule = rules_by_id.get(validated_rule["rule_id"])
            if (
                previous_rule
                and previous_rule.get("text") == validated_rule.get("text")
                and previous_rule.get("scope", "business") == validated_rule.get("scope", "business")
            ):
                continue
            rules_by_id[validated_rule["rule_id"]] = validated_rule
            rules_applied.append(validated_rule["rule_id"])
            owner_changed = True
        owner_data["rules"] = list(rules_by_id.values())

        limit_aliases = {
            "total_usd": "total_usd", "totalUsd": "total_usd", "total": "total_usd",
            "daily_usd": "daily_usd", "dailyUsd": "daily_usd", "daily": "daily_usd",
            "per_agent_daily_usd": "per_agent_daily_usd",
            "perAgentDailyUsd": "per_agent_daily_usd",
            "per_agent_daily": "per_agent_daily_usd",
        }
        for src in owner_sources:
            for key in ("spend_limits", "spendLimits"):
                if key not in src or src.get(key) is None:
                    continue
                raw_limits = src.get(key)
                if not isinstance(raw_limits, dict):
                    issue("limits", "invalid_spend_limits", value_type=type(raw_limits).__name__)
                    continue
                normalized_limits: dict[str, Any] = {}
                bad_limit_keys = []
                for lk, lv in raw_limits.items():
                    mapped = limit_aliases.get(str(lk))
                    if mapped is None:
                        bad_limit_keys.append(str(lk))
                    else:
                        normalized_limits[mapped] = lv
                if bad_limit_keys:
                    issue("limits", "unknown_limit_fields", fields=sorted(bad_limit_keys)[:10])
                    continue
                try:
                    validated_limits = SpendLimits.model_validate(normalized_limits)
                except Exception as exc:  # noqa: BLE001
                    issue("limits", "invalid_spend_limits", error=str(exc)[:240])
                    continue
                current_limits = SpendLimits.model_validate(owner_data.get("spend_limits") or owner.spend_limits.model_dump())
                new_limits = validated_limits.model_dump()
                current_map = current_limits.model_dump()
                if any(
                    float(new_limits[k]) > float(current_map[k]) + 1e-9
                    for k in ("total_usd", "daily_usd", "per_agent_daily_usd")
                ):
                    issue(
                        "limits",
                        "spend_limit_increase_not_allowed",
                        requested=new_limits,
                        current=current_map,
                    )
                    continue
                if new_limits != current_map:
                    owner_data["spend_limits"] = new_limits
                    owner_changed = True
        for src in owner_sources:
            for key in ("discount_policy", "discountPolicy"):
                if key not in src or src.get(key) is None:
                    continue
                value = src.get(key)
                if not isinstance(value, str) or not value.strip():
                    issue("discount_policy", "invalid_discount_policy")
                    continue
                if value.strip() != owner_data.get("discount_policy"):
                    owner_data["discount_policy"] = value.strip()
                    owner_changed = True

        goal_inputs: list[Any] = []
        if goal is not None:
            goal_inputs.append(goal)
        for src in owner_sources:
            for key in ("goal", "goals"):
                if key not in src or src.get(key) is None:
                    continue
                value = src.get(key)
                if isinstance(value, list):
                    goal_inputs.extend(value)
                else:
                    goal_inputs.append(value)
        goal_alias = {
            "goal_id": "goal_id", "goalId": "goal_id",
            "metric": "metric", "measure": "metric",
            "target": "target", "goal_target": "target", "goalTarget": "target",
            "window_days": "window_days", "windowDays": "window_days", "window": "window_days",
            "counting_rule": "counting_rule", "countingRule": "counting_rule",
            "text": "text",
        }
        active_goal_row = self.db.fetch_one(
            "SELECT * FROM goals WHERE active=1 ORDER BY created_at DESC, rowid DESC LIMIT 1"
        )
        fallback_target: float | None = None
        if active_goal_row is not None:
            try:
                fallback_target = float(active_goal_row["target"])
            except Exception:  # noqa: BLE001
                fallback_target = None
        if fallback_target is None and owner.goals:
            fallback_target = float(owner.goals[0].target)

        validated_goals: list[OwnerGoal] = []
        goal_applied: dict[str, Any] | None = None
        seen_goal_signatures: set[str] = set()
        for goal_index, raw_goal in enumerate(goal_inputs):
            if not isinstance(raw_goal, dict):
                issue("goal", "invalid_goal", index=goal_index, value_type=type(raw_goal).__name__)
                continue
            normalized_goal: dict[str, Any] = {}
            for gk, gv in raw_goal.items():
                mapped = goal_alias.get(str(gk))
                if mapped is not None:
                    normalized_goal[mapped] = gv
            metric = normalized_goal.get("metric")
            text = normalized_goal.get("text")
            if metric is None or not str(metric).strip():
                issue("goal", "goal_measure_missing", index=goal_index)
                continue
            metric = str(metric).strip()
            target_raw = normalized_goal.get("target")
            target_source = "brief"
            if target_raw is None:
                target = fallback_target
                target_source = "existing_owner_goal"
            else:
                if isinstance(target_raw, bool):
                    issue("goal", "invalid_goal_target", index=goal_index)
                    continue
                try:
                    target = float(target_raw)
                except (TypeError, ValueError):
                    issue("goal", "invalid_goal_target", index=goal_index)
                    continue
            if target is None or target <= 0:
                issue("goal", "invalid_goal_target", index=goal_index)
                continue
            window_raw = normalized_goal.get("window_days", 28)
            if isinstance(window_raw, bool):
                issue("goal", "invalid_goal_window", index=goal_index)
                continue
            try:
                window_days = int(window_raw)
            except (TypeError, ValueError):
                issue("goal", "invalid_goal_window", index=goal_index)
                continue
            if window_days <= 0:
                issue("goal", "invalid_goal_window", index=goal_index)
                continue
            counting_rule = str(
                normalized_goal.get("counting_rule")
                or text
                or f"{metric} measured as stated in the owner brief"
            )
            goal_id = str(normalized_goal.get("goal_id") or f"simhours-{run_id}")
            candidate_goal = {
                "goal_id": goal_id,
                "metric": metric,
                "target": target,
                "window_days": window_days,
                "counting_rule": counting_rule,
            }
            signature = json.dumps(
                [metric, target, window_days, counting_rule, goal_id], sort_keys=True, default=str
            )
            if signature in seen_goal_signatures:
                continue
            seen_goal_signatures.add(signature)
            try:
                validated_goal = OwnerGoal.model_validate(candidate_goal)
            except Exception as exc:  # noqa: BLE001
                issue("goal", "invalid_goal", index=goal_index, error=str(exc)[:240])
                continue
            validated_goals.append(validated_goal)
            goal_rows = list(owner_data.get("goals") or [])
            replaced = False
            for idx, existing_goal in enumerate(goal_rows):
                if existing_goal.get("goal_id") == validated_goal.goal_id:
                    goal_rows[idx] = validated_goal.model_dump(mode="json")
                    replaced = True
                    break
            if not replaced:
                goal_rows.append(validated_goal.model_dump(mode="json"))
            owner_data["goals"] = goal_rows
            owner_changed = True
            goal_applied = {
                **validated_goal.model_dump(mode="json"),
                "target_source": target_source,
            }

        owner_version_after = owner.version
        owner_validated = None
        if owner_changed:
            owner_data["version"] = next_version(owner.version, "minor")
            try:
                owner_validated = validate_entry("owner", owner_data)
            except Exception as exc:  # noqa: BLE001
                issue("owner", "owner_validation_failed", error=str(exc)[:240])
                owner_validated = None
                owner_changed = False
            else:
                owner_version_after = owner_validated.version

        result: dict[str, Any] = {
            "run_id": run_id,
            "owner_brief_id": owner_brief_id,
            "products_applied": [
                {"product_id": pid, "version": validated.version, "action": product_actions.get(pid, "updated")}
                for pid, validated in pending_products.items()
            ],
            "owner_version": owner_version_after,
            "rules_applied": rules_applied,
            "goal_applied": goal_applied,
            "issues": issues,
        }
        try:
            with self._write_tx() as conn:
                for product_id, validated_product in pending_products.items():
                    self.registry.insert_entry(
                        "product",
                        validated_product.model_dump(mode="json"),
                        status="active",
                        effective_at=now,
                        created_at=now,
                        change_reason="simhours_session_brief",
                        supersede=True,
                        conn=conn,
                    )
                if owner_changed and owner_validated is not None:
                    self.registry.insert_entry(
                        "owner",
                        owner_validated.model_dump(mode="json"),
                        status="active",
                        effective_at=now,
                        created_at=now,
                        change_reason="simhours_session_brief",
                        supersede=True,
                        conn=conn,
                    )
                if goal_applied is not None:
                    conn.execute("UPDATE goals SET active=0")
                    conn.execute(
                        "INSERT INTO goals(goal_id, metric, target, window_start, window_end, counting_rule, created_at, active) "
                        "VALUES(?,?,?,?,?,?,?,1)",
                        (
                            goal_applied["goal_id"],
                            goal_applied["metric"],
                            float(goal_applied["target"]),
                            now_iso,
                            iso(now + timedelta(days=int(goal_applied["window_days"]))),
                            goal_applied["counting_rule"],
                            now_iso,
                        ),
                    )
                conn.execute(
                    "INSERT INTO session_brief_applications(run_id, applied_at, result) VALUES(?,?,?)",
                    (run_id, now_iso, json.dumps(result, sort_keys=True, default=str)),
                )
                self._trace(
                    conn,
                    TraceKind.INGRESS,
                    data={
                        "event": "session_brief_applied",
                        "run_id": run_id,
                        "products_applied": result["products_applied"],
                        "rules_applied": rules_applied,
                        "owner_version": owner_version_after,
                        "goal_metric": goal_applied.get("metric") if goal_applied else None,
                        "issue_count": len(issues),
                    },
                )
                if issues:
                    self._trace(
                        conn,
                        TraceKind.ERROR,
                        data={
                            "event": "session_brief_unloadable",
                            "run_id": run_id,
                            "issues": issues[:50],
                        },
                    )
        except Exception as exc:  # noqa: BLE001
            issue("brief", "application_failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            result["issues"] = issues
            try:
                self._trace_now(
                    TraceKind.ERROR,
                    data={"event": "session_brief_unloadable", "run_id": run_id, "issues": issues[:50]},
                )
            except Exception:  # noqa: BLE001
                pass
            return result
        if pending_products:
            for product_id in pending_products:
                try:
                    self.terms_cache.invalidate(product_id)
                except Exception:  # noqa: BLE001
                    pass
        if issues:
            try:
                summary = "; ".join(
                    f"{item.get('field')}:{item.get('reason')}" for item in issues[:10]
                )
                with self._write_tx() as conn:
                    self._insert_owner_notice_action(
                        conn,
                        action_ref=f"brief:{run_id}",
                        title="Session brief input needs owner review",
                        body=f"Some owner brief input could not be loaded: {summary}",
                        prospect_id=None,
                        now_iso=now_iso,
                        metadata={"run_id": run_id, "issues": issues[:50]},
                    )
            except Exception:  # noqa: BLE001 - trace already recorded the failures
                pass
        return result

    def _authorize(self, principal: Principal, command) -> None:
        scope_by_type = {
            OwnerCommandType.APPROVE_ACTION: "approvals",
            OwnerCommandType.REJECT_APPROVAL: "approvals",
            OwnerCommandType.REJECT_DRAFT: "approvals",
            OwnerCommandType.EDIT_DRAFT: "approvals",
            OwnerCommandType.UPDATE_PRICE: "prices",
            OwnerCommandType.UPDATE_RULE: "rules",
            OwnerCommandType.APPROVE_TEMPLATE: "templates",
            OwnerCommandType.SET_GOAL: "goal",
            OwnerCommandType.STOP: "control",
            OwnerCommandType.RESUME: "control",
            OwnerCommandType.FORGET_SUBJECT: "forget",
            OwnerCommandType.REPLACE_FACT: "rules",
            OwnerCommandType.STAKEHOLDER_ANSWER: "stakeholders.answer",
            OwnerCommandType.ACTIVATE_CANDIDATE: "candidates",
            OwnerCommandType.REDRIVE_DEAD_LETTER: "rules",
            OwnerCommandType.ADJUST_PLAN: "plans",
        }
        needed = scope_by_type.get(command.type)
        if needed is None or not principal.has(needed):
            self._trace_now(
                TraceKind.AUTH,
                data={"event": "owner_command_denied", "command_id": command.command_id,
                      "actor": principal.actor_id, "scope_required": needed},
            )
            raise UnauthorizedError(f"scope_required:{needed}")

    def _record_command(self, conn, principal: Principal, command, status: str, result: dict[str, Any]) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO owner_commands(command_id, type, actor_id, verified_channel, issued_at, received_at, "
            "payload, result, status) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                command.command_id,
                command.type.value if hasattr(command.type, "value") else str(command.type),
                principal.actor_id,
                principal.channel,
                iso(command.issued_at),
                self._now_iso(),
                command.model_dump_json(),
                json.dumps(result, sort_keys=True, default=str),
                status,
            ),
        )

    def _cached_command_result(self, conn, principal: Principal, command) -> dict[str, Any] | None:
        existing = conn.execute(
            "SELECT result, status, actor_id, type, payload FROM owner_commands WHERE command_id=?",
            (command.command_id,),
        ).fetchone()
        if existing is None:
            return None
        if existing["actor_id"] != principal.actor_id or existing["type"] != (
            command.type.value if hasattr(command.type, "value") else str(command.type)
        ):
            raise CommandRejected("command_id_conflict")
        try:
            stored_payload = json.loads(existing["payload"] or "{}")
            requested_payload = json.loads(command.model_dump_json())
        except Exception:
            stored_payload, requested_payload = None, None
        if stored_payload != requested_payload:
            raise CommandRejected("command_id_conflict")
        return json.loads(existing["result"] or "{}")

    def submit_owner_command(self, command, credential: str | None) -> dict[str, Any]:
        principal = self.auth.authenticate_command(credential)
        self._authorize(principal, command)
        existing = self.db.fetch_one(
            "SELECT result, status, actor_id, type, payload FROM owner_commands WHERE command_id=?",
            (command.command_id,),
        )
        if existing is not None:
            if existing["actor_id"] != principal.actor_id or existing["type"] != (
                command.type.value if hasattr(command.type, "value") else str(command.type)
            ):
                raise CommandRejected("command_id_conflict")
            try:
                stored_payload = json.loads(existing["payload"] or "{}")
                requested_payload = json.loads(command.model_dump_json())
            except Exception:
                stored_payload, requested_payload = None, None
            if stored_payload != requested_payload:
                raise CommandRejected("command_id_conflict")
            result = json.loads(existing["result"] or "{}")
            if isinstance(command, ForgetSubjectCommand) and result.get("scrub_status") != "complete":
                return self._run_forget_scrub(command.command_id, result)
            return result
        if isinstance(command, ForgetSubjectCommand):
            return self._handle_forget_command(principal, command)
        rejected_reason: str | None = None
        result: dict[str, Any] = {}
        with self._write_tx() as conn:
            race = self._cached_command_result(conn, principal, command)
            if race is not None:
                return race
            try:
                result = self._apply_command(conn, principal, command)
            except CommandRejected as exc:
                # Persist any domain state such as approval expiry/staleness
                # alongside the rejection record in the same transaction.
                rejected_reason = str(exc)
                result = {"status": "rejected", "reason": rejected_reason}
                self._record_command(conn, principal, command, "rejected", result)
                self._trace(
                    conn,
                    TraceKind.ERROR,
                    data={"event": "owner_command_rejected", "command_id": command.command_id,
                          "type": command.type.value if hasattr(command.type, "value") else str(command.type),
                          "reason": rejected_reason},
                )
            else:
                self._record_command(conn, principal, command, "applied", result)
        if rejected_reason is not None:
            raise CommandRejected(rejected_reason)
        return result

    def _apply_command(self, conn, principal: Principal, command) -> dict[str, Any]:
        if isinstance(command, ApproveActionCommand):
            return self._cmd_approve_action(conn, principal, command)
        if isinstance(command, RejectApprovalCommand):
            return self._cmd_reject_approval(conn, principal, command)
        if isinstance(command, RejectDraftCommand):
            return self._cmd_reject_draft(conn, principal, command)
        if isinstance(command, EditDraftCommand):
            return self._cmd_edit_draft(conn, principal, command)
        if isinstance(command, UpdatePriceCommand):
            return self._cmd_update_price(conn, principal, command)
        if isinstance(command, UpdateRuleCommand):
            return self._cmd_update_rule(conn, principal, command)
        if isinstance(command, ApproveTemplateCommand):
            return self._cmd_approve_template(conn, principal, command)
        if isinstance(command, SetGoalCommand):
            return self._cmd_set_goal(conn, principal, command)
        if isinstance(command, StopCommand):
            return self._cmd_stop(conn, principal, command)
        if isinstance(command, ResumeCommand):
            return self._cmd_resume(conn, principal, command)
        if isinstance(command, ReplaceFactCommand):
            return self._cmd_replace_fact(conn, principal, command)
        if isinstance(command, StakeholderAnswerCommand):
            return self._cmd_stakeholder_answer(conn, principal, command)
        if isinstance(command, ActivateCandidateCommand):
            return self._cmd_activate_candidate(conn, principal, command)
        if isinstance(command, RedriveDeadLetterCommand):
            return self._cmd_redrive_dead_letter(conn, principal, command)
        if isinstance(command, AdjustPlanCommand):
            return self._cmd_adjust_plan(conn, principal, command)
        raise CommandRejected("unsupported_command")

    def _approval_row(self, conn, approval_id: str):
        return conn.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()

    def _record_owner_feedback(
        self,
        conn,
        *,
        action,
        decision: str,
        reason: str,
        actor_id: str,
        command_id: str,
        approval_id: str | None = None,
        now_iso: str | None = None,
    ) -> str | None:
        """Write an owner decision as prospect-scoped (or business-scoped) memory."""
        if action is None:
            return None
        now_iso = now_iso or self._now_iso()
        action_type = str(action["action_type"] or "unknown")
        try:
            payload = json.loads(action["payload"] or "{}")
        except Exception:  # noqa: BLE001
            payload = {}
        template_id = payload.get("template_id")
        prospect_id = action["prospect_id"]
        if prospect_id:
            scope, scope_id = "prospect", prospect_id
        else:
            scope, scope_id = "business", "owner"
        value = f"{decision}: {reason or decision}"
        entry_id = remember(
            conn,
            scope=scope,
            scope_id=scope_id,
            key=f"owner_feedback:{action_type}",
            value=value,
            source=f"owner_command:{command_id}",
            observed_at=now_iso,
            source_type="owner_feedback",
            meta={
                "decision": decision,
                "action_type": action_type,
                "template_id": template_id,
                "prospect_id": prospect_id,
                "action_id": action["action_id"],
                "actor": actor_id,
            },
        )
        self._trace(
            conn,
            TraceKind.MEMORY,
            work_item_id=action["work_item_id"],
            prospect_id=prospect_id,
            action_id=action["action_id"],
            data={
                "event": "owner_feedback_recorded",
                "decision": decision,
                "action_type": action_type,
                "template_id": template_id,
                "reason": reason,
                "entry_id": entry_id,
                "scope": scope,
                "scope_id": scope_id,
                "actor": actor_id,
                "approval_id": approval_id,
            },
        )
        return entry_id

    def _cmd_approve_action(self, conn, principal: Principal, cmd: ApproveActionCommand) -> dict[str, Any]:
        now = self._now()
        now_iso = iso(now)
        approval = self._approval_row(conn, cmd.approval_id)
        if approval is None:
            raise CommandRejected("unknown_approval")
        if approval["status"] != "pending":
            raise CommandRejected(f"approval_not_pending:{approval['status']}")
        if approval["expires_at"] and parse_iso(approval["expires_at"]) <= now:
            conn.execute("UPDATE approvals SET status='expired', reason='expired' WHERE approval_id=?", (cmd.approval_id,))
            conn.execute("UPDATE outbox_actions SET status='expired', held_reason='approval_expired', updated_at=? "
                         "WHERE action_id=?", (now_iso, approval["action_id"]))
            raise CommandRejected("approval_expired")
        if approval["payload_hash"] != cmd.payload_hash:
            raise CommandRejected("payload_hash_mismatch")
        if approval["registry_version"] != cmd.registry_version:
            raise CommandRejected("registry_version_mismatch")
        action = self._action_row(conn, approval["action_id"])
        if action is None:
            raise CommandRejected("unknown_action")
        if action["status"] not in ("pending_approval",):
            raise CommandRejected(f"action_not_pending_approval:{action['status']}")
        if action["payload_hash"] != approval["payload_hash"] or int(action["payload_revision"]) != int(approval["revision"]):
            raise CommandRejected("stale_action_revision")
        payload = json.loads(action["payload"])
        if action["action_type"] in ("quote", "pilot_order"):
            product_id = payload.get("product_id") or (payload.get("order") or {}).get("product_id")
            try:
                product_record = self.registry.get_record("product", product_id)
                product = validate_entry("product", product_record.data)
            except RegistryValidationError as exc:
                raise CommandRejected("unknown_product") from exc
            if product.status != "active":
                conn.execute("UPDATE approvals SET status='stale', reason='product_not_active' WHERE approval_id=?",
                             (cmd.approval_id,))
                conn.execute("UPDATE outbox_actions SET status='held', held_reason='product_not_active', updated_at=? "
                             "WHERE action_id=?", (now_iso, action["action_id"]))
                raise CommandRejected("product_not_active")
            if product.pricing.price_revision_id != approval["registry_version"] or (
                approval["price_credits"] is not None and approval["price_credits"] != product.pricing.list_price_credits
            ):
                conn.execute("UPDATE approvals SET status='stale', reason='stale_price_version' WHERE approval_id=?",
                             (cmd.approval_id,))
                conn.execute("UPDATE outbox_actions SET status='held', held_reason='stale_price_version', updated_at=? "
                             "WHERE action_id=?", (now_iso, action["action_id"]))
                raise CommandRejected("stale_price_version")
        conn.execute(
            "UPDATE approvals SET status='approved', approved_by=?, decided_at=?, reason=? WHERE approval_id=?",
            (principal.actor_id, now_iso, cmd.note or "approved", cmd.approval_id),
        )
        dispatch_after = action["dispatch_after"] or now_iso
        conn.execute(
            "UPDATE outbox_actions SET status='eligible', dispatch_after=?, updated_at=? WHERE action_id=?",
            (dispatch_after, now_iso, action["action_id"]),
        )
        self._trace(
            conn,
            TraceKind.POLICY_DECISION,
            action_id=action["action_id"],
            prospect_id=action["prospect_id"],
            data={
                "event": "owner_approved",
                "approval_id": cmd.approval_id,
                "action_id": action["action_id"],
                "actor": principal.actor_id,
                "verified_channel": principal.channel,
                "payload_hash": approval["payload_hash"],
                "registry_version": approval["registry_version"],
                "revision": approval["revision"],
            },
        )
        # A later approval of the same action type clears an earlier rejection
        # note for that prospect so it no longer blocks future work.
        if action["prospect_id"]:
            prior = conn.execute(
                "SELECT value FROM memory_entries WHERE scope='prospect' AND scope_id=? "
                "AND key=? AND forgotten=0 AND tombstone=0 AND superseded_by IS NULL "
                "ORDER BY observed_at DESC, rowid DESC LIMIT 1",
                (action["prospect_id"], f"owner_feedback:{action['action_type']}"),
            ).fetchone()
            if prior is not None and str(prior["value"]).startswith("rejected:"):
                self._record_owner_feedback(
                    conn,
                    action=action,
                    decision="approved",
                    reason=cmd.note or "owner approved action",
                    actor_id=principal.actor_id,
                    command_id=cmd.command_id,
                    approval_id=cmd.approval_id,
                    now_iso=now_iso,
                )
        return {"status": "applied", "approval_id": cmd.approval_id, "action_id": action["action_id"],
                "action_status": "eligible"}

    def _cmd_reject_approval(self, conn, principal: Principal, cmd: RejectApprovalCommand) -> dict[str, Any]:
        approval = self._approval_row(conn, cmd.approval_id)
        if approval is None:
            raise CommandRejected("unknown_approval")
        if approval["status"] != "pending":
            raise CommandRejected(f"approval_not_pending:{approval['status']}")
        now_iso = self._now_iso()
        reason = cmd.reason or "rejected_by_owner"
        action = self._action_row(conn, approval["action_id"])
        conn.execute("UPDATE approvals SET status='rejected', approved_by=?, decided_at=?, reason=? WHERE approval_id=?",
                     (principal.actor_id, now_iso, reason, cmd.approval_id))
        conn.execute("UPDATE outbox_actions SET status='rejected', held_reason=?, updated_at=? WHERE action_id=?",
                     (reason, now_iso, approval["action_id"]))
        self._trace(conn, TraceKind.POLICY_DECISION, action_id=approval["action_id"],
                    data={"event": "owner_rejected", "approval_id": cmd.approval_id, "reason": reason,
                          "actor": principal.actor_id})
        self._record_owner_feedback(
            conn,
            action=action,
            decision="rejected",
            reason=reason,
            actor_id=principal.actor_id,
            command_id=cmd.command_id,
            approval_id=cmd.approval_id,
            now_iso=now_iso,
        )
        return {"status": "applied", "approval_id": cmd.approval_id, "reason": reason}

    def _cmd_reject_draft(self, conn, principal: Principal, cmd: RejectDraftCommand) -> dict[str, Any]:
        action = self._action_row(conn, cmd.action_id)
        if action is None:
            raise CommandRejected("unknown_action")
        if action["status"] not in ("pending_approval", "eligible", "held"):
            raise CommandRejected(f"action_not_rejectable:{action['status']}")
        now_iso = self._now_iso()
        reason = cmd.reason or "rejected_by_owner"
        conn.execute("UPDATE outbox_actions SET status='rejected', held_reason=?, updated_at=? WHERE action_id=?",
                     (reason, now_iso, cmd.action_id))
        conn.execute("UPDATE approvals SET status='rejected', reason=? WHERE action_id=? AND status='pending'",
                     (reason, cmd.action_id))
        self._trace(conn, TraceKind.POLICY_DECISION, action_id=cmd.action_id, prospect_id=action["prospect_id"],
                    data={"event": "draft_rejected", "reason": reason, "actor": principal.actor_id})
        self._record_owner_feedback(
            conn,
            action=action,
            decision="rejected",
            reason=reason,
            actor_id=principal.actor_id,
            command_id=cmd.command_id,
            now_iso=now_iso,
        )
        return {"status": "applied", "action_id": cmd.action_id, "reason": reason}

    def _cmd_edit_draft(self, conn, principal: Principal, cmd: EditDraftCommand) -> dict[str, Any]:
        action = self._action_row(conn, cmd.action_id)
        if action is None:
            raise CommandRejected("unknown_action")
        if action["status"] not in ("pending_approval", "held"):
            raise CommandRejected(f"action_not_editable:{action['status']}")
        if action["held_reason"] in {"subject_forgotten", "contact_opted_out", "contact_on_hold"}:
            raise CommandRejected(f"action_not_editable:{action['held_reason']}")
        payload = json.loads(action["payload"])
        template_id = payload.get("template_id")
        template = self.registry.template(template_id) if template_id else None
        if template is None:
            raise CommandRejected("unknown_template")
        product = self.registry.get_optional("product", payload.get("product_id"))
        proposal_payload = (payload.get("proposal") or {}).get("payload") or {}
        order_id_value = payload.get("order_id") or proposal_payload.get("order_id")
        status_value = payload.get("status") or proposal_payload.get("status")
        try:
            rendered = render_message(
                template=template,
                product=product,
                contact_name=payload.get("contact_name", "there"),
                company=payload.get("company", ""),
                free_text=cmd.new_free_text,
                claim_refs=payload.get("claim_refs") or [],
                price_credits=payload.get("price_credits"),
                price_revision_id=payload.get("price_revision_id"),
                order_id=order_id_value,
                status=status_value,
                subject_context=payload.get("subject_context"),
            )
        except ClaimBlocked as exc:
            raise CommandRejected(f"edit_blocked:{exc.reason}") from exc
        now_iso = self._now_iso()
        proposal = payload.get("proposal") or {}
        proposal["free_text"] = cmd.new_free_text
        payload["proposal"] = proposal
        payload["free_text"] = cmd.new_free_text
        payload["rendered"] = rendered
        payload["template_version"] = template.version
        payload["template_kind"] = template.kind
        payload["payload_revision"] = int(action["payload_revision"]) + 1
        new_hash = payload_hash(payload)
        revision = int(action["payload_revision"]) + 1
        conn.execute("UPDATE approvals SET status='superseded', reason='payload_edited' WHERE action_id=? AND status='pending'",
                     (cmd.action_id,))
        conn.execute(
            "UPDATE outbox_actions SET payload=?, rendered_payload=?, payload_hash=?, payload_revision=?, "
            "status='pending_approval', updated_at=? WHERE action_id=?",
            (json.dumps(payload, sort_keys=True), rendered["body"], new_hash, revision, now_iso, cmd.action_id),
        )
        approval_id = self._id("apr")
        expires_at = iso(self._now() + timedelta(seconds=self.settings.approval_ttl_seconds))
        conn.execute(
            "INSERT INTO approvals(approval_id, action_id, operation_id, revision, requested_at, requested_by, status, "
            "expires_at, payload_hash, recipient, registry_version, price_credits, product_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                approval_id,
                cmd.action_id,
                action["operation_id"],
                revision,
                now_iso,
                "operator",
                "pending",
                expires_at,
                new_hash,
                action["contact_id"],
                action["registry_version"],
                action["price_credits"],
                payload.get("product_id"),
            ),
        )
        conn.execute("UPDATE outbox_actions SET approval_id=? WHERE action_id=?", (approval_id, cmd.action_id))
        self._insert_approval_request_action(
            conn,
            approval_id=approval_id,
            action_id=cmd.action_id,
            action_type=action["action_type"],
            prospect_id=action["prospect_id"],
            recipient=action["contact_id"],
            target_payload_hash=new_hash,
            registry_version=action["registry_version"],
            revision=revision,
            price_credits=action["price_credits"],
            product_id=payload.get("product_id"),
            expires_at=expires_at,
            rendered_body=rendered["body"],
            now_iso=now_iso,
        )
        if template_id:
            edit_scope, edit_scope_id = (
                ("prospect", action["prospect_id"])
                if action["prospect_id"]
                else ("business", "owner")
            )
            edit_entry_id = remember(
                conn,
                scope=edit_scope,
                scope_id=edit_scope_id,
                key=f"owner_edit:{template_id}",
                value=cmd.new_free_text,
                source=f"owner_command:{cmd.command_id}",
                observed_at=now_iso,
                source_type="owner_edit",
                meta={
                    "template_id": template_id,
                    "prospect_id": action["prospect_id"],
                    "action_id": cmd.action_id,
                    "actor": principal.actor_id,
                },
            )
            self._trace(
                conn,
                TraceKind.MEMORY,
                action_id=cmd.action_id,
                work_item_id=action["work_item_id"],
                prospect_id=action["prospect_id"],
                data={
                    "event": "owner_edit_recorded",
                    "template_id": template_id,
                    "entry_id": edit_entry_id,
                    "scope": edit_scope,
                    "scope_id": edit_scope_id,
                    "actor": principal.actor_id,
                },
            )
        self._trace(
            conn,
            TraceKind.POLICY_DECISION,
            action_id=cmd.action_id,
            prospect_id=action["prospect_id"],
            data={"event": "draft_edited", "actor": principal.actor_id, "new_hash": new_hash,
                  "revision": revision, "new_approval_id": approval_id, "template_id": template_id},
        )
        return {"status": "applied", "action_id": cmd.action_id, "payload_hash": new_hash,
                "revision": revision, "approval_id": approval_id}

    def _invalidate_actions_for_change(
        self,
        conn,
        *,
        scope_type: str,
        target_id: str | None,
        new_version: str,
        reason: str,
        now_iso: str,
        product_price: int | None = None,
        price_revision_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM outbox_actions WHERE status IN ('pending_approval','eligible','held') ORDER BY created_at"
        ).fetchall()
        affected: list[dict[str, Any]] = []
        for row in rows:
            if row["action_type"] in {"owner_notice", "pipeline_update"}:
                continue
            payload = json.loads(row["payload"])
            product_id = payload.get("product_id") or (payload.get("order") or {}).get("product_id")
            agent_id = (payload.get("proposal") or {}).get("agent_id")
            if scope_type == "product" and product_id != target_id:
                continue
            if scope_type == "agent" and agent_id != target_id:
                continue
            if scope_type == "template" and payload.get("template_id") != target_id:
                continue
            if scope_type not in {"business", "product", "agent", "template"}:
                continue
            conn.execute(
                "UPDATE outbox_actions SET status='held', held_reason=?, updated_at=? WHERE action_id=?",
                (reason, now_iso, row["action_id"]),
            )
            conn.execute(
                "UPDATE approvals SET status='stale', reason=? WHERE action_id=? AND status IN ('pending','approved')",
                (reason, row["action_id"]),
            )
            affected.append(
                {
                    "action_id": row["action_id"],
                    "action_type": row["action_type"],
                    "prospect_id": row["prospect_id"],
                    "contact_id": row["contact_id"],
                    "opportunity_id": payload.get("opportunity_id"),
                    "operation_id": row["operation_id"],
                    "outbox_key": row["outbox_key"],
                    "price_credits": row["price_credits"],
                    "product_id": product_id,
                }
            )
            if row["action_type"] == "quote":
                opp = self._opportunity_row(conn, row["prospect_id"])
                opp_id = opp["opportunity_id"] if opp else payload.get("opportunity_id")
                work_item_id, created = self._enqueue_work(
                    conn,
                    purpose="reprice",
                    cause_key=f"reprice:{row['action_id']}:{new_version}",
                    prospect_id=row["prospect_id"],
                    opportunity_id=opp_id,
                    payload={
                        "prospect_id": row["prospect_id"],
                        "opportunity_id": opp_id,
                        "contact_id": row["contact_id"],
                        "product_id": product_id,
                        "original_action_id": row["action_id"],
                        "original_operation_id": row["operation_id"],
                        "original_outbox_key": row["outbox_key"],
                        "previous_price_credits": row["price_credits"],
                        "new_price_credits": product_price,
                        "price_revision_id": price_revision_id,
                    },
                )
                if created:
                    affected[-1]["requeued_work"] = work_item_id
            elif row["action_type"] == "pilot_order":
                if row["prospect_id"]:
                    self._insert_owner_notice_action(
                        conn,
                        action_ref=f"stale_order:{row['action_id']}:{new_version}",
                        title="Held pilot order after change",
                        body=(
                            f"Pilot order {row['action_id']} for {row['prospect_id']} was held because "
                            f"{reason}; fresh owner approval and terms are required."
                        ),
                        prospect_id=row["prospect_id"],
                        now_iso=now_iso,
                        metadata={"action_id": row["action_id"], "reason": reason},
                    )
        return affected

    def _cmd_update_price(self, conn, principal: Principal, cmd: UpdatePriceCommand) -> dict[str, Any]:
        record = self.registry.get_record("product", cmd.product_id)
        current = validate_entry("product", record.data)
        if current.status != "active":
            raise CommandRejected("product_not_active")
        now = self._now()
        now_iso = iso(now)
        new_version = next_version(current.version, "minor")
        revision_num = 1
        match = re.match(r"^V(\d+)$", current.pricing.price_revision_id)
        if match:
            revision_num = int(match.group(1)) + 1
        new_revision = f"V{revision_num}"
        data = current.model_dump(mode="json")
        data["version"] = new_version
        data["pricing"]["list_price_credits"] = cmd.price_credits
        data["pricing"]["price_revision_id"] = new_revision
        data["pricing"]["effective_at"] = now_iso
        data["lineage"] = f"Price changed from {current.pricing.list_price_credits} to {cmd.price_credits} credits by {principal.actor_id}: {cmd.change_reason}"
        self.registry.insert_entry(
            "product", data, status="active", effective_at=now, created_at=now, change_reason=cmd.change_reason or "owner_price_change", supersede=True, conn=conn
        )
        self.terms_cache.invalidate(cmd.product_id)
        affected = self._invalidate_actions_for_change(
            conn,
            scope_type="product",
            target_id=cmd.product_id,
            new_version=new_version,
            reason="stale_price_version",
            now_iso=now_iso,
            product_price=cmd.price_credits,
            price_revision_id=new_revision,
        )
        self._trace(
            conn,
            TraceKind.REGISTRY_CHANGE,
            data={
                "event": "price_updated",
                "product_id": cmd.product_id,
                "old_price_credits": current.pricing.list_price_credits,
                "new_price_credits": cmd.price_credits,
                "old_revision": current.pricing.price_revision_id,
                "new_revision": new_revision,
                "registry_version": new_version,
                "effective_at": now_iso,
                "invalidated_actions": [a["action_id"] for a in affected],
                "actor": principal.actor_id,
            },
        )
        return {
            "status": "applied",
            "product_id": cmd.product_id,
            "registry_version": new_version,
            "price_revision_id": new_revision,
            "price_credits": cmd.price_credits,
            "effective_at": now_iso,
            "invalidated_actions": [a["action_id"] for a in affected],
            "requeued_work": [a["requeued_work"] for a in affected if a.get("requeued_work")],
        }

    def _cmd_update_rule(self, conn, principal: Principal, cmd: UpdateRuleCommand) -> dict[str, Any]:
        owner = self.registry.owner()
        now = self._now()
        now_iso = iso(now)
        new_version = next_version(owner.version, "minor")
        old_scope = next((r.scope for r in owner.rules if r.rule_id == cmd.rule_id), None)
        data = owner.model_dump(mode="json")
        data["version"] = new_version
        rules = data.setdefault("rules", [])
        updated = False
        for rule in rules:
            if rule["rule_id"] == cmd.rule_id:
                rule["text"] = cmd.text
                rule["scope"] = cmd.scope
                rule["source"] = f"owner_command:{cmd.command_id}"
                rule["created_at"] = now_iso
                updated = True
                break
        if not updated:
            rules.append(
                {
                    "rule_id": cmd.rule_id,
                    "text": cmd.text,
                    "scope": cmd.scope,
                    "owner_id": owner.owner_id,
                    "source": f"owner_command:{cmd.command_id}",
                    "created_at": now_iso,
                }
            )
        self.registry.insert_entry(
            "owner", data, status="active", effective_at=now, created_at=now,
            change_reason=cmd.rationale or f"rule {cmd.rule_id} updated", supersede=True, conn=conn,
        )
        def _scope_target(scope_value: str):
            if scope_value.startswith("product:"):
                return "product", scope_value.split(":", 1)[1]
            if scope_value.startswith("agent:"):
                return "agent", scope_value.split(":", 1)[1]
            return "business", None

        scope_type, target = _scope_target(cmd.scope)
        affected = self._invalidate_actions_for_change(
            conn,
            scope_type=scope_type,
            target_id=target,
            new_version=new_version,
            reason="rule_version_changed",
            now_iso=now_iso,
        )
        if old_scope and old_scope != cmd.scope:
            old_type, old_target = _scope_target(old_scope)
            old_affected = self._invalidate_actions_for_change(
                conn,
                scope_type=old_type,
                target_id=old_target,
                new_version=new_version,
                reason="rule_version_changed",
                now_iso=now_iso,
            )
            seen = {a["action_id"] for a in affected}
            for item in old_affected:
                if item["action_id"] not in seen:
                    affected.append(item)
                    seen.add(item["action_id"])
        self._trace(
            conn,
            TraceKind.REGISTRY_CHANGE,
            data={
                "event": "rule_updated",
                "rule_id": cmd.rule_id,
                "scope": cmd.scope,
                "owner_registry_version": new_version,
                "effective_at": now_iso,
                "invalidated_actions": [a["action_id"] for a in affected],
                "actor": principal.actor_id,
            },
        )
        return {
            "status": "applied",
            "rule_id": cmd.rule_id,
            "owner_registry_version": new_version,
            "effective_at": now_iso,
            "invalidated_actions": [a["action_id"] for a in affected],
        }

    def _cmd_approve_template(self, conn, principal: Principal, cmd: ApproveTemplateCommand) -> dict[str, Any]:
        now = self._now()
        now_iso = iso(now)
        existing = self.registry.get_optional("instruction", cmd.template_id)
        version = next_version(existing.version, "minor") if existing else "1.0.0"
        data = {
            "template_id": cmd.template_id,
            "version": version,
            "status": "approved",
            "kind": cmd.template_kind,
            "subject_template": cmd.subject_template,
            "body_template": cmd.body_template,
            "allowed_free_text": cmd.allowed_free_text,
            "requires_approval": cmd.requires_approval,
            "free_text_sentences": list(cmd.free_text_sentences),
            "owner_scope": "business",
        }
        self.registry.insert_entry(
            "instruction", data, status="active", effective_at=now, created_at=now,
            change_reason=f"template approved by {principal.actor_id}", supersede=True, conn=conn,
        )
        affected = self._invalidate_actions_for_change(
            conn,
            scope_type="template",
            target_id=cmd.template_id,
            new_version=version,
            reason="template_version_changed",
            now_iso=now_iso,
        )
        self._trace(conn, TraceKind.REGISTRY_CHANGE,
                    data={"event": "template_approved", "template_id": cmd.template_id, "version": version,
                          "invalidated_actions": [a["action_id"] for a in affected],
                          "actor": principal.actor_id, "effective_at": now_iso})
        return {"status": "applied", "template_id": cmd.template_id, "version": version,
                "invalidated_actions": [a["action_id"] for a in affected], "effective_at": now_iso}

    def _cmd_stop(self, conn, principal: Principal, cmd: StopCommand) -> dict[str, Any]:
        control = self._control(conn)
        new_version = int(control["control_version"]) + 1
        now_iso = self._now_iso()
        conn.execute(
            "UPDATE control SET stopped=1, control_version=?, updated_at=?, reason=? WHERE id=1",
            (new_version, now_iso, cmd.reason),
        )
        self._trace(conn, TraceKind.CONTROL,
                    data={"event": "stop", "actor": principal.actor_id, "control_version": new_version,
                          "reason": cmd.reason, "stopped": True, "effective_at": now_iso})
        return {"status": "applied", "stopped": True, "control_version": new_version, "effective_at": now_iso}

    def _cmd_resume(self, conn, principal: Principal, cmd: ResumeCommand) -> dict[str, Any]:
        control = self._control(conn)
        new_version = int(control["control_version"]) + 1
        now_iso = self._now_iso()
        conn.execute(
            "UPDATE control SET stopped=0, control_version=?, updated_at=?, reason=? WHERE id=1",
            (new_version, now_iso, cmd.reason),
        )
        self._trace(conn, TraceKind.CONTROL,
                    data={"event": "resume", "actor": principal.actor_id, "control_version": new_version,
                          "reason": cmd.reason, "stopped": False, "effective_at": now_iso})
        return {"status": "applied", "stopped": False, "control_version": new_version, "effective_at": now_iso}

    def stop(self, *, credential: str, reason: str = "", command_id: str | None = None) -> dict[str, Any]:
        return self.submit_owner_command(
            StopCommand(command_id=command_id or self._id("cmd"), issued_at=self._now(), reason=reason),
            credential,
        )

    def resume(self, *, credential: str, reason: str = "", command_id: str | None = None) -> dict[str, Any]:
        return self.submit_owner_command(
            ResumeCommand(command_id=command_id or self._id("cmd"), issued_at=self._now(), reason=reason),
            credential,
        )

    def is_stopped(self) -> bool:
        return bool(self._control()["stopped"])

    def _cmd_set_goal(self, conn, principal: Principal, cmd: SetGoalCommand) -> dict[str, Any]:
        now = self._now()
        now_iso = iso(now)
        conn.execute("UPDATE goals SET active=0")
        goal_id = self._id("goal")
        conn.execute(
            "INSERT INTO goals(goal_id, metric, target, window_start, window_end, counting_rule, created_at, active) "
            "VALUES(?,?,?,?,?,?,?,1)",
            (goal_id, cmd.metric, cmd.target, now_iso, iso(now + timedelta(days=cmd.window_days)),
             cmd.counting_rule, now_iso),
        )
        self._trace(conn, TraceKind.GOAL, data={"event": "goal_set", "metric": cmd.metric, "target": cmd.target,
                                                 "window_days": cmd.window_days, "actor": principal.actor_id})
        return {"status": "applied", "goal_id": goal_id, "metric": cmd.metric, "target": cmd.target}

    def _cmd_replace_fact(self, conn, principal: Principal, cmd: ReplaceFactCommand) -> dict[str, Any]:
        now_iso = self._now_iso()
        entry_id = remember(
            conn,
            scope=cmd.scope,
            scope_id=cmd.scope_id,
            key=cmd.key,
            value=cmd.value,
            source=f"owner_command:{cmd.command_id}",
            observed_at=now_iso,
            source_type="owner_verified_replacement",
            meta={"note": cmd.source_note},
        )
        invalidated: list[str] = []
        if cmd.scope == "prospect":
            rows = conn.execute(
                "SELECT action_id FROM outbox_actions WHERE prospect_id=? AND status IN ('pending_approval','eligible','held')",
                (cmd.scope_id,),
            ).fetchall()
        elif cmd.scope == "contact":
            rows = conn.execute(
                "SELECT action_id FROM outbox_actions WHERE contact_id=? AND status IN ('pending_approval','eligible','held')",
                (cmd.scope_id,),
            ).fetchall()
        elif cmd.scope == "work":
            rows = conn.execute(
                "SELECT action_id FROM outbox_actions WHERE work_item_id=? AND status IN ('pending_approval','eligible','held')",
                (cmd.scope_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT action_id FROM outbox_actions WHERE status IN ('pending_approval','eligible','held') "
                "AND action_type NOT IN ('owner_notice','pipeline_update')"
            ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE outbox_actions SET status='held', held_reason='fact_replaced', updated_at=? WHERE action_id=?",
                (now_iso, row["action_id"]),
            )
            conn.execute(
                "UPDATE approvals SET status='stale', reason='fact_replaced' WHERE action_id=? AND status IN ('pending','approved')",
                (row["action_id"],),
            )
            invalidated.append(row["action_id"])
        summary_filters = "scope=? AND scope_id=?"
        summary_params: list[Any] = [cmd.scope, cmd.scope_id]
        conn.execute(
            "UPDATE memory_entries SET forgotten=1, tombstone=1, value='', key='forgotten', meta='{}' "
            "WHERE forgotten=0 AND key='thread_summary' AND " + summary_filters,
            summary_params,
        )
        self._trace(conn, TraceKind.MEMORY, data={"event": "fact_replaced", "scope": cmd.scope,
                                                  "scope_id": cmd.scope_id, "key": cmd.key,
                                                  "entry_id": entry_id, "source": f"owner_command:{cmd.command_id}",
                                                  "invalidated_actions": invalidated,
                                                  "actor": principal.actor_id})
        return {"status": "applied", "entry_id": entry_id, "scope": cmd.scope, "scope_id": cmd.scope_id,
                "key": cmd.key, "invalidated_actions": invalidated}

    def _cmd_stakeholder_answer(self, conn, principal: Principal, cmd: StakeholderAnswerCommand) -> dict[str, Any]:
        owner = self.registry.owner()
        if principal.role != "owner":
            registered = next((s for s in owner.stakeholders if s.stakeholder_id == principal.actor_id), None)
            if registered is None:
                raise CommandRejected("not_a_registered_stakeholder")
            if cmd.topic not in registered.topics:
                raise CommandRejected("topic_out_of_scope")
            if cmd.scope != "business":
                raise CommandRejected("scope_out_of_authority")
            if cmd.activate_as_rule and not principal.has("rules.operational"):
                raise CommandRejected("scope_required:rules.operational")
        now = self._now()
        now_iso = iso(now)
        answer_id = self._id("ans")
        conn.execute(
            "INSERT INTO stakeholder_answers(answer_id, question_id, topic, answer, answered_by, verified_channel, "
            "scope, committed_at) VALUES(?,?,?,?,?,?,?,?)",
            (answer_id, cmd.note, cmd.topic, cmd.answer, principal.actor_id, principal.channel, cmd.scope, now_iso),
        )
        remember(
            conn,
            scope="business",
            scope_id="stakeholder_answers",
            key=f"answer:{cmd.topic}",
            value=cmd.answer,
            source=f"owner_command:{cmd.command_id}",
            observed_at=now_iso,
            source_type="stakeholder_answer",
            meta={"answered_by": principal.actor_id, "verified_channel": principal.channel, "scope": cmd.scope},
        )
        rule_result = None
        if cmd.activate_as_rule:
            owner_data = owner.model_dump(mode="json")
            new_version = next_version(owner.version, "minor")
            owner_data["version"] = new_version
            rule_id = f"SA-{re.sub(r'[^A-Za-z0-9]+', '-', cmd.topic).upper()}"
            rules = owner_data.setdefault("rules", [])
            for rule in rules:
                if rule["rule_id"] == rule_id:
                    rule["text"] = cmd.answer
                    rule["scope"] = cmd.scope
                    rule["source"] = f"stakeholder:{principal.actor_id}"
                    rule["created_at"] = now_iso
                    break
            else:
                rules.append(
                    {
                        "rule_id": rule_id,
                        "text": cmd.answer,
                        "scope": cmd.scope,
                        "owner_id": owner.owner_id,
                        "source": f"stakeholder:{principal.actor_id}",
                        "created_at": now_iso,
                    }
                )
            self.registry.insert_entry(
                "owner", owner_data, status="active", effective_at=now, created_at=now,
                change_reason=f"stakeholder answer recorded for {cmd.topic}", supersede=True, conn=conn,
            )
            if cmd.scope.startswith("product:"):
                scope_type, target = "product", cmd.scope.split(":", 1)[1]
            elif cmd.scope.startswith("agent:"):
                scope_type, target = "agent", cmd.scope.split(":", 1)[1]
            else:
                scope_type, target = "business", None
            affected = self._invalidate_actions_for_change(
                conn,
                scope_type=scope_type,
                target_id=target,
                new_version=new_version,
                reason="rule_version_changed",
                now_iso=now_iso,
            )
            rule_result = {
                "rule_id": rule_id,
                "owner_registry_version": new_version,
                "invalidated_actions": [a["action_id"] for a in affected],
            }
        self._trace(
            conn,
            TraceKind.MEMORY,
            data={"event": "stakeholder_answer", "answer_id": answer_id, "topic": cmd.topic,
                  "answered_by": principal.actor_id, "verified_channel": principal.channel,
                  "scope": cmd.scope, "activated_rule": rule_result},
        )
        return {"status": "applied", "answer_id": answer_id, "topic": cmd.topic, "answered_by": principal.actor_id,
                "rule": rule_result}

    def _cmd_adjust_plan(self, conn, principal: Principal, cmd: AdjustPlanCommand) -> dict[str, Any]:
        plan_id = self._id("plan")
        conn.execute(
            "INSERT INTO plans(plan_id, plan_ref, adjustment, metric, target, created_at) VALUES(?,?,?,?,?,?)",
            (plan_id, cmd.plan_ref, cmd.adjustment, cmd.metric, cmd.target, self._now_iso()),
        )
        self._trace(conn, TraceKind.GOAL, data={"event": "plan_adjusted", "plan_ref": cmd.plan_ref,
                                                "adjustment": cmd.adjustment, "metric": cmd.metric,
                                                "target": cmd.target, "actor": principal.actor_id})
        return {"status": "applied", "plan_id": plan_id, "plan_ref": cmd.plan_ref, "adjustment": cmd.adjustment}

    def _cmd_activate_candidate(self, conn, principal: Principal, cmd: ActivateCandidateCommand) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM candidates WHERE candidate_id=?", (cmd.candidate_id,)).fetchone()
        if row is None:
            raise CommandRejected("unknown_candidate")
        if row["status"] == "active":
            return {"status": "applied", "candidate_id": cmd.candidate_id, "candidate_status": "active"}
        results = json.loads(row["results"] or "null")
        required = json.loads(row["required_cases"] or "[]")
        if not results or not results.get("all_required_passed"):
            raise CommandRejected("candidate_failed_required_evals")
        case_results = results.get("case_results") or {}
        for case_id in required:
            if case_id not in case_results:
                raise CommandRejected(f"missing_required_eval:{case_id}")
            if not case_results[case_id].get("all_trials_passed"):
                raise CommandRejected(f"failed_required_eval:{case_id}")
        now_iso = self._now_iso()
        conn.execute(
            "UPDATE candidates SET status='active', activated_at=? WHERE candidate_id=?",
            (now_iso, cmd.candidate_id),
        )
        self._trace(conn, TraceKind.GOAL, data={"event": "candidate_activated", "candidate_id": cmd.candidate_id,
                                                "kind": row["kind"], "version": row["version"],
                                                "pass_power_k": results.get("pass_power_k")})
        return {"status": "applied", "candidate_id": cmd.candidate_id, "candidate_status": "active"}

    def _cmd_redrive_dead_letter(self, conn, principal: Principal, cmd: RedriveDeadLetterCommand) -> dict[str, Any]:
        letter = conn.execute("SELECT * FROM dead_letters WHERE letter_id=?", (cmd.letter_id,)).fetchone()
        if letter is None:
            raise CommandRejected("unknown_dead_letter")
        if letter["status"] not in ("quarantined", "repaired"):
            raise CommandRejected(f"dead_letter_not_redrivable:{letter['status']}")
        if letter["source_table"] != "work_items":
            raise CommandRejected("unsupported_dead_letter_source")
        work = conn.execute("SELECT * FROM work_items WHERE work_item_id=?", (letter["source_id"],)).fetchone()
        if work is None:
            raise CommandRejected("missing_source_work_item")
        payload = json.loads(letter["payload"] or "{}")
        if cmd.repair:
            payload.update(cmd.repair)
        now_iso = self._now_iso()
        original_cause = letter["original_cause"] or letter["cause"]
        # A model failure says nothing about the work itself, so a redriven item
        # gets the full retry ladder again.
        model_failure = str(original_cause or "").startswith("model_")
        retry_count = 0 if model_failure else int(work["retry_count"] or 0) + 1
        conn.execute(
            "UPDATE work_items SET payload=?, status=?, failure_cause=NULL, next_retry_at=NULL, "
            "updated_at=?, retry_count=? WHERE work_item_id=?",
            (json.dumps(payload, sort_keys=True), WorkStatus.QUEUED.value, now_iso, retry_count, work["work_item_id"]),
        )
        conn.execute(
            "UPDATE dead_letters SET status='redriven', resolved_at=?, resolution=?, original_cause=? WHERE letter_id=?",
            (now_iso, f"redrive_queued:{work['work_item_id']}", original_cause, cmd.letter_id),
        )
        self._trace(
            conn,
            TraceKind.DEAD_LETTER,
            work_item_id=work["work_item_id"],
            prospect_id=work["prospect_id"],
            data={"event": "dead_letter_redriven", "letter_id": cmd.letter_id, "work_item_id": work["work_item_id"],
                  "original_cause": original_cause, "cause": letter["cause"], "repair_keys": sorted(cmd.repair.keys()),
                  "actor": principal.actor_id},
        )
        return {"status": "applied", "letter_id": cmd.letter_id, "work_item_id": work["work_item_id"],
                "original_cause": original_cause, "requeued": True}

    def _forget_work_ids(self, conn, scope: str, scope_id: str) -> list[str]:
        if scope == "work":
            row = conn.execute(
                "SELECT work_item_id FROM work_items WHERE work_item_id=?", (scope_id,)
            ).fetchone()
            return [row["work_item_id"]] if row else []
        if scope == "prospect":
            return [
                r["work_item_id"]
                for r in conn.execute(
                    "SELECT work_item_id FROM work_items WHERE prospect_id=? ORDER BY rowid", (scope_id,)
                ).fetchall()
            ]
        if scope == "contact":
            contact = conn.execute(
                "SELECT prospect_id FROM contacts WHERE contact_id=?", (scope_id,)
            ).fetchone()
            if contact is None:
                return []
            event_ids = {
                r["event_id"]
                for r in conn.execute(
                    "SELECT event_id FROM inbox_events WHERE contact_id=?", (scope_id,)
                ).fetchall()
            }
            matched: list[str] = []
            for row in conn.execute(
                "SELECT work_item_id, payload, inbound_event_id FROM work_items WHERE prospect_id=? ORDER BY rowid",
                (contact["prospect_id"],),
            ).fetchall():
                try:
                    payload = self._safe_json(row["payload"])
                except Exception:
                    payload = {}
                event = payload.get("latest_event") or {}
                if (
                    payload.get("contact_id") == scope_id
                    or event.get("contact_id") == scope_id
                    or (row["inbound_event_id"] and row["inbound_event_id"] in event_ids)
                ):
                    matched.append(row["work_item_id"])
            return matched
        return [
            r["work_item_id"]
            for r in conn.execute(
                "SELECT work_item_id FROM work_items WHERE prospect_id IS NULL ORDER BY rowid"
            ).fetchall()
        ]

    def _forget_flow_trace_ids(
        self, conn, scope: str, scope_id: str, work_ids: list[str]
    ) -> list[str]:
        ids: set[str] = set()
        work_set = set(work_ids)
        prospective_rows = conn.execute(
            "SELECT work_item_id, prospect_id, action_id, data FROM traces"
        ).fetchall()
        matched_flows: set[str] = set()
        for row in prospective_rows:
            in_work = row["work_item_id"] in work_set
            include = False
            if scope == "work":
                include = in_work
            elif scope == "prospect":
                include = in_work or row["prospect_id"] == scope_id
            elif scope == "contact":
                include = in_work
            else:
                include = in_work or row["prospect_id"] is None
            if not include:
                continue
            data = self._safe_json(row["data"])
            for key in ("flow_trace_id", "langfuse_trace_id"):
                value = data.get(key)
                if value:
                    matched_flows.add(str(value))
                    ids.add(str(value))
        # Include every trace record sharing a matched flow id (e.g. ingress,
        # policy and receipt observations with no work_item_id).
        if matched_flows:
            for row in prospective_rows:
                data = self._safe_json(row["data"])
                for key in ("flow_trace_id", "langfuse_trace_id"):
                    value = data.get(key)
                    if value and str(value) in matched_flows:
                        ids.add(str(value))
        return sorted(ids)

    def _run_forget_scrub(
        self, command_id: str, fallback_result: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        job = self.db.fetch_one(
            "SELECT * FROM redaction_jobs WHERE command_id=?", (command_id,)
        )
        if job is None:
            return dict(fallback_result or {})
        result = self._safe_json(job["result"]) if job["result"] else dict(fallback_result or {})
        if job["status"] == "complete":
            return result
        try:
            terms = json.loads(base64.b64decode(job["terms"] or "").decode("utf-8"))
        except Exception:
            try:
                terms = json.loads(job["terms"] or "[]")
            except Exception:
                terms = []
        work_ids = json.loads(job["work_ids"] or "[]")
        flow_ids = json.loads(job["flow_ids"] or "[]")
        status = "complete"
        error: str | None = None
        try:
            from . import service as _service_module

            files_changed = _service_module.scrub_files(self.scrub_roots, terms)
            graph_scrub = self.agent_runtime.scrub_threads(work_ids, terms)
            telemetry_redactions = self.telemetry.delete_traces(flow_ids) if flow_ids else 0
            self.db.compact()
            result["files_scrubbed"] = int(result.get("files_scrubbed") or 0) + files_changed
            result["graph_threads_scrubbed"] = max(len(work_ids), 1 if graph_scrub and work_ids else 0)
            result["graph_checkpoint_rows_removed"] = int(
                result.get("graph_checkpoint_rows_removed") or 0
            ) + graph_scrub
            result["telemetry_traces_redacted"] = int(
                result.get("telemetry_traces_redacted") or 0
            ) + telemetry_redactions
            result["scrub_status"] = "complete"
            result.pop("scrub_error", None)
        except Exception as exc:  # noqa: BLE001 - persisted job remains retryable
            status = "pending"
            error = f"{type(exc).__name__}:{str(exc)[:240]}"
            result["scrub_status"] = "pending"
            result["scrub_error"] = error
        updated_iso = self._now_iso()
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE redaction_jobs SET status=?, attempts=attempts+1, last_error=?, result=?, "
                "terms=?, updated_at=? WHERE command_id=?",
                (
                    status,
                    error,
                    json.dumps(result, sort_keys=True, default=str),
                    "[]" if status == "complete" else (job["terms"] or ""),
                    updated_iso,
                    command_id,
                ),
            )
            conn.execute(
                "UPDATE owner_commands SET result=? WHERE command_id=?",
                (json.dumps(result, sort_keys=True, default=str), command_id),
            )
            self._trace(
                conn,
                TraceKind.MEMORY,
                data={
                    "event": "retention_scrubbed",
                    "command_id": command_id,
                    "status": status,
                    "scope": job["scope"],
                    "scope_id": job["scope_id"],
                    "files_scrubbed": result.get("files_scrubbed", 0),
                    "graph_checkpoint_rows_removed": result.get("graph_checkpoint_rows_removed", 0),
                    "telemetry_traces_redacted": result.get("telemetry_traces_redacted", 0),
                    "scrub_error": error,
                },
            )
        return result

    def _handle_forget_command(self, principal: Principal, cmd: ForgetSubjectCommand) -> dict[str, Any]:
        with self._write_tx() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS redaction_jobs("
                "job_id TEXT PRIMARY KEY, command_id TEXT NOT NULL UNIQUE, scope TEXT NOT NULL, "
                "scope_id TEXT NOT NULL, terms TEXT NOT NULL, work_ids TEXT NOT NULL, flow_ids TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, "
                "result TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            existing_job = conn.execute(
                "SELECT * FROM redaction_jobs WHERE command_id=?", (cmd.command_id,)
            ).fetchone()
            if existing_job is not None and existing_job["status"] == "complete":
                result = self._safe_json(existing_job["result"])
                self._record_command(conn, principal, cmd, "applied", result)
                return result
            work_ids = self._forget_work_ids(conn, cmd.scope, cmd.scope_id)
            flow_ids = self._forget_flow_trace_ids(conn, cmd.scope, cmd.scope_id, work_ids)
            result, terms = forget_in_transaction(
                conn,
                scope=cmd.scope,
                scope_id=cmd.scope_id,
                reason=cmd.reason,
                requested_by=principal.actor_id,
                now_iso=self._now_iso(),
            )
            work_ids = list(result.get("target_work_ids") or work_ids)
            result["graph_threads_scrubbed"] = 0
            result["scrub_status"] = "pending"
            now_iso = self._now_iso()
            conn.execute(
                "INSERT OR REPLACE INTO redaction_jobs(job_id, command_id, scope, scope_id, terms, work_ids, "
                "flow_ids, status, attempts, last_error, result, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,0,NULL,?,?,?)",
                (
                    self._id("redact"),
                    cmd.command_id,
                    cmd.scope,
                    cmd.scope_id,
                    base64.b64encode(json.dumps(terms).encode("utf-8")).decode("ascii"),
                    json.dumps(work_ids),
                    json.dumps(flow_ids),
                    "pending",
                    json.dumps(result, sort_keys=True, default=str),
                    now_iso,
                    now_iso,
                ),
            )
            self._trace(conn, TraceKind.MEMORY, data={"event": "subject_forgotten", **result})
            self._record_command(conn, principal, cmd, "applied", result)
        return self._run_forget_scrub(cmd.command_id, result)

    def register_candidate(
        self,
        *,
        candidate_id: str,
        kind: str,
        version: str,
        required_cases: list[str],
        results: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO candidates(candidate_id, kind, version, data, status, created_at, "
                "required_cases, results) VALUES(?,?,?,?,?,?,?,?)",
                (
                    candidate_id,
                    kind,
                    version,
                    json.dumps(data or {}, sort_keys=True),
                    "candidate",
                    self._now_iso(),
                    json.dumps(required_cases),
                    json.dumps(results, sort_keys=True) if results is not None else None,
                ),
            )

    def activate_candidate(self, candidate_id: str, credential: str) -> dict[str, Any]:
        return self.submit_owner_command(
            ActivateCandidateCommand(
                command_id=self._id("cmd"), issued_at=self._now(), candidate_id=candidate_id
            ),
            credential,
        )
