#!/usr/bin/env python3
"""clean: the /orch-clean loop — changed set -> sweep -> trace -> realign -> gate.

Ties the pieces together and enforces the ordering that makes cleanup safe:

    smoke (pre) -> sweep + trace -> realign -> smoke (post)

The post-smoke is the point. Cleanup DELETES code, so a smoke test that ran
before the deletion has verified nothing. Re-running it is a script invocation,
which is approximately free, and it is the only thing standing between "removed
dead code" and "removed load-bearing code".

Two realignment tiers, because an interlock that fires on every run trains you
to rubber-stamp it:

    AUTO       unused imports, commented-out code — mechanical, reversible,
               landed via the deterministic applier.
    PLAN-ONLY  removed symbols with surviving references, orphaned files —
               presented with rollback, never auto-applied.

stdlib only. Python 3.12. Windows-first.

Usage:
    python clean.py --root .                    # report only (the default)
    python clean.py --root . --apply            # land the AUTO tier
    python clean.py --root . --apply --smoke "python -m pytest -q"
    python clean.py --root . --seed             # baseline this repo
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import apply_blocks  # noqa: E402
import changed_set  # noqa: E402
import sweep  # noqa: E402
import trace as trace_mod  # noqa: E402

AUTO_SIGNALS = {"unused_import", "commented_code"}
PLAN_SIGNALS = {"unresolved_ref", "dead_symbol", "orphan_module"}

EXIT_CLEAN = 0
EXIT_DEBT = 1
EXIT_ERROR = 2


def _read_lines(root: str, rel: str) -> list[str] | None:
    try:
        with open(os.path.join(root, rel.replace("/", os.sep)), "r",
                  encoding="utf-8", newline="") as fh:
            return fh.readlines()
    except OSError:
        return None


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping/adjacent 1-indexed inclusive line ranges."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _strip_one_eol(text: str) -> str:
    """Drop exactly ONE trailing line terminator, never a run of them.

    The block format is line-based, so the last line's terminator is implied by
    the closing marker. Stripping the whole run instead silently drops trailing
    BLANK lines from the SEARCH text -- which is how a deletion leaves the gap
    it was supposed to close.
    """
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


def _absorb_trailing_blanks(lines: list[str], start: int, end: int) -> int:
    """Extend a removal over trailing blank lines so deletion leaves no gap.

    Removing a block from between two blank runs otherwise leaves a widening
    hole. A tool that fights bloat should not leave litter behind.
    """
    blanks_before = 0
    i = start - 1
    while i >= 1 and not lines[i - 1].strip():
        blanks_before += 1
        i -= 1

    trailing = 0
    j = end
    while j < len(lines) and not lines[j].strip():
        trailing += 1
        j += 1

    keep = max(0, 2 - blanks_before)
    return end + max(0, trailing - keep)


def plan_realignment(root: str, findings: list[dict]) -> tuple[str, list[dict]]:
    """Emit SEARCH/REPLACE blocks for the AUTO tier only.

    One leading line of context is included so the SEARCH is unique. If it still
    is not unique the applier reports residue rather than guessing — which is
    exactly the behaviour we want from a tool that deletes things.
    """
    by_file: dict[str, list[tuple[int, int]]] = {}
    planned: list[dict] = []
    for f in findings:
        if f["signal"] not in AUTO_SIGNALS or f["line"] < 1:
            continue
        span = f.get("span", 1)
        by_file.setdefault(f["path"], []).append((f["line"], f["line"] + span - 1))
        planned.append(f)

    chunks: list[str] = []
    for rel, ranges in sorted(by_file.items()):
        lines = _read_lines(root, rel)
        if lines is None:
            continue
        for start, end in _merge_ranges(ranges):
            if end > len(lines):
                continue
            end = _absorb_trailing_blanks(lines, start, end)
            ctx = 1 if start > 1 else 0
            search = "".join(lines[start - 1 - ctx:end])
            replace = "".join(lines[start - 1 - ctx:start - 1])
            if not search.strip():
                continue
            chunks.append(
                f"FILE: {rel}\n<<<<<<< SEARCH\n{_strip_one_eol(search)}\n"
                f"=======\n{_strip_one_eol(replace)}\n>>>>>>> REPLACE\n"
            )
    return "\n".join(chunks), planned


def run_smoke(cmd: str, root: str) -> dict:
    proc = subprocess.run(cmd, shell=True, cwd=root, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "ok": proc.returncode == 0,
        "tail": (proc.stdout + proc.stderr).strip()[-1500:],
    }


def run(root: str, apply: bool = False, smoke: str | None = None,
        since: str | None = None, exclude: list[str] | None = None,
        use_external: bool = True) -> dict:
    resolved = changed_set.resolve(root, since=since)
    paths = [p for p, v in resolved["changed"].items() if v.get("sha")]

    report: dict = {
        "root": root,
        "baseline": resolved["baseline"],
        "changed_count": resolved["changed_count"],
        "changed": sorted(resolved["changed"]),
        "applied": False,
    }

    if resolved["baseline"]:
        report["note"] = ("no prior clean recorded - run with --seed to baseline, "
                          "otherwise the whole tree reads as changed")
    if not resolved["changed"]:
        # On a baseline there is no marker to compare against, so "nothing
        # changed" would be a claim we have not earned. Keep the baseline note.
        if not resolved["baseline"]:
            report["note"] = "nothing changed since the last clean - nothing to do"
        report["status"] = "clean"
        return report

    # Cleaning a tree that is already broken is meaningless: the post-smoke
    # would fail and we could not tell whether cleanup caused it.
    if smoke:
        report["smoke_pre"] = run_smoke(smoke, root)
        if not report["smoke_pre"]["ok"]:
            report["status"] = "error"
            report["note"] = "pre-clean smoke FAILED - refusing to clean a broken tree"
            return report

    card = sweep.scorecard(root, paths, since=resolved["marker"],
                           use_external=use_external, exclude=exclude)
    traced = trace_mod.trace(root, resolved["changed"], marker=resolved["marker"],
                             exclude=exclude)

    # knip reads the real import graph; where it ran, the name-grep tracer's
    # dead_symbol guesses for JS (every Next.js page, for one) are noise.
    findings = card["findings"] + [
        f for f in traced["findings"]
        if not (card["knip_ran"] and f["signal"] == "dead_symbol"
                and os.path.splitext(f["path"])[1].lower() in sweep.JS_EXT)]
    report["scorecard"] = {k: card[k] for k in ("by_signal", "total", "loc",
                                                "degraded", "excluded", "scanned")}
    report["findings"] = findings
    report["auto"] = [f for f in findings if f["signal"] in AUTO_SIGNALS]
    report["plan_only"] = [f for f in findings if f["signal"] in PLAN_SIGNALS]
    report["info"] = [f for f in findings
                      if f["signal"] not in AUTO_SIGNALS and f["signal"] not in PLAN_SIGNALS]

    blocks_text, planned = plan_realignment(root, findings)
    report["auto_planned"] = len(planned)

    if apply and blocks_text:
        try:
            blocks = apply_blocks.parse_blocks(blocks_text)
        except apply_blocks.BlockParseError as exc:
            report["status"] = "error"
            report["note"] = f"realignment blocks malformed: {exc}"
            return report
        report["apply"] = apply_blocks.apply_blocks(blocks, root=root)
        report["applied"] = True

        # Idempotence is the success test: re-sweeping must find nothing new.
        recard = sweep.scorecard(root, paths, since=resolved["marker"],
                                 use_external=use_external, exclude=exclude)
        remaining = [f for f in recard["findings"] if f["signal"] in AUTO_SIGNALS]
        report["idempotent"] = not remaining
        report["remaining_after_apply"] = remaining

    if smoke and report["applied"]:
        report["smoke_post"] = run_smoke(smoke, root)
        if not report["smoke_post"]["ok"]:
            report["status"] = "error"
            report["note"] = ("post-clean smoke FAILED - cleanup broke something; "
                              "revert with `git checkout -- .`")
            return report

    if report["plan_only"]:
        report["status"] = "debt"
    elif report["auto"] and not report["applied"]:
        report["status"] = "debt"
    else:
        report["status"] = "clean"
    return report


def render(report: dict) -> str:
    out: list[str] = []
    status = report.get("status", "?")
    out.append(f"CLEAN: {status.upper()} changed={report.get('changed_count', 0)} "
               f"findings={len(report.get('findings', []))}")
    if report.get("note"):
        out.append(f"  note: {report['note']}")

    card = report.get("scorecard") or {}
    if card.get("by_signal"):
        out.append("  signals: " + ", ".join(f"{k}={v}" for k, v in
                                             sorted(card["by_signal"].items())))
    loc = card.get("loc") or {}
    if loc:
        out.append(f"  loc: +{loc.get('added', 0)} -{loc.get('removed', 0)} "
                   f"net={loc.get('net', 0)} ({loc.get('net_per_file', 0)}/file)")

    for f in report.get("plan_only", []):
        out.append(f"  [PLAN-ONLY] {f['path']}:{f['line']} {f['detail']}")
    for f in report.get("auto", [])[:20]:
        out.append(f"  [AUTO] {f['path']}:{f['line']} {f['detail']}")
    # Judgment-tier signals belong to neither bucket. Rendering them as nothing
    # would let the report claim a clean run while findings sit in the JSON.
    for f in report.get("info", [])[:20]:
        out.append(f"  [INFO] {f['path']}:{f['line']} {f['detail']}")

    ap = report.get("apply")
    if ap:
        c = ap["counts"]
        out.append(f"  applied: {c['applied']} blocks "
                   f"(nomatch={c['nomatch']} nonunique={c['nonunique']})")
        out.append(f"  idempotent: {report.get('idempotent')}")
    for key in ("smoke_pre", "smoke_post"):
        if report.get(key):
            out.append(f"  {key}: {'PASS' if report[key]['ok'] else 'FAIL'} "
                       f"({report[key]['cmd']})")
    for note in card.get("degraded", []):
        out.append(f"  DEGRADED: {note}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="/orch-clean — hash-scoped change-tracing cleanup.")
    ap.add_argument("--root", default=".")
    ap.add_argument("--apply", action="store_true", help="land the AUTO tier (default: report)")
    ap.add_argument("--smoke", default=None, help="smoke command; runs before AND after")
    ap.add_argument("--since", default=None)
    ap.add_argument("--exclude", nargs="*", default=[])
    ap.add_argument("--no-external", action="store_true")
    ap.add_argument("--seed", action="store_true", help="record current state as clean")
    ap.add_argument("--json", dest="json_out", default=None)
    args = ap.parse_args(argv)

    try:
        root = changed_set.repo_root(args.root)
    except changed_set.GitError as exc:
        print(f"clean: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.seed:
        changed_set.seed(root)
        print(f"clean: baseline recorded for {root}")
        return EXIT_CLEAN

    report = run(root, apply=args.apply, smoke=args.smoke, since=args.since,
                 exclude=args.exclude, use_external=not args.no_external)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
    print(render(report))

    if report["status"] == "error":
        return EXIT_ERROR
    if report["status"] == "debt":
        return EXIT_DEBT
    # Only a verified-clean pass may advance the marker.
    if args.apply:
        changed_set.seed(root)
    return EXIT_CLEAN


if __name__ == "__main__":
    raise SystemExit(main())
