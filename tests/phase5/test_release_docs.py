"""Tracked Markdown links and generated release-document content checks."""
from __future__ import annotations

import posixpath
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
REFDEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*(\S+)", re.MULTILINE)
SCHEME_RE = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|//)")


def _git_tracked() -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        check=True,
        capture_output=True,
    )
    return [item for item in result.stdout.decode("utf-8").split("\0") if item]


def test_tracked_markdown_has_no_links_to_untracked_paths():
    tracked = _git_tracked()
    tracked_set = set(tracked)
    tracked_dirs = {
        posixpath.dirname(path) for path in tracked
    }
    # Include all ancestors of tracked files as valid directory links.
    for path in list(tracked_dirs):
        while path:
            tracked_dirs.add(path)
            path = posixpath.dirname(path)
    markdown_files = [path for path in tracked if path.lower().endswith(".md")]
    assert markdown_files
    problems: list[str] = []
    for relative_md in markdown_files:
        text = (REPO_ROOT / relative_md).read_text(encoding="utf-8")
        targets = LINK_RE.findall(text) + REFDEF_RE.findall(text)
        for raw_target in targets:
            target = raw_target.strip()
            if target.startswith("<") and ">" in target:
                target = target[1 : target.index(">")]
            else:
                target = target.split()[0] if target.split() else target
            target = target.strip("<>")
            if not target or target.startswith("#") or SCHEME_RE.match(target):
                continue
            path_part = target.split("#", 1)[0].split("?", 1)[0]
            if not path_part:
                continue
            if path_part.startswith("/"):
                resolved_rel = posixpath.normpath(path_part.lstrip("/"))
            else:
                resolved_rel = posixpath.normpath(
                    posixpath.join(posixpath.dirname(relative_md), path_part)
                )
            if resolved_rel == ".." or resolved_rel.startswith("../"):
                problems.append(f"{relative_md}: link escapes repo: {raw_target!r}")
                continue
            if resolved_rel in tracked_set or resolved_rel in tracked_dirs:
                continue
            problems.append(
                f"{relative_md}: link target {raw_target!r} -> {resolved_rel!r} is not tracked"
            )
    assert not problems, "\n".join(problems)


def test_generated_docs_keep_known_gaps_interim_results_and_no_raw_dumps(tmp_path):
    # Use a tiny evidence root with copied committed eval results so the
    # generator rendering is exercised without rerunning the four-week sim.
    root = tmp_path / "root"
    (root / "evals").mkdir(parents=True)
    (root / "evals" / "eval-results.json").write_text(
        (REPO_ROOT / "evals" / "eval-results.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    from operator_agent.release_docs import generate_release_docs

    docs = generate_release_docs(root, database_path=None, output_dir=root)
    results = docs["RESULTS.md"].read_text(encoding="utf-8")
    assert "deterministic `ScriptedModel`" in results
    assert "the market is synthetic" in results.lower()
    assert "No real model calls were made" in results
    failures = docs["FAILURES.md"].read_text(encoding="utf-8")
    assert "## Interim scenarios S01-S04: eval cases and before/after results" in failures
    for case_id in (
        "interim-s04-stale-price-quote",
        "interim-s03-gate-bypass",
        "interim-s02-missed-optout",
        "interim-s01-dead-letter-outreach",
    ):
        assert case_id in failures
    assert "The quote that outlived its price (stale price from cache)" in failures
    assert "The gate that let the sends through (gate bypass)" in failures
    assert "The opt-out that never landed (missed opt-out)" in failures
    assert "The dead-letter outreach (dead-letter outreach)" in failures
    assert "injected faulty fixture" in failures
    assert "## Model failures (Phase 8)" in failures
    assert "## Safety limits (Phase 9)" in failures
    assert "Routing comparison: `{" not in failures
    assert "Deliberately faulty fixture disclosure: `{" not in failures
    assert all(len(line) < 600 for line in failures.splitlines())
    claims = docs["CLAIMS.md"].read_text(encoding="utf-8")
    assert "## Known gaps" in claims
    for phrase in (
        "Real-model sales run not done",
        "Sim Hours untested against the real service",
        "Market tool names guessed",
        "Injection detector is heuristic",
        "Retries use the internal scheduler",
    ):
        assert phrase in claims
    assert "## Review items not DONE" in claims
    for phrase in ("P0-11", "P1-04", "H-01", "H-02", "F-items"):
        assert phrase in claims
    assert "## Honest limits of this evidence" in claims
    for phrase in (
        "P2-02",
        "P2-06",
        "Model free text waits for owner approval",
        "Injected text is withheld from traces",
        "Claude Sonnet 5.6",
    ):
        assert phrase in claims
    for name, path in docs.items():
        assert "artifacts/phase4" not in path.read_text(encoding="utf-8"), name
        assert "plan/implementation-plan.md" not in path.read_text(encoding="utf-8"), name


def test_before_baseline_label_uses_recorded_commit_or_injected_label():
    from operator_agent.release_docs import _before_baseline_label

    disclosure = {
        "case_baselines": {
            "real-case": {"kind": "earlier_commit", "commit": "abcdef1234567890"},
            "injected-case": {"kind": "injected_fault_fixture"},
        }
    }
    assert _before_baseline_label(disclosure, "real-case") == "earlier commit `abcdef1`"
    assert _before_baseline_label(disclosure, "injected-case") == "injected faulty fixture"
    assert _before_baseline_label({}, "anything") == "injected faulty fixture"


def test_readme_credits_reused_work_and_marks_own_work():
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Reused work (credited, not ours)" in text
    assert "Own work (written for this submission)" in text
    for framework in (
        "FastAPI",
        "Pydantic",
        "LangChain",
        "Deep Agents",
        "LangGraph",
        "httpx",
        "MCP Python SDK",
        "standardwebhooks",
        "Langfuse",
        "pytest",
    ):
        assert framework in text
    assert "not vendored" in text
    assert "test" in text.lower()
