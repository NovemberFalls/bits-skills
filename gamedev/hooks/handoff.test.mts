import assert from "node:assert/strict";
import test from "node:test";
import { agentsFrom, handoffGaps, judgeStop, MAX_LINES, missingSections, namedPaths, orchestratorNews, readTranscript, SECTIONS } from "./handoff.mts";

const full = "# note\n" + SECTIONS.map((s) => `## ${s}\ntext\n`).join("\n");
const ok = { last: "All done.\nORDER: DONE", retry: false, handoff: full, handoffMs: 2, orderMs: 1, reported: true, handoffPath: "QA.md", tagged: [] as string[], lead: "GAME-Lead" };

test("the roster decides who is covered", () =>
  assert.deepEqual(agentsFrom(JSON.stringify({ agents: [{ id: "QA", session_name: "GAME-QA" }, { id: "X" }] })), { "GAME-QA": "QA" }));
test("a complete hand-off closes the agent's half", () => assert.equal(judgeStop(ok), null));
test("each gap blocks and is named", () => {
  assert.match(judgeStop({ ...ok, handoffMs: 0 })!, /not been rewritten/);
  assert.match(judgeStop({ ...ok, reported: false })!, /no SendMessage/);
  assert.match(judgeStop({ ...ok, handoff: full.replace("## Avoid\ntext", "## Avoid\n") })!, /empty sections: Avoid\./);
  assert.match(judgeStop({ ...ok, handoff: "", retry: true })!, /Order; Landed/);
});
test("a hand-off over the limit is refused, with the count", () => {
  const long = full + "\nline".repeat(MAX_LINES);
  assert.match(judgeStop({ ...ok, handoff: long })!, new RegExp(`non-blank lines and the limit is ${MAX_LINES}`));
  assert.deepEqual(handoffGaps(full + "\n\n\n".repeat(MAX_LINES), []), [], "blank lines are free");
});
test("a hand-off must name one of the agent's own commits, if it made any", () => {
  assert.match(judgeStop({ ...ok, tagged: ["aaaa111bb", "cccc222dd"] })!, /names none of your 2 commit\(s\).*aaaa111bb/);
  assert.equal(judgeStop({ ...ok, tagged: ["aaaa111bb"], handoff: full + "landed in aaaa111\n" }), null, "a 7-character prefix counts");
  assert.equal(judgeStop({ ...ok, tagged: [], handoff: full + "see engine repo eeee333ff0\n" }), null, "another repo's hash is not checked");
});
test("waiting and working may stop; a missing status is asked for once", () => {
  assert.equal(judgeStop({ ...ok, handoff: "", last: "ORDER: WAITING GAME-Lead, slot" }), null);
  assert.equal(judgeStop({ ...ok, handoff: "", last: "**ORDER: WORKING** gate" }), null);
  assert.match(judgeStop({ ...ok, handoff: "", last: "finished" })!, /End your message/);
  assert.equal(judgeStop({ ...ok, handoff: "", last: "finished", retry: true }), null);
});
test("an agent whose half is done is not asked again while the orchestrator decides", () =>
  assert.equal(judgeStop({ ...ok, last: "Answering a question about the order." }), null));
test("CRLF hand-offs count", () => assert.deepEqual(missingSections(full.replaceAll("\n", "\r\n")), []));
test("the orchestrator hears of each ready order and each close once", () => {
  const none = { ready: {}, closed: [] };
  assert.equal(orchestratorNews(none, {}, []), null);
  const first = orchestratorNews(none, { QA: 10, VFX: 11 }, ["2026-01-02-ART.md"])!;
  assert.match(first, /Ready to accept.*: QA, VFX\./);
  assert.match(first, /Closed since your last stop: 2026-01-02-ART\.md\..*DOCS agent/);
  const seen = { ready: { QA: 10, VFX: 11 }, closed: ["2026-01-02-ART.md"] };
  assert.equal(orchestratorNews(seen, { QA: 10, VFX: 11 }, ["2026-01-02-ART.md"]), null);
  assert.match(orchestratorNews(seen, { QA: 12, VFX: 11 }, ["2026-01-02-ART.md"])!, /: QA\./, "a new order for the same agent is news again");
});
test("paths a hand-off names", () =>
  assert.deepEqual(namedPaths("see `tools/a.ts`, `ORDER: DONE`, [plan](../PLAN.md#row) and [site](https://x.y/z); `README.md`"),
    ["tools/a.ts", "../PLAN.md", "README.md"]));
test("transcript: name, and only a report sent after the order", () => {
  const send = (to: string, t: string) => JSON.stringify({ type: "assistant", timestamp: t, message: { content: [{ type: "tool_use", name: "SendMessage", input: { to } }] } });
  const name = JSON.stringify({ type: "agent-name", agentName: "GAME-QA" });
  const since = Date.parse("2026-01-01T12:00:00Z");
  assert.deepEqual(readTranscript([name, send("GAME-Lead", "2026-01-01T13:00:00Z"), '{"SendMessage" half'].join("\n"), since, "GAME-Lead"), { title: "GAME-QA", reported: true });
  assert.equal(readTranscript(send("GAME-Lead", "2026-01-01T11:00:00Z"), since, "GAME-Lead").reported, false);
  const pipe = (who: string) => JSON.stringify({ type: "user", message: { content: `<cross-session-message from="uds:\\\\.\\pipe\\x-${who}" from-name="${who}">hi` } });
  const toPipe = (who: string) => [pipe("GAME-Lead"), pipe("GAME-VFX"), send(`uds:\\\\.\\pipe\\x-${who}`, "2026-01-01T13:00:00Z")].join("\n");
  assert.equal(readTranscript(toPipe("GAME-Lead"), since, "GAME-Lead").reported, true);
  assert.equal(readTranscript(toPipe("GAME-VFX"), since, "GAME-Lead").reported, false);
  assert.equal(readTranscript(send("GAME-VFX", "2026-01-01T13:00:00Z"), since, "GAME-Lead").reported, false);
});
