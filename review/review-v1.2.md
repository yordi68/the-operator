# Review v1.2: verification of v1.0

- **Date:** 2026-12-25
- **Reviewed:** commit `21607eb` plus the edits uncommitted at that time
- **Scope:** the items ticked in v1.0. Verdicts are on the `Review` lines in `review-v1.0.md`.
- **Order:** finish `review-v1.1.md` M-01 to M-06 first, then R-01 and R-02 here, then the rest of both files.
- **Process:** see `review/README.md`
- **Tests at review:** 420 passed, 1 skipped.

Only work that `review-v1.1.md` doesn't already cover is listed. If a v1.1 fix also resolves an item here, tick it and say so.

**Source:** **R** reproduced by a review pass with fakes. **C** from reading code; confirm first. Paths are relative to `src/operator_agent/`.

---

## Live run

### - [x] R-01 A replayed stop or a restart must not silently block sending (R; P0-09)
Redelivering an old `stop_id` after resume blocks writes while control says not stopped, because the block is set before the duplicate check (`simhours_mcp/frontdoor.py`, `stop`). `stop` also marks the session `stopped`, resume never reopens it, and after a restart nothing sends.
**Done when:** a replayed stop changes nothing, and stop, resume, restart, send works on both paths.
- Status: DONE
- Notes: A replayed stop returns its stored answer before blocking anything; restart rebinds a stopped run, with control state still gating writes. Commit `b31fb54`. Test `tests/phase6/test_simhours_frontdoor.py::test_a_replayed_stop_and_a_restart_leave_sending_possible` (stop, resume, replay, restart, mail sent): failed without each half of the fix, passes now. It runs the pipeline path; the market path uses the same `stop` and reconnect code but has no send-after-restart test.
- Review: 2026-12-26, commit 8e89b46. PARTIAL: the literal case holds by reading; a repeated stop_id in a later run doesn't stop it: v1.3 B-04.

### - [x] R-02 Check the deployed profile's tokens (C; P0-10)
The `local` profile, the compose default, still accepts `owner-token-ada`. The service was deployed at a public address.
**Done when:** the deployment is confirmed to use a non-default profile or tokens, or refuses the default when reachable from outside. Needs the owner if you can't reach the server.
- Status: DONE
- Notes: Checked on the server: `OPERATOR_PROFILE=simhours-practice`, and owner, source and stakeholder tokens are each set to a non-default 64-character value. No code change; no test applies.
- Review: 2026-12-26, commit 8e89b46. Accepted on the implementer's server check; the reviewer did not access the server.

### - [ ] R-03 Retry the world connection after a failed restart (R; P0-01)
If the world is unreachable at restart, it is never retried and nothing sends. In a market run, events then fall through to the other handler.
**Done when:** ticks retry the connection, events stay retryable until it succeeds, and a test covers both paths.
- Status: PARTIAL: the retry covers market runs only
- Notes: Happened for real on 2026-12-25: a 502 at session start sent a run to the old pipeline. Now the connection is retried three times at session start and on every later event, and events stay retryable until it succeeds. Commit `b650cd0`. Tests `tests/phase11/test_run_blockers.py` (`test_a_world_error_at_session_start_is_retried_at_once`, `test_events_wait_for_the_world_and_never_reach_the_old_pipeline`). A restart uses the same event path but has no test of its own; a deployment with no model keeps the old behaviour.
- Review: 2026-12-26, commit 8e89b46. PARTIAL confirmed: a 502 during restart still runs the old pipeline brief, and reconnect holds the state lock.

### - [ ] R-04 Time send leases on real time (R; P0-08)
The lease uses the market clock (`worker/dispatch.py`). Advancing it an hour during a send let a second dispatcher send again.
**Done when:** a market-clock jump doesn't expire a live lease, with a test.
- Status: OPEN
- Notes:
- Review:

### - [ ] R-05 No silent end for a reply (R; F-01)
Unparseable model output, a wrong recipient or a bare handoff proposal ends `done` with no reply, no notice and stage `replied`. `MarketAgent` has no owner hand-off; it chases once.
**Done when:** every inbound message ends in a reply, a suppression or an owner hand-off with a reason, on both paths.
- Status: OPEN
- Notes:
- Review:

### - [x] R-06 More opt-out cases (R; extends v1.1 M-07)
Also missed: "don't reach out again", "Stop bothering me", "No further emails please", "Don't send me anything else", "Quit emailing me", "Please stop. Thanks, Bo". Also wrongly opted out: "We don't email invoices by hand today", "users can't unsubscribe from alerts", "stop writing these migrations", "remove us-east", "opt out of the old vendor. Send pricing".
**Done when:** all these and the M-07 examples are tests, and unclear cases hold the contact for the owner.
- Status: DONE
- Notes: Resolved by v1.3 B-02: every R-06 and M-07 example is a test. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b02_*`: pass.
- Review:

## Graded evidence

### - [ ] R-07 Make the evals test the submitted faults (C; P1-01)
Compare with `plan/platform/out/*_sealed.yaml`.
- S01 submitted: a poison message that dies after three attempts while the alert stays green. The eval tests neither attempts nor alerting, and its "before" comes from a no-op patch.
- S03 submitted: a mislabelled scheduler source. That check already passes on the "before" commit.
- S04 submitted: a refresh job keeping a stale price snapshot. The "before" passes the refresh check and fails only on approval status.

**Done when:** each eval's "before" fails for the submitted reason. If it can't be reproduced, `FAILURES.md` says so.
- Status: OPEN
- Notes:
- Review:

### - [ ] R-08 Fix two citations in `AUTONOMY.md` (C; P1-06)
Line 7 (Tier 0 reads) cites a `subject_forgotten` row and line 18 (candidate activation) cites a `price_updated` row.
**Done when:** every line cites a row showing that behavior, or says no trace exists. Fix it in `release_docs.py` and add a check.
- Status: OPEN
- Notes:
- Review:

### - [ ] R-09 Measure every agent split (C; P1-10)
`ARCHITECTURE.md` admits some splits have no A/B baseline.
**Done when:** each choice has a measured effect, or `CLAIMS.md` lists it as a gap.
- Status: OPEN
- Notes:
- Review:

### - [ ] R-10 New rules must take effect or be disclosed (C; P2-03)
Only known parameters such as R11 are enforced; a new rule only reaches prompts.
**Done when:** rule entries can express enforceable limits (contact, approval, price), or `ARCHITECTURE.md` and `CLAIMS.md` say which rules code enforces.
- Status: OPEN
- Notes:
- Review:

### - [ ] R-11 Injection handling on the market path (C; P2-08c)
`MarketAgent` checks only the current message for injection and only warns the model.
**Done when:** a flagged message keeps later actions for that person behind approval.
- Status: OPEN
- Notes:
- Review:

### - [ ] R-12 Check the removed eval assertions (C)
Some `tests/phase5` baseline and market assertions were removed when the evals were reworked.
**Done when:** each removed assertion has an equivalent or a stated reason in `Notes`.
- Status: OPEN
- Notes:
- Review:

## Always last

### - [ ] R-13 Redo Z-01
After every other change: run the full suite, regenerate results and release documents, and list every unfinished item from all review files in `CLAIMS.md`.
**Done when:** the documents describe `MarketAgent` (v1.1 M-15) and are newer than the last code change.
- Status: OPEN
- Notes:
- Review:

---

## Found by implementer

_Add new problems here._
