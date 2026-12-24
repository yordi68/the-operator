# Evidence — forge-c3: release record and recorded checks

- **Claim ID:** `forge-c3`
- **Scope:** `pilot`
- **Verdict on the original claim wording:** **PARTLY** — release records, release notes and separate release-gate check rows exist, but there is no per-change receipt and release notes do not record files changed or checks run.
- **Final claim wording:** "Each accepted change has a release record with version, commit SHA, order id and release note; release-gate check outcomes are recorded separately."
- **Harness repository:** https://github.com/yordi68/verified-delivery-harness
- **Pinned commit:** `ce587deb24794380ece0c5af12597490be9d3b13`

## Source paths and verbatim excerpts at the pinned commit

`src/harness/builders/placeholder.py:240-253` — release notes are generated as a short mold/order sentence; the release row records version, order id and commit SHA.

```python
        notes = (
            f"Release {version} from mold {version} for order {order['order_id']}"
            if using_discovery_mold
            else f"Placeholder release {version} from mold {version} for order {order['order_id']}"
        )
        release = await self.db.create_candidate_release(
            product_id=product_id,
            version=version,
            order_id=order["order_id"],
            run_id=order["run_id"],
            commit_sha=commit_sha,
            repo_url=repo_url,
            notes=notes,
        )
```

`src/harness/orchestration/orchestrator.py:227-256` — the test stage evaluates the gate and records check outcomes in the stage ledger.

```python
                gate_result = await evaluate_candidate(
                    self.settings,
                    self.db,
                    order,
                    candidate,
                    health_ok=healthy,
                )
                duration_ms = int((time.perf_counter() - stage_started) * 1000)
                check_outcomes = {
                    check["name"]: check["outcome"] for check in gate_result["checks"]
                }
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage="test",
                    outcome="succeeded",
                    duration_ms=duration_ms,
                    commit_sha=candidate.get("commit_sha"),
                    details={
                        "version": candidate["version"],
                        "port": candidate.get("port"),
                        "gate": gate_result["gate"],
                        "checks": gate_result["checks"],
                        "check_outcomes": check_outcomes,
                        "health": healthy,
                        "remote_verified": remote_verified,
                        "release_checkout": candidate.get("release_checkout"),
                    },
                )
```

`src/harness/evidence/exporter.py:1745-1761` — `RELEASES.md` renders product, version, full commit SHA, repo URL, status, timestamps, run/order ids, order kind, mold and release notes.

`RELEASES.md:7-10` — supplies the header and two release rows for `halden-trail` (`1.0.0` superseded, `2.0.0` active) with full commit SHAs, run id, order ids, order kinds and notes.

`RESULTS.md:19` — defines acceptance from recorded live evidence.

> A change is accepted only with live evidence on a linked release (switched_live_at, release status active/superseded, product active pointer, or order state live with matching release_version); a candidate release row alone is not accepted.

`RESULTS.md:25` — the recorded accepted change row has order `halden-change-1`, product `halden-trail`, state `live`, accepted `yes`, release `2.0.0`, status `active`, and the release commit SHA.

`CLAIMS.md:15` — check rows are a separate export.

> All 14 release-gate check rows in harness.db are exported to checks/checks.jsonl with product, version, run, order, rule id, check name, outcome and details.

`checks/checks.jsonl` — contains 14 per-release rows naming checks such as `release_shape`, `repo_traceability`, `mold_artifact`, `commit_trailers`, `mold_traceability`, `version_semantics` and `health` for releases `1.0.0` and `2.0.0`; per `CLAIMS.md:19`, these are legacy gate/examiner rows for Run 2.

`src/harness/evidence/exporter.py:1908-1913` — the exporter discloses that release SHAs are not verified against remote repositories.

> Release commit SHAs are recorded in RELEASES.md but were not verified against remote product repositories by this exporter.

`src/harness/builders/placeholder.py:230,238-239` — build metadata includes a builder-generated `generated_files` list in a sidecar; it is not a changed-files diff and is not written into the release note or a per-change receipt.

## What this shows

- Each release record links product, version, full commit SHA, repo URL, run id, order id, order kind, timestamps, status and notes.
- Release notes are generated for each build (`Release <version> from mold <version> for order <order_id>`).
- Accepted changes require live evidence on a linked release; Run 2 has one accepted change and two releases.
- Release-gate check rows are persisted to `checks` and exported separately in `checks/checks.jsonl`; stage details also carry gate check outcomes.

## What this does NOT show

- No "receipt" artifact, table, field, or export for a change; repository-wide search at the pinned commit finds "receipt" only in unrelated discovery vocabulary and submission notes.
- Release notes do not list files changed or checks run.
- No changed-files list is attached to a release record; `generated_files` is builder metadata in a sidecar, not an acceptance receipt or change diff.
- The 14 Run 2 check rows are legacy gate/examiner rows; no behavioral_checks rows exist for Run 2, and release commit SHAs were not verified against remote product repositories by the exporter.
- No measured live-model cost or quality, and no Friday/unseen-client run evidence.
