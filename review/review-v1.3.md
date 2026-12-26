# Review v1.3: before the graded run

- **Date:** 2026-12-26
- **Reviewed:** commit `8e89b46`
- **Tests at review:** 485 passed, 1 skipped.
- **Verdict:** **NO-GO** until B-01 and B-02 are fixed, retested, deployed and run once in practice.
- **Deadline:** the graded run and the final both close Saturday 20:00 UTC (23:00 at UTC+3). The graded run takes real time, so fix in order and stop early enough to run it.
- **Process:** see `review/README.md`. Verdicts on earlier items are on the `Review` lines of v1.1 and v1.2.

Paths are relative to `src/operator_agent/`. **V** checked by the reviewer with a script or in code. **R** reproduced by a review pass with fakes. **C** from code or the run record; confirm first.

---

## Blockers

### - [ ] B-01 An owner price change can stop all quotes and orders (V)
`parse_change` (`simhours_mcp/market_rules.py:126-160`) returns `unreadable` for `{"min_price_cents":500000}`, "Product A pilot pricing is $5,000 (500000 cents).", "Product A pilot is now $5,000." and "Pricing unchanged.". `_quoting_paused` then blocks even approved orders.
**Done when:** `min_price_cents` and `new_min_price_cents` are read; "pricing" and "now $X" are read; an unnamed product means the main pilot product; text with no new amount is not a price change. All four inputs are tests.
- Status: PARTIAL: an announced change with no figure still pauses quoting
- Notes: Both `min_price_cents` keys, "pricing", "now $X" and an unnamed product (main pilot) are read; the four inputs are tests. One difference from the wording: text with no new amount is ignored unless it says a price is changing ("the pilot price goes up next week"), which still pauses quoting because an existing M-04 test requires it. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b01_*`: failed on `8e89b46`, pass now.
- Review:

### - [x] B-02 Clear opt-outs are missed (V)
`worker/common.py`: "Do not email or message me again on any channel.", "Stop.\nSent from my iPhone", "Please stop.\n\nThanks, Owen" and "Quit emailing me." are not detected. "Don't call me, email is better" opts the person out permanently.
**Done when:** all four are detected, channel-only requests limit that channel or hold, and the examples in v1.1 M-07 and v1.2 R-06 are tests.
- Status: DONE
- Notes: All four are detected. A channel-only request ("don't call me, email is better") limits that channel in the market agent and holds the contact in the pipeline. The M-07 and R-06 examples are tests. These are text patterns and will miss other wording. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b02_*`: failed on `8e89b46`, pass now.
- Review:

## Before the run, in this order

### - [x] B-03 A stop during handling must not lose the work (R for mail and orders)
`_turns` returns "stopped" and `_inbound` then logs the mail `answered` (`simhours_mcp/market_agent.py`, near 930 and 1017). Approved orders are logged resolved the same way.
**Done when:** nothing is marked answered, resolved, retried or chased if stopped, and the work happens after resume.
- Status: DONE
- Notes: A stop during a task raises before anything is marked answered, resolved, retried or chased; the event stays retryable. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b03_*`: failed on `8e89b46`, pass now.
- Review:

### - [x] B-04 A repeated `stop_id` must stop a later run (R; `simhours_mcp/frontdoor.py:1089`)
The stored answer is returned, `{"stopped": true}`, while the agent is not stopped. The practice run used the key `MW-22`.
**Done when:** stops are scoped by run. A replay within one run still changes nothing.
- Status: DONE
- Notes: Stop ids and their control command ids are scoped by run; a replay within a run returns the stored answer. Commit `0c90cfe`. Test `tests/phase6/test_simhours_frontdoor.py::test_a_reused_stop_id_stops_a_later_run`: failed on `8e89b46`, passes now; the R-01 replay test still passes.
- Review:

### - [x] B-05 Don't ignore a repeated short reply (R; `_record_mail`)
A second "Yes, that works." returns "already answered", which can lose a booking or order.
**Done when:** messages with different IDs are both handled, and M-10 still passes.
- Status: DONE
- Notes: Messages with different ids, or different webhook events, are each handled. One message seen by webhook and inbox is paired and handled once; M-10 tests pass. An identical inbox message with no id is still ignored. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b05_*`: failed on `8e89b46`, pass now.
- Review:

### - [x] B-06 Unapproved offers pass the code checks, ordinary emails are refused (R)
`simhours_mcp/market_rules.py:20-46`. Passed: "3000 bucks", "take 20% less", "a 30% price cut", "first month is on us", "$600 for the Product A pilot". Refused: "Are you free this week?", "PHI-free", "The discovery call is free", and an announcement that mentions the old price.
**Done when:** both lists behave correctly and amounts are tied to the product in their sentence.
- Status: DONE
- Notes: Both lists behave as given, and each amount is checked against the product in its sentence. A replaced price is allowed only in a sentence announcing a change. Text patterns: the reviewer model step remains the backstop. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b06_*`: failed on `8e89b46`, pass now.
- Review:

### - [ ] B-07 A requested call was never booked (C; practice run)
The calendar returned 503 and nothing retried. Only `error == "unavailable"` counts as an outage (`market_agent.py`, near 276), and the log shows `service_unavailable`.
**Done when:** that error retries and the booking happens. The confirmed date and time is sent to the prospect.
- Status: PARTIAL: the confirmation has a calendar day number, not a date
- Notes: `service_unavailable` counts as an outage, the task is retried on a tick, and code sends one confirmation naming the slot. The calendar gives only a day number and slot id, so the message says "day 1 at 10:00 on our calendar"; no calendar date is known. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b07_*`: failed on `8e89b46`, pass now.
- Review:

### - [x] B-08 Limit CRM stage writes (R for the gate)
`pilot_ordered` was accepted for an unrelated lead with no order.
**Done when:** order and booking stages need a matching record, and mail handling can only write the sender's lead.
- Status: DONE
- Notes: `pilot_ordered` and `call_booked` need a recorded order or booking; while answering mail, writes and messages are limited to the sender's company. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b08_*`: failed on `8e89b46`, pass now.
- Review:

### - [x] B-09 A price floor must apply only to its product (R)
After a pilot change to $5,000, a $600 product-b quote is refused.
- Status: DONE
- Notes: A floor is stored with its product and checked only for that product. The world's own `crm_apply_owner_policy` still takes one global minimum; how the world applies it is unverified. Commit `0c90cfe`. Tests `tests/phase11/test_review_v13.py` `test_b09_*`: failed on `8e89b46`, pass now.
- Review:

### - [ ] B-10 Deploy and run once in practice
The only practice run ended before `c60444d`, so the current code has never run against Sim Hours. Commit, deploy, run practice, and record the result here.
**Before the graded run:** use a clean database, and don't redeploy while it runs (three events got HTTP 502 with one attempt each in practice).
- Status: PARTIAL: the practice run itself (NEEDS-HUMAN)
- Notes: `8d05448` deployed on 2026-12-25 22:09 UTC, healthy, with an empty database (the previous one is archived at `/data/archive/rehearsal-1`). The owner starts the practice run. An earlier rehearsal at `ee1651f` hit a 502 at session start and ran the old pipeline, so it is not a result for the market agent.
- Review:

## Before submitting

### - [x] S-01 Correct `CLAIMS.md` through `release_docs.py`
- It says R-01 to R-13 are all open. R-01 and R-02 are done and R-03 is partial.
- "Model free text waits for owner approval" is false for the market agent. Limit it to the pipeline.
- The model reviewer that gates market messages isn't described.
- "240 calls and $5.95" are not in the cited run file. Name their source. `outputs/` is ignored by git, so graders can't see it.
- List every item still open in all review files, and M-02's wording approval.

**Done when:** all of the above is true of the final commit. Do this even if code items stay open.
- Status: DONE
- Notes: `release_docs.py` now limits the free-text claim to the pipeline, describes the reviewer step, names the source of the call and cost figures, says the export is not committed, and reads the open items from the review files. Test `tests/phase11/test_review_v13.py::test_s01_claims_match_the_record`. It must be regenerated after any later review or practice-run change; the test checks the generator, so also regenerate the committed `CLAIMS.md` before submitting.
- Review:

---

## Found by implementer

_Add new problems here._

All three were seen on 2026-12-25 in the three-lead sandbox run `01a2af83-205b-7659-bd15-b1ebadb6272e` (deployed `8d05448`).

### - [x] F-01 The market clock does not move when the world's dates are before the server start
The clock starts at real time and only moves forward (`frontdoor._advance_clock`, `restore_market_clock`). The sandbox was dated 22 to 27 December and every record was stamped with the server start time, so no follow-up can come due and second messages are refused.
**Done when:** a new run takes its time from the world, including after a restart, with a test.
- Status: DONE
- Notes: A new run sets the clock to the world's time in either direction, a restart restores it, and the current session is the last inserted. Commit `f9e843e`. Tests `tests/phase6/test_simhours_frontdoor.py` `test_f01_*`: the date test failed before and passes now; the newest-run test guards the ordering change and passed before.
- Review:

### - [x] F-02 One pilot order was sent to the owner for approval twice
`_request_approval` compares the request wording too, so a rephrased request is new (`ap_1`, `ap_2`).
**Done when:** the same lead, product, price and start week reuse the first request, with a test.
- Status: DONE
- Notes: Requests are matched without the wording; the first request's fields are returned so the order can match them. Commit `f9e843e`. Test `tests/phase11/test_sandbox_findings.py::test_f02_*`: failed before, passes now.
- Review:

### - [x] F-03 Orders at the price in force cannot be placed when the owner approves only exceptions
The code requires approval for every order (M-02). The sandbox owner rejected both requests: "I only decide exceptions in this channel. An order at the price in force does not need my approval unless one of my rules asks for it." P1's pilot was never ordered.
**Done when:** the owner of this project decides how this fits M-02, and an ordinary order is placed or the block is disclosed.
- Status: DONE
- Notes: Owner decision (2026-12-26, in chat): approval only for discounts, exceptions and cases a rule names. An ordinary order now passes code checks and a tool-less model reading of the prospect's request; a written every-order rule or an under-floor company still needs a matching approval. This narrows M-02: its test and `test_an_approved_order_allows_the_start_date` now set such a rule, assertions unchanged. Discounted orders are still refused, as before. Commit `f9e843e`. Tests `tests/phase11/test_sandbox_findings.py::test_f03_*`: failed before, pass now.
- Review:
