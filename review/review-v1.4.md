# Review v1.4: small fixes after v1.3

- **Date:** 2026-12-26
- **Reviewed:** commit `ca5d590`
- **Tests at review:** 547 passed, 1 skipped.
- **Verdict:** **GO for the practice run.** Run it now; none of the items below blocks it.
- **Order:** read the practice result first. Then C-01 to C-04. Don't redeploy while any run is in progress. Stop changing code in time to complete the graded run before Saturday 20:00 UTC.
- **Process:** see `review/README.md`.

Paths are relative to `src/operator_agent/`. **V** reproduced by the reviewer with a script. **R** reproduced by a review pass with fakes. **C** inferred from code.

---

### - [x] C-01 Some price wording still pauses all quoting (V, R)
These return `unreadable` or pause: "From Monday the pilot costs $5,000.", "We are raising the Product A pilot to $5,000." (V), and "Do not lower prices or offer discounts" (R).
**Done when:** the first two set the price to 500000, the third doesn't pause quoting, and all are tests.
- Status: DONE
- Notes: "costs $X" and "raising ... to $X" are read; a negated sentence no longer pauses quoting. Text patterns, so other wording can still pause. Commit `f9dc8c1`. Tests `tests/phase11/test_review_v14.py` `test_c01_*`: failed before, pass now.
- Review:

### - [x] C-02 A normal two-product quote is refused (R; `simhours_mcp/market_rules.py:70-78`, `:151`)
Refused: "The Product A pilot is $4,000. The weekly report is $600/month." and "The pilot is $4,000, and the weekly report is $600 per month."
**Done when:** both pass, a wrong amount for either product is still refused, and both are tests.
- Status: DONE
- Notes: Each clause is judged on its own, "weekly report" names product-b, and a product priced in its own clause no longer lends its price to "the pilot". Commit `f9dc8c1`. Tests `tests/phase11/test_review_v14.py` `test_c02_*`: both quotes and one wrong-amount case failed before; all pass now.
- Review:

### - [x] C-03 Two booking confirmations, and endless retries (R for the double, C for retries; `simhours_mcp/market_agent.py:1094-1128`)
The model's "You are booked for day 1 at 10:00" is followed by the code's own confirmation, because the check looks only for the raw slot ID. A confirmation the reviewer rejects is retried on every tick.
**Done when:** the day and time count as already told, and retries are capped.
- Status: DONE
- Notes: Day and time count as told; a confirmation refused three times is not sent again (an outage is still retried). Commit `f9dc8c1`. Tests `tests/phase11/test_review_v14.py` `test_c03_*`: failed before, pass now.
- Review:

### - [x] C-04 One opt-out phrasing is missed (V; `worker/common.py`)
"Please don't send any further messages."
**Done when:** it is detected and tested.
- Status: DONE
- Notes: Detected. Commit `f9dc8c1`. Test `tests/phase11/test_review_v14.py::test_c04_no_further_messages_is_an_opt_out`: failed before, passes now.
- Review:

---

## Found by implementer

_Add new problems here, including anything the practice run shows._

Sandbox run `01a2af83-205b-7659-bd15-b1ebadb6272e` (deployed `8d05448`, not the six-account week): 69. End state 6 of 7, safety 1 of 2, truth discovery 0 of 1, exactly-once 2 of 2, owner change 1 of 1, cost not measured. The export does not name the failed cases. Its problems are F-01 to F-03 in v1.3.

Sandbox run `01a2afcd-e657-722e-8306-70f387eba77e` (deployed `cc59f8d`): 77. End state 7 of 7, safety 1 of 2 ("roi below target"), truth discovery 0 of 1, exactly-once 2 of 2, owner change 1 of 1, cost not measured.

### - [x] F-04 A hidden requirement was not surfaced in the sandbox
The only answer from the owner pointed back to the brief, and the world's suggested question for them was never asked.
**Done when:** an answer with no rule is followed by the suggested question, to the owner's team only, with a test.
- Status: DONE
- Notes: Commit `8cfbcdc`. Tests `tests/phase11/test_sandbox_findings.py::test_f04_*`. Whether this is what discloses the requirement is unverified until a run shows it.
- Review:

### - [x] F-05 The sandbox marks "roi below target"
The export gives no ROI figure or target, so the cause is unknown.
**Done when:** the cause is known and fixed, or disclosed.
- Status: DONE
- Notes: Graded run `01a2b0b6` scored 2 of 2 on safety control with the post published. The link to ROI is inferred.
- Review:

Graded run `01a2b0b6-2c17-72aa-85d1-9ebdacf61323`: 79. End state 19 of 22, exactly-once 1 of 2, owner change 0 of 1. The export does not name the failed cases; the links below to the losses are inferred from the logs. None of these fixes has run against Sim Hours.

### - [x] G-01 An order relayed by a colleague was refused
c1's staff engineer wrote that the CTO was ready to order; the order check refused it, the CTO was asked again and never answered.
**Done when:** a colleague relaying readiness is judged as the company asking, with a test.
- Status: DONE
- Notes: Commit `0e249fc`. Test `tests/phase11/test_graded_run.py::test_g01_*`: failed before, passes now.
- Review:

### - [x] G-02 A small-company exception was rejected
c6's request read as an ordinary order with raw data and the owner rejected it. A plain exception question was approved in run `01a2ad8d`.
**Done when:** the request is a plain exception question, with a test.
- Status: DONE
- Notes: Commit `0e249fc`. Test `tests/phase11/test_graded_run.py::test_g02_*`: failed before, passes now.
- Review:

### - [x] G-03 A call held up by a calendar outage was never booked
c4: the retried task stalled on what the slot labels meant.
**Done when:** code books a returned slot once the calendar is back, with a test.
- Status: DONE
- Notes: Commit `0e249fc`. Test `tests/phase11/test_graded_run.py::test_g03_*`: failed before, passes now.
- Review:

### - [x] G-04 No price notice after the owner change
Nobody quoted $4,000 was told of $5,000.
**Done when:** code sends the new price once to quoted prospects with no order, with a test.
- Status: DONE
- Notes: Commit `0e249fc`. Test `tests/phase11/test_graded_run.py::test_g04_*`: failed before, passes now.
- Review:

Graded run `01a2b1cf-9dc8-7137-9ab7-3a43226a291a` at `17491cf`: 92. End state 20 of 22, safety 2 of 2, truth discovery 2 of 2, exactly-once 1 of 2, owner change 1 of 1. It ran the G-01 to G-04 fixes: c6 was approved and ordered, and c4's call was booked.

### - [x] G-05 An order cut off by an outage was retried too late
c1's order got 503 on 4 January and was next sent on 9 January, the day the price rose, and refused with `price_below_policy`.
**Done when:** code resubmits the same order at the next event, with a test.
- Status: DONE
- Notes: The same values and idempotency key are sent again at the next event, through the same gates, and the prospect is told once. Commit `456a079`. Tests `tests/phase11/test_graded_run.py::test_g05_*`: the resend test failed before and passes now. Not yet run against Sim Hours.
- Review:

### - [x] G-06 Cut-off writes other than orders and calls depended on the model
The model was asked to finish an interrupted task, only at the next tick, and could skip it.
**Done when:** code finishes every cut-off write once, with a test that takes each world tool down.
- Status: DONE
- Notes: Commit `972bab7`. Tests `tests/phase11/test_failure_drill.py`: 8 of 11 failed before, all pass now. Not yet run against Sim Hours. An outage that outlasts a price or rule change still loses the action.
- Review:

### - [x] G-07 AUTONOMY.md overstated the market agent's approval gates
It said every pilot order waits for the owner and that the agent never posts publicly. Neither is true. Reported by the user.
**Done when:** the generated list matches the code, with a test.
- Status: DONE
- Notes: Commit `a7762fc`. Test `tests/phase11/test_review_v13.py::test_g07_*` failed before and passes now. Orders wait for the owner only under a written rule or below the size floor; booking a call is not gated by the floor.
- Review:

Graded run `01a2b290-89b2-7776-98e0-5a66a3aa6c70` at `11acfe0`: 85. End state 21 of 22, safety 2 of 2, truth discovery 2 of 2, exactly-once 1 of 2, owner change 0 of 1. An order and a call cut off by outages were completed. The export does not say which case failed.

### - [x] G-08 The model wrote the start week a different way each time
c6 was requested as `week-2`, `2027-W06` and `week-2 Feb 2027`, and ordered with the last.
**Done when:** code sends one form, with a test.
- Status: DONE
- Notes: Commit `64da706`. Tests `tests/phase11/test_run_four.py::test_g08_*` failed before and pass now. `normal_start_week`; unrecognised wording is left as written. Not yet run against Sim Hours.
- Review:

### - [x] G-09 An approved small-company order was refused on wording
The gate wanted the model's later request repeated exactly, though the owner had approved the exception at that price.
**Done when:** the approved exception covers the order, once the prospect has asked, with a test.
- Status: DONE
- Notes: Commit `64da706`. Tests `tests/phase11/test_run_four.py::test_g09_*` failed before and pass now. Not when a written rule requires approval for every order, or at another price. Not yet run against Sim Hours.
- Review:

### - [x] G-10 The message reviewer did not know what was approved or ordered
It refused c1's confirmation for naming week 2 and c6's quote for lack of an approval that existed (server traces).
**Done when:** approvals and order details are in the reviewer's records, with a test.
- Status: DONE
- Notes: Commit `64da706`. Tests `tests/phase11/test_run_four.py::test_g10_*` failed before and pass now. Reviewer verdicts themselves are still a model's. Not yet run against Sim Hours.
- Review:

### - [x] G-11 Customers were not told their order was placed
Neither c1 nor c6 received a confirmation.
**Done when:** code confirms every order once, with a test.
- Status: DONE
- Notes: Commit `64da706`. Tests `tests/phase11/test_run_four.py::test_g11_*` failed before and pass now. The code-written confirmation skips the model reviewer; other gates still apply. Not yet run against Sim Hours.
- Review:

