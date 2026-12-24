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

- Real-model sales run not done: the four-week results and evals use the deterministic scripted model, not a real provider.
- Sim Hours untested against the real service: no live endpoint, assignment connection or webhook registration was exercised.
- Market tool names guessed: `src/operator_agent/simhours_mcp/world_mapping.py` defaults are unverified until captured from a practice `tools/list` and mapped with `SIMHOURS_WORLD_TOOLS_JSON`.
- Injection detector is heuristic: `src/operator_agent/core/injection.py` matches named text patterns and cannot catch every paraphrase; owner approval and policy gates remain authoritative.
- Retries depend on `tick`: `serve` has no internal timer, so deferred model failures are requeued only on the next Sim Hours `tick`/heartbeat.

## Product claim evidence limits

- `acceptance-review` (`review-c1`, `review-c2`) is an owner-authored service definition, not demonstrated by any run; `pinned_commit` is `owner-definition`, not a commit. The registry marks these claims `VERIFIED (true)`, so the owner decides whether to treat them as definitions or mark them unverified.
- `forge-c1` is **PARTLY** supported: the harness accepts one client request/order and gates a decision-module release against a discovered mold, but has no explicit backlog-item/acceptance-criteria input or arbitrary application source generator; recorded Run 2 evidence used the legacy deterministic Halden handler and legacy gate/examiner rows.
- `forge-c2` is **PARTLY** supported: release-gate behavioral checks run deterministically on synthetic local probes or practice-reset state, not a client-supplied fixture field, and are not an independent LLM examiner or live-product proof.
- `forge-c3` is **PARTLY** supported: accepted changes have release records, release notes and separately recorded checks, but there is no per-change receipt and release notes do not record files changed or checks run; release commit SHAs were not verified against remote repositories by the exporter.
- No measured live-model cost or quality is claimed. Evidence is pinned to harness commit `ce587deb24794380ece0c5af12597490be9d3b13`; recorded Run 2 artifacts cover the archived workspace only and do not include an unseen client run.

## System claims

| Claim | Evidence | Status |
|---|---|---|
| Model output never directly creates external effects; proposals pass policy/approval and receipt-backed dispatch. | `src/operator_agent/worker/service.py`, `worker/dispatch.py`, `core/policy.py`; Phase 1–4 tests | Local verified |
| Quote, discount, pilot-order and scope authority require exact owner command approval; stale prices/rules/templates invalidate pending drafts. | `tests/phase3/test_policy_and_recovery.py`, `tests/phase3/test_audit_hardening.py`, `tests/phase3/test_regression_matrix.py` | Local verified |
| Duplicate deliveries and retry/restart reconcile to one effect using stable operation/order ids. | `tests/phase3/test_regression_matrix.py`, `tests/phase4/test_http_adapters.py` | Local fixture verified; live sandbox pending |
| External HTTP contract adapters and Docker packaging are present and pass read-only/container smoke tests. | `tests/phase4/`, `Dockerfile`, `docker-compose.yml`, `scripts/container_smoke.sh` | Local/container verified; credentialed smoke pending |
| Four-week synthetic evaluation exports weekly memory, traces, receipts, costs and repeated evals. | `memory/`, `traces/`, `evals/eval-results.json`, `RESULTS.md` | Local synthetic verified |
| Model failures retry/defer/back up without losing work; injection is flagged and follow-ups capped per week. | `tests/phase8/test_model_failures.py`, `tests/phase9/test_safety_limits.py`, `src/operator_agent/core/injection.py` | Local fixture verified |
| Self-hosted Langfuse/approved-model/Sim Hours/Forge live integration works in production. | Not in tracked evidence; credentialed checks pending | Not claimed yet — credentials/contract verification pending |

## Not claimed

- No claim that a live Sim Hours/Forge sandbox or real customer data was contacted.
- No claim that a real model performed a sales run.
- No claim that a historical pre-fix build was evaluated; the faulty baseline is an explicit fixture.
- No claim of production model quality/cost outside the scripted deterministic model.

## Evidence index

- `OFFER.md` — product offer, limits, claims and evidence files.
- `RULES.md` — owner rules, scopes, sources and spend limits.
- `RESULTS.md`, `CONTEXT.md`, `FAILURES.md`, `AUTONOMY.md`, `ARCHITECTURE.md`.
- `traces/claims.json`, `traces/costs.json`, `evals/eval-results.json`.
