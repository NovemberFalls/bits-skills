// Claude Code hook for the standing agents: no work order ends without a hand-off the next
// session can act on, and a cleared session starts from that hand-off instead of a compacted
// transcript.
// Runs as `node handoff.mts` (Node strips the types). team/PIPELINE.md has the rules.
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const MAX_LINES = 80;
export const SECTIONS = [
  "Order", "Landed", "What worked", "What did not work, and why", "Avoid", "Adhere to", "State and next",
];

/** Session name -> agent id, for every agent in the roster. */
export function agentsFrom(rosterJson: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const a of JSON.parse(rosterJson).agents ?? []) if (a.session_name) out[a.session_name] = a.id;
  return out;
}

export function missingSections(handoff: string): string[] {
  const parts = handoff.split(/^## +/m).slice(1);
  return SECTIONS.filter((s) => {
    const part = parts.find((p) => p.split(/\r?\n/, 1)[0].trim().toLowerCase() === s.toLowerCase());
    return !part || part.split(/\r?\n/).slice(1).join("").trim() === "";
  });
}

/** What stops a hand-off from being usable. `tagged`: the agent's own commits since the order. */
export function handoffGaps(handoff: string, tagged: string[]): string[] {
  const gaps: string[] = [];
  const missing = missingSections(handoff);
  if (missing.length) gaps.push("missing or empty sections: " + missing.join("; "));
  const lines = handoff.split(/\r?\n/).filter((l) => l.trim()).length;
  if (lines > MAX_LINES) gaps.push(`it is ${lines} non-blank lines and the limit is ${MAX_LINES}: keep what the next session needs and cut the history`);
  // Other repos' commits are named here too, so a hash cannot be checked for existence; ours can be required.
  if (tagged.length && !tagged.some((h) => handoff.includes(h.slice(0, 7))))
    gaps.push(`it names none of your ${tagged.length} commit(s) since the order (for example ${tagged[0]}): list what landed under "Landed"`);
  return gaps;
}

type Line = { type?: string; timestamp?: string; customTitle?: string; agentName?: string; message?: { content?: unknown } };

export function readTranscript(text: string, sinceMs: number, lead: string): { title: string; reported: boolean } {
  let title = "", reported = false;
  // A reply often goes to the sender's pipe address, not its name: take that address from the messages received.
  const names = new Set([lead]);
  for (const m of text.matchAll(/from=\\?"(uds:[^"]+?)\\?" from-name=\\?"([^"\\]+)\\?"/g)) if (m[2] === lead) names.add(m[1].replaceAll("\\\\", "\\"));
  for (const raw of text.split("\n")) {
    if (!/"(customTitle|agentName|SendMessage)"/.test(raw)) continue;
    let l: Line;
    try { l = JSON.parse(raw); } catch { continue; } // the last line may be half written
    if (l.type === "agent-name" || l.type === "custom-title") title = l.agentName ?? l.customTitle ?? title;
    if (l.type !== "assistant" || !Array.isArray(l.message?.content) || Date.parse(l.timestamp ?? "") < sinceMs) continue;
    if (l.message.content.some((c) => c.type === "tool_use" && c.name === "SendMessage" && names.has(c.input?.to))) reported = true;
  }
  return { title, reported };
}

export const orderStatus = (last: string) => last.match(/^\W*ORDER: *(WORKING|WAITING|DONE)\b/m)?.[1];

/** The reason to keep the agent working, or null to let it stop. */
export function judgeStop(a: {
  last: string; retry: boolean; handoff: string; handoffMs: number; orderMs: number; reported: boolean; handoffPath: string;
  tagged: string[]; lead: string;
}): string | null {
  const gaps = () => [
    ...(a.handoffMs < a.orderMs ? ["it has not been rewritten since this order was given"] : []),
    ...handoffGaps(a.handoff, a.tagged),
    ...(a.reported ? [] : [`no SendMessage to ${a.lead} since this order was given`]),
  ];
  const status = orderStatus(a.last);
  if (!status) {
    // Asked once only: a missing status line must never trap a session. And not asked at all
    // once the agent's half is complete: the order then waits on the orchestrator, not on it.
    return a.retry || !gaps().length ? null
      : "You have an open work order. End your message with one line: `ORDER: DONE`, `ORDER: WAITING <on whom, for what>`, or `ORDER: WORKING <what is still running>`. If it is finished, write the hand-off and report to the orchestrator first.";
  }
  if (status !== "DONE") return null;
  const found = gaps();
  return found.length ? `The work order is not closed. ${a.handoffPath}: ${found.join(". ")}.\nFix these, then end with ORDER: DONE.` : null;
}

export type Seen = { ready: Record<string, number>; closed: string[] };

/** What is new for the orchestrator: orders ready to accept, orders it closed. `ready` maps an agent to the order
 *  (its mtime) the agent closed its half of, so each order is announced once however often the hand-off is rewritten. */
export function orchestratorNews(seen: Seen, ready: Record<string, number>, closed: string[]): string | null {
  const nowReady = Object.keys(ready).filter((id) => seen.ready[id] !== ready[id]).sort();
  const nowClosed = closed.filter((f) => !seen.closed.includes(f)).sort();
  const out: string[] = [];
  if (nowReady.length) out.push(
    `Ready to accept (the agent said ORDER: DONE and its half passed): ${nowReady.join(", ")}. Read team/handoff/<ID>.md. ` +
    "Accept by moving team/orders/<ID>.md to team/orders/closed/<date>-<ID>.md; reopen by rewriting the order. An order is open until you move it.");
  if (nowClosed.length) out.push(
    `Closed since your last stop: ${nowClosed.join(", ")}. For each: tell the DOCS agent what changed, ` +
    "then clear the agent so it starts from the hand-off, not from memory.");
  return out.length ? "Hand-off hook, for the orchestrator.\n" + out.join("\n") : null;
}

/** Path-like words a hand-off puts in backticks or links. The caller keeps the ones that are files. */
export function namedPaths(handoff: string): string[] {
  const out = new Set<string>();
  for (const m of handoff.matchAll(/`([^`\s]+)`|\]\(([^)\s#]+)/g)) {
    const t = m[1] ?? m[2];
    if (/[\/.]/.test(t) && !/^(https?:|mailto:)/.test(t)) out.add(t);
  }
  return [...out];
}

const root = resolve(process.env.CLAUDE_PROJECT_DIR || process.cwd());
const rel = (p: string) => relative(root, p).replaceAll("\\", "/");
const team = (...p: string[]) => join(root, "team", ...p);

function git(...args: string[]): string {
  try { return execFileSync("git", ["-C", root, ...args], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"], maxBuffer: 1 << 26 }); }
  catch { return ""; }
}

/** The agent's own commits since `sinceMs`, found by its [ID] tag: the one thing that says whose work is whose in a shared tree. */
function ownCommits(id: string, sinceMs: number): string[] {
  return git("log", `--since=${new Date(sinceMs).toISOString()}`, "--fixed-strings", `--grep=[${id}]`, "--format=%h").split(/\r?\n/).filter(Boolean);
}

/** Files the hand-off names that someone else has committed to since it was written. */
function changedByOthers(id: string, handoffPath: string): string[] {
  const text = readFileSync(handoffPath, "utf8");
  const files = new Set<string>();
  for (const t of namedPaths(text)) for (const p of [join(root, t), resolve(dirname(handoffPath), t)])
    if (p.startsWith(root) && existsSync(p) && statSync(p).isFile()) files.add(rel(p));
  if (!files.size) return [];
  const out = git("log", `--since=${new Date(statSync(handoffPath).mtimeMs).toISOString()}`, "--format=%x00%s", "--name-only", "--", ...files);
  const by = new Map<string, string>();
  for (const chunk of out.split("\0").slice(1)) {
    const [subject, ...names] = chunk.split(/\r?\n/).filter(Boolean);
    if (subject.includes(`[${id}]`)) continue;
    const who = subject.match(/\[([A-Z][A-Z0-9-]*)\]/g)?.[0] ?? "someone";
    for (const n of names) if (!by.has(n)) by.set(n, who);
  }
  return [...by].slice(0, 15).map(([f, who]) => `${f} (${who})`);
}

/** Local, untracked state: which agents have closed their half, and what the orchestrator has been told. */
function stateFile(name: string): string {
  const dir = join(git("rev-parse", "--path-format=absolute", "--git-common-dir").trim() || join(root, ".git"), "agent-handoff");
  mkdirSync(dir, { recursive: true });
  return join(dir, name);
}

function orchestratorStop(agents: Record<string, string>): string | null {
  const statePath = stateFile("orchestrator.json");
  const seen: Seen = existsSync(statePath) ? JSON.parse(readFileSync(statePath, "utf8")) : { ready: {}, closed: [] };
  const ready: Record<string, number> = {};
  for (const id of new Set(Object.values(agents))) {
    // Ready is a fact the agent's own stop recorded, for this order: a complete hand-off alone is not a claim of DONE.
    const order = team("orders", `${id}.md`), done = stateFile(`${id}.done`);
    if (existsSync(order) && existsSync(done) && readFileSync(done, "utf8") === String(statSync(order).mtimeMs)) ready[id] = statSync(order).mtimeMs;
  }
  const closedDir = team("orders", "closed");
  const closed = existsSync(closedDir) ? readdirSync(closedDir).filter((f) => f.endsWith(".md") && f !== "README.md") : [];
  writeFileSync(statePath, JSON.stringify({ ready, closed }));
  return orchestratorNews(seen, ready, closed);
}

function main() {
  const input = JSON.parse(readFileSync(0, "utf8"));
  // The plugin is on in every project; only one with a roster has agents.
  if (!existsSync(team("agents.json"))) return;
  const roster = readFileSync(team("agents.json"), "utf8");
  const agents = agentsFrom(roster), lead: string = JSON.parse(roster).orchestrator.name;
  const paths = (id: string) => ({ boot: team("nodes", `${id}.md`), handoff: team("handoff", `${id}.md`), order: team("orders", `${id}.md`) });

  if (input.hook_event_name === "SessionStart") {
    const title = input.session_title ?? "", id = agents[title];
    if (title === lead) console.log(JSON.stringify({ hookSpecificOutput: { hookEventName: "SessionStart", additionalContext:
      `You are ${lead}, the lead. Read these in full before anything else:\n` +
      ["PROJECT.md", "RULES.md", "PIPELINE.md", "nodes/LEAD.md", "handoff/LEAD.md"].map((f) => team(f)).filter((f) => existsSync(f)).map((f) => `- ${f}`).join("\n") } }));
    if (!id) return;
    const p = paths(id);
    const files = [team("PROJECT.md"), team("RULES.md"), p.boot, p.handoff, p.order].filter((f) => existsSync(f));
    const moved = existsSync(p.handoff) ? changedByOthers(id, p.handoff) : [];
    console.log(JSON.stringify({ hookSpecificOutput: { hookEventName: "SessionStart", additionalContext:
      `You are ${input.session_title}, starting fresh on purpose. Read these in full, in this order, before anything else:\n` +
      files.map((f) => `- ${f}`).join("\n") +
      (existsSync(p.order) ? `\n${p.order} is your current goal.` : `\nYou have no open work order: report to the orchestrator and wait.`) +
      ` Read other files only when the order needs them. Do not open old transcripts. The orchestrator is the session ${lead}.` +
      (moved.length ? `\nSince your hand-off was written, other agents committed to files it names. What it says about these may be out of date; re-read each before relying on it:\n${moved.map((m) => `- ${m}`).join("\n")}` : "") } }));
    return;
  }

  if (input.hook_event_name === "Stop") {
    const transcript = existsSync(input.transcript_path ?? "") ? readFileSync(input.transcript_path, "utf8") : "";
    const title = input.session_title ?? readTranscript(transcript, 0, lead).title;
    const retry = input.stop_hook_active === true;
    let reason: string | null = null;
    if (title === lead) reason = retry ? null : orchestratorStop(agents);
    const id = agents[title];
    if (id && existsSync(paths(id).order)) {
      const p = paths(id), orderMs = statSync(p.order).mtimeMs, has = existsSync(p.handoff);
      const last = input.last_assistant_message ?? "";
      const own = ownCommits(id, orderMs);
      reason = judgeStop({
        last, retry, handoff: has ? readFileSync(p.handoff, "utf8") : "", handoffMs: has ? statSync(p.handoff).mtimeMs : 0,
        orderMs, reported: readTranscript(transcript, orderMs, lead).reported, handoffPath: p.handoff, tagged: own, lead,
      });
      if (!reason && orderStatus(last) === "DONE") writeFileSync(stateFile(`${id}.done`), String(orderMs));
    }
    if (reason) console.log(JSON.stringify({ decision: "block", reason }));
  }
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  // A fault here must be seen but must never stop an agent: exit 1 is a non-blocking hook error.
  try { main(); } catch (e) { console.error(`agent-handoff hook: ${e}`); process.exit(1); }
}
