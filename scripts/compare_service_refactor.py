"""Verify the worker.service mixin split is behaviour-preserving.

Compares the AST of every class method, module-level function and constant in
the original ``worker/service.py`` at a git revision against the split modules,
checks that every method/name exists exactly once with an identical AST body
(reporting intentional differences), that every original public ``worker.service``
name is still importable, and scans the moved modules for undefined global names
with ``symtable``.
"""
from __future__ import annotations

import ast
import builtins
import importlib
import subprocess
import sys
import symtable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_DIR = REPO_ROOT / "src" / "operator_agent" / "worker"
SPLIT_MODULES = [
    "common.py",
    "intake.py",
    "commands.py",
    "execution.py",
    "proposals.py",
    "outbox.py",
    "service.py",
]

# Differences that are deliberate and required to keep existing tests/wiring.
INTENTIONAL_DIFFERENCES = {
    "_run_forget_scrub": (
        "uses worker.service.scrub_files at call time so tests monkeypatching "
        "operator_agent.worker.service.scrub_files still affect the moved method"
    ),
}


def _git_source(ref: str, path: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"{ref}:{path}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _dump(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def _module_defs(source: str):
    """Return module-level function/constant/class-condition definitions."""
    tree = ast.parse(source)
    defs: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if isinstance(node, ast.ClassDef):
                if node.name in {"OperatorService"}:
                    continue
                defs[f"class:{node.name}"] = _dump(node)
            else:
                defs[f"func:{node.name}"] = _dump(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = []
            if isinstance(node, ast.Assign):
                targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            elif isinstance(node.target, ast.Name):
                targets = [node.target.id]
            for name in targets:
                defs[f"const:{name}"] = _dump(node)
    return defs


def _class_methods(source: str, service_class: str = "OperatorService"):
    tree = ast.parse(source)
    result: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for member in node.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == service_class:
                    key = f"method:{member.name}"
                else:
                    key = f"method:{node.name}.{member.name}"
                result[key] = _dump(member)
            elif isinstance(member, (ast.Assign, ast.AnnAssign)):
                targets = []
                if isinstance(member, ast.Assign):
                    targets = [t.id for t in member.targets if isinstance(t, ast.Name)]
                elif isinstance(member.target, ast.Name):
                    targets = [member.target.id]
                for name in targets:
                    if node.name == service_class:
                        key = f"method:{name}"
                    else:
                        key = f"method:{node.name}.{name}"
                    result[key] = _dump(member)
    return result


def _all_new_defs():
    defs: dict[str, list[tuple[str, str]]] = {}
    for filename in SPLIT_MODULES:
        source = (WORKER_DIR / filename).read_text()
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.setdefault(f"func:{node.name}", []).append((filename, _dump(node)))
            elif isinstance(node, ast.ClassDef):
                if node.name not in {
                    "OperatorService",
                    "IntakeMixin",
                    "OwnerCommandsMixin",
                    "ExecutionMixin",
                    "ProposalCommitMixin",
                    "OutboxMixin",
                }:
                    defs.setdefault(f"class:{node.name}", []).append((filename, _dump(node)))
                prefix = "" if node.name in {
                    "OperatorService",
                    "IntakeMixin",
                    "OwnerCommandsMixin",
                    "ExecutionMixin",
                    "ProposalCommitMixin",
                    "OutboxMixin",
                } else f"{node.name}."
                for member in node.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        defs.setdefault(f"method:{prefix}{member.name}", []).append(
                            (filename, _dump(member))
                        )
                    elif isinstance(member, (ast.Assign, ast.AnnAssign)):
                        targets = []
                        if isinstance(member, ast.Assign):
                            targets = [
                                t.id for t in member.targets if isinstance(t, ast.Name)
                            ]
                        elif isinstance(member.target, ast.Name):
                            targets = [member.target.id]
                        for name in targets:
                            defs.setdefault(f"method:{prefix}{name}", []).append(
                                (filename, _dump(member))
                            )
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = []
                if isinstance(node, ast.Assign):
                    targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                elif isinstance(node.target, ast.Name):
                    targets = [node.target.id]
                for name in targets:
                    defs.setdefault(f"const:{name}", []).append((filename, _dump(node)))
    return defs


def _check_undefined_names() -> list[str]:
    problems: list[str] = []
    builtin = set(dir(builtins))
    for filename in SPLIT_MODULES:
        path = WORKER_DIR / filename
        source = path.read_text()
        table = symtable.symtable(source, str(path), "exec")
        module_names = set()
        for sym in table.get_symbols():
            if sym.is_assigned() or sym.is_imported() or sym.is_namespace():
                module_names.add(sym.get_name())

        def visit(tbl):
            for sym in tbl.get_symbols():
                name = sym.get_name()
                if (
                    sym.is_global()
                    and not sym.is_assigned()
                    and name not in module_names
                    and name not in builtin
                ):
                    problems.append(f"{filename}: {tbl.get_name()}: undefined {name}")
            for child in tbl.get_children():
                visit(child)

        visit(table)
    return problems


def _check_public_names(before_ref: str) -> list[str]:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    old_tree = ast.parse(_git_source(before_ref, "src/operator_agent/worker/service.py"))
    old_names = set()
    for node in old_tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                old_names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                old_names.add(alias.asname or alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            old_names.add(node.name)
        elif isinstance(node, ast.Assign):
            old_names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            old_names.add(node.target.id)
    module = importlib.import_module("operator_agent.worker.service")
    missing = sorted(name for name in old_names if not hasattr(module, name))
    return [f"missing public name on worker.service: {name}" for name in missing]


def main() -> int:
    before = sys.argv[1] if len(sys.argv) > 1 else "cf71b22"
    original = _git_source(before, "src/operator_agent/worker/service.py")
    old_defs = _module_defs(original)
    old_defs.update(_class_methods(original))
    new_defs = _all_new_defs()

    # Also include the original exception classes' methods under qualified keys.
    old_exception_methods = {
        f"method:{cls}.{meth}": dump
        for key, dump in old_defs.items()
        if key.startswith("method:") and "." in key
        for cls, meth in [key[len("method:"):].split(".", 1)]
    }

    problems: list[str] = []
    missing: list[str] = []
    duplicates: list[str] = []
    changed: list[tuple[str, str]] = []
    identical = 0
    intentional: list[str] = []

    for key, old_dump in old_defs.items():
        matches = new_defs.get(key, [])
        if not matches:
            missing.append(key)
            continue
        if len(matches) != 1:
            duplicates.append(f"{key}: {[filename for filename, _ in matches]}")
            continue
        filename, new_dump = matches[0]
        if new_dump == old_dump:
            identical += 1
        else:
            changed.append((key, f"{filename}"))
            name = key.split(":", 1)[1]
            if name in INTENTIONAL_DIFFERENCES:
                intentional.append(f"{key} ({filename}): {INTENTIONAL_DIFFERENCES[name]}")
            else:
                problems.append(f"unexpected AST change: {key} in {filename}")

    missing.extend(_check_undefined_names())
    missing.extend(_check_public_names(before))

    print(f"before ref: {before}")
    print(f"module-level functions/constants/classes compared: {sum(1 for k in old_defs if not k.startswith('method:'))}")
    print(f"class methods compared: {sum(1 for k in old_defs if k.startswith('method:'))}")
    print(f"identical AST bodies: {identical}")
    print(f"intentional differences ({len(intentional)}):")
    for line in intentional:
        print(f"  - {line}")
    print(f"changed (all): {len(changed)}")
    print(f"missing: {len(missing)}")
    for item in missing:
        print(f"  - {item}")
    print(f"duplicates: {len(duplicates)}")
    for item in duplicates:
        print(f"  - {item}")
    print(f"unexpected problems: {len(problems)}")
    for item in problems:
        print(f"  - {item}")
    return 1 if (missing or duplicates or problems) else 0


if __name__ == "__main__":
    raise SystemExit(main())
