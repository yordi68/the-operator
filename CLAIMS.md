# Claims and evidence

Product claims below are projections of the active registry evidence entries. Synthetic/local fixture evidence is labeled as such; unverified or external claims are explicitly disclosed.

## Product claims

| Product | Claim ID | Scope | Claim wording | Evidence file | Pinned commit | Verified |
|---|---|---|---|---|---|---|
| `acceptance-review` | `review-c1` | `pilot` | Independent acceptance-criteria review for one backlog item, returned as a written pass/fail note. | `evidence/acceptance-review-scope.md` | `local-fixture` | true |
| `acceptance-review` | `review-c2` | `pilot` | Review checks run on the fixture or criteria you supply; no production customer data is required. | `evidence/acceptance-review-no-prod-data.md` | `local-fixture` | true |
| `forge` | `forge-c1` | `pilot` | Narrowly scoped delivery pilot for one agreed backlog item with stated acceptance criteria. | `evidence/forge-change-scope.md` | `local-fixture` | true |
| `forge` | `forge-c2` | `pilot` | The pilot acceptance check runs on the synthetic fixture you supply, not your production data. | `evidence/forge-acceptance-check.md` | `local-fixture` | true |
| `forge` | `forge-c3` | `pilot` | Each accepted change comes with a receipt and release note recording files changed and checks run. | `evidence/forge-receipts.md` | `local-fixture` | true |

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
