# Review v1.1: market agent

- **Date:** 2026-12-25
- **Reviewed:** commit `21607eb` plus the uncommitted edits in `frontdoor.py`, `market_agent.py` and `tests/phase11/`
- **Scope:** `simhours_mcp/market_agent.py` and its wiring only. It was added after v1.0 and had not been reviewed.
- **Not in this file:** verification of the items ticked in v1.0 is still running and will be in v1.2.
- **Process and status rules:** see `review/README.md`
- **Verdict:** not safe for the graded market run yet.
- **Tests at review:** 420 passed, 1 skipped.

**When this agent runs:** when the world offers both `world_channel_send` and `crm_list_leads` and a model URL, key and session row exist (`frontdoor.py`, near line 516). It does not use the `OperatorService` pipeline, so don't assume a v1.0 fix applies to it.

**Source:** **V** checked in code by the reviewer. **R** reproduced by a review pass with the practice fixture and a fake transport that accepts every write, so the real world may refuse some. **C** from reading code; confirm first.

Paths are `simhours_mcp/market_agent.py` unless noted. Line numbers are approximate because the code is changing.

**Order:** M-01 to M-06, then the rest.

---

## Critical

### - [x] M-01 Don't lose events during a stop or spend limit (V for stop, R for spend)
`handle()` returns `handled` without doing anything, and `frontdoor.py` marks the event done (`:839-893`). An opt-out or owner price change sent while stopped is gone.
**Done when:** inbound mail, opt-outs and owner changes are recorded before these checks, unfinished events stay retryable, and both cases are tested through `frontdoor.py`. Nothing is sent while stopped.
- Status: DONE
- Notes: Mail, opt-outs and owner changes are recorded before the stop and spend checks; the event returns `retry` and `frontdoor.py` leaves it unfinished. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m01_*` (both through `frontdoor.py`): failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. CONFIRMED for events arriving during a stop (code). A stop mid-handling still loses work: v1.3 B-03.

### - [ ] M-02 Require owner approval for pilot orders and new templates (V for the missing check, R for the orders)
Writes check approval only for companies under the size floor (`:567-577`). Orders went through after "No thanks, not interested" and after an opt-out.
**Done when:** every order needs an approved, single-use approval bound to lead, product, price, start week and request text; opted-out or declined leads are blocked; new message templates need approval.
- Status: PARTIAL: approval of new message templates (NEEDS-HUMAN)
- Notes: Orders: done. Code writes the request (`request_approval`), and submit needs an unused approved one matching lead, product, price, start week and request text; opted-out and declined leads are blocked. Templates: NOT done, this agent writes free text and has none. Owner must choose: approve every message, restrict to approved templates, or accept the code gates plus reviewer. One existing test (`test_a_small_company_needs_the_owners_written_approval`) now also supplies an order approval. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m02_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. CONFIRMED for orders. Template approval needs the owner.

### - [x] M-03 Bind discount approvals (V for the unchecked status, R for the exploit)
The approval ID is stored whatever its status (`:563`, `:610`). A rejected 5% request for one person allowed a 50% quote for another.
**Done when:** the status is re-read and must be `approved`, and lead, product, percentage and price must all match.
- Status: DONE
- Notes: Discount approvals record lead, product, percentage and price; status is re-read at quote time. The world's discount approval response has not been seen; if it has no approval id, discounts stay blocked. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m03_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. CONFIRMED with a new probe.

### - [x] M-04 Keep one current price per product (R)
Old prices stay allowed after a change (`:364-383`, `:882`). A decrease keeps the higher price, earlier new prices remain valid, and "Pilot price is now $4,500" doesn't update the pilot price.
**Done when:** each product has one current price that a change replaces, a change that can't be parsed pauses quoting and tells the owner, and all three cases are tested.
- Status: DONE
- Notes: One pilot price per product, rebuilt from the brief and each change in order. A price change that cannot be read pauses quotes and orders and posts to the owner. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m04_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. PARTIAL: see v1.3 B-01, B-09.

### - [x] M-05 Block unapproved prices and discounts in code (R)
"2,500 USD", "2500 dollars", "30% off", "half price" and "free" pass when the model reviewer says ok (`:56`, `:489`). A product-b order at product-a's price was accepted.
**Done when:** code checks currency and discount language against the price of the right product, without relying on the model reviewer.
- Status: DONE
- Notes: Currency words and codes, non-dollar amounts, discount wording and per-product prices are checked in `market_rules.py`. It is a text pattern and can miss wording it does not know. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m05_*` (reviewer step replaced by approve): failed on `c60444d`, pass now. The ordinary-wording control test passed before as well.
- Review: 2026-12-26, commit 8e89b46. PARTIAL: see v1.3 B-06.

### - [x] M-06 Allow only known fields in outgoing messages (R)
Only subject and body are reviewed (`:483-495`). `payload.text` with a false certification claim, a different `to`, and `boost_cents` were forwarded.
**Done when:** the send arguments are built from an allow-list and everything sent is checked.
- Status: DONE
- Notes: Send arguments are rebuilt as channel id, subject, body and evidence ids. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m06_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. CONFIRMED (code).

## High

### - [x] M-07 Fix opt-out detection (R; `worker/common.py:8`)
Missed: "don’t email me" (curly apostrophe), "No further contact", "Take Owen off your list", "opt-out", "Cease all communication", "do not reach out". Wrongly opted out: "Can your tool stop sending alerts", "We don't email customers from CI".
**Done when:** text is normalised, all those examples behave correctly, and unclear cases hold the contact.
- Status: DONE
- Notes: Text is normalised in `worker/common.py`; the listed examples behave and unclear messages hold the contact. v1.2 R-06 lists further cases, not done. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m07_*`: failed on `c60444d`, pass now. The curly-apostrophe case already passed before.
- Review: 2026-12-26, commit 8e89b46. PARTIAL: see v1.3 B-02.

### - [x] M-08 Apply company-wide opt-outs to colleagues (R; `:473-478`)
A colleague who wrote earlier can still be messaged after "stop contacting our company".
**Done when:** the whole lead is suppressed, except for colleagues who write afterwards.
- Status: DONE
- Notes: Company-wide opt-outs suppress the lead; a colleague can be answered only after writing later. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m08_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.

### - [x] M-09 Stop injected mail changing owner policy (R; `:64`, `:620`)
While handling mail, the lead can call `crm_apply_owner_policy` with floors of 1 and 0.
**Done when:** that tool is offered only on `owner.changed` and its values come from the event payload.
- Status: DONE
- Notes: `crm_apply_owner_policy` is offered to no role; code calls it on `owner.changed` with values from the payload. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m09_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.

### - [x] M-10 Answer each message once (R; `:661`)
An inbox poll followed by the webhook sent two replies.
**Done when:** duplicates are detected by message ID, or by person and content, in either order and after a restart.
- Status: DONE
- Notes: Duplicates match on message id, or person and content. An identical repeat from the same person is therefore ignored. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m10_*` (both orders, after a restart): failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. PARTIAL: see v1.3 B-05.

### - [x] M-11 Match size-floor approval strictly (R; `:416-421`)
An approved discount that mentions the company also unlocks the size floor.
**Done when:** approvals are matched by ID, kind and lead, not by text.
- Status: DONE
- Notes: Only `size_exception` or `pilot_order` approvals for that lead count, by id, re-read. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m11_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.

## Medium

### - [x] M-12 Allow rebooking a cancelled call (R; `:581`)
**Done when:** `call.updated` clears the booking.
- Status: DONE
- Notes: A cancelling `call.updated` clears the booking and changes the key. The payload shape has not been seen. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m12_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.

### - [x] M-13 Make retries safe (C)
`retried` and `chased` are written before the work runs (`:702`, `:719`), timeouts don't set `_outage`, approval keys use model-written subjects, and discount requests are never polled.
**Done when:** each is fixed and fault-tested.
- Status: DONE
- Notes: Retries and chases are marked after the work; up to three attempts; timeouts other than `ask_person` count as outages; approval keys come from fields; discount approvals are polled. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m13_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.

### - [x] M-14 Trace every step (R for model calls)
No event ID, trigger or context is recorded, and tool calls carry no role.
**Done when:** every model and tool call records trigger, agent, context, cost, action and reason.
- Status: DONE
- Notes: Every model and tool call records event id, trigger, agent, context, cost, action and reason. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m14_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.

### - [x] M-15 Make the documents match what runs (C)
`ARCHITECTURE.md` doesn't mention this agent. It has no registries or policy tiers, its agents are hardcoded, and every role gets all pages, people and owner answers (`:634-649`).
**Done when:** either the agent uses the registries, per-role context and policy tiers, or `ARCHITECTURE.md`, `CONTEXT.md`, `AUTONOMY.md` and `CLAIMS.md` describe it honestly. Change the generator, not only the files.
- Status: DONE
- Notes: Took the second option: `release_docs.py` now describes the agent in the four documents. `ARCHITECTURE.md` was at its 1100-word limit, so the two Phase 8/9 bullets were condensed. Practice figures come from `traces/sim-hours-practice.json`, extracted from the Sim Hours export. Three claim phrases that existing tests require are now scoped to the pipeline and four-week results. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m15_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. PARTIAL: CLAIMS.md is stale and has one false line: v1.3 S-01.

### - [x] M-16 Reduce fitting to the practice world (R for the role block)
A "product owner" prospect is blocked (`:464`). Owner questions depend on role substrings, lead mapping assumes company names or `p1_` IDs (`:287`), prices and evidence need exact page wording, and outreach tries only the first person per lead (`:750`).
**Done when:** a second fixture with different IDs, roles and wording still finds people, prices and evidence, and failures to parse are surfaced.
- Status: DONE
- Notes: Second fixture `tests/fixtures/other_world.json`; parse failures are traced and posted to the owner; outreach moves to the next person. Parsing still assumes one bulleted line per product and per evidence id. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m16_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.

### - [x] M-17 Count spend per run (C; `:629`)
Practice-run spend counts against the graded run's limit.
**Done when:** the limit applies per run, or the owner confirms it should span runs.
- Status: DONE
- Notes: All three limits are per run. Nothing caps spend across runs on this path any more; confirm that is what you want. Commit `5e49325`. Tests `tests/phase11/test_market_review.py` `test_m17_*`: failed on `c60444d`, pass now.
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.

---

## Found by implementer

_Add new problems here._

### - [x] F-02 A second run on the same database ignored its events
Sim Hours numbers events from the start in every run, so `MW-01` returned the earlier run's stored answer.
- Status: DONE
- Notes: a new run sets earlier events aside. Commit `5e49325`. Test `tests/phase11/test_market_review.py::test_a_new_run_on_the_same_database_handles_repeated_event_ids`: failed on `c60444d`, passes now (test rewritten in `38c2f39` to go through `start_session`).
- Review: 2026-12-26, commit 8e89b46. Not attacked; its phase11 tests pass.
