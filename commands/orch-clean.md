---
description: "automatic end-of-turn hygiene gate, plus a manual change-traced sweep"
---

# /orch-clean — automatic end-of-turn hygiene gate, plus a manual change-traced sweep

STATUS: **v2 built 2026-12-20. Unit-tested; not yet proven on real sessions or in the arena.**
The engine ships in this plugin under `${CLAUDE_PLUGIN_ROOT}/tools/clean/` (stdlib only).

There are two parts. You only ever type the second.

## 1. The gate (automatic)

A `Stop` hook, `hooks/clean_gate.py`. Claude Code runs it every time Claude finishes a
turn; Claude does not choose to. It is quiet unless code files changed since its last run.
When they did, it checks the change and, if anything is left behind, blocks the stop
**once** and hands Claude the list to fix:

| check | scope | source |
|---|---|---|
| unused imports (Python), commented-out code | the changed files | `sweep.py` |
| comment lines the change **added** | the changed files | `git diff` |
| unused files, exports, types, dependencies (JS/TS) | the whole package | `knip` |

- **Blast radius.** `knip` reads the real import graph, so an export orphaned in a file the
  change never touched is caught. This is the Reaper idea, done by a tool built for it.
- **Raised once.** Every item is recorded as known whether or not it gets fixed. A false
  positive or a deliberate keep never nags twice.
- **Backlog never blocks.** The first `knip` run over a package only records what is there.
- **Comments.** No tool can tell that a prose comment has gone stale. The gate's handle is
  the moment one is written: each new comment line is listed, and Claude deletes it unless
  it states a why the code cannot show. Directives (`noqa`, `@ts-`, `eslint`, JSDoc `@tags`,
  `shortcut:`) are not comments.
- **Not a turn.** More than 100 changed code files is a pull, merge or branch switch: it is
  recorded and nothing blocks.
- **Off switch.** `CLEAN_GATE=off` in the environment. Use it for benchmark runs: a gate
  that adds a turn changes the cost being measured.

Limits: it checks the repo the session's working directory is in, and only `.py` and
JS/TS files. Rust and Go rely on their compilers' own dead-code warnings. Python has no
project-wide dead-function check here (the manual sweep's tracer covers it).

## 2. The sweep (manual: `/orch-clean`)

For the deep pass after a rename or refactor, and for anything the gate only reports:

```
python "${CLAUDE_PLUGIN_ROOT}/tools/clean/clean.py" --root .                      # report
python "${CLAUDE_PLUGIN_ROOT}/tools/clean/clean.py" --root . --apply --smoke "<gate cmd>"
```

Exit `0` clean · `1` debt · `2` error. It keeps its own marker, so the gate running every
turn does not consume the changed set the sweep works from.

1. **Changed set** since the last sweep, from git (`changed_set.py`). Git is the manifest;
   the only stored fact is when the sweep last ran and against what content, kept in
   `~/.claude/state/clean/`, outside the repo.
2. **Sweep** the changed files: unused imports, commented-out code, duplicate blocks, net
   LOC, plus `ruff` / `vulture` / `knip` when installed. A missing tool is listed under
   `DEGRADED`, never silently skipped.
3. **Trace** each removed or renamed symbol to what still references it: call sites,
   string-dispatch tables, docs. This is the part no linter does.
4. **Realign.** AUTO tier (`unused_import`, `commented_code`) is applied by the
   deterministic applier. PLAN-ONLY (`unresolved_ref`, `dead_symbol`, `orphan_module`) is
   reported with sites and never auto-applied; fix those by hand.
5. **Smoke before and after.** Cleanup deletes code, so a gate that ran before the
   deletion has verified nothing. A second pass must be a no-op.

For a repo's existing backlog, run the tools directly: `knip` (JS/TS), `ruff check --select
F401,F841,ERA001 .` (Python).

## Install

The plugin registers the Stop hook; there is nothing to copy. Once per machine, for the JS/TS
checks: `npm i -g knip`. Python 3.10+ must be on PATH (on Windows, hooks run in Git Bash).

## What v2 changed, and why

v1 triggered from a `PostToolUse` recorder that parsed shell text for deletions, and a
`Stop` gate that only wrote to stderr. Measured on this machine, 2026-12-12 to 12-20:

- 469 events queued across 21 repos; 438 were `rm` commands (build output, `node_modules`,
  temp files, "paths" like `-q`). 31 were real edits.
- No repo had ever been swept, and Claude never saw the advisory.
- On one Next.js repo the sweep took 43s and flagged 13 Next.js pages as dead code. `knip` was
  listed as an external tool but its output was never parsed. Run directly it took 10s and
  flagged none of them.

So: the recorder and its queue are deleted (git already knows what changed), the gate
computes findings itself and speaks to Claude, `knip` is wired in properly, and where it
ran the tracer's JS `dead_symbol` guesses are dropped.

## Invariants

- Scope is the changed set, never a whole-repo crusade. If nothing changed, do nothing.
- Deterministic first. A standard tool where one exists; the model only for what it cannot see.
- A missed finding costs a little bloat. A false positive costs live code, or the reader's
  trust in the gate. Weight accordingly.
- The gate never reports clean when it could not check.

## The arena fixture (unchanged, still unrun at k)

Our fixture, which is not in this plugin: a rename left debt in a string-dispatch table and in docs,
so the seed tree's suite is green with the debt present. Oracle is 16 checks, half removal
and half restraint; seed scores 9/16. It measures the sweep. The gate has no fixture yet.

## Open questions (pre-registered)

1. Gate false-positive rate on real sessions: how often does Claude answer "deliberate"?
2. Does the gate change what gets written, or only clean up after it?
3. Does hash-scoping save tokens against a whole-repo hygiene pass, and by how much?
4. Does the sweep's tracing catch skipped debt without false-positive deletions?
