---
name: game-agents
description: Set up and run a standing team of AI agents for a game project (docs, QA, systems, design, world, art, characters, VFX, audio, items, NPCs, news), with a lead, work orders and hand-offs. Any engine.
argument-hint: "[setup | status | AGENT_ID,AGENT_ID]"
disable-model-invocation: true
---

# /gamedev:game-agents

Arguments: $ARGUMENTS

Run everything from the root of the game's git repo. `AGENTS` below means
`python "${CLAUDE_PLUGIN_ROOT}/skills/game-agents/scripts/agents.py"`. Use `python3` where `python` is missing.

## First time in a repo (no `team/agents.json`, or the person says setup)

If `team/PROJECT.md` is already filled in, setup is done: run `AGENTS check` and `AGENTS status`, say so, and stop.

1. `AGENTS init` adds the `team/` folder. It never overwrites a file.
2. Fill in `team/PROJECT.md` with the person. Read the repo first and propose the engine, folders and the
   build and test commands. Ask only for what you cannot find: art direction, target platforms, what is public.
3. Agree which agents run. Suggest DOCS, QA and SYSTEMS, the ones marked `up`. The others stay `on_demand`
   until their area is active, because every running agent uses tokens.
   With more than one game on this computer, change the `GAME-` prefix in `team/agents.json`, the lead's name
   included, so sessions do not share names.
4. Offer to add this line to `CLAUDE.md`: `Read team/PROJECT.md and team/RULES.md before any work.`
5. Ask before committing `team/`. Then have the person start the lead in their own terminal, so its name is
   right for messages and hooks: `claude --name GAME-Lead`

## Bring the agents up

If `team/PROJECT.md` still contains `TODO`, finish setup first.

1. `AGENTS status` shows who is live. If it notes that the lead is not running, have the person start it first.
2. `AGENTS up --dry-run`, then `AGENTS up`. If the arguments name agents, add `--only ID,ID`; that also starts
   `on_demand` ones. An agent that is already live is never started twice.
   "Workspace not trusted" means the person must run `claude` in this folder once and accept the prompt.
   Run `AGENTS status` again after a minute. `blocked` means the agent waits on a prompt only the person can answer,
   such as enabling MCP servers: give them the `claude attach` command it prints.
3. Say, one line per agent, which session it is and what it reported.
4. Remind the person: agents use their normal permission settings, and one that needs approval waits until they
   run `claude attach <name>`.

If this session is the lead, follow `team/nodes/LEAD.md` from here on.

Never stop or clear an agent unless the person asks: work that is not in its hand-off is lost.
