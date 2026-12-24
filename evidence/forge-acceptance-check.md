# Evidence — forge-c2: acceptance / release-gate check

- **Claim ID:** `forge-c2`
- **Scope:** `pilot`
- **Verdict on the original claim wording:** **PARTLY** — checks do run against synthetic/local fixture probes and isolated or practice-reset state rather than production data, but the client does not supply a fixture field and the checks are deterministic, not a full live-world acceptance proof.
- **Final claim wording:** "Release-gate behavioral checks run on synthetic local probes or a practice-reset world, not on production data."
- **Harness repository:** https://github.com/yordi68/verified-delivery-harness
- **Pinned commit:** `ce587deb24794380ece0c5af12597490be9d3b13`

## Source paths and verbatim excerpts at the pinned commit

`src/harness/mcp/schemas.py:19-30` — the client order has no synthetic-fixture upload or fixture-reference field; it carries `request_text`, world info and gateway config.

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

`README.md:462` — known deterministic-check scope and uncovered rules.

> **Deterministic check scope**: `verification/examiner.py` implements deterministic rule/traceability/structured-fact checks generated from the mold, stored outside the product repo, with every rule covered, `financial_rules`/`approvals` repeated twice, per-rule rows in `checks`, and 8 planted-bug mold mutation classes. `verification/artifacts.py` + `verification/behavior.py` validate `forge-product-v1` artifacts and run decision-module behavioral probes ... in isolated state ... practice; money cases repeat twice. They are **not** an independent LLM examiner, do not run the full live product server or prove live-world outcome equivalence, leave Harbor R1 (business objective) and R3 (runtime retry/transient behavior) disclosed as uncovered, and disclose uncovered rules for non-appointment/unknown molds; there is no separate check spec per defaults/assumptions entry.

`src/harness/verification/behavior.py:5483-5497` — behavioral probes are generated from the mold and executed against the candidate commit checkout.

```python
def evaluate_candidate_behavior(
    repo_path: Path,
    *,
    commit_sha: str,
    product_id: str,
    version: str,
    mold: dict[str, Any],
    order: dict[str, Any],
) -> dict[str, Any]:
    bundle = build_behavioral_probes(mold, product_id=product_id, version=version)
    probes: dict[str, dict[str, Any]] = dict(bundle["probes"])
    contract_probe = _contract_probe()
    probes["decision_contract"] = contract_probe
    probe_list = [contract_probe, *[probe for pid, probe in bundle["probes"].items()]]
    raw = _run_probe_subprocess(repo_path, commit_sha, "app.decision", probe_list)
```

`src/harness/verification/behavior.py:5864-5875,5883,5911-5912` — the default path is `local_isolated`; when a factory world is available the practice path switches to `remote_factory_practice` and calls `practice_reset()` before executing probes.

```python
    result: dict[str, Any] = {
        "used": False,
        "mode": "local_isolated",
        "role": None,
        "live_token_used": False,
        "practice_reset_called": False,
        "practice_reset_after": False,
        "actions_executed": 0,
        "duplicate_check": None,
        "errors": [],
        "reason": None,
    }
```

```python
    result["mode"] = "remote_factory_practice"
```

```python
        await client.practice_reset()
        result["practice_reset_called"] = True
```

`tests/unit/test_release_gate.py:1075-1104` — the Harbor synthetic fixture gate passes product and behavioral checks, reports uncovered R1/R3, and the behavioral practice mode is `local_isolated`.

```python
async def test_gate_passes_harbor_product_artifacts_and_behavioral_checks(db, settings):
    order = _harbor_order()
    mold = harbor_mold()
    release, _repo, sha = await _write_harbor_candidate(
        db, settings, order, version="1.0.0", mold=mold
    )

    result = await evaluate_candidate(settings, db, order, release, health_ok=True)

    assert result["gate"] == "passed"
    outcomes = {check["name"]: check["outcome"] for check in result["checks"]}
    assert outcomes["product_artifacts"] == "passed"
    assert outcomes["behavioral_checks"] == "passed"
    artifacts = next(c for c in result["checks"] if c["name"] == "product_artifacts")
    assert artifacts["details"]["manifest"]["schema"] == "forge-product-v1"
    assert artifacts["details"]["issue_file"] == "issues/issue-1.md"
    assert artifacts["details"]["candidate_sha"] == sha
    behavior = next(c for c in result["checks"] if c["name"] == "behavioral_checks")
    details = behavior["details"]
    assert details["candidate_sha"] == sha
    assert details["passed"] is True
    assert details["covered_rule_ids"] == ["G1", "G2", "G3", "G4", "G5", "G6", "R2", "R4", "R5"]
    assert details["uncovered_rule_ids"] == ["R1", "R3"]
    assert {item["rule_id"]: item["reason"] for item in details["uncovered_rules"]} == {
        "R1": "business_objective_not_directly_observable",
        "R3": "runtime_retry_and_transient_failure_behavior",
    }
    assert details["trial_count"] >= 12
    assert details["decision_contract"]["outcome"] == "passed"
    assert details["practice"]["mode"] == "local_isolated"
```

`tests/unit/test_behavior.py:71-86` — the generic freight fixture passes all generated behavioral probes with deterministic source.

`CLAIMS.md:19,33` — the recorded Run 2 archive has no behavioral_checks rows for its releases.

> No behavioral_checks rows were recorded in harness.db; deterministic behavioral rule coverage is not available for these releases.

## What this shows

- Behavioral checks are generated from the discovered mold and run against a materialized candidate commit.
- When no factory world is available, probes run in `local_isolated` mode; when a factory world is used, the probe path calls `practice_reset()` in `remote_factory_practice` mode.
- Tests exercise synthetic/local fixtures, including Harbor and freight, with explicit uncovered-rule reporting.
- The implementation does not require or contain a client-uploaded production dataset field.

## What this does NOT show

- No "synthetic fixture you supply" field or upload flow in the order schema; the fixture/probes are generated by the harness or exercised from test fixtures.
- Not an independent LLM examiner and not a full live product server; deterministic checks do not prove live-world outcome equivalence.
- Harbor R1/R3 and rules for non-appointment/unknown molds are disclosed as uncovered.
- Run 2's archived releases have no behavioral_checks rows; its 14 checks are legacy gate/examiner rows.
- No measured live-model cost or quality, and no verified real Sim Hours service/model behavior; no Friday client run evidence.
