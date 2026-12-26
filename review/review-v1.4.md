# Review v1.4: small fixes after v1.3

- **Date:** 2026-12-26
- **Reviewed:** commit `ca5d590`
- **Tests at review:** 547 passed, 1 skipped.
- **Verdict:** **GO for the practice run.** Run it now; none of the items below blocks it.
- **Order:** read the practice result first. Then C-01 to C-04. Don't redeploy while any run is in progress. Stop changing code in time to complete the graded run before Saturday 20:00 UTC.
- **Process:** see `review/README.md`.

Paths are relative to `src/operator_agent/`. **V** reproduced by the reviewer with a script. **R** reproduced by a review pass with fakes. **C** inferred from code.

---

### - [ ] C-01 Some price wording still pauses all quoting (V, R)
These return `unreadable` or pause: "From Monday the pilot costs $5,000.", "We are raising the Product A pilot to $5,000." (V), and "Do not lower prices or offer discounts" (R).
**Done when:** the first two set the price to 500000, the third doesn't pause quoting, and all are tests.
- Status: OPEN
- Notes:
- Review:

### - [ ] C-02 A normal two-product quote is refused (R; `simhours_mcp/market_rules.py:70-78`, `:151`)
Refused: "The Product A pilot is $4,000. The weekly report is $600/month." and "The pilot is $4,000, and the weekly report is $600 per month."
**Done when:** both pass, a wrong amount for either product is still refused, and both are tests.
- Status: OPEN
- Notes:
- Review:

### - [ ] C-03 Two booking confirmations, and endless retries (R for the double, C for retries; `simhours_mcp/market_agent.py:1094-1128`)
The model's "You are booked for day 1 at 10:00" is followed by the code's own confirmation, because the check looks only for the raw slot ID. A confirmation the reviewer rejects is retried on every tick.
**Done when:** the day and time count as already told, and retries are capped.
- Status: OPEN
- Notes:
- Review:

### - [ ] C-04 One opt-out phrasing is missed (V; `worker/common.py`)
"Please don't send any further messages."
**Done when:** it is detected and tested.
- Status: OPEN
- Notes:
- Review:

---

## Found by implementer

_Add new problems here, including anything the practice run shows._
