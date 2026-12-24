# gamedev: a standing AI team for a game project

A Claude Code plugin. Twelve long-lived agents each own one area of your game, and a lead gives out the work.
You make the decisions; the agents build, check and report. Works with any engine.

## Needs
Claude Code with background sessions (`claude --help` lists `--bg`), Git, Python 3.10+ and Node 22.18+.

## Install
From a folder you unzipped or cloned, for one session:

```
claude --plugin-dir ./gamedev
```

To keep it installed, add it from GitHub in Claude Code:

```
/plugin marketplace add NovemberFalls/bits-skills
/plugin install gamedev@bits-skills
```

Or from a zip, unzipped somewhere permanent:

```
claude plugin marketplace add <path to the folder that holds .claude-plugin/marketplace.json>
claude plugin install gamedev@<marketplace name>
```

The zip is marketplace `bits-gamedev`. Agents start as separate sessions, so the hand-off hook only covers
them when the plugin is installed, not with `--plugin-dir`.

## Use
1. In your game's repo, run `/gamedev:game-agents setup`. It adds a `team/` folder and helps you fill it in.
2. Start the lead: `claude --name GAME-Lead`, then `/gamedev:game-agents`. Accept the trust prompt if Claude Code
   shows one: agents cannot start in a folder you have not trusted.
3. Talk to the lead. Answer questions in `team/QUESTIONS.md`.

## The team

| Runs from the start | Start when the area is active |
|---|---|
| DOCS, QA, SYSTEMS | DESIGN, WORLD, ART, CHARACTERS, VFX, SFX, ITEMS, NPC, NEWS |

Change names, models and who runs in `team/agents.json`. To add an agent, add a row and `team/nodes/<ID>.md`.

## What is inside
- `skills/game-agents/`: the command, the launcher (`scripts/agents.py`) and the `team/` templates
- `hooks/`: refuses "done" without a usable hand-off, and starts a cleared agent from its hand-off. It does
  nothing in a project without `team/agents.json`.

Test: `node --test hooks/handoff.test.mts`
