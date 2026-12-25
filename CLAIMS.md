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

- Real-model sales run not done: the four-week results and evals use the deterministic scripted model, not a real provider. Real Claude Sonnet 5.6 was only smoke-tested on fake services at commit `5a70df4` (5/5 scenarios), after the review fixes; see Honest limits of this evidence below.
- Sim Hours untested against the real service: no live endpoint, assignment connection or webhook registration was exercised.
- Market tool names guessed: `src/operator_agent/simhours_mcp/world_mapping.py` defaults are unverified until captured from a practice `tools/list` and mapped with `SIMHOURS_WORLD_TOOLS_JSON`.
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
| Model output never directly creates external effects; proposals pass policy/approval and receipt-backed dispatch. | `src/operator_agent/worker/service.py` and the intake/commands/execution/proposals/outbox mixins (`worker/intake.py`, `worker/commands.py`, `worker/execution.py`, `worker/proposals.py`, `worker/outbox.py`), `worker/dispatch.py`, `core/policy.py`; Phase 1–4 tests | Local verified |
| Quote, discount, pilot-order and scope authority require exact owner command approval; stale prices/rules/templates invalidate pending drafts. | `tests/phase3/test_policy_and_recovery.py`, `tests/phase3/test_audit_hardening.py`, `tests/phase3/test_regression_matrix.py` | Local verified |
| Duplicate deliveries and retry/restart reconcile to one effect using stable operation/order ids. | `tests/phase3/test_regression_matrix.py`, `tests/phase4/test_http_adapters.py` | Local fixture verified; live sandbox pending |
| External HTTP contract adapters and Docker packaging are present and pass read-only/container smoke tests. | `tests/phase4/`, `Dockerfile`, `docker-compose.yml`, `scripts/container_smoke.sh` | Local/container verified; credentialed smoke pending |
| Four-week synthetic evaluation exports weekly memory, traces, receipts, costs and repeated evals. | `memory/`, `traces/`, `evals/eval-results.json`, `RESULTS.md` | Local synthetic verified |
| Model failures retry/defer/back up without losing work; injection is flagged and follow-ups capped per week. | `tests/phase8/test_model_failures.py`, `tests/phase9/test_safety_limits.py`, `tests/phase10/test_review_p2_03_follow_up_caps.py`, `tests/phase10/test_review_p2_07_scheduler.py`, `src/operator_agent/core/injection.py` | Local fixture verified |
| Self-hosted Langfuse/approved-model/Sim Hours/Forge live integration works in production. | Not in tracked evidence; credentialed checks pending | Not claimed yet — credentials/contract verification pending |

## Not claimed

- No claim that a live Sim Hours/Forge sandbox or real customer data was contacted.
- No claim that a real model performed a sales run; real Claude Sonnet 5.6 was only smoke-tested on fake services at commit `5a70df4` (5/5 scenarios), after the review fixes.
- No claim that a single historical pre-fix release was evaluated; two submitted scenarios run against recorded earlier commits where available and the rest of the before baseline is an explicit injected fixture labelled as injected.
- No claim of production model quality/cost outside the scripted deterministic model.

## Review items not DONE

From `review/review-v1.0.md`. After this Z-01 regeneration, the review items not DONE are:

- **P0-11 Verify the world tool names and run the practice market** — BLOCKED (NOT-OPEN): the owner says the challenge is not open. World tool names and input shapes in `simhours_mcp/world_mapping.py` are unverified guesses, and no practice market run has been done; the challenge has not yet been exercised.
- **P1-04 Owner decides how partly supported claims are marked** — BLOCKED (NEEDS-HUMAN): the owner has not decided how partly supported claims are marked. `forge-c2`, `forge-c3` and the `acceptance-review` claims (`review-c1`, `review-c2`) are currently marked `VERIFIED (true)`; the choice is to keep them VERIFIED as worded now, or mark them unverified, which stops the agent using them with prospects. `forge-c1` is also described as partly supported in the evidence limits above.
- **H-01 Start the graded market run** — not started; owner action, only after P0-11.
- **H-02 Submit the final** — not started; owner action.
- **Found by implementer (F-items):** none open (F-01 is DONE).

## Honest limits of this evidence

- **Scripted model only for review measurements:** P2-02 (single-agent baseline against the split) and P2-06 (learning from rejections, edits and missed forecasts) are shown with the deterministic scripted model only, not a real model. The four-week sales week and repeated evals also use the scripted model only.
- **Model free text waits for owner approval:** model-written sentences outside verified claim wording and approved template text are not sent automatically; they route the action to owner approval. A real model's replies will therefore mostly wait for the owner.
- **Injected text is withheld from traces:** traces record named injection patterns, and flagged raw text is replaced by the marker `[untrusted_instruction_text_withheld]` in trace content.
- **Real-model smoke test only:** real Claude Sonnet 5.6 was only smoke-tested on fake services at commit `5a70df4` (5/5 scenarios), after the review fixes, and no real-model sales week was run.

## Evidence index

- `OFFER.md` — product offer, limits, claims and evidence files.
- `RULES.md` — owner rules, scopes, sources and spend limits.
- `RESULTS.md`, `CONTEXT.md`, `FAILURES.md`, `AUTONOMY.md`, `ARCHITECTURE.md`.
- `traces/claims.json`, `traces/costs.json`, `evals/eval-results.json`.
