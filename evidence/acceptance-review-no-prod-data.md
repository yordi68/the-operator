# Evidence — review-c2: acceptance-review data handling

**Owner-authored service definition — not demonstrated by any run.**

- **Claim ID:** `review-c2`
- **Scope:** `pilot`
- **Claim wording:** "Review checks run on the fixture or criteria you supply; no production customer data is required."
- **Pinned commit field:** `owner-definition` (not a commit)
- **Owner definition source:** `src/operator_agent/registries/defaults.py:133-141,169-175` (this repository's owner-authored registry defaults)
- **Harness repository checked:** https://github.com/yordi68/verified-delivery-harness
- **Harness commit checked:** `ce587deb24794380ece0c5af12597490be9d3b13`

## What this file is

This file records the owner's product **definition** of the acceptance-review offer's data-handling claim. It is not run evidence. The delivery-harness repository at the pinned commit contains no acceptance-review service, fixture-intake endpoint, code path, test or run; searching the commit for `acceptance-review` / `acceptance_review` / `review-c1` / `review-c2` returns no matches. The harness order input (`src/harness/mcp/schemas.py:19-30`) defines fields such as `request_text` and world info for Forge orders, not an acceptance-review fixture or criteria intake.

## What it shows

- The owner registry defines the `review-c2` claim wording above as part of the acceptance-review service definition.
- The definition states a proposed data-handling boundary for that service.

## What it does NOT show

- No implementation of fixture or criteria intake for acceptance-review, and no run demonstrating checks on a client-supplied fixture or criteria.
- No evidence that acceptance-review handled any production or non-production customer data, or any data-handling control beyond the definition text.
- No harness capability evidence at `ce587deb24794380ece0c5af12597490be9d3b13`; the claim remains an owner-authored service definition only and must not be treated as demonstrated capability.
