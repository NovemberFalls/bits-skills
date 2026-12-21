#!/usr/bin/env python3
"""trace: blast-radius tracing for the changed set.

The CDG in /orch-code-anth records what the orchestrator INTENDED to touch. This
records what actually moved, and asks the question the coder routinely skips:
**a definition disappeared — who still references it?**

For each changed file it diffs the symbol table (old revision vs working tree)
and, for every symbol that vanished, searches the repo for surviving references.
A survivor is either a genuine break (a rename that updated the definition but
not the callers) or an orphan (a deleted function still imported).

Symbol extraction is deterministic: `ast` for Python, anchored patterns for
JS/TS. Reference search is `git grep -w`, which also catches the references
static analysis misses — docs, configs, string-dispatch, templates.

stdlib only. Python 3.12. Windows-first.

Usage:
    python trace.py --root . --changed-json changed.json --json trace.json
    python trace.py --root . --paths src/api.py
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sweep import (  # noqa: E402
    CODE_EXT, JS_EXT, PY_EXT, finding, is_excluded, load_excludes,
)

# Anchored JS/TS definition patterns. Anchoring to line start avoids matching
# the same name inside a call expression.
JS_DEFS = [
    (re.compile(r"^\s*export\s+(?:default\s+)?(?:async\s+)?function\s+(\w+)"), "function"),
    (re.compile(r"^\s*(?:async\s+)?function\s+(\w+)"), "function"),
    (re.compile(r"^\s*export\s+class\s+(\w+)"), "class"),
    (re.compile(r"^\s*class\s+(\w+)"), "class"),
    (re.compile(r"^\s*export\s+(?:const|let|var)\s+(\w+)"), "const"),
    (re.compile(r"^\s*(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:\(|function|\w+\s*=>)"),
     "const"),
    (re.compile(r"^\s*export\s+(?:interface|type|enum)\s+(\w+)"), "type"),
]

# Names too generic for a reference search to mean anything.
GENERIC = {
    "main", "run", "get", "set", "list", "data", "value", "name", "test", "setup",
    "init", "config", "handler", "index", "type", "id", "key", "item", "result",
}
MIN_SYMBOL_LEN = 3

# Symbols invoked BY CONVENTION rather than by reference. A reference search
# will never find their caller, so "referenced nowhere" says nothing about
# whether they are live. Found by dogfooding: every test function in the suite
# and every ast.NodeVisitor `visit_*` method reported as dead.
TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__)(/|$)|(^|/)conftest\.py$|(^|/)test_[^/]*$|_test\.[jt]?s?x?$|"
    r"\.(test|spec)\.[jt]sx?$")
DISPATCH_PREFIX = ("test_", "visit_", "on_", "handle_", "do_", "setUp", "tearDown")


def dispatched_by_convention(rel: str, name: str) -> bool:
    bare = name.split(".")[-1]
    return bool(TEST_PATH.search(rel)) or bare.startswith(DISPATCH_PREFIX)


def decorated_names(source: str) -> set[str]:
    """Decorated definitions are wired up by a framework, not by a call site."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                and node.decorator_list:
            out.add(node.name)
    return out


def git(root: str, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", root, *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    return proc.returncode, proc.stdout


def old_source(root: str, rel: str, rev: str) -> str:
    code, out = git(root, "show", f"{rev}:{rel}")
    return out if code == 0 else ""


def py_symbols(source: str) -> dict[str, tuple[str, int]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    out: dict[str, tuple[str, int]] = {}
    for node in tree.body:  # module level only — nested defs are private detail
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = ("function", node.lineno)
        elif isinstance(node, ast.ClassDef):
            out[node.name] = ("class", node.lineno)
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not sub.name.startswith("_"):
                        out[f"{node.name}.{sub.name}"] = ("method", sub.lineno)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    out[target.id] = ("constant", node.lineno)
    return out


def js_symbols(source: str) -> dict[str, tuple[str, int]]:
    out: dict[str, tuple[str, int]] = {}
    for i, line in enumerate(source.replace("\r\n", "\n").split("\n"), 1):
        for pattern, kind in JS_DEFS:
            m = pattern.match(line)
            if m and m.group(1) not in out:
                out[m.group(1)] = (kind, i)
                break
    return out


def symbols(rel: str, source: str) -> dict[str, tuple[str, int]]:
    ext = os.path.splitext(rel)[1].lower()
    if ext in PY_EXT:
        return py_symbols(source)
    if ext in JS_EXT:
        return js_symbols(source)
    return {}


def py_imports(source: str) -> set[str]:
    """Modules imported by a Python source file, as dotted names."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            out.add(node.module)
    return out


def module_to_path(root: str, module: str) -> str | None:
    """Resolve a dotted module to a repo file, or None if it is not ours."""
    base = module.replace(".", "/")
    for candidate in (f"{base}.py", f"{base}/__init__.py"):
        if os.path.isfile(os.path.join(root, candidate.replace("/", os.sep))):
            return candidate
    return None


def remaining_importers(root: str, module: str, patterns: list[str],
                        ignore: set[str]) -> list[str]:
    """Files that still import `module`, excluding the ones we know changed."""
    leaf = module.rsplit(".", 1)[-1]
    code, out = git(root, "grep", "-l", "-w", "-I", "--untracked", "--", leaf)
    if code not in (0, 1):
        return []
    keep = []
    for path in out.split("\n"):
        path = path.strip().replace(os.sep, "/")
        if not path or path in ignore or is_excluded(path, patterns):
            continue
        if module_to_path(root, module) == path:
            continue  # the module itself
        try:
            with open(os.path.join(root, path.replace("/", os.sep)), "r",
                      encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        if re.search(rf"^\s*(?:from|import)\s+\S*\b{re.escape(leaf)}\b", text, re.M):
            keep.append(path)
    return keep


def is_traceable(name: str) -> bool:
    """Skip names whose reference search would be pure noise."""
    bare = name.split(".")[-1]
    if len(bare) < MIN_SYMBOL_LEN or bare.lower() in GENERIC:
        return False
    return not bare.startswith("_")  # leading underscore = module-private


def find_references(root: str, name: str, exclude_self: str,
                    patterns: list[str]) -> list[dict]:
    """Surviving references to `name`, anywhere in the repo."""
    bare = name.split(".")[-1]
    code, out = git(root, "grep", "-n", "-w", "-I", "--untracked", "--", bare)
    if code not in (0, 1):
        return []
    refs = []
    for line in out.split("\n"):
        parts = line.split(":", 2)
        if len(parts) < 3:
            continue
        path, lineno, text = parts[0].replace(os.sep, "/"), parts[1], parts[2]
        if path == exclude_self or is_excluded(path, patterns):
            continue
        if not lineno.isdigit():
            continue
        refs.append({"path": path, "line": int(lineno), "text": text.strip()[:120]})
    return refs


def trace(root: str, changed: dict[str, dict], marker: str | None = None,
          exclude: list[str] | None = None) -> dict:
    """Diff the symbol table per changed file and hunt surviving references."""
    patterns = load_excludes(root, exclude)
    rev = marker or "HEAD"
    findings: list[dict] = []
    removed_clean: list[dict] = []
    dead: list[dict] = []
    scanned = 0

    for rel, info in sorted(changed.items()):
        if os.path.splitext(rel)[1].lower() not in CODE_EXT:
            continue
        if is_excluded(rel, patterns):
            continue

        old = old_source(root, rel, rev)
        if info.get("sha") is None:
            new = ""  # file deleted outright
        else:
            abspath = os.path.join(root, rel.replace("/", os.sep))
            try:
                with open(abspath, "r", encoding="utf-8", errors="replace") as fh:
                    new = fh.read()
            except OSError:
                continue
        if not old and not new:
            continue
        scanned += 1

        before, after = symbols(rel, old), symbols(rel, new)
        gone = [n for n in before if n not in after]

        for name in sorted(gone):
            if not is_traceable(name):
                continue
            kind, lineno = before[name]
            refs = find_references(root, name, rel, patterns)
            record = {"symbol": name, "kind": kind, "defined_in": rel,
                      "was_line": lineno, "refs": refs}
            if refs:
                sites = ", ".join(f"{r['path']}:{r['line']}" for r in refs[:4])
                findings.append(finding(
                    "unresolved_ref", rel, lineno,
                    f"{kind} '{name}' removed but still referenced at {sites}"
                    + (f" (+{len(refs) - 4} more)" if len(refs) > 4 else ""),
                    severity="fail"))
                findings[-1]["symbol"] = name
                findings[-1]["refs"] = refs
            else:
                removed_clean.append(record)

        # Symbols that SURVIVED the change but are referenced nowhere else. The
        # change did not remove them; it removed their last caller.
        # Scope stays file-level: this file changed, so its whole symbol table is
        # in scope, whether or not a given symbol is new.
        decorated = decorated_names(new) if os.path.splitext(rel)[1].lower() in PY_EXT \
            else set()
        for name, (kind, lineno) in sorted(after.items()):
            if not is_traceable(name) or os.path.basename(rel) == "__init__.py":
                continue
            if dispatched_by_convention(rel, name) or name.split(".")[-1] in decorated:
                continue
            # Unlike a REMOVED symbol -- where self-references are not external
            # breakage -- a symbol used inside its own module is simply live.
            # So search the defining file too, minus the definition line itself.
            refs = [r for r in find_references(root, name, "", patterns)
                    if not (r["path"] == rel and r["line"] == lineno)]
            if refs:
                continue
            dead.append({"symbol": name, "kind": kind, "defined_in": rel, "line": lineno})
            findings.append(finding(
                "dead_symbol", rel, lineno,
                f"{kind} '{name}' is defined but referenced nowhere in the repo"))
            findings[-1]["symbol"] = name

        # A module whose last importer just stopped importing it is orphaned by
        # this change -- the dependency-tree half of blast radius.
        if os.path.splitext(rel)[1].lower() in PY_EXT:
            for module in sorted(py_imports(old) - py_imports(new)):
                target = module_to_path(root, module)
                if not target or is_excluded(target, patterns):
                    continue
                importers = remaining_importers(root, module, patterns, {rel})
                if not importers:
                    findings.append(finding(
                        "orphan_module", target, 0,
                        f"'{module}' lost its last importer ({rel}) and is now unreachable",
                        severity="fail"))
                    findings[-1]["module"] = module

    return {
        "root": root,
        "rev": rev,
        "scanned": scanned,
        "findings": findings,
        "unresolved": sum(1 for f in findings if f["signal"] == "unresolved_ref"),
        "removed_clean": removed_clean,
        "dead": dead,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Trace blast radius of the changed set.")
    ap.add_argument("--root", default=".")
    ap.add_argument("--paths", nargs="*", default=[])
    ap.add_argument("--changed-json", default=None)
    ap.add_argument("--rev", default=None, help="revision to diff symbols against")
    ap.add_argument("--exclude", nargs="*", default=[])
    ap.add_argument("--json", dest="json_out", default=None)
    args = ap.parse_args(argv)

    changed: dict[str, dict] = {p: {"sha": "?"} for p in args.paths}
    marker = args.rev
    if args.changed_json:
        with open(args.changed_json, encoding="utf-8") as fh:
            data = json.load(fh)
        changed.update(data.get("changed", {}))
        marker = marker or data.get("marker")

    root = os.path.abspath(args.root)
    result = trace(root, changed, marker=marker, exclude=args.exclude)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2)
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
