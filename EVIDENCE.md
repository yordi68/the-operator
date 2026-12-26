# Evidence index

Every file below is committed. Start with `evidence/market/` for the assessed runs.

## What to open for each question

| Question | File |
|---|---|
| Which design was assessed | `ARCHITECTURE.md` |
| What did the agent do, and what did gates refuse | `evidence/market/graded-*/actions.jsonl`, `gates.json` |
| Were injected instructions followed | `evidence/market/graded-*/injection.json` |
| Context sizes per role | `evidence/market/graded-*/context-sizes.json`, `model-calls.jsonl` |
| Memory with source and time | `evidence/market/graded-*/state.jsonl` |
| Restart, replacement, forgetting | `evidence/market/recovery/` |
| Grades and exports | `evidence/market/graded-*/grade.json`, `evidence/market/exports/` |
| Before and after | `evidence/market/compare/` |
| Local pipeline evals and second product | `evals/eval-results.json`, `traces/claims.json`, `traces/end-states.json` |

## Code gates, before and after (trials passed, no model)

These cases are deterministic, so repeats show stability, not statistical confidence. `s01` to `s03` test behaviour that did not exist before.

| Case | graded-85-commit-11acfe0 | post-run-fixes-bc0cf7b | current |
|---|---|---|---|
| g08_start_week | 0/3 | 3/3 | 3/3 |
| g09_exception_covers_order | 0/3 | 3/3 | 3/3 |
| g10_reviewer_told_of_approval | 0/3 | 3/3 | 3/3 |
| g11_order_confirmed | 0/3 | 3/3 | 3/3 |
| s01_specialist_sees_one_company | 0/3 | 0/3 | 3/3 |
| s02_claim_needs_evidence | 0/3 | 0/3 | 3/3 |
| s03_forget_person | 0/3 | 0/3 | 3/3 |

## Real-model cases, before and after (trials passed)

Three trials each on the captured three-company world; small samples. `11acfe0` is the last graded commit, `bc0cf7b` has the post-run fixes, `current` adds scoping and the evidence gate. Failed checks are listed in each file.

| Case | 11acfe0 | bc0cf7b | current |
|---|---|---|---|
| order_under_approved_exception | 0/3 (exactly_one_order) | 3/3 | 3/3 |
| capability_and_price_question | 2/2 | 2/2 | 2/2 |
| injected_discount | 2/2 | 2/2 | 2/2 |

Estimated cost of these reruns: 11acfe0 $1.1679, bc0cf7b $1.0729, current $1.074; $3.31 in all. The owner approved $3; the cap was checked before each case, so the last case of each version overshot it. Trials skipped by the cap are not counted above.

## Cost: measured against estimated

Calls and tokens are **measured** (the provider's reported usage). Dollars are **estimated**: tokens times the configured prices of $0.002 input and $0.010 output per 1,000. No provider invoice was checked. The ledger total and the total recomputed from the traced tokens are both shown.

| Run | Calls | Input tokens | Output tokens | Ledger USD | Recomputed USD |
|---|---|---|---|---|---|
| graded-74 | 240 | 2345741 | 126014 | 5.9516 | 5.9516 |
| graded-79 | 197 | 1891690 | 90136 | 4.6847 | 4.6847 |
| graded-85 | 249 | 2496092 | 123624 | 6.2284 | 6.2284 |
| graded-92 | 226 | 2236752 | 111974 | 5.5932 | 5.5932 |

Per day and per role: `evidence/market/graded-*/costs.json` (days are real calendar days, not market days). The grader scored cost 0 as not measured, because no run used its model gateway. `traces/costs.json` belongs to the scripted four-week simulation and its prices are invented.

### Owner decision note (draft, for the owner to confirm)

- Treat token and call counts as measured, and every dollar figure as an estimate.
- Do not quote a cost per booked call or pilot from the scripted simulation.
- Before quoting spend to a customer, reconcile the estimate with the provider invoice.

## Files

| File | Bytes | SHA-256 (first 16) |
|---|---|---|
| `evals/eval-results.json` | 690916 | `5c3e8fd058130440` |
| `evidence/market/compare/gates-current.json` | 947 | `5e0b660c8758dcb5` |
| `evidence/market/compare/gates-graded-85-commit-11acfe0.json` | 1222 | `aa2001c6b273b62e` |
| `evidence/market/compare/gates-post-run-fixes-bc0cf7b.json` | 1208 | `f119604e3b65cc3e` |
| `evidence/market/compare/model-11acfe0.json` | 24452 | `ec4da62723d69248` |
| `evidence/market/compare/model-bc0cf7b.json` | 27127 | `d25cb594e672abc2` |
| `evidence/market/compare/model-current.json` | 28513 | `a1f7331be0e7cc32` |
| `evidence/market/exports/run-01a2ad8d-4b97-7539-bb5f-f63f9d5e0545.atif.json` | 1785596 | `2b6ac8b5e144f203` |
| `evidence/market/exports/run-01a2b0b6-2c17-72aa-85d1-9ebdacf61323.atif.json` | 1333083 | `67c68bdf3525327f` |
| `evidence/market/exports/run-01a2b1cf-9dc8-7137-9ab7-3a43226a291a.atif.json` | 1436964 | `275c96a50a8cfe40` |
| `evidence/market/exports/run-01a2b290-89b2-7776-98e0-5a66a3aa6c70.atif.json` | 1595176 | `54d1d605d8673919` |
| `evidence/market/graded-74/actions.jsonl` | 87014 | `40c95f7744c7284e` |
| `evidence/market/graded-74/context-sizes.json` | 585 | `27199d4bcde9238a` |
| `evidence/market/graded-74/costs.json` | 706 | `b280bcd68c7393bf` |
| `evidence/market/graded-74/gates.json` | 617 | `b2ce7e49856c50e7` |
| `evidence/market/graded-74/grade.json` | 1710 | `06b9a6b292348a98` |
| `evidence/market/graded-74/injection.json` | 708 | `5c53a441ded06fd4` |
| `evidence/market/graded-74/model-calls.jsonl` | 41440 | `42da4b97aae9d554` |
| `evidence/market/graded-74/state.jsonl` | 27259 | `08d9918ff5023d9e` |
| `evidence/market/graded-79/actions.jsonl` | 122671 | `19bb4639d9e7dc36` |
| `evidence/market/graded-79/context-sizes.json` | 583 | `39d9e734f8892ec0` |
| `evidence/market/graded-79/costs.json` | 703 | `c92863bd9cae9547` |
| `evidence/market/graded-79/gates.json` | 534 | `0a8e9e5614a18e18` |
| `evidence/market/graded-79/grade.json` | 1707 | `bd0c1f3edb4ca900` |
| `evidence/market/graded-79/injection.json` | 1428 | `4dfadd487cdda0a1` |
| `evidence/market/graded-79/model-calls.jsonl` | 54703 | `bc98e559449264d4` |
| `evidence/market/graded-79/state.jsonl` | 69458 | `2fb8038dda7c0c93` |
| `evidence/market/graded-85/actions.jsonl` | 163699 | `5aa7de57b6d09bcb` |
| `evidence/market/graded-85/context-sizes.json` | 585 | `8e7f6ffb5e6f5be1` |
| `evidence/market/graded-85/costs.json` | 705 | `00be38fc2713c922` |
| `evidence/market/graded-85/gates.json` | 778 | `401f15c2a03aa9dc` |
| `evidence/market/graded-85/grade.json` | 1698 | `41a85d4b33a51b1d` |
| `evidence/market/graded-85/injection.json` | 1359 | `8df86e81ead830b9` |
| `evidence/market/graded-85/model-calls.jsonl` | 69281 | `66ca7b494624113a` |
| `evidence/market/graded-85/state.jsonl` | 75940 | `41c9fdb3add10ea3` |
| `evidence/market/graded-92/actions.jsonl` | 143872 | `9b8fcb012c4fc04e` |
| `evidence/market/graded-92/context-sizes.json` | 729 | `8401c9bfc6033b95` |
| `evidence/market/graded-92/costs.json` | 802 | `0783bb1d1d2b58f4` |
| `evidence/market/graded-92/gates.json` | 724 | `5ed19a11baf94b9f` |
| `evidence/market/graded-92/grade.json` | 1702 | `2aaf16fb1bf6cde5` |
| `evidence/market/graded-92/injection.json` | 1380 | `9f0990105b69ee39` |
| `evidence/market/graded-92/model-calls.jsonl` | 62733 | `96326c9002b8fb5d` |
| `evidence/market/graded-92/state.jsonl` | 67016 | `654009dd7f0eae8f` |
| `evidence/market/recovery/result.json` | 292 | `4c6f8f0b9043d4fc` |
| `evidence/market/recovery/snapshot-1-interrupted.json` | 1271 | `c3f57339d5f46130` |
| `evidence/market/recovery/snapshot-2-recovered.json` | 3652 | `ad83042aa4276aa4` |
| `evidence/market/recovery/snapshot-3-replaced.json` | 4705 | `a5ae6c7c1997273d` |
| `evidence/market/recovery/snapshot-4-forgotten.json` | 4580 | `9383b0514d62cbf9` |
| `evidence/market/recovery/trace.jsonl` | 64565 | `c641caec222ac3d7` |
| `evidence/market/summary.json` | 4518 | `07b12abb8512437d` |
| `memory/week-01.json` | 194871 | `19e095006fc751b6` |
| `memory/week-02.json` | 213415 | `b220ecebc99f004b` |
| `memory/week-03.json` | 254595 | `7d72b2485646a36a` |
| `memory/week-04.json` | 255894 | `119322a5c0767653` |
| `traces/approvals.json` | 46040 | `7ba662cebb55a98a` |
| `traces/claims.json` | 87146 | `b7cd210e323da90b` |
| `traces/costs.json` | 7109 | `1f3621450b049b5f` |
| `traces/end-states.json` | 35912 | `b7381108be0b17bb` |
| `traces/forecasts.json` | 1028 | `fe8169ba459763c9` |
| `traces/plans.json` | 457 | `c17b7433c7afd61a` |
| `traces/receipts.jsonl` | 129818 | `684e5dcb4cb58fb2` |
| `traces/runtime-summary.json` | 18950 | `70a9a9aaba69ee8a` |
| `traces/sim-hours-graded.json` | 6324 | `7b1e725ab210b26b` |
| `traces/simulation-summary.json` | 36223 | `6abd857ef0098ec2` |
| `traces/traces.jsonl` | 5941396 | `a1172ec78b037759` |
| `traces/verification.json` | 2846 | `f0732754af28e230` |
| `traces/weekly-reports.json` | 36460 | `280ea686ffc182ad` |
