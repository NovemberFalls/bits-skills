#!/usr/bin/env python3
"""changed_set: resolve WHAT CHANGED since the last clean, using git as the manifest.

Git already is a content-hash manifest (blob SHAs) with correct .gitignore and
rename handling. Building a parallel hash manifest would be a second source of
truth that drifts from the first — bloat, in the tool whose job is to prevent it.
So the only thing persisted here is the ONE fact git does not record:
**when did /orch-clean last run, and against what content**.

State lives OUTSIDE the repo (under ~/.claude/state/clean/) so a hygiene tool
never dirties the tree it is grading.

The changed set is:
    (committed changes since last_clean_commit)
  U (working-tree changes vs HEAD, tracked + untracked)
  - (paths whose CURRENT blob SHA equals the one recorded at last clean)

That last subtraction is what makes uncommitted work resumable: a file dirty at
the last clean and byte-identical now has already been cleaned, so it costs zero.

stdlib only. Python 3.12. Windows-first.

Usage:
    python changed_set.py --root .            # JSON changed set
    python changed_set.py --root . --seed     # baseline only; record and exit
    python changed_set.py --since HEAD~3      # override the marker
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys

STATE_HOME = os.path.join(
    os.environ.get("CLAUDE_STATE_HOME")
    or os.path.join(os.path.expanduser("~"), ".claude", "state"),
    "clean",
)

# Status codes from `git diff --name-status` / `git status --porcelain`.
DELETED = "D"


class GitError(RuntimeError):
    pass


def git(root: str, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", root, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


def repo_root(path: str = ".") -> str:
    out = git(path, "rev-parse", "--show-toplevel").strip()
    if not out:
        raise GitError(f"not a git repository: {path}")
    return os.path.normpath(out)


def state_path(root: str, kind: str = "") -> str:
    """`kind` keeps a second marker (the Stop gate's) apart from /orch-clean's own."""
    key = hashlib.sha1(os.path.normcase(root).encode("utf-8")).hexdigest()[:12]
    return os.path.join(STATE_HOME, f"{os.path.basename(root)}-{key}{kind}.json")


def load_state(root: str, kind: str = "") -> dict | None:
    p = state_path(root, kind)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def save_state(root: str, state: dict, kind: str = "") -> str:
    p = state_path(root, kind)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, p)
    return p


def head_commit(root: str) -> str | None:
    try:
        return git(root, "rev-parse", "HEAD").strip() or None
    except GitError:
        return None  # unborn branch: a repo with no commits yet


def is_valid_rev(root: str, rev: str) -> bool:
    proc = subprocess.run(["git", "-C", root, "rev-parse", "--verify", "--quiet", rev + "^{commit}"],
                          capture_output=True, text=True)
    return proc.returncode == 0


def _porcelain_paths(root: str) -> dict[str, str]:
    """Working-tree + index changes vs HEAD. Returns path -> status char."""
    out = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    paths: dict[str, str] = {}
    fields = out.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        if not entry:
            i += 1
            continue
        xy, _, name = entry[:2], entry[2:3], entry[3:]
        if "R" in xy or "C" in xy:
            # Rename/copy: the NEXT NUL field is the original path.
            i += 1
            if i < len(fields) and fields[i]:
                paths[fields[i].strip()] = DELETED  # the source path went away
        status = "D" if "D" in xy else ("A" if "?" in xy or "A" in xy else "M")
        if name:
            paths[name.strip()] = status
        i += 1
    return paths


def _committed_paths(root: str, since: str) -> dict[str, str]:
    """Path -> status for commits between `since` and HEAD."""
    out = git(root, "diff", "--name-status", "-z", "--find-renames", f"{since}..HEAD")
    paths: dict[str, str] = {}
    fields = [f for f in out.split("\0")]
    i = 0
    while i < len(fields):
        code = fields[i]
        if not code:
            i += 1
            continue
        letter = code[0]
        if letter in ("R", "C"):
            old, new = fields[i + 1], fields[i + 2]
            paths[old] = DELETED
            paths[new] = "M"
            i += 3
            continue
        paths[fields[i + 1]] = "D" if letter == "D" else ("A" if letter == "A" else "M")
        i += 2
    return paths


def blob_hashes(root: str, paths: list[str]) -> dict[str, str | None]:
    """Current content SHA per path (None if the file is gone)."""
    existing = [p for p in paths if os.path.isfile(os.path.join(root, p.replace("/", os.sep)))]
    result: dict[str, str | None] = {p: None for p in paths}
    if not existing:
        return result
    proc = subprocess.run(
        ["git", "-C", root, "hash-object", "--stdin-paths"],
        input="\n".join(existing) + "\n",
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise GitError(f"git hash-object: {proc.stderr.strip()}")
    shas = [s for s in proc.stdout.split("\n") if s.strip()]
    for path, sha in zip(existing, shas):
        result[path] = sha.strip()
    return result


def resolve(root: str, since: str | None = None, include_untracked: bool = True,
            kind: str = "") -> dict:
    """Compute the changed set. Pure read — never writes state."""
    state = load_state(root, kind)
    head = head_commit(root)
    marker = since or (state or {}).get("last_clean_commit")

    candidates: dict[str, str] = {}
    marker_used = None
    if marker and head and is_valid_rev(root, marker):
        marker_used = marker
        candidates.update(_committed_paths(root, marker))
    candidates.update(_porcelain_paths(root))

    if not include_untracked:
        candidates = {p: s for p, s in candidates.items() if s != "A"}

    current = blob_hashes(root, list(candidates))
    prior = (state or {}).get("last_clean_dirty", {})

    changed, skipped = {}, []
    for path, status in sorted(candidates.items()):
        sha = current.get(path)
        if path in prior and prior[path] == sha:
            skipped.append(path)  # identical content already cleaned
            continue
        changed[path] = {"status": "D" if sha is None else status, "sha": sha}

    return {
        "root": root,
        "head": head,
        "marker": marker_used,
        "baseline": state is None,
        "changed": changed,
        "changed_count": len(changed),
        "skipped_unchanged": skipped,
        "state_file": state_path(root, kind),
    }


def seed(root: str, resolved: dict | None = None, kind: str = "") -> dict:
    """Record the current state as 'clean'. Returns the written state."""
    res = resolved or resolve(root, kind=kind)
    dirty = {p: v["sha"] for p, v in res["changed"].items() if v["sha"]}
    prior = (load_state(root, kind) or {}).get("last_clean_dirty", {})
    # Keep prior entries that are still byte-identical, so a partial clean does
    # not lose the record of what was already verified.
    for p in res["skipped_unchanged"]:
        if p in prior:
            dirty[p] = prior[p]
    state = {
        "version": 1,
        "last_clean_commit": res["head"],
        "last_clean_dirty": dirty,
    }
    save_state(root, state, kind)
    return state


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Resolve the changed set since the last clean.")
    ap.add_argument("--root", default=".")
    ap.add_argument("--since", default=None, help="override the last-clean marker (any git rev)")
    ap.add_argument("--seed", action="store_true",
                    help="record current state as clean and exit (baseline)")
    ap.add_argument("--no-untracked", action="store_true")
    ap.add_argument("--json", dest="json_out", default=None)
    args = ap.parse_args(argv)

    try:
        root = repo_root(args.root)
    except GitError as exc:
        print(f"changed_set: {exc}", file=sys.stderr)
        return 2

    res = resolve(root, since=args.since, include_untracked=not args.no_untracked)

    if args.seed:
        seed(root, res)
        print(f"changed_set: baseline recorded - {len(res['changed'])} path(s) marked clean "
              f"at {res['head'] or 'unborn HEAD'}")
        return 0

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
    else:
        print(json.dumps(res, indent=2))

    if res["baseline"]:
        print("changed_set: NOTE - no prior clean recorded; this is a baseline. "
              "Run with --seed to establish it.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
