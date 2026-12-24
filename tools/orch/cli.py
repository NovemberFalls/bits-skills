"""`orch <step>`: the enforced run, from a terminal or a chat session.

Every command prints the same three things, so a session can relay them without rewording:

    OK <step>: <what happened>            or    REFUSED [<rule>]: <why>
    <facts, one per line>                       FIX: <what to do instead>
    NEXT: <the one next legal move>

Exit 0 is OK, 2 is REFUSED, 1 is "ran, and the answer is no" (a failed check or gate).
`--json` prints the same thing as one object.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys

from . import ledger, local, orch


# ---------------------------------------------------------------- draft
# The arithmetic of a plan, done by code instead of by feel.
#
# The session decides WHAT the work is (nodes: risk, files, check). draft() computes the scale
# verdict, the lane of each node, the grouping into workers and the batches, and returns a plan
# that `orch freeze` accepts (it is validated with orch._check_plan before it is returned).

_PASS_NODE = ("diffable", "destructive", "pinned", "sensitive", "sites")
_MODEL_BY_RISK = {"critical": "opus", "workhorse": "sonnet", "mundane": "haiku"}
_WHY_BY_LANE_RISK = {"opus": "critical work goes to opus", "sonnet": "contained work goes to sonnet",
                     "haiku": "mechanical work goes to haiku"}


class DraftError(ValueError):
    def __init__(self, rule: str, why: str, fix: str):
        super().__init__("%s: %s" % (rule, why))
        self.rule, self.why, self.fix = rule, why, fix


def _validate(nodes: list) -> None:
    if not nodes:
        raise DraftError("inventory", "the spec lists no nodes", "list every deliverable under \"nodes\"")
    ids: set = set()
    for n in nodes:
        nid = n.get("id") if isinstance(n, dict) else None
        if not nid or not isinstance(nid, str):
            raise DraftError("inventory", "a node has no id", "give every node a unique \"id\"")
        if nid in ids:
            raise DraftError("inventory", "node id %s is repeated" % nid, "give every node a unique \"id\"")
        ids.add(nid)
    by_id = {n["id"]: n for n in nodes}
    for n in nodes:
        nid, review = n["id"], bool(n.get("review"))
        if not review and n.get("risk") not in orch.RISKS:
            raise DraftError("inventory", "node %s has risk %r" % (nid, n.get("risk")),
                             "label it critical, workhorse or mundane")
        for d in n.get("deps") or []:
            if d not in by_id:
                raise DraftError("dependencies", "node %s depends on unknown node %s" % (nid, d),
                                 "fix the id or add the node")
            if by_id[d].get("review") and not review:
                raise DraftError("dependencies", "node %s depends on review node %s" % (nid, d),
                                 "reviews run last; nothing but another review may depend on one")
    state: dict = {}

    def visit(x: str, path: list) -> None:
        if state.get(x) == 2:
            return
        if state.get(x) == 1:
            cyc = path[path.index(x):] + [x]
            raise DraftError("dependencies", "dependency cycle: %s" % " -> ".join(cyc),
                             "break the cycle; a node cannot wait on itself")
        state[x] = 1
        for d in by_id[x].get("deps") or []:
            visit(d, path + [x])
        state[x] = 2

    for nid in by_id:
        visit(nid, [])
    for n in nodes:
        if n.get("review"):
            continue
        if not n.get("read_only") and not n.get("files"):
            raise DraftError("owned files", "node %s owns no files" % n["id"],
                             "list the files it changes, or mark it \"read_only\": true")
        if not (n.get("check") or "").strip():
            raise DraftError("node check", "node %s has no check" % n["id"],
                             "give it the command that proves it")


def _counts(spec: dict, nodes: list, repo: str) -> dict:
    paths: list = []
    for n in nodes:
        for f in n.get("files") or []:
            if f not in paths:
                paths.append(f)
    sites = sum(int(n["sites"]) if n.get("sites") is not None else max(1, len(n.get("files") or []))
                for n in nodes if not n.get("review"))
    total, seen = 0, set()
    for f in paths + list(spec.get("reads") or []):
        p = pathlib.Path(repo, f)
        key = str(p).replace("\\", "/")
        if key in seen:
            continue
        seen.add(key)
        if p.is_file():
            total += p.stat().st_size
    return {"sites": sites, "files": len(paths), "read_k": round(total / 4000, 1),
            "pressure": bool(spec.get("pressure"))}


def _lane(n: dict, mode: str, use_local: bool = False) -> tuple:
    """(lane, why)"""
    if n.get("review"):
        return "sonnet", "read-only review"
    if n.get("destructive"):
        return "opus", "destructive: plan and rollback only"
    if n.get("diffable") and n.get("blocks"):
        return "apply", "exact text swaps, no model"
    if mode == "SWARM" or n.get("delegate"):
        if (use_local and not n.get("sensitive") and (local.config().get("admit") or {}).get(n["risk"])
                and (n["risk"] != "critical" or n.get("sensitive") is False)):
            return "local", "a solid check and not sensitive: the local lane" + (", delegated" if mode == "SOLO" else "")
        lane = _MODEL_BY_RISK[n["risk"]]
        why = _WHY_BY_LANE_RISK[lane]
        if mode == "SOLO":
            why += ", delegated"
        return lane, why
    return "self", "the session does it: a SOLO run"


def draft(spec: dict, repo: str) -> dict:
    nodes = list(spec.get("nodes") or [])
    _validate(nodes)
    counts = _counts(spec, nodes, repo)
    real = [n for n in nodes if not n.get("review")]
    sv = orch.scale_verdict(counts, real)
    mode = sv["verdict"]

    lane_of = {n["id"]: _lane(n, mode, bool(spec.get("local"))) for n in nodes}

    # workers (rule 5)
    groups: list = []          # [{"key", "nodes": [node]}] in first-node order, non-review
    by_key: dict = {}
    for n in real:
        lane = lane_of[n["id"]][0]
        g = (n.get("group") or "").strip() if isinstance(n.get("group"), str) else ""
        if lane != "apply" and g:
            key = (lane, n["risk"], g)
            if key in by_key:
                by_key[key]["nodes"].append(n)
                continue
            grp = {"nodes": [n], "lane": lane}
            by_key[key] = grp
        else:
            grp = {"nodes": [n], "lane": lane}
        groups.append(grp)
    reviews = [n for n in nodes if n.get("review")]

    worker_of: dict = {}
    wlist: list = []
    for i, grp in enumerate(groups, 1):
        wid = "W%d" % i
        for m in grp["nodes"]:
            worker_of[m["id"]] = wid
        wlist.append((wid, grp["nodes"], grp["lane"], False))
    for i, n in enumerate(reviews, 1):
        wid = "R%d" % i
        worker_of[n["id"]] = wid
        wlist.append((wid, [n], "sonnet", True))

    workers: list = []
    whys: dict = {}
    member_ids: dict = {}
    for wid, members, lane, is_review in wlist:
        deps = sorted({worker_of[d] for m in members for d in (m.get("deps") or [])} - {wid})
        w: dict = {"id": wid, "nodes": [] if is_review else [m["id"] for m in members], "lane": lane}
        member_ids[wid] = [m["id"] for m in members]
        if not is_review:
            files: list = []
            for m in members:
                for f in m.get("files") or []:
                    if f not in files:
                        files.append(f)
            w["files"] = files
            w["check"] = " && ".join((m.get("check") or "").strip() for m in members)
        w["deps"] = deps
        trap = next((m["trap"] for m in members if (m.get("trap") or "").strip()), None)
        if trap:
            w["trap"] = trap
        if members and all(m.get("read_only") for m in members) and not is_review:
            w["read_only"] = True
        if any(m.get("destructive") for m in members):
            w["plan_only"] = True
        blocks = next((m["blocks"] for m in members if m.get("blocks")), None)
        if blocks:
            w["blocks"] = blocks
        if is_review:
            w["review"] = True
        workers.append(w)
        why = lane_of[members[0]["id"]][1]
        if any(lane_of[m["id"]][1].endswith(", delegated") for m in members) and not why.endswith(", delegated"):
            why += ", delegated"
        whys[wid] = why

    # batches (rule 6)
    by_wid = {w["id"]: w for w in workers}
    order = [w["id"] for w in workers]
    batch_of: dict = {}
    batches: list = []
    pending = list(order)
    n_real_batches = None
    while pending:
        pick = next((x for x in pending if all(d in batch_of for d in by_wid[x]["deps"])), None)
        if pick is None:
            raise DraftError("dependencies", "workers %s wait on each other after grouping" % ", ".join(pending),
                             "split the group so the dependency runs one way")
        pending.remove(pick)
        w = by_wid[pick]
        if w.get("review") and n_real_batches is None:
            n_real_batches = len(batches)
        start = max([batch_of[d] + 1 for d in w["deps"]] or [0])
        if w.get("review"):
            # non-review workers are all placed first, so len(batches) is the final batch's slot
            start = max(start, n_real_batches)
        b = start
        while True:
            if b >= len(batches):
                batches.append([])
            clash = any(orch._overlap(fa, fb) for o in batches[b] for fa in by_wid[o].get("files") or []
                        for fb in w.get("files") or [])
            if not clash:
                break
            b += 1
        batches[b].append(pick)
        batch_of[pick] = b

    plan: dict = {"mode": mode, "counts": counts, "nodes": [], "workers": workers, "batches": batches,
                  "gate_script": spec.get("gate_script")}
    for n in real:
        pn = {"id": n["id"], "risk": n["risk"]}
        for k in _PASS_NODE:
            if k in n and n[k] is not None:
                pn[k] = n[k]
        plan["nodes"].append(pn)
    if spec.get("preamble"):
        plan["preamble"] = spec["preamble"]
    if spec.get("interfaces_declared"):
        plan["interfaces_declared"] = spec["interfaces_declared"]
    if spec.get("interfaces_consumed"):
        plan["interfaces_consumed"] = spec["interfaces_consumed"]

    bad, _warn, _facts = orch._check_plan(plan, repo)
    if bad:
        rule, why, fix = bad[0]
        raise DraftError(rule, why, fix)

    notes = [sv["line"]]
    for w in workers:
        notes.append("%s: %s on %s (%s)" % (w["id"], ", ".join(member_ids[w["id"]]), w["lane"], whys[w["id"]]))
    notes.append("batches: " + " | ".join(" ".join(b) for b in batches))
    return {"plan": plan, "notes": notes}


# ---------------------------------------------------------------- kpi
# Runtime KPIs from the orch ledger rows (counted_by == "runtime").

_NAME = re.compile(r"^dispatch-(\d{4}-\d{2}-\d{2})\.jsonl$")


def load(days: int | None = None) -> list[dict]:
    d = ledger.log_dir()
    try:
        files = sorted((m.group(1), p) for p in d.iterdir()
                       if p.is_file() and (m := _NAME.match(p.name)))
    except OSError:
        return []
    if days is not None:
        files = files[-days:] if days > 0 else []
    rows: list[dict] = []
    for _, p in files:
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "counted_by" not in line:
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get("counted_by") == "runtime":
                        rows.append(r)
        except OSError:
            continue
    return rows


def _rate(num: int, den: int):
    return round(num / den, 4) if den else None


def compute(rows: list[dict]) -> dict:
    rows = [r for r in rows if isinstance(r, dict) and r.get("counted_by") == "runtime"]
    outs = [r for r in rows if r.get("event") == "outcome" and r.get("review") is not True
            and r.get("status") != "LADDER_EXHAUSTED"]
    by_node: dict = {}
    for r in outs:
        by_node.setdefault((r.get("run_id"), r.get("node_id")), []).append(r)
    ok = [g for g in by_node.values()
          if not any(o.get("status") == "BLOCKED" and o.get("blocked_cause") != "brief" for o in g)]
    first = []
    for g in ok:
        a1 = [o for o in g if o.get("attempts") == 1 and o.get("node_check_exit") is not None]
        if a1:
            first.append(a1[0].get("node_check_exit") == 0)
    maxes = [max(o["attempts"] for o in g if isinstance(o.get("attempts"), (int, float))
                 and not isinstance(o.get("attempts"), bool))
             for g in ok if any(isinstance(o.get("attempts"), (int, float)) for o in g)]
    said = [o for o in outs if o.get("report_status") == "DONE" and o.get("node_check_exit") is not None]
    runs: dict = {}
    refusals: dict = {}
    for r in rows:
        if r.get("event") == "run":
            runs[r.get("status")] = runs.get(r.get("status"), 0) + 1
        elif r.get("event") == "orch_refused":
            refusals[r.get("rule")] = refusals.get(r.get("rule"), 0) + 1
    # per lane, joined on (run, node): which lane did the work, first-try rate, tokens, local context version
    lane_of, lanes = {}, {}
    new = lambda: {"attempts": 0, "tokens_in": 0, "tokens_out": 0, "first": [], "context": {}}
    for r in rows:
        k = (r.get("run_id"), r.get("node_id"))
        if r.get("event") == "dispatch":
            ln = r.get("lane") if r.get("lane") not in (None, "none") else "self"
            lane_of[k] = ln
            lanes.setdefault(ln, new())["attempts"] += 1
        elif r.get("event") == "worker_usage":
            ln = lane_of.get(k) or r.get("lane") or "?"
            L = lanes.setdefault(ln, new())
            L["tokens_in"] += r.get("tokens_in") or 0; L["tokens_out"] += r.get("tokens_out") or 0
            ctx = (r.get("extra") or {}).get("context")
            if ctx:
                L["context"][ctx] = L["context"].get(ctx, 0) + 1
    for k, g in by_node.items():
        a1 = [o for o in g if o.get("attempts") == 1 and o.get("node_check_exit") is not None]
        if a1 and k in lane_of:
            lanes[lane_of[k]]["first"].append(a1[0].get("node_check_exit") == 0)
    for L in lanes.values():
        f = L.pop("first"); L["first_try_rate"] = _rate(sum(f), len(f)); L["nodes_judged"] = len(f)
        if not L["context"]:
            del L["context"]
    return {
        "nodes": len(by_node), "outcomes": len(outs), "lanes": lanes,
        "first_try_rate": _rate(sum(first), len(first)),
        "mean_attempts": round(sum(maxes) / len(maxes), 4) if maxes else None,
        "disagreement_rate": _rate(sum(1 for o in said if o["node_check_exit"] != 0), len(said)),
        "runs": runs, "refusals": refusals,
    }


# ---------------------------------------------------------------- the command line


def build_parser() -> argparse.ArgumentParser:
    o = argparse.ArgumentParser(prog="orch",
                                description="an enforced orchestrated run: start, freeze, dispatch, land, gate, close")
    o.add_argument("--json", action="store_true", help="print one JSON object")
    s = o.add_subparsers(dest="step", required=True)

    def step(name, help_):
        p = s.add_parser(name, help=help_)
        p.add_argument("--run", help="run id (default: the one open run in this folder)")
        p.add_argument("--json", action="store_true", dest="json2", help="print one JSON object")
        return p

    p = step("start", "open a run and write its first row")
    p.add_argument("--task", required=True)
    p.add_argument("--model", help="the orchestrating model")
    p = step("freeze", "validate and freeze plan.json")
    p.add_argument("plan")
    p = step("dispatch", "build a worker's card, count the attempt, say what to spawn")
    p.add_argument("worker")
    p.add_argument("--card", help="file with the card body ('-' for stdin)")
    p.add_argument("--effort", default="low")
    p.add_argument("--lane-reason", default="")
    p.add_argument("--author-model")
    p.add_argument("--delta", action="store_true", help="resume the same worker with a delta card")
    p = step("report", "record a worker's report (a claim)")
    p.add_argument("worker")
    p.add_argument("file", nargs="?", default="-", help="the report text ('-' for stdin)")
    p.add_argument("--blocked-cause", choices=orch.BLOCKED_CAUSES)
    p.add_argument("--brief-defect", help="JSON: {cause, note, caught_by}")
    p.add_argument("--tokens-in", type=int, help="worker's input tokens, from its usage (Agent result)")
    p.add_argument("--tokens-out", type=int, help="worker's output tokens, from its usage")
    p.add_argument("--total-tokens", type=int, help="when only a total is reported (Agent task notification)")
    p.add_argument("--worker-model", help="model id that actually ran")
    p = step("run-local", "run a worker dispatched on the local lane, and record its report")
    p.add_argument("worker")
    p.add_argument("--model", dest="local_model", help="override local.json's model for this run")
    p.add_argument("--base-url", help="override local.json's base_url for this run")
    p = step("land", "scope sweep and every worker's check, run by the runtime")
    p.add_argument("--accept-scope", action="append", default=[], metavar="PATH=REASON",
                   help="accept an out-of-scope change, with the reason (repeatable)")
    p.add_argument("--only", metavar="WORKER",
                   help="judge this one reported worker now, while the rest of its batch is still out")
    p = step("replan", "replace the frozen plan with a new one, with the reason")
    p.add_argument("plan")
    p.add_argument("--reason", required=True)
    p = step("gate", "run the registered gate script; the exit code decides")
    p.add_argument("--changed-reason", help="why the gate script itself had to change")
    p = step("reopen", "the gate blamed a landed worker")
    p.add_argument("worker")
    p.add_argument("--reason", required=True)
    p = step("repair", "record a fix the session made itself")
    p.add_argument("worker", nargs="?")
    p.add_argument("--note", required=True)
    p = step("close", "write the closing row")
    p.add_argument("--status", required=True, choices=orch.CLOSE_STATUSES)
    p.add_argument("--evidence")
    p.add_argument("--verified", choices=orch.VERIFIED)
    step("status", "where the run is and the one next move")
    s.add_parser("list", help="open runs")
    d = s.add_parser("draft", help="turn a list of nodes into a plan: scale verdict, lanes, workers, batches")
    d.add_argument("nodes", help="nodes.json ('-' for stdin)")
    d.add_argument("-o", "--out", help="write the plan here (default: print it)")
    d.add_argument("--json", action="store_true", dest="json2", help="print one JSON object")
    k = s.add_parser("kpi", help="first-try rate, attempts and report-vs-check disagreement, from runtime-counted rows")
    k.add_argument("--days", type=int, help="only the N most recent days of the log")
    k.add_argument("--json", action="store_true", dest="json2", help="print one JSON object")
    return o


def _text(arg: str | None) -> str:
    if arg in (None, "-"):
        return sys.stdin.read()
    return pathlib.Path(arg).read_text(encoding="utf-8")


def _print(step: str, r: dict) -> None:
    def kv(k, v):
        print("  %s: %s" % (k, v))
    head = {"start": "run %s opened" % r.get("run_id"),
            "freeze": r.get("gate_line"),
            "dispatch": "%s attempt %s on %s" % (r.get("worker"), r.get("attempt"), r.get("lane")),
            "report": "%s claims %s" % (r.get("worker"), r.get("claimed")),
            "land": "batch %s %s" % (r.get("batch"), "landed" if r.get("landed") else "NOT landed"),
            "gate": "gate exit %s" % r.get("gate_exit"),
            "reopen": "%s reopened" % r.get("worker"),
            "settle": "%s %s (claimed %s, check exit %s, attempt %s)" % (
                r.get("worker"), r.get("status"), r.get("claimed"), r.get("check_exit"), r.get("attempts")),
            "replan": "re-plan %s: %s" % (r.get("replan"), r.get("gate_line")),
            "repair": "%s repair(s) on record" % r.get("repairs"),
            "close": "run closed %s" % r.get("status"),
            "status": "%s, %s" % (r.get("state"), r.get("task"))}.get(step, "")
    print("OK %s: %s" % (step, head))
    if step == "settle":
        if r.get("question"):
            kv("question", r["question"])
        if r.get("check_tail"):
            print("  " + r["check_tail"].replace("\n", "\n  "))
    if step == "replan":
        kv("kept", ", ".join(r["kept"]) or "none")
        kv("starting over", ", ".join(r["restarted"]) or "none")
    if step in ("freeze", "replan"):
        kv("workers", "%s in %s batch(es)" % (r["workers"], r["batches"]))
        for w in r.get("warnings") or []:
            kv("warning", w)
    if step == "dispatch":
        kv("card", r["card_path"])
        if r.get("model"):
            kv("spawn", "model=%s description=\"%s\"" % (r["model"], r["description"]))
            kv("prompt", r["prompt"])
            kv("env (headless workers)", " ".join("%s=%s" % kv_ for kv_ in r["orch_env"].items()))
        if r.get("fallback"):
            kv("fallback", r["fallback"])
        if r.get("local"):
            kv("run", r["local"]["run"])
        if r.get("apply"):
            kv("apply", "exit %s%s" % (r["apply"]["exit"], "" if r["apply"]["clean"] else "\n" + r["apply"]["tail"]))
    if step == "land":
        for x in r["results"]:
            kv(x["worker"], "%s (claimed %s, check exit %s, attempt %s)%s" % (
                x["status"], x.get("claimed"), x.get("check_exit"), x.get("attempts"),
                ("\n      question: %s" % x["question"]) if x.get("question") else
                ("\n      " + x["check_tail"].replace("\n", "\n      ")) if x.get("check_tail") else ""))
        if not r["scope_observable"]:
            kv("scope", "could not be observed (not a git tree); nothing was checked")
        for v in r["scope_violations"]:
            kv("out of scope", v)
        for p in r["revert_plan"]:
            kv("revert plan (not run)", "%s   # destroys %s" % (p["command"], p["destroys"]))
    if step == "gate" and not r["passed"]:
        print("  " + (r["tail"] or "").replace("\n", "\n  "))
    if step == "close":
        kv("gate exit", r["gate_exit"])
        kv("orchestrator repairs", r["orchestrator_repairs"])
        for e in r["uncalled_interfaces"]:
            kv("declared but never called", "%s %s" % (e.get("kind"), e.get("name")))
    if step == "status":
        kv("run", r["run_id"])
        if r["mode"]:
            kv("plan", "%s, batch %s of %s landed" % (r["mode"], r["batches_landed"], r["batches"]))
        for w in r["workers"]:
            kv(w["worker"], "batch %s, %s, %s, attempts %s, check exit %s%s" % (
                w["batch"], w["lane"], w["status"], w["attempts"], w["check_exit"],
                (", asks: %s" % w["question"]) if w.get("question") and w["status"] == "BLOCKED" else ""))
        if r["gate"]:
            kv("gate", "exit %s" % r["gate"]["exit"])
    print("NEXT: %s" % r.get("next"))


def run(a) -> int:
    as_json = bool(getattr(a, "json", False) or getattr(a, "json2", False))
    step = a.step
    try:
        if step == "list":
            runs = orch.open_runs()
            if as_json:
                print(json.dumps(runs))
            else:
                for r in runs:
                    print("%s  %s  %s" % (r["run_id"], r["state"], r["cwd"]))
                if not runs:
                    print("No open runs.")
            return 0
        if step == "kpi":
            k = compute(load(a.days))
            if as_json:
                print(json.dumps(k))
            else:
                for key in ("nodes", "outcomes", "first_try_rate", "mean_attempts", "disagreement_rate",
                            "runs", "refusals"):
                    print("%s: %s" % (key, k.get(key)))
                for ln, L in sorted(k.get("lanes", {}).items()):
                    print("lane %s: %s" % (ln, L))
            return 0
        if step == "draft":
            try:
                got = draft(json.loads(_text(a.nodes)), os.getcwd())
            except DraftError as e:
                raise orch.Refused(e.rule, e.why, e.fix)
            except (OSError, ValueError) as e:
                raise orch.Refused("plan-as-data", "nodes file unreadable: %s" % e, "write valid JSON")
            if a.out:
                pathlib.Path(a.out).write_text(json.dumps(got["plan"], indent=1), encoding="utf-8")
            if as_json:
                print(json.dumps(got))
            else:
                print("OK draft: %s" % got["notes"][0])
                for line in got["notes"][1:]:
                    print("  " + line)
                print("NEXT: %s" % ("`orch freeze %s`" % a.out if a.out
                                    else "save the plan (-o plan.json), then `orch freeze plan.json`"))
            return 0
        if step == "start":
            r = orch.start(os.getcwd(), a.task, run_id=a.run, orchestrator_model=a.model)
        else:
            rid = orch.resolve(a.run)
            if step == "freeze":
                try:
                    plan = json.loads(_text(a.plan))
                except (OSError, ValueError) as e:
                    raise orch.Refused("plan-as-data", "plan file unreadable: %s" % e, "write valid JSON")
                r = orch.freeze(rid, plan)
            elif step == "dispatch":
                r = orch.dispatch(rid, a.worker, card=_text(a.card) if a.card else "", effort=a.effort,
                                  lane_reason=a.lane_reason, author_model=a.author_model, delta=a.delta)
            elif step == "report":
                bd = json.loads(a.brief_defect) if a.brief_defect else None
                us = {"tokens_in": a.tokens_in, "tokens_out": a.tokens_out, "model": a.worker_model,
                      "total_tokens": a.total_tokens, "source": "session-supplied"}
                us = us if any(v is not None for k, v in us.items() if k != "source") else None
                r = orch.report(rid, a.worker, _text(a.file), blocked_cause=a.blocked_cause, brief_defect=bd,
                                usage=us)
            elif step == "run-local":
                r = orch.run_local(rid, a.worker, {"model": a.local_model, "base_url": a.base_url})
                step = "report"
            elif step == "land" and a.only:
                r = orch.settle(rid, a.only)
                step = "settle"
            elif step == "land":
                acc = dict(x.split("=", 1) for x in a.accept_scope if "=" in x)
                r = orch.land(rid, accept_scope=acc)
            elif step == "replan":
                try:
                    plan = json.loads(_text(a.plan))
                except (OSError, ValueError) as e:
                    raise orch.Refused("plan-as-data", "plan file unreadable: %s" % e, "write valid JSON")
                r = orch.replan(rid, plan, a.reason)
            elif step == "gate":
                r = orch.gate(rid, changed_reason=a.changed_reason)
            elif step == "reopen":
                r = orch.reopen(rid, a.worker, a.reason)
            elif step == "repair":
                r = orch.repair(rid, a.note, wid=a.worker)
            elif step == "close":
                r = orch.close(rid, a.status, evidence=a.evidence, verified=a.verified)
            else:
                r = orch.status(rid)
    except (orch.Refused, OSError) as e:
        if isinstance(e, OSError):
            e = orch.Refused("files", "could not read %s" % (e.filename or e), "check the path and try again")
        if as_json:
            print(json.dumps({"ok": False, "refused": True, "rule": e.rule, "why": e.why, "fix": e.fix}))
        else:
            print("REFUSED [%s]: %s" % (e.rule, e.why))
            print("FIX: %s" % e.fix)
        return 2
    soft_no = (step == "gate" and not r["passed"]) or (step == "land" and not r["landed"]) or \
              (step == "settle" and r["status"] != "DONE") or \
              (step == "dispatch" and r.get("apply") and not r["apply"]["clean"])
    if as_json:
        print(json.dumps({"ok": not soft_no, **r}, default=str))
    else:
        _print(step, r)
    return 1 if soft_no else 0


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    return run(a)
