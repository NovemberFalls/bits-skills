# bits

Orchestration commands for Claude Code, a runtime that owns the loop, an end-of-turn gate
for leftover code, and a wiki checker. These are the files we run, with our private parts
removed by a script rather than by hand. From [Bits, LLC](https://boord-its.com).

## Install

In Claude Code:

```
/plugin marketplace add NovemberFalls/bits-skills
/plugin install bits@bits-skills
/plugin install gamedev@bits-skills
```

`bits` is for any codebase. `gamedev` is only for game projects; skip it otherwise.

Needs Python 3.10 or newer on PATH (standard library only). On Windows, hooks run in Git
Bash. For the JS/TS dead-code check, once per machine: `npm i -g knip`.

## What you get

| | What it does | Who starts it |
|---|---|---|
| Clean gate | When a turn changed code, blocks the turn from ending once and lists what the change left behind: unused imports, commented-out code, comment lines it added, and (JS/TS) unused files, exports and dependencies. Each item is raised once. | Claude Code, at the end of every turn |
| `/bits:orch-plan` | Turns an idea into an executable backlog with a decision log | You |
| `/bits:orch-plan-ralph` | Plans, then stands the first big round up in one push | You |
| `/bits:orch-enforced` | Builds card by card. The `orch` runtime owns the loop: a check per card, and a ladder that retries a failed card and then moves it to a stronger model | You |
| `/bits:orchestrate` | The standalone build loop, with no runtime | You |
| `/bits:orch-qa` | Verifies: a master test plan and a pass ledger | You |
| `/bits:orch-clean` | The manual deep sweep behind the clean gate: traces a rename or removal to what still references it | You |
| `/bits:wiki` | Keeps an LLM-maintained wiki current, with a checker that compares page links against git | You |

`orch` is on PATH in Claude's shell while the plugin is enabled.

## Game development: the `gamedev` plugin

`/gamedev:game-agents setup` gives a game project a standing team of AI agents (docs, QA, systems, design, world,
art, audio and more) with a lead, work orders and hand-offs. Any engine. It also needs Git and Node 22.18+.
Details: [gamedev/README.md](gamedev/README.md).

## What to expect

- The clean gate reads Python and JS/TS. Other languages get nothing from it.
- It checks the repository the session is working in. In a working tree several agents
  share, it cannot tell whose change is whose.
- Turn it off for a run with `CLEAN_GATE=off` in the environment. Do that for benchmarks: a
  gate that adds a turn changes the cost you are measuring.
- `/bits:orch-enforced` is a trial. Each command file states its own status and what has
  and has not been measured.

## How we choose what ships

A check a script can decide beats a model being asked to remember. Use the standard tool
where one exists. Measure against the plain model. Count the cost per turn. The evidence
behind each piece is at [boord-its.com/skills](https://boord-its.com/skills).

Free to use and adapt; no warranty.
