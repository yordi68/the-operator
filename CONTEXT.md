# Context architecture

Generated from the active registry and weekly evidence exports. Every agent invocation assembles a fresh scoped context from SQLite; no agent sees another prospect's thread, and prospect text is data rather than instructions.

## Active registry revision

- Owner: Ada Quinn (`ada_quinn`) version `1.1.0`.
- Registered products: `acceptance-review`@1.0.0, `forge`@1.1.0.
- Registered agents: `lead`@1.0.0, `pilot_delivery`@1.0.0, `prospect_engagement`@1.0.0, `research`@1.0.0.
- Registered templates: 6; owner rules: 14.

## Role recipes, tools and boundaries

| Agent | Version | Context sources | Budget (tokens) | Kept out | Memory reads → writes | Tools (write-back) |
|---|---|---|---|---|---|---|
| `lead` | `1.0.0` | goal, pipeline_aggregates, capacity, exceptions, work_brief, report_data | 4000 | other_prospect_messages, contact_emails, owner_credentials, sealed_fixtures | business, work_summary → work | read_pipeline_metrics, read_work_brief, delegate_task |
| `pilot_delivery` | `1.0.0` | signed_terms, owner_rules, product_terms, order_state, contact, prospect | 5000 | other_prospects, prospect_replies, owner_credentials, sealed_fixtures | business, prospect, work → work | read_signed_terms, read_order_status, propose_order, propose_status_update |
| `prospect_engagement` | `1.0.0` | contact, prospect, opportunity, thread, commitments, terms, offer_claims, fit_finding, memory_facts, calendar_slots, requote | 5200 (first_contact 5200, follow_up 5200, reply 6000) | other_prospects, owner_credentials, sealed_fixtures, other_contact_threads | business, prospect, contact, work → prospect, contact, work | read_prospect_thread, propose_message, propose_quote, propose_booking, propose_handoff |
| `research` | `1.0.0` | prospect_profile, contacts, product_offer, owner_rules, memory_facts, owner_discovery | 8000 | other_prospects, message_threads, owner_credentials, sealed_fixtures | business, prospect → prospect | read_prospect_profile, read_product_evidence, propose_research_finding, ask_stakeholder_question |

Write-back is the tools column plus the memory writes column: `propose_*`, `delegate_task` and `ask_stakeholder_question` create proposals or delegated work, `read_*` tools only read, and every memory write goes through `remember()` with a source and time. The assembler scopes every query to the work prospect/contact and excludes every other prospect ID (`prospect:<id>`) and `sealed_fixtures` for every invocation (`context/assembler.py:ContextAssembler.assemble`, `excluded_scopes`); cross-prospect recipients are rejected at proposal commit and the approval recipient is rechecked at release. Inbound text matching the injection heuristic is labelled `untrusted_data` (`context/assembler.py:_label_untrusted_message`), and flagged raw text is withheld from trace content (`context/assembler.py:_withhold_injected_text`). Model free text that is not verified claim wording or approved template text routes the action to owner approval (`core/render.py:approved_free_text_sentences` / `unapproved_free_text_sentences`, `core/policy.py:_free_text_needs_approval` / `evaluate_gate`).

## Measured context sizes

Measured tokens come from `context_assembled` rows in `traces/traces.jsonl`; budgets come from the active registry recipe (`ContextRecipe.budget_for` in `contracts/registry.py`).

| Agent | Task kind | Variant | Budget | Runs | Max measured | Avg measured | Compacted |
|---|---|---|---|---|---|---|---|
| `lead` | `lead.plan` | — | 4000 | 45 | 3728 | 2832.5 | 0 |
| `lead` | `lead.report` | — | 4000 | 4 | 3997 | 3827.0 | 0 |
| `pilot_delivery` | `pilot.prepare_order` | — | 5000 | 10 | 4613 | 4507.6 | 0 |
| `pilot_delivery` | `pilot.status_update` | — | 5000 | 20 | 4149 | 4037.3 | 0 |
| `prospect_engagement` | `engagement.first_contact` | first_contact | 5200 | 30 | 4228 | 4133.5 | 0 |
| `prospect_engagement` | `engagement.follow_up` | follow_up | 5200 | 16 | 5004 | 4641.7 | 0 |
| `prospect_engagement` | `engagement.reply` | reply | 6000 | 36 | 5989 | 5185.5 | 2 |
| `prospect_engagement` | `engagement.requote` | reply | 6000 | 1 | 5293 | 5293.0 | 0 |
| `research` | `research.assess` | — | 8000 | 35 | 4108 | 4016.4 | 0 |

## Shared facts and their single source

| Fact | Single source | Read path | Write path |
|---|---|---|---|
| Prices, price revision, pilot terms, delivery channel, claims/evidence files, limits, objections | Product registry entry (`registry_entries` kind `product`, loaded from `registry/products.json` through `registries/defaults.py` / `registry/entries.py`) | `RegistryStore.products()` → `worker/execution.py:_business_context` → `ContextAssembler.assemble` scoped to the opportunity product | `UpdatePriceCommand` handled by `worker/commands.py:_cmd_update_price` creates a new product version and invalidates stale drafts |
| Offer and claim wording | `product.claims` in the same product entry | `core/render.py:claim_block` and the protected `product_offer_and_claims` section built by `context/assembler.py:ContextAssembler.assemble` | Registry entry change; `OFFER.md` generated by `core/registry_docs.py` |
| Owner rules, discount policy, stakeholders, spend limits | Owner registry entry (`registry_entries` kind `owner`, loaded from `registry/owner.json`) | `RegistryStore.owner()` → `worker/execution.py:_business_context`; only agents whose recipe includes `owner_rules`/`terms`/`product_terms` receive rules | `UpdateRuleCommand` handled by `worker/commands.py:_cmd_update_rule` creates a new owner version and invalidates affected actions |
| Approved templates | Instruction registry entries (`registry_entries` kind `instruction`, loaded from `registry/instructions.json`) | `RegistryStore.templates()` → `_business_context`; protected `approved_templates` built by `context/assembler.py:ContextAssembler.assemble` (task-kind scoped) | `ApproveTemplateCommand` handled by `worker/commands.py:_cmd_approve_template` |
| Goal | `goals` table (`active=1`) | `worker/execution.py:_gather_raw` and `worker/execution.py:_business_context` | `SetGoalCommand` handled by `worker/commands.py:_cmd_set_goal` |
| Prospect/contact history | `prospects`, `contacts`, `messages`, `opportunities`, `inbox_events` tables | `worker/execution.py:_gather_raw` scoped by `prospect_id`/`contact_id` | Message/opportunity writes during proposal commit and dispatch |
| Commitments | `commitments` table (`status='open'`) | `worker/execution.py:_gather_raw` → protected `open_commitments` built by `context/assembler.py:ContextAssembler.assemble` | Inserted at receipt commit from `proposal.commitments` (`worker/dispatch.py:_commit_receipt`) |
| Scoped memory facts | `memory_entries` table keyed by `(scope, scope_id, key)` | `worker/execution.py:_gather_raw` (`active_facts` in `core/memory_ops.py`) → `memory_facts` in `context/assembler.py:ContextAssembler.assemble` (bounded and protected for outreach) | `remember` (`core/memory_ops.py`); `ReplaceFactCommand` handled by `worker/commands.py:_cmd_replace_fact` |
| Pilot and order state | `pilots`, `delivery_orders` tables | `worker/execution.py:_latest_pilot`/`_latest_order` | Pilot terms commit (`worker/proposals.py:_commit_pilot_terms`) and delivery receipt commit (`worker/dispatch.py:_commit_receipt`) |
| Calendar slots | Calendar adapter `next_business_slots` | `worker/execution.py:_gather_raw` | Read-only |
| Spend | `spend_reservations`, `spend_ledger` tables | `core/spend.py:SpendLedger` | Reserve/settle in `core/spend.py:SpendLedger` |
| Context traces | `traces` table kind `context_assembled` | `evidence.py:export_runtime_evidence` | Assembled by `context/assembler.py:ContextAssembler.assemble` (`ContextTrace`) and recorded by `worker/execution.py:_record_context_trace` |

## Replacement and forgetting

- **Replacement:** `remember()` (`core/memory_ops.py:remember`) inserts a new row with `supersedes=<old entry_id>` and sets the old row's `superseded_by=<new entry_id>` for the same `(scope, scope_id, key)`. `active_facts` (`core/memory_ops.py:active_facts`) returns only rows with `forgotten=0`, `tombstone=0` and `superseded_by IS NULL`; `snapshot_memory` (`evidence.py:snapshot_memory`) exports every entry with a status (`active`, `replaced` carrying `superseded_by`, or `forgotten` with the value withheld) so replacements and tombstones stay visible beside active state. `ReplaceFactCommand` (handled by `worker/commands.py:_cmd_replace_fact`) writes an owner-verified replacement with source `owner_command:<id>`; owner draft edits are stored as scoped memory key `owner_edit:<template_id>` (prospect scope for a prospect action, business otherwise; `worker/commands.py:_cmd_edit_draft`), and owner rejections/edits are stored as `owner_feedback:<action_type>` (`worker/commands.py:_record_owner_feedback`).
- **Forgetting:** `ForgetSubjectCommand` → `_handle_forget_command` (`worker/commands.py:_handle_forget_command`) → `forget_in_transaction` (`core/memory_ops.py`) sets `forgotten=1, tombstone=1, value='', key='forgotten'` on scoped memory entries, writes a `redaction_tombstones` row, holds unsent actions and marks approvals stale, cancels queued/deferred work, redacts messages/receipts/proposals/outbox/commitments/checkpoints/traces, and preserves active contact suppression. A durable `redaction_jobs` row retries scrubbing exports, the checkpoint DB and telemetry (`worker/commands.py:_run_forget_scrub`, `core/memory_ops.py:scrub_files`); compaction checkpoints the WAL and vacuums (`persistence/db.py:Database.compact`). Contact/prospect shells keep only the identity needed for suppression.

## Commitments through compaction

- `ContextAssembler.assemble` adds protected sections (`current_terms`, `current_owner_rules`, `product_offer_and_claims`, `approved_templates`, `goal`, `open_commitments`, `thread_promises`, and task-required sections such as `prospect`, `contact`, `requote` and `report_data`) before optional sections; if a protected section does not fit, optional sections are dropped first, and if protected sections alone exceed the budget it raises `ContextBudgetExceeded` (`context/assembler.py:ContextAssembler.assemble`).
- Only thread messages are compacted: messages beyond `max_recent_messages` or the remaining budget are dropped and summarized into `thread_summary` (`context/assembler.py:ContextAssembler.assemble`). `open_commitments` is a separate protected section read from the `commitments` table, so structured commitments survive compaction.
- Promise text (P2-04): `ContextAssembler` deterministically extracts commitment-like sentences from thread message text (`_collect_promises` / `_promise_sentences`) into a protected `thread_promises` section and pins them in the compaction summary, in addition to the `open_commitments` section read from structured records.

## Isolation, compaction and persistence

- Prospect/contact/work/business memory is read through scoped IDs; the assembler scopes queries to the work prospect/contact, proposal commit rejects cross-prospect recipients, and release rechecks the approval recipient.
- Protected sections carry active terms, owner rules, offer/claims, templates, goal, open commitments, thread promises, task-required sections and (for outreach) bounded prospect memory facts before recent history; token budgets are role/variant specific and overflow is compacted or refused.
- Stable LangGraph threads (`work:<work_id>`, `work:<work_id>:<agent_id>`) are checkpointed durably in `<database>.langgraph.sqlite`; a restart resumes pending state and revalidates leases/control.
- Context traces record section text (with injected raw text withheld), source IDs, registry versions, exclusions, measured tokens, compacted flag, compaction summary, dropped message IDs, truncated fields, trigger and flow trace id (`context/assembler.py:ContextAssembler.assemble`, `ContextTrace` in `contracts/actions.py`, recorded by `worker/execution.py:_record_context_trace`).

## Weekly memory snapshots

| Week | Active entries | Captured at |
|---|---|---|
| 1 | 295 | 2026-01-12T08:00:00+00:00 |
| 2 | 321 | 2026-01-19T08:00:00+00:00 |
| 3 | 380 | 2026-01-26T08:00:00+00:00 |
| 4 | 377 | 2026-02-02T08:00:00+00:00 |

## Evidence

- `memory/week-01.json` … `memory/week-04.json`
- `traces/traces.jsonl`, `traces/claims.json`, `traces/costs.json`
- `traces/runtime-summary.json`, `evidence` sections in `RESULTS.md`
- Registry entries and code: `registry/*.json` (loaded by `src/operator_agent/registries/defaults.py` / `registries/entries.py` / `registries/store.py`), `src/operator_agent/context/assembler.py`, `src/operator_agent/core/memory_ops.py`, `src/operator_agent/worker/execution.py`, `src/operator_agent/worker/commands.py`, `src/operator_agent/worker/proposals.py`, `src/operator_agent/worker/dispatch.py`


## Market run context (`MarketAgent`)

The assembler and recipes above are not used for the Sim Hours market. `MarketAgent._system` builds each prompt from the role's goal, the hard rules, the run brief, the policy pages, owner changes and the owner team's answers, plus:

| Role | People and channels in the prompt | Left out |
|---|---|---|
| lead, event about no single company | everyone | nothing |
| lead, task about one company | that company and the owner's team | other companies |
| engagement, delivery, research | the company in hand and the owner's team | other companies |

Delivery is also not given the evidence catalogue. The reviewer gets the brief, rules, evidence, owner changes and answers, and one person's history. A role working on one company is refused reads and writes about another. The task message carries the event and that person's history. **The graded runs ran before this scoping:** every role then saw every company.

Measured in the graded runs (provider-reported input tokens per call, **before** per-company scoping):

| Run | Role | Calls | Min | Average | Max |
|---|---|---|---|---|---|
| graded-74 | delivery | 15 | 7110 | 7839 | 9436 |
| graded-74 | engagement | 110 | 8250 | 9366 | 11973 |
| graded-74 | lead | 88 | 7699 | 12950 | 21380 |
| graded-74 | reviewer | 27 | 1726 | 2160 | 2974 |
| graded-79 | delivery | 8 | 7965 | 8332 | 8775 |
| graded-79 | engagement | 84 | 9065 | 10118 | 12671 |
| graded-79 | lead | 72 | 8399 | 12436 | 16563 |
| graded-79 | reviewer | 33 | 353 | 2416 | 3232 |
| graded-85 | delivery | 32 | 7784 | 8835 | 10497 |
| graded-85 | engagement | 96 | 9082 | 10181 | 13040 |
| graded-85 | lead | 86 | 8416 | 13348 | 22339 |
| graded-85 | reviewer | 35 | 410 | 2514 | 3406 |
| graded-92 | delivery | 26 | 7950 | 8855 | 10347 |
| graded-92 | engagement | 84 | 9082 | 9964 | 12518 |
| graded-92 | lead | 81 | 8416 | 13175 | 24853 |
| graded-92 | research | 3 | 6926 | 9015 | 10165 |
| graded-92 | reviewer | 32 | 410 | 2354 | 3480 |

The same three mails on the captured three-company world, real model, before and after scoping (`evidence/market/compare/model-*.json`):

| Role | Calls before | Average input tokens before | Calls after | Average input tokens after |
|---|---|---|---|---|
| delivery | 12 | 4810 | 14 | 4151 |
| engagement | 20 | 6254 | 21 | 5957 |
| lead | 33 | 6561 | 32 | 6435 |
| reviewer | 11 | 1570 | 11 | 1571 |

Prompts naming a contact at another company: 65 of 76 before, 0 of 78 after.

A lead delegates to specialists through a tool loop of at most 16 model turns each:

| Role | Tools |
|---|---|
| lead | `view`, `crm_list_leads`, `crm_get_lead`, `policy_read`, `world_channel_list`, `world_channel_inbox`, `calendar_list_bookings`, `teamchat_get_approval`, `request_approval`, `teamchat_post`, `ask_person`, `crm_upsert_lead` |
| engagement | `crm_get_lead`, `world_channel_send`, `crm_record_opt_out`, `crm_record_inbound_contact`, `calendar_list_slots`, `calendar_book_call`, `calendar_list_bookings`, `crm_create_quote`, `crm_request_discount`, `crm_upsert_lead`, `ask_person`, `request_approval`, `teamchat_get_approval` |
| delivery | `crm_get_lead`, `crm_submit_delivery_order`, `crm_get_delivery_order`, `ask_person`, `request_approval`, `teamchat_get_approval`, `crm_upsert_lead` |
| research | `view`, `crm_get_lead`, `ask_person`, `world_channel_inbox` |
