# Context architecture

Generated from the active registry and weekly evidence exports. Every agent invocation assembles a fresh scoped context from SQLite; no agent sees another prospect's thread, and prospect text is data rather than instructions.

## Active registry revision

- Owner: Ada Quinn (`ada_quinn`) version `1.1.0`.
- Registered products: `acceptance-review`@1.0.0, `forge`@1.1.0.
- Registered agents: `lead`@1.0.0, `pilot_delivery`@1.0.0, `prospect_engagement`@1.0.0, `research`@1.0.0.
- Registered templates: 6; owner rules: 14.

## Role recipes, tools and boundaries

| Agent | Version | Context sources | Budget | Memory reads/writes | Tools |
|---|---|---|---|---|---|
| `lead` | `1.0.0` | goal, pipeline_aggregates, capacity, exceptions, work_brief, report_data | 4000 | business, work_summary / work | read_pipeline_metrics, read_work_brief, delegate_task |
| `pilot_delivery` | `1.0.0` | signed_terms, owner_rules, product_terms, order_state, contact, prospect | 3000 | business, prospect, work / work | read_signed_terms, read_order_status, propose_order, propose_status_update |
| `prospect_engagement` | `1.0.0` | contact, prospect, opportunity, thread, commitments, terms, offer_claims, fit_finding, calendar_slots | 3000 | business, prospect, contact, work / prospect, contact, work | read_prospect_thread, read_offer_claims, read_calendar_slots, propose_message, propose_quote, propose_booking, propose_handoff |
| `research` | `1.0.0` | prospect_profile, contacts, product_offer, owner_rules, memory_facts | 4000 | business, prospect / prospect | read_prospect_profile, read_product_evidence, propose_research_finding, ask_stakeholder_question |

## Isolation, compaction and persistence

- Prospect/contact/work/business memory is read through scoped IDs; the assembler rejects cross-prospect recipients and identifiers before context assembly and release.
- Protected sections carry active owner terms, open commitments and receipts before recent history; token budgets are role/variant specific and overflow is compacted or refused.
- Stable LangGraph threads (`work:<work_id>`, `work:<work_id>:<agent_id>`) are checkpointed durably in `<database>.langgraph.sqlite`; a restart resumes pending state and revalidates leases/control.
- Context traces record source IDs, registry versions, exclusions, measured tokens and flow trace id.

## Weekly memory snapshots

| Week | Active entries | Captured at |
|---|---|---|
| 1 | 103 | 2026-01-12T08:00:00+00:00 |
| 2 | 112 | 2026-01-19T08:00:00+00:00 |
| 3 | 130 | 2026-01-26T08:00:00+00:00 |
| 4 | 130 | 2026-02-02T08:00:00+00:00 |

## Evidence

- `memory/week-01.json` … `memory/week-04.json`
- `traces/traces.jsonl`, `traces/claims.json`, `traces/costs.json`
- `traces/runtime-summary.json`, `evidence` sections in `RESULTS.md`
- Registry defaults/code: `src/operator_agent/registries/defaults.py`, `src/operator_agent/context/assembler.py`
