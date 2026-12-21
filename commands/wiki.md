---
description: "keep a repo's LLM-maintained wiki current (draft v1)"
---

# /wiki — keep a repo's LLM-maintained wiki current (draft v1)

STATUS: **draft, 2026-12-21.** Written from our first live wiki and
Karpathy's LLM Wiki pattern. The checker is unit-tested; the workflow below is one repo old.
Expect it to change as that wiki grows.

Use this when a repo has `wiki/index.md`, or when asked to start a wiki, ingest a source,
or check the wiki for stale pages.

## The three layers

- **Raw sources**: reviews, owner-verbatim files, reports, plans, the docs agents work
  from. Never edited by wiki work, only linked.
- **The wiki**: `wiki/*.md`. Each topic page states what is TRUE NOW and links every source
  it was written from. `wiki/index.md` lists every page with one line. `wiki/log.md` is
  append-only: one line per ingest or update.
- **The schema**: the repo's `CLAUDE.md` says "read `wiki/index.md` first" and names who
  owns the wiki. If one agent owns it, other agents report to that agent and do not edit pages.

## Page rules

1. Say what is true now, not the history of how it got there.
2. Every claim names its source as a relative markdown link (`[PIPELINE](../OPERATIONS/PIPELINE.md)`).
   The link is what lets the checker see the page has gone stale. A claim with no link can
   rot unseen. Link a stable file: a hand-off or scratch note that is rewritten constantly
   marks the page stale on every rewrite, whether or not the claim changed.
3. Carry a `last checked <date>` line. Re-reading the sources and bumping it is a valid update.
4. Link related pages with `[[page]]`. Add the page to `wiki/index.md` in the same change.

## The checker

`${CLAUDE_PLUGIN_ROOT}/tools/clean/hooks/wiki_gate.py`. It reads no prose; it compares links against git.

| finding | meaning |
|---|---|
| stale | a file the page links to changed, and the page did not |
| unindexed | a page `wiki/index.md` does not link |
| uncited | a raw source (a glob in `wiki/.sources`) that no page links |

`wiki/.sources` holds one glob per line, e.g. `reviews/*/owner-verbatim.md`. Without it the
uncited check is off. It only globs this repo: a raw source that lives in another repo is
cited by a link to its commit, which the checker does not follow.

The checker alone does not settle a source. It sees links, not ids: a verbatim already
folded into a plan row and cited by that row's id still shows as uncited until a page or
`wiki/log.md` links the file. If the repo cites by id, it needs its own lint for those, and
both run together.

## Operations

**Boot (first time, or after a long gap).** Nothing is skipped. Run the checker, then the
repo's own wiki lints if it has any:

```
python "${CLAUDE_PLUGIN_ROOT}/tools/clean/hooks/wiki_gate.py" --all --root .
```

Work the list one item at a time, and write a `wiki/log.md` line for each:

- *uncited source*: read it, then either fold what is still true into a page (new or
  existing) and link it, or link it in `wiki/log.md` with why it needs no page. Either
  settles it. Never mark one done unread.
- *stale page*: read what changed in the source (`git log -p -- <source>`), fix the page or
  bump its checked date.
- *unindexed page*: add its line to `wiki/index.md`.

Run it again until it prints `wiki: nothing behind`. For a large backlog, do owner-verbatim
files first, newest first: they outrank everything else.

**Ingest a new source.** Read it, update every page it touches, add or update index lines,
append one log line. One source can touch several pages. The pages and `wiki/log.md` go in
the same commit as the change they describe. In a tree other agents share, commit only
your own paths: `git commit -m "..." -- <paths>`.

**Answer from the wiki.** Read `wiki/index.md`, then the pages it points to, then their
sources if the page is thin. A good answer that took real synthesis becomes a page.

**Every turn (the hook): single-agent trees only.** A repo opts in by adding this to its
`.claude/settings.json` Stop hooks. The path below is where the plugin is installed now; it changes when the plugin
updates, so check it again after an update:

```
sh "${CLAUDE_PLUGIN_ROOT}/hooks/py.sh" "${CLAUDE_PLUGIN_ROOT}/tools/clean/hooks/wiki_gate.py"
```

It looks only at what changed since its last run and blocks the stop once with the list.
Do not use it in a tree several agents share: git cannot say who made a change, so the
list lands on whoever stops first. There the wiki's owner runs the checker by hand, next to
the repo's lints.

## What the checker cannot see

- A page that is wrong while all its sources are unchanged.
- Contradictions between pages.
- A claim with no source link.
- Sources cited by id rather than by link (a plan row number): keep a repo lint for those.

Those need a reader. Schedule a periodic read-through; the checker only makes sure the
mechanical part never slips.
