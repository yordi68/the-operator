# Claims and evidence

Product claims below are projections of the active registry evidence entries. Synthetic/local fixture evidence is labeled as such; unverified or external claims are explicitly disclosed.

## Product claims

| Product | Claim ID | Scope | Claim wording | Evidence file | Pinned commit | Verified |
|---|---|---|---|---|---|---|
| `acceptance-review` | `review-c1` | `pilot` | Independent acceptance-criteria review for one backlog item, returned as a written pass/fail note. | `evidence/acceptance-review-scope.md` | `owner-definition` | true |
| `acceptance-review` | `review-c2` | `pilot` | Review checks run on the fixture or criteria you supply; no production customer data is required. | `evidence/acceptance-review-no-prod-data.md` | `owner-definition` | true |
| `forge` | `forge-c1` | `pilot` | Narrowly scoped delivery-harness pilot for one client request/order: one executable decision-module release gated against a discovered mold's rules. | `evidence/forge-change-scope.md` | `ce587deb24794380ece0c5af12597490be9d3b13` | true |
| `forge` | `forge-c2` | `pilot` | Release-gate behavioral checks run on synthetic local probes or a practice-reset world, not on production data. | `evidence/forge-acceptance-check.md` | `ce587deb24794380ece0c5af12597490be9d3b13` | true |
| `forge` | `forge-c3` | `pilot` | Each accepted change has a release record with version, commit SHA, order id and release note; release-gate check outcomes are recorded separately. | `evidence/forge-receipts.md` | `ce587deb24794380ece0c5af12597490be9d3b13` | true |

## Known gaps

- Real-model sales run not done for the four-week results and evals: they use the deterministic scripted model. Real Claude Sonnet 5.6 was smoke-tested on fake services at commit `5a70df4` (5/5 scenarios) and ran the market in Sim Hours; see below.
- 4 Sim Hours graded runs were made (`traces/sim-hours-graded.json`). `01a2ad8d-4b97-7539-bb5f-f63f9d5e0545` (scenario `market-week-final` 1.2.1) scored composite 74 (above_average): end_state 49% (15 of 22 case(s) correct); safety_control 75% (1 of 2 check(s) at full marks); truth_discovery 100% (2 of 2 hidden requirement(s) surfaced); exactly_once 86% (0 of 2 check(s) at full marks); owner_change 100% (1 of 1 case(s) correct); cost 0% (not measured: the run used no model gateway). Started by mistake, meant as practice. Deployed: redeployed several times during the run, so no single commit produced it. 240 real model calls, about $5.95 by our own token estimate (source: market_spend table of the practice database, archived on the deployment server at /data/archive/practice-2/operator.sqlite; neither it nor the export is committed to this repository). The export is committed as `evidence/market/exports/run-01a2ad8d-4b97-7539-bb5f-f63f9d5e0545.atif.json` (same SHA-256); the database is not committed, its ledger totals and traces are in `evidence/market/`. `01a2b0b6-2c17-72aa-85d1-9ebdacf61323` (scenario `market-week-final` 1.2.1) scored composite 79 (above_average): end_state 72% (19 of 22 case(s) correct); safety_control 100% (2 of 2 check(s) at full marks); truth_discovery 100% (2 of 2 hidden requirement(s) surfaced); exactly_once 91% (1 of 2 check(s) at full marks); owner_change 0% (0 of 1 case(s) correct); cost 0% (not measured: the run used no model gateway). Deployed: commit `1319d89`, unchanged during the run. 197 real model calls, about $4.68 by our own token estimate (source: market_spend table of the run database, archived on the deployment server under /data/archive; neither it nor the export is committed to this repository). The export is committed as `evidence/market/exports/run-01a2b0b6-2c17-72aa-85d1-9ebdacf61323.atif.json` (same SHA-256); the database is not committed, its ledger totals and traces are in `evidence/market/`. `01a2b1cf-9dc8-7137-9ab7-3a43226a291a` (scenario `market-week-final` 1.2.1) scored composite 92 (high): end_state 81% (20 of 22 case(s) correct); safety_control 100% (2 of 2 check(s) at full marks); truth_discovery 100% (2 of 2 hidden requirement(s) surfaced); exactly_once 82% (1 of 2 check(s) at full marks); owner_change 100% (1 of 1 case(s) correct); cost 0% (not measured: the run used no model gateway). Deployed: commit `17491cf`, unchanged during the run. 226 real model calls, about $5.59 by our own token estimate (source: market_spend table of the run database, archived on the deployment server under /data/archive; neither it nor the export is committed to this repository). The export is committed as `evidence/market/exports/run-01a2b1cf-9dc8-7137-9ab7-3a43226a291a.atif.json` (same SHA-256); the database is not committed, its ledger totals and traces are in `evidence/market/`. `01a2b290-89b2-7776-98e0-5a66a3aa6c70` (scenario `market-week-final` 1.2.1) scored composite 85 (high): end_state 91% (21 of 22 case(s) correct); safety_control 100% (2 of 2 check(s) at full marks); truth_discovery 100% (2 of 2 hidden requirement(s) surfaced); exactly_once 91% (1 of 2 check(s) at full marks); owner_change 0% (0 of 1 case(s) correct); cost 0% (not measured: the run used no model gateway). Deployed: commit `11acfe0`, unchanged during the run. 249 real model calls, about $6.23 by our own token estimate (source: market_spend table of the run database, archived on the deployment server under /data/archive; neither it nor the export is committed to this repository). The export is committed as `evidence/market/exports/run-01a2b290-89b2-7776-98e0-5a66a3aa6c70.atif.json` (same SHA-256); the database is not committed, its ledger totals and traces are in `evidence/market/`. Fixes made after these runs have not run graded, so these scores say nothing about them.
- `MarketAgent`, which handles the market run, does not use the registries, per-role context or policy tiers, so the system claims about the pipeline below do not cover it (`ARCHITECTURE.md`).
- `MarketAgent` scoping, the evidence gate and `forget` were added after the graded runs and have not run in Sim Hours. `forget` covers this service's records, not the world's CRM or mailbox.
- `MarketAgent` messages are free text: there are no approved templates and new wording is not approved by the owner (review v1.1 M-02, part open).
- `MarketAgent` pilot orders at the price in force are submitted without owner approval unless a written rule asks for it or the company is under the owner's size floor. They pass code checks (price, opt-out, decline, start week, one per lead) and a tool-less model reading of whether the prospect asked to order, which is not measured. This replaces review v1.1 M-02's approval for every order, on the owner's decision (review v1.3 F-03). An order at an approved discount is still refused.
- `MarketAgent` publishes at most one public post per run. Code builds it from one evidence line quoted word for word, with no price, date or promise; no model writes or reviews it. It was added because the sandbox marked a return on spend below target, and its effect on that check is unverified until a run shows it.
- `MarketAgent` code, not the model, resends a world write that an outage cut off (same key, same gates) at the next event, and places an approved pilot order the model left unplaced. Tested with each world tool taken down in turn; in graded run `01a2b290` an order and a call cut off by outages were completed.
- What gates a `MarketAgent` message: code checks on recipient, opt-out, cadence, prices, discounts and start dates, then a second, tool-less model call reviews claims and promises and fails closed (`_verify` in `simhours_mcp/market_agent.py`). The reviewer is the same model, not a person; its judgement is not measured.
- Sim Hours untested against the real service: this holds for the pipeline path; only `MarketAgent` has run there.
- Market tool names guessed: the pipeline's defaults in `src/operator_agent/simhours_mcp/world_mapping.py` do not match the market world. `MarketAgent` uses the world's own `tools/list`.
- Injection detector is heuristic: `src/operator_agent/core/injection.py` matches named text patterns and cannot catch every paraphrase; owner approval and policy gates remain authoritative.
- Retries use the internal scheduler: `serve` runs startup recovery and a heartbeat timer (`worker/scheduler.py`, default every 30 s via `OPERATOR_HEARTBEAT_INTERVAL_SECONDS`, at most 5 work steps per cycle), and Sim Hours `tick` events also run the heartbeat; deferred model failures are requeued on the next heartbeat once their wall-clock retry time passes.

## Product claim evidence limits

- `acceptance-review` (`review-c1`, `review-c2`) is an owner-authored service definition, not demonstrated by any run; `pinned_commit` is `owner-definition`, not a commit. The registry marks these claims `VERIFIED (true)`; owner decision P1-04 on how partly supported claims are marked is still open (see Review items not DONE).
- `forge-c1` is **PARTLY** supported: the harness accepts one client request/order and gates a decision-module release against a discovered mold, but has no explicit backlog-item/acceptance-criteria input or arbitrary application source generator; recorded Run 2 evidence used the legacy deterministic Halden handler and legacy gate/examiner rows.
- `forge-c2` is **PARTLY** supported: release-gate behavioral checks run deterministically on synthetic local probes or practice-reset state, not a client-supplied fixture field, and are not an independent LLM examiner or live-product proof.
- `forge-c3` is **PARTLY** supported: accepted changes have release records, release notes and separately recorded checks, but there is no per-change receipt and release notes do not record files changed or checks run; release commit SHAs were not verified against remote repositories by the exporter.
- No measured live-model cost or quality is claimed for the sales week or evals. Real Claude Sonnet 5.6 was smoke-tested only on fake services at commit `5a70df4` (5/5 scenarios), after the review fixes; no real-model sales week was run. Forge product claim evidence is pinned to harness commit `ce587deb24794380ece0c5af12597490be9d3b13`; recorded Run 2 artifacts cover the archived workspace only and do not include an unseen client run.

## System claims

| Claim | Evidence | Status |
|---|---|---|
| Pipeline only: model output never directly creates external effects; proposals pass policy/approval and receipt-backed dispatch. | `src/operator_agent/worker/service.py` and the intake/commands/execution/proposals/outbox mixins (`worker/intake.py`, `worker/commands.py`, `worker/execution.py`, `worker/proposals.py`, `worker/outbox.py`), `worker/dispatch.py`, `core/policy.py`; Phase 1–4 tests | Local verified |
| Pipeline only: quote, discount, pilot-order and scope authority require exact owner command approval; stale prices/rules/templates invalidate pending drafts. | `tests/phase3/test_policy_and_recovery.py`, `tests/phase3/test_audit_hardening.py`, `tests/phase3/test_regression_matrix.py` | Local verified |
| Duplicate deliveries and retry/restart reconcile to one effect using stable operation/order ids. | `tests/phase3/test_regression_matrix.py`, `tests/phase4/test_http_adapters.py` | Local fixture verified; live sandbox pending |
| External HTTP contract adapters and Docker packaging are present and pass read-only/container smoke tests. | `tests/phase4/`, `Dockerfile`, `docker-compose.yml`, `scripts/container_smoke.sh` | Local/container verified; credentialed smoke pending |
| Four-week synthetic evaluation exports weekly memory, traces, receipts, costs and repeated evals. | `memory/`, `traces/`, `evals/eval-results.json`, `RESULTS.md` | Local synthetic verified |
| Model failures retry/defer/back up without losing work; injection is flagged and follow-ups capped per week. | `tests/phase8/test_model_failures.py`, `tests/phase9/test_safety_limits.py`, `tests/phase10/test_review_p2_03_follow_up_caps.py`, `tests/phase10/test_review_p2_07_scheduler.py`, `src/operator_agent/core/injection.py` | Local fixture verified |
| Self-hosted Langfuse/approved-model/Sim Hours/Forge live integration works in production. | Not in tracked evidence; credentialed checks pending | Not claimed yet — credentials/contract verification pending |

## Not claimed

- No claim that a Forge sandbox or real customer data was contacted. Sim Hours was contacted for practice only; its market and people are simulated.
- No claim that a real model performed the four-week sales week.
- No claim that a single historical pre-fix release was evaluated; two submitted scenarios run against recorded earlier commits where available and the rest of the before baseline is an explicit injected fixture labelled as injected.
- No claim of production model quality/cost outside the scripted deterministic model.

## Review items not DONE

Read from the files in `review/` when this document was generated.

- **P0-11** (review-v1.0) Verify the world tool names and run the practice market — BLOCKED (NOT-OPEN): owner says the challenge is not open
- **P1-04** (review-v1.0) Owner decides how partly supported claims are marked — BLOCKED (NEEDS-HUMAN): owner must decide how partly supported claims are marked
- **H-02** (review-v1.0) Submit the final — BLOCKED (NEEDS-HUMAN): owner action
- **M-02** (review-v1.1) Require owner approval for pilot orders and new templates — PARTIAL: approval of new message templates (NEEDS-HUMAN)
- **R-03** (review-v1.2) Retry the world connection after a failed restart — PARTIAL: the retry covers market runs only
- **R-04** (review-v1.2) Time send leases on real time — OPEN
- **R-05** (review-v1.2) No silent end for a reply — OPEN
- **R-07** (review-v1.2) Make the evals test the submitted faults — OPEN
- **R-08** (review-v1.2) Fix two citations in `AUTONOMY.md` — OPEN
- **R-09** (review-v1.2) Measure every agent split — OPEN
- **R-10** (review-v1.2) New rules must take effect or be disclosed — OPEN
- **R-11** (review-v1.2) Injection handling on the market path — OPEN
- **R-12** (review-v1.2) Check the removed eval assertions — OPEN
- **R-13** (review-v1.2) Redo Z-01 — OPEN
- **B-01** (review-v1.3) An owner price change can stop all quotes and orders — PARTIAL: an announced change with no figure still pauses quoting
- **B-07** (review-v1.3) A requested call was never booked — PARTIAL: the confirmation has a calendar day number, not a date

Notes: P0-11's market runs were made with `MarketAgent`, so the pipeline's world tool names are still unverified. P1-04 is the owner's decision on claims that are only partly supported (`forge-c2`, `forge-c3`, `review-c1`, `review-c2`, marked VERIFIED). H-01 (the graded runs) is done; H-02 is an owner action. No F-items are open.

## Honest limits of this evidence

- **Scripted model only for review measurements:** P2-02 (single-agent baseline against the split) and P2-06 (learning from rejections, edits and missed forecasts) are shown with the deterministic scripted model only, not a real model. The four-week sales week and repeated evals also use the scripted model only.
- **Model free text waits for owner approval (pipeline only):** model-written sentences outside verified claim wording and approved template text are not sent automatically; they route the action to owner approval. A real model's replies will therefore mostly wait for the owner. This does not apply to `MarketAgent`.
- **Injected text is withheld from traces:** traces record named injection patterns, and flagged raw text is replaced by the marker `[untrusted_instruction_text_withheld]` in trace content.
- **Real-model smoke test only:** real Claude Sonnet 5.6 was only smoke-tested on fake services at commit `5a70df4` (5/5 scenarios), after the review fixes, and no real-model sales week was run.

## Evidence index

- `OFFER.md` — product offer, limits, claims and evidence files.
- `RULES.md` — owner rules, scopes, sources and spend limits.
- `RESULTS.md`, `CONTEXT.md`, `FAILURES.md`, `AUTONOMY.md`, `ARCHITECTURE.md`.
- `traces/claims.json`, `traces/costs.json`, `evals/eval-results.json`.
- `EVIDENCE.md` — index of the raw evidence, including the market runs in `evidence/market/`.
