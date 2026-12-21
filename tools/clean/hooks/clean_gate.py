#!/usr/bin/env python3
"""Stop hook: when a turn changed code, hand Claude what the change left behind.

Claude Code runs this each time Claude finishes a turn. It stays quiet unless
code files changed since its last run. Then it checks the change and, if it
finds anything, blocks the stop ONCE with the list, so Claude fixes it before
the turn ends:

  unused imports, commented-out code      the changed files
  comment lines the change added          the changed files
  unused files / exports / dependencies   the whole package (knip), so an export
                                          orphaned in a file the change never
                                          touched is caught: the blast radius

Every item is raised once. It is recorded as known whether or not Claude fixes
it, so a false positive or a deliberate keep never nags twice. The backlog a
repo already carries never blocks: the first knip run over a package only
records it.

It never reports clean when it could not check: a crash exits non-zero and a
missing tool is named on stderr. CLEAN_GATE=off disables the hook (benchmarks,
or a tree several agents share, where a turn's changes belong to no one).

For such a tree, `--files` runs the same checks over a named set of files, one
agent's own commits, and prints JSON. Another hook calls it; it sets no marker.

Registered by install.py with absolute interpreter + script paths.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import changed_set  # noqa: E402
import sweep  # noqa: E402

KIND = "-gate"
CLOSE = "-close"
MAX_FILES = 100  # more than this is a pull, merge or branch switch, not a turn
SHOWN = 25

PY_COMMENT = re.compile(r"^\s*#(.*)")
JS_COMMENT = re.compile(r"^\s*(?://|/\*|\*(?!/))(.*)")
DIRECTIVE = re.compile(
    r"^(!|/ <|@|-\*-|noqa|type:|pragma|pylint|fmt:|ruff:|mypy:|eslint|prettier|biome|"
    r"istanbul|v8 ignore|c8 ignore|shortcut:)", re.I)


def comment_body(rel: str, text: str) -> str | None:
    """The prose of a comment line, or None for code, directives and bare markers."""
    m = (PY_COMMENT if rel.endswith(".py") else JS_COMMENT).match(text)
    if not m:
        return None
    body = m.group(1).lstrip("*").strip().removesuffix("*/").strip()
    return None if not body or DIRECTIVE.match(body) else body


def added_lines(root: str, base: str | None, changed: dict,
                paths: list[str]) -> dict[str, list[tuple[int, str]]]:
    """(line number, text) of every line the change added, per path."""
    out: dict[str, list[tuple[int, str]]] = {}
    if base and paths:
        diff = changed_set.git(root, "-c", "core.quotepath=off", "diff", "-U0", "--no-color",
                               "--no-ext-diff", base, "--", *paths, check=False)
        cur, n, header = None, 0, False
        for line in diff.split("\n"):
            line = line.rstrip("\r")
            if line.startswith("diff --git "):
                cur, header = None, True
            elif header and line.startswith("+++ b/"):
                cur = line[6:].rstrip("\t")
            elif line.startswith("@@"):
                header = False
                n = int(re.match(r"@@ -\S+ \+(\d+)", line).group(1))
            elif not header and cur and line.startswith("+"):
                out.setdefault(cur, []).append((n, line[1:]))
                n += 1
    for rel in paths:
        # An untracked file is in no diff: every line of it is new.
        if rel not in out and (not base or changed[rel]["status"] == "A"):
            out[rel] = list(enumerate((sweep._read(root, rel) or "").splitlines(), 1))
    return out


def key(f: dict) -> str:
    return f"{f['signal']}|{f['path']}|{f['detail']}"


def code_files(root: str, paths) -> list[str]:
    patterns = sweep.load_excludes(root)
    return [p for p in paths if os.path.splitext(p)[1].lower() in sweep.CODE_EXT
            and not sweep.is_excluded(p, patterns)]


def scan(root: str, code: list[str], changed: dict,
         base: str | None) -> tuple[list[dict], list[str], list[str]]:
    """Every finding for the code files `code`, with added lines read against `base`."""
    present = [p for p in code if changed[p]["sha"]]
    findings: list[dict] = []
    added = added_lines(root, base, changed, present)
    for rel in present:
        src = sweep._read(root, rel)
        if src is None:
            continue
        if rel.endswith(".py"):
            findings += sweep.unused_imports(rel, src)
        findings += sweep.commented_code(rel, src)
        for n, text in added.get(rel, []):
            body = comment_body(rel, text)
            if body:
                findings.append(sweep.finding("new_comment", rel, n, body[:120]))
    # `code`, not `present`: deleting a file is what orphans its dependencies.
    knip, degraded, ran = sweep.run_knip(root, code)
    patterns = sweep.load_excludes(root)
    findings += [f for f in knip if not sweep.is_excluded(f["path"], patterns)]
    return findings, degraded, ran


def check(root: str) -> dict:
    res = changed_set.resolve(root, kind=KIND)
    code = code_files(root, res["changed"])
    findings, degraded, ran = scan(root, code, res["changed"], res["marker"] or res["head"])

    state = changed_set.load_state(root, KIND) or {}
    known = set(state.get("known", []))
    baselined = set(state.get("knip_packages", []))

    def is_new(f: dict) -> bool:
        if key(f) in known:
            return False
        return (not f["signal"].startswith("knip:") or f["path"] in code
                or sweep._package_dir(root, f["path"]) in baselined)

    new = [] if len(code) > MAX_FILES else [f for f in findings if is_new(f)]

    # Seeded on every run, even an empty one: without a marker, work that was
    # committed before the turn ended would never be seen.
    # shortcut: `known` only grows, so a finding fixed and later reintroduced
    # under the same name is not raised again; prune per rescanned file if that bites.
    state = changed_set.seed(root, res, KIND)
    state["known"] = sorted(known | {key(f) for f in findings})
    state["knip_packages"] = sorted(baselined | set(ran))
    changed_set.save_state(root, state, KIND)
    return {"new": new, "degraded": degraded}


def check_files(root: str, files: list[str], base: str | None) -> dict:
    """The same checks over a named set of files. Findings outside them are not
    this caller's to fix, so they are dropped; each one kept is raised once."""
    code = code_files(root, files)
    changed = {p: {"status": "M", "sha": "x" if os.path.isfile(os.path.join(root, p)) else None}
               for p in code}
    findings, degraded, _ = scan(root, code, changed, base)
    known = set((changed_set.load_state(root, CLOSE) or {}).get("known", []))
    new = [f for f in findings if f["path"] in code and key(f) not in known]
    changed_set.save_state(root, {"known": sorted(known | {key(f) for f in new})}, CLOSE)
    return {"new": new, "degraded": degraded}


def render(new: list[dict]) -> str:
    out = [f"[clean-gate] This change left {len(new)} item(s) behind. Fix them, then finish."]
    for title, items in (
        ("Unused or dead code. Delete it, or wire it up if it was meant to be used:",
         [f for f in new if f["signal"] != "new_comment"]),
        ("New comments. Delete each one unless it states a WHY the code cannot show:",
         [f for f in new if f["signal"] == "new_comment"]),
    ):
        if items:
            out.append(title)
            out += [f"  {f['path']}{':%d' % f['line'] if f['line'] else ''} {f['detail']}"
                    for f in items[:SHOWN]]
            if len(items) > SHOWN:
                out.append(f"  (+{len(items) - SHOWN} more)")
    out.append("If an item is wrong or deliberate, say so in one line and leave it. "
               "Nothing here is raised twice.")
    return "\n".join(out)


def main() -> None:
    if len(sys.argv) > 1:
        ap = argparse.ArgumentParser(description="Clean gate. No arguments: run as a Stop hook.")
        ap.add_argument("--root", default=".")
        ap.add_argument("--base", help="commit the files' added lines are read against")
        ap.add_argument("--files", nargs="+", required=True)
        args = ap.parse_args()
        result = check_files(changed_set.repo_root(args.root), args.files, args.base)
        print(json.dumps({**result, "text": render(result["new"]) if result["new"] else ""}))
        return
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    # stop_hook_active: the turn is only still running because we blocked it.
    # Speaking again is how a gate becomes a hang.
    if os.environ.get("CLEAN_GATE") == "off" or payload.get("stop_hook_active"):
        print("{}")
        return
    try:
        root = changed_set.repo_root(payload.get("cwd") or os.getcwd())
    except changed_set.GitError:
        print("{}")  # not a repo: nothing to check, and that is not a fault
        return

    result = check(root)
    for note in result["degraded"]:
        print(f"[clean-gate] could not check: {note}", file=sys.stderr)
    print(json.dumps({"decision": "block", "reason": render(result["new"])}
                     if result["new"] else {}))


if __name__ == "__main__":
    main()
