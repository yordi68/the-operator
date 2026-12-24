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

- `acceptance-review` (`review-c1`, `review-c2`) is an owner-authored service definition, not demonstrated by any run. The delivery harness at `ce587deb24794380ece0c5af12597490be9d3b13` has no acceptance-review implementation, tests, fixture intake or run data; `pinned_commit` is `owner-definition`, not a commit. Its claims remain marked `VERIFIED (true)` in the registry, so the owner decides whether to mark them unverified or keep them as definitions.
- `forge-c1` is **PARTLY** supported. The harness accepts one client request/order and gates a decision-module release against a discovered mold, but has no explicit backlog-item or client-stated acceptance-criteria input, no arbitrary application source generator, and the deterministic template is clinic-style only; Run 2 used the legacy deterministic Halden handler and legacy gate/examiner rows, not the newer generic runtime/codegen/behavioral gate.
- `forge-c2` is **PARTLY** supported. Release-gate behavioral checks run on synthetic local probes or practice-reset state, not a client-supplied fixture field. They are deterministic, not an independent LLM examiner or full live-product/live-world proof; Harbor R1/R3 and unknown/non-appointment mold rules are uncovered; Run 2 recorded no behavioral_checks rows and no model_calls rows, and cost was not measured.
- `forge-c3` is **PARTLY** supported. Accepted changes have release records, release notes and separately recorded check rows, but there is no per-change receipt and release notes do not record files changed or checks run. Run 2's 14 checks are legacy gate/examiner rows; release commit SHAs were not verified against remote product repositories by the exporter.
- No measured live-model cost or quality is claimed. Evidence is pinned to harness commit `ce587deb24794380ece0c5af12597490be9d3b13`; Run 2 artifacts cover the archived workspace only and do not include the unseen Friday client run.

## System claims

| Claim | Evidence | Status |
|---|---|---|
| Model output never directly creates external effects; proposals pass policy/approval and receipt-backed dispatch. | `src/operator_agent/worker/service.py`, `worker/dispatch.py`, `core/policy.py`; Phase 1–4 tests | Local verified |
| Quote, discount, pilot-order and scope authority require exact owner command approval; stale prices/rules/templates invalidate pending drafts. | `tests/phase3/test_policy_and_recovery.py`, `test_audit_hardening.py`, `test_regression_matrix.py` | Local verified |
| Duplicate deliveries and retry/restart reconcile to one effect using stable operation/order ids. | `tests/phase3/test_regression_matrix.py`, `tests/phase4/test_http_adapters.py` | Local fixture verified; live sandbox pending |
| External HTTP contract adapters and Docker packaging are present and pass read-only/container smoke tests. | `tests/phase4/`, `Dockerfile`, `docker-compose.yml`, `scripts/container_smoke.sh`, `artifacts/phase4/gate-report.md` | Local/container verified; credentialed smoke pending |
| Four-week synthetic evaluation exports weekly memory, traces, receipts, costs and repeated evals. | `memory/`, `traces/`, `evals/eval-results.json`, `RESULTS.md` | Local synthetic verified |
| Self-hosted Langfuse/approved-model/Sim Hours/Forge live integration works in production. | `artifacts/phase4/gate-report.md` deferred items | Not claimed yet — credentials/contract verification pending |

## Not claimed

- No claim that a live Sim Hours/Forge sandbox or real customer data was contacted.
- No claim that a historical pre-fix build was evaluated; the faulty baseline is an explicit fixture.
- No claim of production model quality/cost outside the scripted deterministic model.

## Evidence index

- `OFFER.md` — product offer, limits, claims and evidence files.
- `RULES.md` — owner rules, scopes, sources and spend limits.
- `RESULTS.md`, `CONTEXT.md`, `FAILURES.md`, `AUTONOMY.md`, `ARCHITECTURE.md`.
- `traces/claims.json`, `traces/costs.json`, `evals/eval-results.json`.
