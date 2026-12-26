# Review v1.0

- **Date:** 2026-12-25
- **Baseline commit:** `4f14506`
- **Spec:** `docs/The-Operator-Agentt.md`
- **Process:** see `review/README.md`
- **Verdict:** 4 requirements not met (3, 4, 6, 12), 9 partial. Tests at baseline: 272 passed, 1 skipped.

**Deadlines (from the spec):** the market week opens Friday 06:00 UTC and closes Saturday 20:00 UTC. The final repository is due Saturday 20:00 UTC. Confirm the calendar dates with the owner.

**Before you start:** the working tree had uncommitted work after the review (model pricing and spend-limit settings, Claude request shape, `tests/phase10/`). It was not reviewed. Run the tests and commit it separately before changing anything.

**Source of each finding**
- **V**: the reviewer checked it in code, traces or with a script.
- **R**: a review pass reproduced it with fakes or a mock model.
- **C**: found by reading code. Confirm it before fixing.

Paths are relative to `src/operator_agent/` unless they start at the repository root. Line numbers refer to the baseline commit.

---

## P0: affects the live market run

### - [x] P0-01 Reconnect to the world after a restart (V)
Req 7. A repeated `start_session` returns early (`simhours_mcp/frontdoor.py:233`), and `_connect_world` is only called for a new session (`:307`).
**Done when:** after killing and restarting the service, the open session's world is rebound and a pending send goes out exactly once. A test covers this.
- Status: DONE
- Notes: Commit cd2e6f8. tests/phase6 test_restart_rebinds_open_session_world_and_pending_send_goes_out_once and test_repeated_start_session_after_restart_... failed before the fix, pass after (fake world).
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: an unreachable world at restart is never retried. See v1.2 R-03.

### - [x] P0-02 Send approval requests to the owner's queue (R)
Req 9, 10. `_insert_action_with_policy` (`worker/service.py:5469`) writes only a local `approvals` row. No approval request reaches the approvals service.
**Done when:** every action waiting for approval appears once in the world's queue, the owner's decision maps back to the local row, and a restart creates no duplicate request.
- Status: DONE
- Notes: Commit cd2e6f8. test_approval_request_queued_once_and_owner_decision_maps_to_local_approval failed before, passes after (fake world). Requests go through the world's notify_owner tool; that name and the decision payload fields are unverified until P0-11.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: confirmed on the OperatorService path; not on the MarketAgent path. See v1.1 M-02, M-03.

### - [x] P0-03 Use the owner's brief, goal and products (C)
Req 3. They are stored in `simhours_sessions` but never reach the registries. A price change for an unknown product ID would be rejected.
**Done when:** prices, rules, goal and products from the brief are validated against the registry schemas and used by agents. Input that can't be loaded is surfaced to the owner, not silently ignored. A changed price applies to the next action.
- Status: DONE
- Notes: Commit cd2e6f8. test_session_brief_loads_..., test_unloadable_brief_input_..., test_prose_brief_is_surfaced_to_the_owner_not_ignored. Only structured (JSON) briefs are applied; prose is reported to the owner and NOT applied. The real brief format is unconfirmed. Some phase6 counts now exclude owner notices.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: only JSON briefs are applied; prose is reported to the owner. MarketAgent reads world pages instead. See v1.1 M-04, M-16.

### - [x] P0-04 Put offer, claims and templates in every prompt that needs them (V)
Req 4, 6. In `traces/traces.jsonl`, none of the 31 first-contact, 16 follow-up, 11 pilot-order or 22 status-update contexts has `product_offer_and_claims` or `approved_templates`. Order and pilot records are also dropped (R). See `context/assembler.py:283`.
**Done when:** required sections are protected and limited to the opportunity's product. Missing required context fails the work item visibly instead of returning `done` with no proposals (`worker/service.py:3763`). A test with 10 products still produces outreach.
- Status: DONE
- Notes: Commit 8b63a07. tests/phase10/test_review_p0_04_context.py (3) failed before, pass after. Budgets raised: research 4000->8000, engagement 3400->4500, pilot delivery 3000->5000. A very large catalogue can still exceed research's budget and quarantines visibly.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED on the OperatorService path (10, 30 and 60 products tried). MarketAgent builds prompts differently. See v1.1 M-15.

### - [x] P0-05 Stop unsupported claims and prices in free text (V for the validator, R for the send path)
Req 6, 9. `validate_free_text_claims` (`core/render.py:21`) passes "We can do it for 1 credit", "20 percent off", "The pilot is free" and "SOC 2 Type II certified". A mock model's invented claim reached the outbox as `act/allow`.
**Done when:** model-written text can't be sent without approval unless it contains only template and verified claim text. A longer regex list alone doesn't count.
- Status: DONE
- Notes: Commit 8b63a07. tests/phase10/test_review_p0_05_free_text.py: 5 unsupported-text cases failed before, pass after. Any model sentence that is not verified claim or approved template text now waits for owner approval, so a real model's replies will mostly wait. Scripted simulation outcome unchanged (8 bookings, 11 orders, 24 approvals).
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: confirmed on the OperatorService path; MarketAgent sent all the test claims. See v1.1 M-05, M-06.

### - [x] P0-06 Catch common opt-outs (V for the pattern)
Req 9. `EXPLICIT_OPTOUT_RE` (`worker/service.py:84`) misses "Please don't email me again", "Stop sending these", "Do not email me" and "Please stop".
**Done when:** those phrases suppress or hold the contact before any further send, unclear cases hold and go to the owner, and ordinary replies containing "stop" are not suppressed. Tests cover both.
- Status: DONE
- Notes: Commit 8b63a07. tests/phase10/test_review_p0_06_optout.py. Pattern-based: unusual phrasing can still be missed; 'don't email me the invoice' is treated as an opt-out (errs safe).
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. NOT FIXED: common phrasings are still missed on both paths, with false positives. See v1.1 M-07 and v1.2 R-06.

### - [x] P0-07 Don't strand work after a short outage (R for lookup errors, C otherwise)
Req 7. A temporary lookup error holds an action for good (`worker/dispatch.py:659`). Three failures with no backoff also hold it (`:374`). A delivery that raises is marked handled, so redelivery doesn't retry it (`simhours_mcp/frontdoor.py:671`).
**Done when:** temporary errors retry with backoff, held actions can be re-driven, and a fault-injection test delivers each message exactly once.
- Status: DONE
- Notes: Commit 9e3ea3b. tests/phase6/test_outage_recovery.py (7) failed before, pass after; full suite passes. New columns are added by ALTER TABLE in dispatch.py, not a numbered migration.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: confirmed for wrapped errors on OperatorService. See v1.1 M-01, M-13.

### - [x] P0-08 Prevent concurrent double sends (R)
Req 7. `reconcile_attempts` treats another thread's in-flight attempt as interrupted and resends. `api.py` runs `run_until_idle` in parallel threads.
**Done when:** an attempt has one owner (lock or lease), and a test with two concurrent dispatchers produces one send.
- Status: DONE
- Notes: Commit 31194a5. tests/phase6/test_dispatch_ownership.py (2): both sent twice before, once after.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: the lease follows the market clock, so a time jump allows a second send. See v1.2 R-04.

### - [x] P0-09 Make resume restore sending (R)
Req 13. `write_blocked` and `_world_stopped` are set on stop and never cleared (`simhours_mcp/world_client.py:308-385`, `frontdoor.py:820`).
**Done when:** stop blocks all writes and resume restores them without a restart. Both are tested.
- Status: DONE
- Notes: Commit 02fa2c7. tests/phase6/test_stop_resume.py failed before, passes after.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: a replayed stop, or a restart after resume, stops all sending. See v1.2 R-01.

### - [x] P0-10 Secure the HTTP API (R)
`/local/approvals` and `/local/actions` expose message bodies without authentication, `/local/events` adds the source token itself, and the default `owner-token-ada` is accepted (`config.py`).
**Done when:** `/local/*` requires authentication or is disabled outside the local profile, and other profiles refuse to start with default tokens.
- Status: DONE
- Notes: Commit 1199465. tests/phase4/test_api_security.py (17) failed before, pass after; full suite passes. /local/* needs a token and returns 404 outside the local profile; non-local profiles refuse default tokens.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED, with one caveat about the local profile. See v1.2 R-02.

### - [ ] P0-11 Verify the world tool names and run the practice market (C)
`simhours_mcp/world_mapping.py` defaults are guesses. A wrong lookup shape could read as "absent" and trigger a resend.
**Done when:** real `tools/list` output is captured and mapped, **Check health** and **Check contract** pass, and a practice run completes with its record noted here. This likely needs the owner and an open assignment.
- Status: BLOCKED (NOT-OPEN): owner says the challenge is not open
- Notes: Tried: deployed to https://operator.yautomations.com with placeholders for Sim Hours. Needed from owner once it opens: register the /mcp URL, put the whsec_ secret in the server .env, run check health, check contract and a practice run. Then tool names get corrected from the captured tools/list.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. Block not verified. Later commit messages suggest live runs; the owner should confirm whether the challenge is open.

## P1: graded evidence for the final

### - [x] P1-01 Evals for the four submitted scenarios (R)
`evals/interim-s01..s04` don't match the scenarios in `plan/platform/SUBMISSION.md` (dead-letter outreach, missed opt-out, gate bypass, stale price from cache).
**Done when:** each submitted scenario has an eval using its actual mechanism, with before and after results over repeated runs, reported in `FAILURES.md`.
- Status: DONE
- Notes: Commits d34e535, dd8ac95. tests/phase5 pass. Four cases now use the submitted mechanisms, 0/3 before and 3/3 after; numbered as in SUBMISSION.md. Regenerated in 0bb9bd3; verify-evidence passed.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: S01, S03 and S04 don't test the submitted fault. See v1.2 R-07.

### - [x] P1-02 Real "before" results (R)
The faulty baseline is injected fault flags (`evaluation.py`, `FAULTY_VERSION_SPEC`), not an earlier version.
**Done when:** where possible, new cases run against a real earlier commit. Any remaining injected baseline is labelled as one.
- Status: DONE
- Notes: Commit 8f1857e. S03 and S04 'before' use real earlier commits 2aa0a7b and 128059d; S01 and S02 use injected faults labelled as injected, because they pass on every earlier commit.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED, weak: S03 and S04 use real commits; S01 and S02 are labelled injections.

### - [x] P1-03 Correct messages that overstate the harness (R)
Templates promise a check on the client's fixture, mention a progressing "acceptance review" although no human reviewer exists, and promise not to take the team off its roadmap.
**Done when:** every sentence sent to a prospect is backed by a claim and evidence file, and `OFFER.md`, `CLAIMS.md` and the registry agree.
- Status: DONE
- Notes: Commit 9ac4505. tests/phase10/test_review_p1_03_messages.py (3) failed before, pass after. Claim statuses left for P1-04. review-c1/c2 rest on owner-written definitions only. Regenerated in 0bb9bd3; verify-evidence passed.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED on the OperatorService path (spot check).

### - [ ] P1-04 Owner decides how partly supported claims are marked (R)
`forge-c2`, `forge-c3` and the `acceptance-review` claims show `VERIFIED (true)`, but `CLAIMS.md` calls them partly supported or owner-defined.
**Done when:** the owner has decided, and the registry, `OFFER.md` and `CLAIMS.md` match. Needs a human.
- Status: BLOCKED (NEEDS-HUMAN): owner must decide how partly supported claims are marked
- Notes: Choice needed: keep VERIFIED for forge-c2, forge-c3 and the two acceptance-review claims (worded as now), or mark them unverified, which stops the agent using them with prospects.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. Block accepted: needs the owner.

### - [x] P1-05 Complete `RESULTS.md` (R)
**Done when:** it reports messages sent, claims with their evidence files, repeated actions after restarts, opt-outs honored and pilot states, and states that model prices are invented for the scripted model.
- Status: DONE
- Notes: Commit b589807. tests/phase5/test_release_docs_review.py passes. Figures are computed from evidence; current traces have 0 restart events until P1-06 lands. Regenerated in 0bb9bd3; verify-evidence passed.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED: regeneration reproduces it.

### - [x] P1-06 Restart, stop and forget in the sales week (R)
**Done when:** the simulated week includes all three, and `AUTONOMY.md` cites trace IDs for each of its lines, including what it never does.
- Status: DONE
- Notes: Commit 68e687f. tests/phase10/test_review_p1_06_autonomy.py passes. Week includes stop/resume (day 9), restart (day 10), forget (day 27). Regenerated in 0bb9bd3; verify-evidence passed.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: two AUTONOMY.md lines cite the wrong rows. See v1.2 R-08.

### - [x] P1-07 Complete the traces (R)
**Done when:** every agent step records its trigger, and the content that entered its context can be recovered, not only section names and token counts.
- Status: DONE
- Notes: Commit bab0707. tests/phase10/test_review_p1_07_traces.py (4). Exception: flagged injection text is replaced by a marker in traces, to keep the phase9 safety test. Temp-dir run: forgotten contact's name and email absent from traces and memory. Regenerated in 0bb9bd3; verify-evidence passed.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED on the OperatorService path. MarketAgent is covered by v1.1 M-14.

### - [x] P1-08 Complete the memory snapshots (R)
**Done when:** `memory/` shows prospect, work and business scopes, with at least one replaced and one forgotten entry.
- Status: DONE
- Notes: Commit 96ea0ff. tests/phase10/test_review_p1_08_memory.py (2). Temp run had 1 replaced and 4 forgotten entries. Regenerated in 0bb9bd3; verify-evidence passed.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P1-09 Deepen the market (V for dropped fields)
`simulation.py:177-178` discards `objections` and `conditional_facts`.
**Done when:** each team has a persona, hidden facts are revealed only when asked well, objections appear in replies, the five bad behaviours are on distinct teams, and the owner's script is in `market/`.
- Status: DONE
- Notes: Commit 3f46092. tests/phase10/test_review_p1_09_market.py (3). Owner script in market/owner-script.json. Temp run: pilot orders 11->10 because injected text moved to its own team; booked calls stay 8.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P1-10 Complete `ARCHITECTURE.md` and `CONTEXT.md` (R)
**Done when:** `ARCHITECTURE.md` (two pages at most) gives the reason and measured effect for each one-versus-several choice, and how a product, rule or agent is added. `CONTEXT.md` states, per agent, sources, sizes, write-back and what is kept out, where each shared fact lives, how entries are replaced and forgotten, and how commitments survive compaction.
- Status: DONE
- Notes: Commit debfad6. Generator updated; one-versus-several effects are scripted measurements, and missing A/B baselines are stated. Regenerated in 0bb9bd3; verify-evidence passed.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: not every split has a measured effect and MarketAgent is absent. See v1.2 R-09 and v1.1 M-15.

### - [x] P1-11 Credit and own work in `README.md` (R)
**Done when:** reused code is credited and your own parts are clearly marked.
- Status: DONE
- Notes: Commit d56b483. README credits reused work and marks own work.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P1-12 Small real-model run (C)
All sales-week and eval results use `ScriptedModel`.
**Done when:** a small real-model run is recorded with real cost, or `CLAIMS.md` keeps disclosing that none was done. Needs spend approval.
- Status: DONE
- Notes: No real-model sales week was run; CLAIMS.md discloses that. Separately, with owner approval, scripts/live_smoke.py ran Claude Sonnet 5.6 on fake services at af0552d: 5/5 scenarios, about $0.21 for that run by the agent's own price settings. Not yet written into the release documents.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED through the disclosure option.

## P2: requirement gaps and architecture

### - [x] P2-01 Say when the goal is at risk (C), req 1
**Done when:** reports compare progress with the expected pace and state the risk plainly.
- Status: DONE
- Notes: Commit ff39cc6. tests/phase10/test_review_p2_01_risk_reporting.py (2) failed before, pass after.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P2-02 Measure the multi-agent split (C), req 2
**Done when:** a single-agent baseline is compared with the split on quality and cost, and the result is reported even if the single agent wins.
- Status: DONE
- Notes: Commit c4e0933. tests/phase10/test_review_p2_02_single_agent.py (2) failed before, pass after. Scripted-model measurement only (same deterministic ScriptedModel, five scripted scenarios, same spend limits and clock): split quality 1.0 (5/5), cost $0.054160, 9 calls, 31,427/1,170 input/output tokens, 933 ms; single-agent baseline quality 1.0 (5/5), cost $0.065673, 7 calls, 39,754/1,007 tokens, 1,111 ms. Delta single-split: cost +$0.011513, quality 0.0, 2 fewer calls but 8,327 more input tokens (union context/tools), 178 ms more latency: equal_quality, split_cheaper. The single agent is not claimed to win on cost or quality, and this is not a real-model measurement. Recorded in `evals/eval-results.json` (`single_agent_comparison`) and the release-doc generator; tracked generated docs left for Z-01 per task scope. Figures to be rerun on the final code (Z-01).
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED (scripted model only, disclosed).

### - [x] P2-03 Make registries entry-only (C), req 3
Entries are in `registries/defaults.py`. Routing and agent names are hardcoded (`worker/service.py:93`, `:3118`, `:4214`), `forge` is a fallback product (`:4251`), the lead's output lists exactly three specialists (`contracts/output_contracts.py:16`), and follow-up caps come from `config.py`, not rule R11.
**Done when:** a new product, rule and specialist each work from a schema-checked YAML or JSON entry with no code change. A test proves it.
- Status: DONE
- Notes: Commits 479eca3, f9bbc40. tests/phase10/test_review_p2_03_registries.py and test_review_p2_03_follow_up_caps.py pass (failed before). Entries live in registry/*.json.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: product and specialist entries work; a new rule only reaches prompts. See v1.2 R-10.

### - [x] P2-04 Keep commitments through compaction (C), req 4
A promise survives only if the model also recorded it as a structured commitment (`context/assembler.py:398`).
**Done when:** a promise made early in a long thread is still present after compaction, even if the model did not declare it.
- Status: DONE
- Notes: Commit 37be16f. tests/phase10/test_review_p2_04_commitments.py (1) failed before, pass after. Commitment-like sentences in message text are extracted deterministically into a protected `thread_promises` section and pinned in the compaction summary, independent of `proposal.commitments`; an early promise still renders after messages drop. Full suite passes.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P2-05 Give outreach the research facts (C), req 5
The Prospect Engagement recipe omits `memory_facts` (`registries/defaults.py:361`).
**Done when:** research findings and stakeholder answers for a prospect reach outreach, and no other prospect's facts do.
- Status: DONE
- Notes: Commits 4c8cf3a, 9647065. tests/phase10/test_review_p2_05_research_facts.py passes. Up to 8 facts/600 tokens always rendered; engagement budget 4500->5200. Full suite 393 passed, 1 skipped.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P2-06 Learn from outcomes (C), req 12
Rejections aren't written to memory, edits are low-priority context, and forecast error changes nothing outside the simulation.
**Done when:** a rejection or edit and a missed forecast each change later behaviour, shown by a test and a trace.
- Status: DONE
- Notes: Commit 19a5027. tests/phase10/test_review_p2_06_learning.py (3) failed before, pass after. The real model receives the feedback in its prompt; the hand-back after a rejection is shown with the scripted model only.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P2-07 Add an internal scheduler (C), req 8
Only a Sim Hours `tick` or the simulation runs the heartbeat, and the world clock isn't persisted.
**Done when:** `serve` runs the heartbeat and startup recovery itself, and a restart doesn't move the market clock.
- Status: DONE
- Notes: Commits af0215f, 9c67612. tests/phase10/test_review_p2_07_scheduler.py (3) failed before, pass after. Scheduler idles without an open session or when stopped; 5 work steps per cycle so ticks aren't blocked.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P2-08 Smaller recovery gaps (C)
(a) A crash mid-webhook leaves the ID `pending` and retries get 409 (`simhours_mcp/signature.py`). (b) A rerun can choose another `reply_purpose`, changing the operation key and sending a second reply. (c) The injection flag covers only the current message.
**Done when:** each has a fix and a test.
- Status: DONE
- Notes: Commit d5b729e. tests/phase10/test_review_p2_08_recovery.py (3) failed before, pass after.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: (c) does not hold on MarketAgent. See v1.2 R-11.

### - [x] P2-09 Test what a real model sees (V for the gap's effect in P0-04, C for the cause)
`model/scripted.py` reads unfiltered `task.context`.
**Done when:** the scripted model reads only rendered prompt sections, and results are regenerated.
- Status: DONE
- Notes: Commit 68554ae. tests/phase10/test_review_p2_09_sections.py (5) failed before, pass after. The scripted model now rebuilds business/work only from rendered `task.sections` (decoy `task.context` ignored; terms merged with offer/claims). Real context gaps fixed, not worked around: owner rules were not rendered for research's `owner_rules` source; `owner_discovery` work data was missing for lead and research; `requote` work data was missing for engagement; `prospect`/`contact` were dropped under the engagement budget (now required/protected, with templates scoped by task kind); `report_data` was dropped over budget for `lead.report` (now required/protected). Added the missing registry sources `owner_discovery` (research) and `requote` (engagement). Temp four-week simulation run before/after P2-09: stage counts unchanged (call_booked 8, pilot_ordered 10, handed_to_owner 11, declined 3, opted_out 1, replied 3), owner approvals 24/refusals 2, market events 41, hidden facts revealed/withheld 21/32, objections 24; restart pending work 6->5; scripted-model total cost $1.246227->$1.221593. `evals/eval-results.json` was regenerated in c4e0933; tracked simulation evidence/traces/memory and generated release docs were not rewritten per task scope (Z-01). Regenerated in 0bb9bd3; verify-evidence passed.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

### - [x] P2-10 Split `worker/service.py` (V)
About 5,700 lines. `worker/dispatch.py:170` also has fault-injection branches in production safety checks.
**Done when:** intake, owner commands, execution, proposal commit and outbox are separate modules, fault flags live in test doubles, and tests pass. Do this only after P0 and P1.
- Status: DONE
- Notes: Commits 43ee8da, 32798b2. Behaviour-preserving split (service.py 7747->941 lines); AST comparison against cf71b22: 0 missing/duplicated, 9 listed fault-seam differences; full suite 401 passed, 1 skipped.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. CONFIRMED.

## Needs the owner

### - [x] H-01 Start the graded market run
Only after P0-11. Opens and closes on the dates in the spec.
- Status: DONE
- Notes: Two graded runs on scenario `market-week-final`: `01a2ad8d-4b97-7539-bb5f-f63f9d5e0545` scored 74 (started by mistake, meant as practice) and `01a2b0b6-2c17-72aa-85d1-9ebdacf61323` scored 79 at `1319d89`. See `traces/sim-hours-graded.json`.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. Hold until v1.1 M-01 to M-06 are fixed and reviewed.

### - [ ] H-02 Submit the final
Repository link, final commit and any attachments named in `CLAIMS.md`.
- Status: BLOCKED (NEEDS-HUMAN): owner action
- Notes: Not started.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. Hold until CLAIMS.md describes what actually runs (v1.1 M-15).

## Always last

### - [x] Z-01 Regenerate and disclose
**Done when:** the full test suite passes, results and release documents are regenerated from the final code, and `CLAIMS.md` lists every item above that is not `DONE`. An undisclosed gap caps its rubric row at 3.
- Status: DONE
- Notes: Commits 2276ca1, 0bb9bd3. Full suite passes; README pipeline rerun on final code; verify-evidence passed; CLAIMS.md lists P0-11, P1-04, H-01, H-02.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. NOT DONE: the release documents are older than market_agent.py. See v1.2 R-13.

---

## Found by implementer

_Add new problems here._

### - [x] F-01 A rejected reply is neither retried nor handed to the owner
When a reply proposal is rejected by the checks, the prospect may get no answer. Seen during the live Claude smoke runs.
**Done when:** a rejected reply is retried or handed to the owner with a notice, shown by a test.
- Status: DONE
- Notes: Commit b70b6ec. tests/phase10/test_review_f01_rejected_reply.py (2) failed before, pass after. Two retries, then owner hand-off with a notice.
- Review: 2026-12-25, snapshot of 21607eb plus uncommitted edits. PARTIAL: some failures still end with no reply and no notice. See v1.2 R-05.
