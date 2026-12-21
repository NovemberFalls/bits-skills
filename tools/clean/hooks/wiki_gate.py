#!/usr/bin/env python3
"""Wiki gate: find what a change left behind in a repo's wiki/.

For a repo that keeps an LLM-maintained wiki: wiki/index.md, plus topic pages
that link the sources they were written from. Three checks, none of which read
prose:

  stale       a file a page links to changed, and the page did not
  unindexed   a page that wiki/index.md does not link
  uncited     a raw source (a glob in wiki/.sources) that no page links

Two ways to run it:

  Stop hook   no arguments. Looks only at what changed since its last run and
              blocks the stop once with the list. An item is raised once: its
              file then counts as seen until it changes again.
  --all       the boot pass. Every page and every source, nothing skipped.
              Prints the worklist; exit 1 when it is not empty.

Opt-in per repo: install.py copies this file but registers nothing. A repo
turns it on in its own .claude/settings.json Stop hooks. In a tree several
agents share, whoever stops first gets the list, whoever made the change.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
from urllib.parse import unquote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import changed_set  # noqa: E402

KIND = "-wiki"
WIKI = "wiki"
SPECIAL = {"index.md", "log.md"}
SHOWN = 40

MD_LINK = re.compile(r"\]\(([^)\s]+)\)")
WIKILINK = re.compile(r"\[\[([^\]|#]+)")


def read_pages(root: str) -> dict[str, str]:
    """Page file name -> text, for every wiki/*.md."""
    out = {}
    folder = os.path.join(root, WIKI)
    for name in sorted(os.listdir(folder)):
        if name.endswith(".md"):
            with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as fh:
                out[name] = fh.read()
    return out


def linked_files(text: str) -> set[str]:
    """Repo-relative paths a page links to, outside the wiki itself."""
    out = set()
    for target in MD_LINK.findall(text):
        if re.match(r"(https?:|mailto:|#)", target):
            continue
        rel = os.path.normpath(os.path.join(WIKI, unquote(target.split("#")[0])))
        rel = rel.replace(os.sep, "/")
        if not rel.startswith(("../", WIKI + "/")):
            out.add(rel)
    return out


def source_globs(root: str, override: list[str] | None) -> list[str]:
    if override:
        return override
    try:
        with open(os.path.join(root, WIKI, ".sources"), encoding="utf-8") as fh:
            return [ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")]
    except OSError:
        return []


def last_change(root: str, rel: str, dirty: set[str], cache: dict[str, float]) -> float:
    """When `rel` last changed: its last commit, or its mtime while uncommitted."""
    if rel not in cache:
        stamp = "" if rel in dirty else changed_set.git(
            root, "log", "-1", "--format=%ct", "--", rel, check=False).strip()
        try:
            cache[rel] = float(stamp) if stamp else os.path.getmtime(os.path.join(root, rel))
        except OSError:
            cache[rel] = 0.0
    return cache[rel]


def check(root: str, everything: bool = False, sources: list[str] | None = None) -> list[dict]:
    pages = read_pages(root)
    topics = {n: t for n, t in pages.items() if n not in SPECIAL}
    cites = {n: linked_files(t) for n, t in pages.items()}
    cited = set().union(*cites.values()) if cites else set()
    index = pages.get("index.md", "")
    indexed = {w.strip().lower() for w in WIKILINK.findall(index)} | \
              {os.path.basename(t)[:-3].lower() for t in MD_LINK.findall(index) if t.endswith(".md")}
    globs = source_globs(root, sources)

    if everything:
        res = None
        dirty = set(changed_set._porcelain_paths(root))
        scope = set(changed_set.git(root, "ls-files", "-co", "--exclude-standard", "-z")
                    .split("\0")) - {""}
        cache: dict[str, float] = {}

        def is_stale(page: str, src: str) -> bool:
            return last_change(root, src, dirty, cache) > \
                last_change(root, f"{WIKI}/{page}", dirty, cache)
    else:
        res = changed_set.resolve(root, kind=KIND)
        scope = {p for p, v in res["changed"].items() if v["sha"]}

        def is_stale(page: str, src: str) -> bool:
            return src in res["changed"] and f"{WIKI}/{page}" not in res["changed"]

    found = [{"signal": "stale", "page": f"{WIKI}/{p}", "source": s}
             for p in sorted(topics) for s in sorted(cites[p]) if is_stale(p, s)]
    found += [{"signal": "unindexed", "page": f"{WIKI}/{p}"} for p in sorted(topics)
              if f"{WIKI}/{p}" in scope and p[:-3].lower() not in indexed]
    found += [{"signal": "uncited", "source": s} for s in sorted(scope)
              if s not in cited and not s.startswith(WIKI + "/")
              and any(fnmatch.fnmatchcase(s, g) for g in globs)]

    if res is not None:
        changed_set.seed(root, res, KIND)
    return found


def render(found: list[dict]) -> str:
    out = []
    for signal, title, line in (
        ("stale", "Stale: a source changed and the page citing it did not. Update the page, "
                  "or re-read the source and bump the page's checked date:",
         lambda f: f"{f['page']}  <-  {f['source']}"),
        ("unindexed", "Not linked from wiki/index.md:", lambda f: f["page"]),
        ("uncited", "Raw sources no page cites. Ingest each, or link it in wiki/log.md "
                    "with why it needs no page:", lambda f: f["source"]),
    ):
        items = [f for f in found if f["signal"] == signal]
        if items:
            out.append(title)
            out += ["  " + line(f) for f in items[:SHOWN]]
            if len(items) > SHOWN:
                out.append(f"  (+{len(items) - SHOWN} more)")
    return "\n".join(out)


def hook() -> None:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    if payload.get("stop_hook_active"):
        print("{}")
        return
    try:
        root = changed_set.repo_root(payload.get("cwd") or os.getcwd())
    except changed_set.GitError:
        print("{}")
        return
    if not os.path.isfile(os.path.join(root, WIKI, "index.md")):
        print("{}")
        return
    found = check(root)
    reason = (f"[wiki-gate] The wiki is behind on {len(found)} item(s). Fix them, then finish. "
              "If another agent owns the wiki, hand it this list instead of editing.\n"
              + render(found))
    print(json.dumps({"decision": "block", "reason": reason} if found else {}))


def main(argv: list[str]) -> int:
    if not argv:
        hook()
        return 0
    ap = argparse.ArgumentParser(description="Wiki gate. No arguments: run as a Stop hook.")
    ap.add_argument("--all", action="store_true", required=True,
                    help="boot pass: check every page and source, not just what changed")
    ap.add_argument("--root", default=".")
    ap.add_argument("--sources", nargs="*", help="raw-source globs, instead of wiki/.sources")
    args = ap.parse_args(argv)
    root = changed_set.repo_root(args.root)
    found = check(root, everything=True, sources=args.sources)
    print(render(found) if found else "wiki: nothing behind")
    print(f"wiki: {len(found)} item(s)")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
