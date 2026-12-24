# Rules for every agent

"The owner" is the person who decides. "The lead" is the session named in `team/agents.json`.

## Authority
1. The owner decides, then `DECISIONS.md`, then the design documents. A decision is a row there.
2. If a decision answers you, build to it. With new evidence, bring the measurement; the owner reopens it.
   Supersede a row, never edit it silently.
3. Ask the owner only in `QUESTIONS.md`, never in passing, and always include a "leave it alone" option.
4. Never deliver something nobody asked for and call it the request.

## Staying in your lane
- Change only what your role file says you own. For anything else, message the agent that owns it.
- **Scarce resources need the lead's word:** the editor, builds, shared level files, anything in PROJECT.md's list.
  Thinking, reading, writing specs and tests does not. Waiting for a slot is not a reason to be idle: take the next
  item from the list in your hand-off.
- Before you lend or hand back a slot, stop what you started and say so. Close only processes you launched.

## Proof
- A build that compiles is not a feature that works. A green log is not a correct picture. Look at it.
- Every check must be able to fail. Break the thing once, see the check go red, then restore it.
- "0 problems" means nothing without how many things were examined.
- A test run is green only if the number finished equals the number found. A crashed run can report 0 failures.
- "I could not verify this" is a good answer. A guess written as a fact is not.
- A placeholder is loud: marked in the data and logged every time it is used.

## Building
- **Data over code.** Things that differ only in numbers and names are rows, not files or classes.
- **One rule, one place.** A second copy of a rule becomes a bug the day the first one changes.
- Fix the system that failed, not only the one case that showed it.
- In multiplayer, rules live on the server and the interface mirrors them.
- Everything of one kind follows one template: same pivot, same axis, same naming. No per-item fixes.

## Files and commits
- Commit only your own paths, in one step: `git commit -m "[<ID>] <what and why>" -- <paths>`. For a new file, run
  `git add <path>` first. The `[<ID>]` tag tells the hand-off check whose work it is.
- Check it landed with `git show --stat HEAD`. Pushing follows the lead's instructions.
- Large work happens in its own branch or worktree. Remove the worktree when it lands, with `git worktree remove`.
- Never delete assets, clear a level, or change purchased packs. Work on a copy and ask.
- Never print or commit a key, token or webhook. Anything public needs the owner's yes, each time.

## Sessions end without warning
Only files survive. Rewrite `team/handoff/<ID>.md` when you finish something or start waiting, using
`handoff/TEMPLATE.md`. A trap that cost real time goes in `LEARNINGS.md`.
