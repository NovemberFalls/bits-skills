# How work moves

1. **Backlog.** New ideas become a line in `BACKLOG.md`, unless the owner says "now".
2. **Target.** The lead picks one playable thing, such as "one spell feels finished", not one system. The work is
   grouped around it, and it is done when the owner can play it.
3. **Order.** The lead writes `orders/<ID>.md` from `orders/TEMPLATE.md`, then messages the agent.
4. **Work.** The agent works, or starts its own subagents, and ends each turn with a status line:
   `ORDER: WORKING`, `ORDER: WAITING <on whom, for what>` or `ORDER: DONE`.
5. **First key: the agent.** The hook refuses `ORDER: DONE` until the hand-off is rewritten since the order, has all
   seven sections in at most 80 non-blank lines, names one of the agent's own commits if it made any, and the lead
   has been messaged.
6. **Second key: the lead.** It reads the hand-off, checks the proof, and moves the order to
   `orders/closed/<date>-<ID>.md`, or rewrites the order to reopen it.
7. **Refresh.** DOCS updates the documents. The agent is cleared and starts again from its hand-off.

## Three builds

| Build | What it is | Who uses it |
|---|---|---|
| Dev | The working copy. Changes all day | Agents only |
| QA | A packaged build of a commit that passed the gate | The owner tests this one |
| Release | A QA build the owner accepted | Players |

The owner tests round N while round N+1 is built. Never ask the owner to test the working copy.

## Landing work together
- One agent lands at a time, SYSTEMS unless the lead says otherwise.
- Authors check their own branch first and hand over: branch and commit, build result, tests run with counts, the
  break-it-once proof, and what is not verified.
- Ready branches land together, then get one full build and test run. If it goes red, drop branches until it is green
  and send the culprit back with the log.
- Files that cannot be merged, such as binary levels, land alone. So does anything that touches the live game.

## Which model

| Work | Goes to |
|---|---|
| The same steps every time | A script, no model |
| Reading, sorting, summarising | Haiku |
| Contained work against a clear spec | Sonnet |
| Shared contracts, networking, combat rules, art judgement | Opus |

Whatever the model, a check that can fail decides whether the work is accepted.
