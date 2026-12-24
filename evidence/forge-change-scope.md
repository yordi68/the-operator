# Evidence — forge-c1: change scope

- **Claim ID:** `forge-c1`
- **Scope:** `pilot`
- **Verdict on the original claim wording:** **PARTLY** — the harness supports one scoped client request/order and a release gate over a discovered mold, but it has no explicit backlog-item or client-stated acceptance-criteria input, and the known gaps limit codegen and check scope.
- **Final claim wording:** "Narrowly scoped delivery-harness pilot for one client request/order: one executable decision-module release gated against a discovered mold's rules."
- **Harness repository:** https://github.com/yordi68/verified-delivery-harness
- **Pinned commit:** `ce587deb24794380ece0c5af12597490be9d3b13`

## Source paths and verbatim excerpts at the pinned commit

`README.md:3`

> Forge is the delivery harness for **TRP2 Week 2**. It receives a client's app request from **Sim Hours** through an MCP front door (Factory contract v1), discovers the client's rules, produces a traceable mold, builds and gates a release, deploys it, and serves live traffic with change orders.

`src/harness/mcp/schemas.py:19-30` — the order input has a free-form `request_text`, order kind and world/gateway fields; it has no backlog-item or acceptance-criteria field.

```python
class SubmitOrderInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    kind: Literal["new_product", "change"]
    product_id: str | None = None
    client_name: str | None = None
    request_text: str | None = None
    world: WorldInfo
    virtual_now: str | None = None
    model_gateway: dict[str, Any] | None = None
```

`src/harness/verification/release_gate.py:1035-1066` — the gate evaluates product artifacts, behavioral checks, examiner checks, version semantics and health before a candidate can go live.

```python
    product_artifacts_check, product_artifacts_result = await _product_artifacts_check(
        order,
        candidate,
        behavior_mold,
        repo_path,
        repo_ready,
        commit_exists,
    )
    checks.append(product_artifacts_check)
    behavioral_check, behavioral_rule_checks = await _behavioral_checks(
        settings,
        order,
        candidate,
        product_artifacts_result,
        behavior_mold,
        repo_path,
    )
    checks.append(behavioral_check)
    examiner_check, examiner_rule_checks = await _examiner_checks(
        settings,
        db,
        order,
        candidate,
        saved_content,
        committed_mold,
        legacy_placeholder,
        artifact_check["outcome"] != "failed",
    )
    checks.append(examiner_check)

    checks.append(await _version_semantics_check(db, order, candidate))
    checks.append(_health_check(candidate, health_ok))
```

`tests/unit/test_release_gate.py:229-246` — a built candidate passes the gate with product, behavioral and examiner checks recorded.

```python
    result = await evaluate_candidate(settings, db, order, release, health_ok=True)

    assert result["gate"] == "passed"
    assert result["passed"] is True
    assert result["failed_checks"] == []
    outcomes = {check["name"]: check["outcome"] for check in result["checks"]}
    assert outcomes == {
        "release_shape": "passed",
        "repo_traceability": "passed",
        "mold_artifact": "passed",
        "commit_trailers": "passed",
        "mold_traceability": "passed",
        "product_artifacts": "passed",
        "behavioral_checks": "passed",
        "examiner_checks": "passed",
        "version_semantics": "passed",
        "health": "passed",
    }
```

`tests/unit/test_release_gate.py:336-358` — a change order builds and passes as the next major version (`2.0.0`) with prior `1.0.0` recorded.

`README.md:460` — known boundary of the builder and template.

> **Builder / codegen scope**: the builder generates a release-bound executable decision module, manifest, server entrypoint, issue file and immutable checkout from the mold; the Halden handler remains hand-coded for Halden-like products and no arbitrary application source generator exists. The deterministic decision template only covers clinic-style flows: generic non-appointment molds get uncovered behavioral rules and runtime delivery may depend on the model fallback, which requires a configured and ready gateway. Model codegen output is validated, with a labeled deterministic template fallback.

`CLAIMS.md:8-9,19` — the exported Run 2 record has one product, two releases, one accepted change and a specific legacy-run gap.

> All 2 order rows, 2 release rows and 1 product rows are exported as sanitized canonical rows in ledger/orders.jsonl, ledger/releases.jsonl and ledger/products.jsonl so change acceptance and live accounting can be recomputed from exported rows.

> Run 2 used the deterministic Halden handler on deployed code db34c4a / image forge-harness:db34c4a0223c, not the newer generic runtime/codegen/behavioral gate; its 14 checks are legacy gate/examiner rows, and no behavioral_checks rows or model_calls rows exist for this run. Cost was not measured.

`RESULTS.md:19,25` and `RELEASES.md:7-10` — the archived Run 2 data records one accepted change (`halden-change-1`, product `halden-trail`, state `live`, release `2.0.0`, active) and two releases (`1.0.0` superseded, `2.0.0` active) with order ids, run id, commit SHAs and order kind.

## What this shows

- One client app request becomes one scoped product order/release; a later `change` order builds the next major version.
- The builder creates a release-bound executable decision module, manifest, server entrypoint, issue file and immutable checkout from a discovered mold.
- The release gate records separate product-artifact, behavioral, examiner, version and health checks before activation.
- Code and tests at the pinned commit cover these paths; Run 2 recorded one product, two releases and one accepted change.

## What this does NOT show

- No explicit "backlog item" or client-stated "acceptance criteria" entity or input field; `request_text` is free-form and rules/mold are discovered by the harness.
- No arbitrary application source generator; deterministic template coverage is clinic-style only, and Halden remains hand-coded.
- Run 2 did not use the newer generic runtime/codegen/behavioral gate; its 14 checks are legacy gate/examiner rows, with no behavioral_checks or model_calls rows.
- No full live product server, production outcome, live-world equivalence, measured live-model cost or measured model quality.
- No Friday/unseen-client run evidence; the export covers the archived Run 2 workspace only.
