#!/usr/bin/env python3
"""sweep: deterministic hygiene signals over the changed set.

Deterministic-first, per the /orch-clean invariant: tooling runs on the changed
surface BEFORE any model reasoning, and the model only handles what tooling
cannot see. Everything here is a script — no tokens, reproducible, and it either
finds a thing or it does not.

Signals (all scoped to the changed set):
  unused_import     — Python: imported name never referenced (stdlib `ast`)
  commented_code    — commented-out code, verified by parsing the comment body
  duplicate_block   — repeated normalized line-windows (DRY)
  bloat_ratio       — net LOC added per file touched, from `git numstat`
  ruff / vulture    — if present on PATH
  knip:<kind>       — JS/TS unused files, exports, types and dependencies, read
                      from the real import graph (so framework entry points are
                      not flagged)

External tools are OPTIONAL. A missing tool degrades the sweep (recorded in
`degraded`), it never fails it — otherwise the gate would be lying about what it
actually checked.

stdlib only. Python 3.12. Windows-first.

Usage:
    python sweep.py --root . --paths a.py b.ts
    python sweep.py --root . --changed-json changed.json --json scorecard.json
"""
from __future__ import annotations

import argparse
import ast
import collections
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

PY_EXT = {".py"}
JS_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
CODE_EXT = PY_EXT | JS_EXT

# A commented line whose body still looks like code. Deliberately conservative:
# the Python path PARSES the body rather than pattern-matching it.
JS_CODE_COMMENT = re.compile(
    r"^\s*//\s*("
    r"(const|let|var|function|class|import|export|return|await|async)\s+\S"
    r"|if\s*\(|for\s*\(|while\s*\(|switch\s*\("
    r"|[\w.$\[\]'\"]+\s*[-+*/|&?]?=[^=]"
    r"|[\w.$]+\([^)]*\)\s*[;{]?\s*$"
    r"|[}\])]+[;,]?\s*$"
    r")"
)
PY_COMMENT = re.compile(r"^\s*#\s?(.*)$")

# Prose frequently parses as a valid Python EXPRESSION: "# ---- tests ----" is a
# unary-minus chain, "# lockfile / manifest / binary" is a division chain. So
# parsing is necessary but not sufficient — the body must also contain a
# statement that is structurally code, not a bare expression.
PY_CODE_STMT = (
    ast.Assign, ast.AugAssign, ast.AnnAssign, ast.FunctionDef, ast.AsyncFunctionDef,
    ast.ClassDef, ast.Return, ast.If, ast.For, ast.AsyncFor, ast.While, ast.With,
    ast.AsyncWith, ast.Try, ast.Import, ast.ImportFrom, ast.Raise, ast.Assert,
    ast.Delete, ast.Global, ast.Nonlocal, ast.Match,
)
NOQA = re.compile(r"#\s*(noqa|type:\s*ignore|pragma:\s*no\s*cover)")

DUP_WINDOW = 6  # normalized lines per clone window
DUP_MIN_CHARS = 60  # ignore windows that are trivially short
BLOAT_RATIO_WARN = 60  # net added LOC per file touched


CLEANIGNORE = ".cleanignore"


def load_excludes(root: str, extra: list[str] | None = None) -> list[str]:
    """Glob patterns excluded from the sweep, from .cleanignore plus overrides.

    Some duplication is intentional — bench oracles mirror their solutions,
    vendored trees are not ours to clean. Flagging those forever would train the
    reader to ignore the scorecard, which is how a gate dies.
    """
    patterns = list(extra or [])
    path = os.path.join(root, CLEANIGNORE)
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    patterns.append(line)
    return patterns


def is_excluded(rel: str, patterns: list[str]) -> bool:
    for pat in patterns:
        if fnmatch.fnmatch(rel, pat):
            return True
        # A bare directory pattern excludes everything beneath it.
        bare = pat.rstrip("/*")
        if bare and (rel == bare or rel.startswith(bare + "/")):
            return True
    return False


def _rel(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def _read(root: str, rel: str) -> str | None:
    try:
        with open(os.path.join(root, rel.replace("/", os.sep)), "r",
                  encoding="utf-8", errors="replace", newline="") as fh:
            return fh.read()
    except OSError:
        return None


def finding(signal, path, line, detail, severity="warn"):
    return {"signal": signal, "path": path, "line": line, "detail": detail,
            "severity": severity}


# --- signal: unused imports (Python, stdlib ast) -------------------------

class _UsageCollector(ast.NodeVisitor):
    """Every bare name and attribute root referenced anywhere in the module."""

    def __init__(self):
        self.used: set[str] = set()

    def visit_Name(self, node):
        self.used.add(node.id)

    def visit_Attribute(self, node):
        n = node
        while isinstance(n, ast.Attribute):
            n = n.value
        if isinstance(n, ast.Name):
            self.used.add(n.id)
        self.generic_visit(node)


def unused_imports(rel: str, source: str) -> list[dict]:
    """Imports never referenced in the module. Skips re-export surfaces."""
    if os.path.basename(rel) == "__init__.py":
        return []  # a package init legitimately imports for re-export
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    if any(isinstance(n, ast.Name) and n.id == "__all__"
           for n in ast.walk(tree)):
        return []  # explicit export surface; names may be referenced only there

    imported: dict[str, tuple[int, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                imported[bound] = (node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                continue
            for alias in node.names:
                if alias.name == "*":
                    return []  # star import defeats static reference analysis
                imported[alias.asname or alias.name] = (node.lineno, alias.name)

    collector = _UsageCollector()
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            collector.visit(node)

    out = []
    lines = source.split("\n")
    # Names can also appear inside string annotations, __all__, or doctests, so
    # a name occurring more than once in the raw text is treated as referenced.
    text_count = collections.Counter(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", source))
    for bound, (lineno, origin) in sorted(imported.items(), key=lambda kv: kv[1][0]):
        if bound in collector.used:
            continue
        raw = lines[lineno - 1] if lineno - 1 < len(lines) else ""
        if NOQA.search(raw):
            continue
        # A name occurring exactly once in the whole file text = only the import line.
        if text_count[bound] > 1:
            continue
        out.append(finding("unused_import", rel, lineno,
                           f"'{bound}' imported from '{origin}' but never used"))
    return out


# --- signal: commented-out code -----------------------------------------

def _is_code_stmt(node: ast.AST) -> bool:
    """True for statements prose cannot plausibly be. A bare expression is not
    enough — only a CALL expression counts, since prose rarely has call syntax."""
    if isinstance(node, PY_CODE_STMT):
        return True
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)


def commented_code(rel: str, source: str) -> list[dict]:
    ext = os.path.splitext(rel)[1].lower()
    lines = source.replace("\r\n", "\n").split("\n")
    out = []

    if ext in PY_EXT:
        run: list[int] = []
        bodies: list[str] = []

        def flush():
            if not run:
                return
            body = "\n".join(bodies)
            if not body.strip() or NOQA.search(body):
                run.clear(); bodies.clear(); return
            # The strongest possible test: does the comment body parse as code?
            try:
                parsed = ast.parse(body)
            except (SyntaxError, ValueError):
                run.clear(); bodies.clear(); return
            if any(_is_code_stmt(n) for n in parsed.body):
                f = finding("commented_code", rel, run[0],
                            f"{len(run)} line(s) of commented-out code")
                f["span"] = len(run)
                out.append(f)
            run.clear(); bodies.clear()

        for i, line in enumerate(lines, 1):
            m = PY_COMMENT.match(line)
            if m and line.strip().startswith("#"):
                run.append(i)
                bodies.append(m.group(1))
            else:
                flush()
        flush()
        return out

    if ext in JS_EXT:
        run_start, count = None, 0
        for i, line in enumerate(lines, 1):
            if JS_CODE_COMMENT.match(line):
                if run_start is None:
                    run_start, count = i, 0
                count += 1
            else:
                if run_start is not None:
                    out.append(_js_comment_finding(rel, run_start, count))
                run_start, count = None, 0
        if run_start is not None:
            out.append(_js_comment_finding(rel, run_start, count))
    return out


def _js_comment_finding(rel: str, line: int, count: int) -> dict:
    f = finding("commented_code", rel, line, f"{count} line(s) of commented-out code")
    f["span"] = count
    return f


# --- signal: duplicate blocks (DRY) -------------------------------------

def _normalize_lines(source: str, ext: str) -> list[tuple[int, str]]:
    out = []
    for i, raw in enumerate(source.replace("\r\n", "\n").split("\n"), 1):
        s = raw.strip()
        if not s:
            continue
        if ext in PY_EXT and s.startswith("#"):
            continue
        if ext in JS_EXT and (s.startswith("//") or s.startswith("*") or s.startswith("/*")):
            continue
        out.append((i, re.sub(r"\s+", " ", s)))
    return out


BOILERPLATE_LINE = re.compile(
    r"^\s*(import\s|from\s+\S+\s+import\s|export\s+\{|const\s+\w+\s*=\s*require\()"
)


def _is_boilerplate(chunk: list[tuple[int, str]]) -> bool:
    """Sibling scripts legitimately share an import header. That is convention,
    not a DRY violation, and reporting it teaches the reader to skim past."""
    hits = sum(1 for _, text in chunk if BOILERPLATE_LINE.match(text))
    return hits >= len(chunk) * 0.75


def duplicate_blocks(files: dict[str, str], window: int = DUP_WINDOW) -> list[dict]:
    """Repeated normalized line-windows within the changed set."""
    # site = (path, normalized index, raw line number)
    seen: dict[str, list[tuple[str, int, int]]] = collections.defaultdict(list)
    for rel, source in files.items():
        ext = os.path.splitext(rel)[1].lower()
        norm = _normalize_lines(source, ext)
        for i in range(len(norm) - window + 1):
            chunk = norm[i:i + window]
            body = "\n".join(c[1] for c in chunk)
            if len(body) < DUP_MIN_CHARS or _is_boilerplate(chunk):
                continue
            key = hashlib.sha1(body.encode("utf-8")).hexdigest()
            seen[key].append((rel, i, chunk[0][0]))

    # Sliding windows overlap: an N-line clone produces N-window+1 hits. Anchor
    # each clone group at its first site, then merge anchors whose normalized
    # indices are consecutive, so one clone reports exactly once.
    anchors: dict[str, dict[int, tuple[int, list[tuple[str, int]]]]] = collections.defaultdict(dict)
    for sites in seen.values():
        if len(sites) < 2:
            continue
        anchor = min(sites)
        partners = [(p, ln) for p, _, ln in sorted(sites) if (p, ln) != (anchor[0], anchor[2])]
        anchors[anchor[0]][anchor[1]] = (anchor[2], partners)

    out: list[dict] = []
    for rel in sorted(anchors):
        by_idx = anchors[rel]
        run_start: int | None = None
        prev: int | None = None
        for idx in sorted(by_idx):
            if prev is not None and idx == prev + 1:
                prev = idx
                continue
            if run_start is not None:
                out.append(_dup_finding(rel, by_idx, run_start, prev, window))
            run_start, prev = idx, idx
        if run_start is not None:
            out.append(_dup_finding(rel, by_idx, run_start, prev, window))
    return out


def _dup_finding(rel, by_idx, run_start, run_end, window) -> dict:
    line, partners = by_idx[run_start]
    span = (run_end - run_start) + window
    copies = len(partners) + 1
    others = ", ".join(f"{p}:{ln}" for p, ln in partners[:3])
    return finding("duplicate_block", rel, line,
                   f"{span}-line block repeated {copies}x (also at {others})")


# --- signal: bloat ratio -------------------------------------------------

def bloat_ratio(root: str, paths: list[str], since: str | None) -> dict:
    """Net LOC delta per file touched. Uncommitted work counts too."""
    args = ["diff", "--numstat"]
    if since:
        args.append(f"{since}..HEAD")
    proc = subprocess.run(["git", "-C", root, *args, "--", *paths] if paths
                          else ["git", "-C", root, *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    added = removed = 0
    for line in proc.stdout.split("\n"):
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            removed += int(parts[1])
    files = max(len(paths), 1)
    net = added - removed
    return {"added": added, "removed": removed, "net": net,
            "files": len(paths), "net_per_file": round(net / files, 1)}


# --- optional external tools --------------------------------------------

EXTERNAL = {
    "ruff": (["ruff", "check", "--select", "F401,F841,ERA001", "--output-format", "json"], PY_EXT),
    "vulture": (["vulture"], PY_EXT),
}

KNIP_KINDS = {"files": "file", "exports": "export", "types": "exported type",
              "dependencies": "dependency", "devDependencies": "devDependency"}


def run_external(root: str, paths: list[str], enabled: bool) -> tuple[list[dict], list[str]]:
    findings: list[dict] = []
    degraded: list[str] = []
    for name, (cmd, exts) in EXTERNAL.items():
        targets = [p for p in paths if os.path.splitext(p)[1].lower() in exts]
        if not targets:
            continue
        if not shutil.which(cmd[0]):
            degraded.append(f"{name} (not on PATH)")
            continue
        if not enabled:
            degraded.append(f"{name} (disabled)")
            continue
        try:
            proc = subprocess.run([*cmd, *targets], cwd=root, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            degraded.append(f"{name} ({exc.__class__.__name__})")
            continue
        if name == "ruff" and proc.stdout.strip():
            try:
                for item in json.loads(proc.stdout):
                    findings.append(finding(
                        f"ruff:{item.get('code')}",
                        _rel(root, item.get("filename", "")),
                        (item.get("location") or {}).get("row", 0),
                        item.get("message", "")))
            except json.JSONDecodeError:
                degraded.append("ruff (unparseable output)")
        elif name == "vulture":
            for line in proc.stdout.split("\n"):
                m = re.match(r"^(.*?):(\d+): (.*)$", line.strip())
                if m:
                    findings.append(finding("vulture", m.group(1).replace(os.sep, "/"),
                                            int(m.group(2)), m.group(3)))
    return findings, degraded


def _package_dir(root: str, rel: str) -> str | None:
    """Nearest ancestor of `rel`, inside the repo, that holds a package.json."""
    d = os.path.dirname(rel)
    while True:
        if os.path.isfile(os.path.join(root, d, "package.json")):
            return d
        if not d:
            return None
        d = os.path.dirname(d)


def run_knip(root: str, paths: list[str]) -> tuple[list[dict], list[str], list[str]]:
    """knip over each package that owns a path in `paths`.

    Returns (findings, degraded, the package dirs it analysed).

    Findings cover the WHOLE package, not just `paths`: an export this change
    left unused sits in a file the change never touched. Callers scope them.
    """
    pkgs = {_package_dir(root, p) for p in paths
            if os.path.splitext(p)[1].lower() in JS_EXT}
    pkgs.discard(None)
    findings: list[dict] = []
    degraded: list[str] = []
    ran: list[str] = []
    for pkg in sorted(pkgs):
        cwd = os.path.join(root, pkg)
        # The resolved path, not the bare name: on Windows knip is a .cmd shim.
        exe = (shutil.which("knip", path=os.path.join(cwd, "node_modules", ".bin"))
               or shutil.which("knip"))
        if not exe:
            degraded.append("knip (not installed: npm i -g knip)")
            continue
        try:
            proc = subprocess.run([exe, "--no-progress", "--reporter", "json"], cwd=cwd,
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=120)
            issues = json.loads(proc.stdout)["issues"]
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
            degraded.append(f"knip ({exc.__class__.__name__} in {pkg or '.'})")
            continue
        ran.append(pkg)
        for issue in issues:
            rel = "/".join(x for x in (pkg.replace(os.sep, "/"), issue.get("file", "")) if x)
            for kind, label in KNIP_KINDS.items():
                for item in issue.get(kind) or []:
                    detail = "unused file" if kind == "files" \
                        else f"unused {label} '{item.get('name', '')}'"
                    findings.append(finding(f"knip:{kind}", rel, item.get("line", 0), detail))
    return findings, degraded, ran


# --- scorecard -----------------------------------------------------------

def scorecard(root: str, paths: list[str], since: str | None = None,
              use_external: bool = True, exclude: list[str] | None = None) -> dict:
    patterns = load_excludes(root, exclude)
    excluded = [p for p in paths if is_excluded(p, patterns)]
    code_paths = [p for p in paths
                  if p not in set(excluded)
                  and os.path.splitext(p)[1].lower() in CODE_EXT
                  and os.path.isfile(os.path.join(root, p.replace("/", os.sep)))]

    sources: dict[str, str] = {}
    for rel in code_paths:
        src = _read(root, rel)
        if src is not None:
            sources[rel] = src

    findings: list[dict] = []
    for rel, src in sources.items():
        if os.path.splitext(rel)[1].lower() in PY_EXT:
            findings.extend(unused_imports(rel, src))
        findings.extend(commented_code(rel, src))
    findings.extend(duplicate_blocks(sources))

    ext_findings, degraded = run_external(root, code_paths, use_external)
    findings.extend(ext_findings)
    knip_ran = False
    if use_external:
        knip, knip_degraded, ran = run_knip(root, code_paths)
        findings.extend(f for f in knip if f["path"] in sources)
        degraded.extend(knip_degraded)
        knip_ran = bool(ran) and not knip_degraded

    ratio = bloat_ratio(root, code_paths, since)
    if ratio["net_per_file"] > BLOAT_RATIO_WARN:
        findings.append(finding("bloat_ratio", "-", 0,
                                f"net +{ratio['net']} LOC across {ratio['files']} file(s) "
                                f"({ratio['net_per_file']}/file)"))

    by_signal = collections.Counter(f["signal"] for f in findings)
    return {
        "root": root,
        "scanned": len(sources),
        "paths": code_paths,
        "findings": sorted(findings, key=lambda f: (f["path"], f["line"])),
        "by_signal": dict(by_signal),
        "total": len(findings),
        "loc": ratio,
        "degraded": degraded,
        "knip_ran": knip_ran,
        "excluded": sorted(excluded),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic hygiene sweep over the changed set.")
    ap.add_argument("--root", default=".")
    ap.add_argument("--paths", nargs="*", default=[])
    ap.add_argument("--changed-json", default=None,
                    help="a changed_set.py report to take paths from")
    ap.add_argument("--since", default=None)
    ap.add_argument("--no-external", action="store_true")
    ap.add_argument("--exclude", nargs="*", default=[],
                    help="glob patterns to skip, on top of .cleanignore")
    ap.add_argument("--json", dest="json_out", default=None)
    args = ap.parse_args(argv)

    paths = list(args.paths)
    if args.changed_json:
        with open(args.changed_json, encoding="utf-8") as fh:
            data = json.load(fh)
        paths.extend(p for p, v in data.get("changed", {}).items() if v.get("sha"))

    root = os.path.abspath(args.root)
    card = scorecard(root, sorted(set(paths)), since=args.since,
                     use_external=not args.no_external, exclude=args.exclude)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(card, fh, indent=2)
    else:
        print(json.dumps(card, indent=2))

    for note in card["degraded"]:
        print(f"sweep: DEGRADED - {note}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
