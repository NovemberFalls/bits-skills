"""orch: one orchestrated run, as a state machine the runtime owns.

The orchestration skill describes a loop: count the work, freeze a plan, dispatch workers
from cards, land the batch, run one gate, close. Measured over a month of real runs, a
session asked to remember that loop skipped parts of it most of the time: 165 of 167 plans
recorded no gate script, 68 of 363 runs never wrote a closing row, and no attempt was ever
counted by anything but the model's own memory.

So the loop lives here. The session still does every piece of thinking (the plan, the cards,
the gate script, the judgement calls). The runtime owns the TRANSITIONS: each step is a
function that either moves the run forward and writes its log row, or raises `Refused` with
the rule that was broken, why, and how to fix it.

    start    -> STARTED     run_start row
    freeze   -> FROZEN      plan validated (computed scale verdict, lanes, batches, gate script)
    dispatch                card built and hashed by the runtime, attempt counted, dispatch row
    report                  the worker's report, parsed; a claim, nothing more
    land                    scope sweep and each worker's check RUN here; outcome rows
    gate     -> GATED       the registered gate script, hash-checked, run here; exit decides
    close    -> CLOSED      run row; COMPLETED only after a passing gate

Nothing here spawns a model. A worker can be an Agent call, a headless runner task
or the session itself: `dispatch` hands back the card path and the model to use.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

from . import cards, ladder, ledger, local, scope, store

SKILL = "orch-code-anth"
SKILL_VERSION = "s10-v15-2026-09-29"
INDEX = "orch-index"

MODEL_LANES = ("haiku", "sonnet", "opus")      # spawned by the session through the Agent tool
RUNTIME_LANES = ("local",)                      # run by the runtime itself: `orch run-local`
WORKER_LANES = MODEL_LANES + RUNTIME_LANES
LANES = WORKER_LANES + ("self", "apply")
RISKS = ("critical", "workhorse", "mundane")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
BLOCKED_CAUSES = ("brief", "orchestrator-broken", "orchestrator-misleading")
# not-applicable: the run fixed no escaped defect, so there was nothing to reintroduce. Without it an
# honest run had to say "false", which reads as a check that was skipped.
VERIFIED = ("true", "false", "not-reproducible-in-harness", "not-applicable")
IFACE_KINDS = ("function", "method", "channel", "http_route", "env_var", "payload_shape",
               "cli_flag", "config_key")
# ANSWERED: the run was a question and it was answered; nothing changed, so there is nothing to
# gate. Read from the log, 2026-11-23: with no such status, answered questions were closed
# ABANDONED or HALTED and counted as work that stopped (17 of 77 runs; 13 never froze a plan).
CLOSE_STATUSES = ("COMPLETED", "ANSWERED", "HALTED_FOR_DECISION", "ABANDONED")
CHECK_TIMEOUT_S = 900
GATE_TIMEOUT_S = 1800
FEED = "orch-events"          # the global event feed, across every run
EVENTS_MAX = 200              # newest events kept per run
FEED_MAX = 2000               # newest events kept in the global feed
RUN_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class Refused(RuntimeError):
    """An illegal move. Carries what a person in a chat needs: the rule, why, and the fix."""

    def __init__(self, rule: str, why: str, fix: str):
        self.rule, self.why, self.fix = rule, why, fix
        super().__init__("%s: %s" % (rule, why))


# ---------------------------------------------------------------- state

def _load(run_id: str) -> dict:
    st = store.read(run_id).get("orch")
    if not st:
        raise Refused("no such run", "there is no run %r" % run_id,
                      "start one with `orch start --task \"...\"`, or pass --run")
    return st


def _event(step: str, ok: bool, worker: str | None, rule: str | None, detail: str) -> dict:
    detail = (detail or "").strip() or step
    return {"ts": _iso(time.time()), "step": step, "ok": bool(ok), "worker": worker, "rule": rule,
            "detail": detail if len(detail) <= 300 else detail[:297] + "..."}


def _feed(run_id: str, session: str | None, ev: dict, kind: str | None) -> None:
    """The one global feed (toasts). Ids come from a locked counter, so two processes never share one."""
    def put(state):
        n = int(state.get("next_id") or 0) + 1
        state["next_id"] = n
        evs = state.get("events") or []
        evs.append({"id": n, "ts": ev["ts"], "run_id": run_id, "session_id": session, "step": ev["step"],
                    "ok": ev["ok"], "worker": ev["worker"], "rule": ev["rule"], "detail": ev["detail"],
                    "kind": kind, "close_status": ev.get("close_status")})
        state["events"] = evs[-FEED_MAX:]
        return state
    store.update(FEED, put)


def _kind(ev: dict, st: dict) -> str | None:
    if not ev["ok"]:
        return "refusal"
    if ev["step"] == "gate":
        return "gate_pass" if (st.get("gate") or {}).get("exit") == 0 else "gate_fail"
    if ev["step"] == "close":
        return "halted_for_decision" if st.get("close_status") == "HALTED_FOR_DECISION" else "run_closed"
    return None


def _save(run_id: str, st: dict, ev: dict | None = None) -> None:
    """Write the run. Events are taken from the STORED state (never the caller's copy), so a refusal
    recorded meanwhile by another call is kept; the new event goes to the run and the feed under one lock."""
    st["updated"] = time.time()

    def put(state):
        old = (state.get("orch") or {}).get("events") or []
        new = dict(st)
        new["events"] = (old + [ev])[-EVENTS_MAX:] if ev else old
        if ev:
            _feed(run_id, st.get("session"), ev, _kind(ev, st))
        state["orch"] = new
        return state
    st["events"] = store.update(run_id, put)["orch"]["events"]

    def idx(state):
        runs = state.setdefault("runs", {})
        if st["state"] == "CLOSED":
            runs.pop(run_id, None)
        else:
            runs[run_id] = {"cwd": st["cwd"], "state": st["state"], "t0": st["t0"]}
        return state
    store.update(INDEX, idx)


def _norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def open_runs(cwd: str | None = None) -> list[dict]:
    """Runs not yet closed, newest first; filtered to one working directory when given."""
    runs = store.read(INDEX).get("runs", {})
    out = [{"run_id": k, **v} for k, v in runs.items()
           if cwd is None or _norm(v.get("cwd", "")) == _norm(cwd)]
    return sorted(out, key=lambda r: r.get("t0", 0), reverse=True)


def resolve(run_id: str | None, cwd: str | None = None) -> str:
    """The run a command means: the one named, else the single open run in this folder."""
    if run_id:
        return run_id
    runs = open_runs(cwd or os.getcwd())
    if len(runs) == 1:
        return runs[0]["run_id"]
    if not runs:
        raise Refused("no open run", "no run is open in this folder",
                      "start one with `orch start --task \"...\"`")
    raise Refused("which run?", "%d runs are open here: %s"
                  % (len(runs), ", ".join(r["run_id"] for r in runs)), "pass --run <id>")


def _refuse(run_id: str, step: str, node: str | None, rule: str, why: str, fix: str):
    """Every refusal is a row: the runs where the runtime said no are training data too."""
    ledger.write("orch_refused", run_id, node, step=step, rule=rule, why=why, fix=fix,
                 counted_by="runtime")
    # The caller may hold an unsaved, modified copy: record on the stored state only, under its lock.
    if store.read(run_id).get("orch"):
        ev = _event(step, False, node, rule, why)

        def put(state):
            o = state.get("orch")
            if o:
                o["events"] = ((o.get("events") or []) + [ev])[-EVENTS_MAX:]
                _feed(run_id, o.get("session"), ev, "refusal")
            return state
        store.update(run_id, put)
    raise Refused(rule, why, fix)


def _sha(path: pathlib.Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


_PATHISH = re.compile(r"""[A-Za-z]:[\\/][^\s"'`<>|;&()]+|/[^\s"'`<>|;&()]+|[\w.\-]+(?:[\\/][\w.\-]+)+|[\w.\-]+\.(?:py|sh|bash|js|mjs|ps1|json|txt)""")


def gate_files(script: pathlib.Path, repo: str) -> list[pathlib.Path]:
    """Files the gate script names that exist OUTSIDE the repo: its helpers.

    Found 2026-11-22, by the orchestrator doing it: the runtime fingerprinted only the gate
    script, so a helper the script calls could be edited after the freeze and nothing
    refused. Files inside the repo are left out on purpose: they are the work being gated
    and are meant to change. A path the script builds at run time cannot be seen here.
    """
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    root, found = _norm(repo), {}
    for tok in _PATHISH.findall(text):
        tok = tok.rstrip(".,:")
        m = re.match(r"^/([A-Za-z])/(.*)$", tok)            # Git Bash spells C:\x as /c/x
        cands = [pathlib.Path("%s:/%s" % (m.group(1), m.group(2)))] if m else [pathlib.Path(tok)]
        if not cands[0].is_absolute():
            cands = [script.parent / tok]
        for c in cands:
            try:
                r = c.resolve()
                if r.is_file() and r != script.resolve() and not _norm(str(r)).startswith(root + os.sep):
                    found[_norm(str(r))] = r
            except OSError:
                continue
    return [found[k] for k in sorted(found)]


def gate_fingerprint(script: pathlib.Path, repo: str) -> str | None:
    """One hash over the gate script and every helper it names. None when the script is gone."""
    base = _sha(script)
    if base is None:
        return None
    h = hashlib.sha256(base.encode())
    for f in gate_files(script, repo):
        h.update(b"\0" + _norm(str(f)).encode("utf-8", "replace") + b"\0" + (_sha(f) or "gone").encode())
    return h.hexdigest()


def _gate_now(st: dict) -> str | None:
    """The fingerprint to compare with the one taken at freeze, by the rule that run was frozen under."""
    script = pathlib.Path(st["plan"]["gate_script"])
    return gate_fingerprint(script, st["cwd"]) if st.get("gate_fp") == 2 else _sha(script)


def _sh(cmd: str, cwd: str, timeout: int) -> tuple[int, str]:
    """Run a check the way the session would type it: through bash when there is one."""
    bash = shutil.which("bash")
    argv = [bash, "-c", cmd] if bash else cmd
    # Output goes to a file, not a pipe: a server the check started and left running keeps
    # an inherited pipe open forever, and reading it hung whole bench runs for 12 hours.
    with tempfile.TemporaryFile() as out:
        try:
            p = subprocess.Popen(argv, cwd=cwd, shell=not bash, stdout=out, stderr=subprocess.STDOUT,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            return 127, str(e)
        try:
            code = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(p.pid)
            code = 124
        _kill_under(cwd)
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
        return code, text + ("\ntimed out after %ds" % timeout if code == 124 else "")


def _kill_tree(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _kill_under(cwd: str) -> None:
    """Stop leftover processes whose executable lives inside the checked tree (built servers,
    build scripts). They outlive the check, lock its files and make the next reset fail."""
    if sys.platform != "win32":
        return  # shortcut: Windows only, where the hang was seen; add a /proc walk if it shows up elsewhere
    root = os.path.abspath(cwd).replace("'", "''")
    ps = ("Get-Process | ? { $_.Path -and $_.Path.StartsWith('%s', 'OrdinalIgnoreCase') } "
          "| Stop-Process -Force -ErrorAction SilentlyContinue" % root)
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


# ---------------------------------------------------------------- start

def start(cwd: str, task: str, run_id: str | None = None, skill: str = SKILL,
          skill_version: str = SKILL_VERSION, orchestrator_model: str | None = None) -> dict:
    if not (task or "").strip():
        raise Refused("run_start", "a run needs a task summary", "pass --task \"...\"")
    if not run_id:
        slug = re.sub(r"[^a-z0-9]+", "-", task.lower()).strip("-")[:32] or "run"
        run_id = "orch-%s-%s" % (datetime.datetime.now().strftime("%Y%m%d-%H%M%S"), slug)
    elif not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise Refused("run_start", "run id %r is not allowed" % run_id,
                      "use 1 to 128 of letters, digits and . _ : -")
    if store.read(run_id).get("orch"):
        raise Refused("run_start", "run %r already exists" % run_id, "pick another --run id")
    st = {"run_id": run_id, "state": "STARTED", "cwd": str(pathlib.Path(cwd).resolve()),
          "task": task, "t0": time.time(), "plan": None, "workers": {}, "landed": [],
          "baselines": {}, "accepted_scope": {}, "gate": None, "repairs": [],
          "orchestrator_model": orchestrator_model,
          # Set by the caller when it wants runs grouped by session; otherwise None.
          "session": os.environ.get("ORCH_SESSION_ID") or None, "close_status": None}
    _save(run_id, st, _event("start", True, None, None, "run started: %s" % task.strip()))
    ledger.write("run_start", run_id, None, skill=skill, skill_version=skill_version,
                 cwd=st["cwd"].replace("\\", "/"), task_summary=task,
                 orchestrator_model=orchestrator_model, counted_by="runtime")
    return {"run_id": run_id, "state": "STARTED", "next": _next(st)}


# ---------------------------------------------------------------- freeze

def scale_verdict(counts: dict, nodes: list[dict]) -> dict:
    """The scale gate, computed. SWARM if any line is crossed; SOLO otherwise."""
    sites, files = int(counts.get("sites") or 0), int(counts.get("files") or 0)
    read_k, n = float(counts.get("read_k") or 0), len(nodes)
    cheap = sum(1 for x in nodes if x.get("risk") in ("workhorse", "mundane"))
    reasons, boundary = [], True
    if sites >= 25:
        reasons.append("sites=%d >= 25" % sites)
        boundary &= sites == 25
    if files >= 12:
        reasons.append("files=%d >= 12" % files)
        boundary &= files == 12
    if n >= 12 and cheap / n >= 0.4:
        reasons.append("nodes=%d >= 12 with %d%% workhorse+mundane" % (n, round(100 * cheap / n)))
        boundary &= n == 12
    if read_k >= 150:
        reasons.append("read=%dK >= 150K" % read_k)
        boundary = False
    if counts.get("pressure"):
        reasons.append("premium-token pressure flagged")
        boundary = False
    mix = "/".join(str(sum(1 for x in nodes if x.get("risk") == r)) for r in RISKS)
    verdict = "SWARM" if reasons else "SOLO"
    return {"verdict": verdict, "reasons": reasons, "tiebreak_solo_ok": bool(reasons) and boundary,
            "line": "GATE: %s - sites=%d files=%d read~%dK nodes=%d mix=%s"
                    % (verdict, sites, files, read_k, n, mix)}


def _overlap(a: str, b: str) -> bool:
    a, b = a.replace("\\", "/").rstrip("/"), b.replace("\\", "/").rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _check_plan(plan: dict, repo: str) -> tuple[list[tuple[str, str, str]], list[str], dict]:
    """(problems, warnings, facts). Each problem is (rule, why, fix)."""
    bad, warn = [], []
    nodes = plan.get("nodes") or []
    workers = plan.get("workers") or []
    batches = plan.get("batches") or []
    by_node = {n.get("id"): n for n in nodes}
    by_worker = {w.get("id"): w for w in workers}

    if not nodes:
        bad.append(("inventory", "the plan lists no nodes", "list every deliverable under \"nodes\" with a risk"))
    for n in nodes:
        if n.get("risk") not in RISKS:
            bad.append(("inventory", "node %s has risk %r" % (n.get("id"), n.get("risk")),
                        "label it critical, workhorse or mundane"))

    sv = scale_verdict(plan.get("counts") or {}, nodes)
    mode = (plan.get("mode") or "").upper()
    if mode not in ("SOLO", "SWARM"):
        bad.append(("scale gate", "mode is %r" % plan.get("mode"), "set \"mode\" to SOLO or SWARM"))
    elif mode != sv["verdict"] and not (mode == "SOLO" and sv["tiebreak_solo_ok"]):
        bad.append(("scale gate", "the plan says %s but the counts say %s (%s)"
                    % (mode, sv["verdict"], "; ".join(sv["reasons"]) or "below every SWARM line"),
                    "obey the computed verdict, or correct the counts if they were mis-counted"))

    owned_nodes: dict[str, str] = {}
    for w in workers:
        wid, lane = w.get("id"), w.get("lane")
        if lane not in LANES:
            bad.append(("lanes", "worker %s has lane %r" % (wid, lane), "use one of %s" % ", ".join(LANES)))
            continue
        if w.get("read_only") and (w.get("files") or lane == "apply"):
            bad.append(("read-only workers", "read-only worker %s lists files or is on the apply lane" % wid,
                        "a read-only worker changes nothing: no \"files\", and a self or model lane"))
        if not w.get("files") and not w.get("review") and not w.get("read_only"):
            bad.append(("owned files", "worker %s owns no files" % wid,
                        "give it an exact \"files\" list, or mark it \"read_only\": true if it changes nothing"))
        if w.get("review") and lane not in MODEL_LANES:
            bad.append(("review workers", "review worker %s is on lane %r" % (wid, lane),
                        "a review is a read-only model worker: haiku, sonnet or opus"))
        if not (w.get("check") or "").strip() and not w.get("review"):
            bad.append(("worker check", "worker %s has no check command" % wid,
                        "give it a \"check\": the runtime runs it at landing, not the worker"))
        wn = []
        for nid in w.get("nodes") or []:
            if nid not in by_node:
                bad.append(("plan", "worker %s names unknown node %s" % (wid, nid), "add the node or fix the id"))
            elif nid in owned_nodes:
                bad.append(("plan", "node %s is in both %s and %s" % (nid, owned_nodes[nid], wid),
                            "one node, one worker"))
            else:
                owned_nodes[nid] = wid
                wn.append(by_node[nid])
        risks = {n.get("risk") for n in wn}
        if any(n.get("destructive") for n in wn) and (lane != "opus" or not w.get("plan_only")):
            bad.append(("destructive interlock", "worker %s holds a destructive node" % wid,
                        "route it to opus with \"plan_only\": true; it returns a plan and rollback, it does not execute"))
        if lane == "apply":
            if any(not n.get("diffable") for n in wn):
                bad.append(("apply-tier", "worker %s is on the apply lane with a non-diffable node" % wid,
                            "generative work is never faked as a diff; give it a model lane"))
            if not w.get("blocks") or not pathlib.Path(w["blocks"]).is_file():
                bad.append(("apply-tier", "worker %s has no blocks file on disk" % wid,
                            "compute the SEARCH/REPLACE blocks to a file and name it in \"blocks\""))
        elif lane == "self":
            if mode == "SWARM":
                bad.append(("the mandate", "worker %s is the session itself on a SWARM run" % wid,
                            "dispatch generative work to a model lane; the session does not implement on SWARM"))
        else:
            if len(risks) > 1:
                bad.append(("lanes", "worker %s mixes %s nodes" % (wid, " and ".join(sorted(risks))),
                            "group within a lane, never across; split the worker"))
            if lane == "local":
                admit = local.config().get("admit") or {}
                for rk in sorted(risks - {None}):
                    if not admit.get(rk):
                        bad.append(("lanes", "worker %s runs %s work on the local lane" % (wid, rk),
                                    "local.json admits it only for %s; that list is set from measured results"
                                    % (", ".join(k for k, v in admit.items() if v) or "nothing")))
                for n in wn:
                    # Fail closed: critical work must SAY it is not sensitive; silence is not a no.
                    if n.get("destructive") or n.get("sensitive") or (
                            n.get("risk") == "critical" and n.get("sensitive") is not False):
                        bad.append(("lanes", "worker %s puts node %s on the local lane without clearing it as not sensitive"
                                    % (wid, n.get("id")),
                                    "auth, money, concurrency, migrations and destructive work go to opus; for any other "
                                    "critical node with a solid check, set \"sensitive\": false"))
            elif "critical" in risks and lane != "opus":
                pinned = all(n.get("pinned") and not n.get("destructive") and not n.get("sensitive")
                             for n in wn if n.get("risk") == "critical")
                if not (lane == "sonnet" and pinned):
                    bad.append(("lanes", "worker %s runs critical work on %s" % (wid, lane),
                                "use opus; sonnet only when every critical node is \"pinned\" by the spec "
                                "and is not auth, money, concurrency or destructive"))
            if lane != "local" and risks == {"mundane"} and lane != "haiku" and not (w.get("trap") or "").strip():
                bad.append(("lanes", "worker %s is all mundane but runs on %s" % (wid, lane),
                            "run it on haiku, or name the trap in its own files under \"trap\""))
            if risks == {"workhorse"} and lane == "opus" and not (w.get("trap") or "").strip():
                bad.append(("lanes", "worker %s is workhorse work on opus" % wid,
                            "run it on sonnet, or name the reason under \"trap\""))
            if any(n.get("diffable") for n in wn):
                warn.append("worker %s carries a diffable node on a model lane; the apply lane needs no model" % wid)
    for nid in by_node:
        if nid not in owned_nodes:
            bad.append(("plan", "node %s belongs to no worker" % nid, "assign it"))

    seen: dict[str, int] = {}
    for i, batch in enumerate(batches):
        for wid in batch:
            if wid not in by_worker:
                bad.append(("batches", "batch %d names unknown worker %s" % (i + 1, wid), "fix the id"))
            elif wid in seen:
                bad.append(("batches", "worker %s is in two batches" % wid, "one batch per worker"))
            else:
                seen[wid] = i
        ws = [by_worker[w] for w in batch if w in by_worker]
        for a in range(len(ws)):
            for b in range(a + 1, len(ws)):
                for fa in ws[a].get("files") or []:
                    for fb in ws[b].get("files") or []:
                        if _overlap(fa, fb):
                            bad.append(("one writer per file", "%s and %s both own %s in batch %d"
                                        % (ws[a]["id"], ws[b]["id"], fa, i + 1),
                                        "merge them or move one to a later batch"))
    for w in workers:
        if w.get("id") not in seen:
            bad.append(("batches", "worker %s is in no batch" % w.get("id"), "add it to \"batches\""))
        for dep in w.get("deps") or []:
            if dep in seen and w.get("id") in seen and seen[dep] >= seen[w["id"]]:
                bad.append(("batches", "%s depends on %s but does not run after it" % (w["id"], dep),
                            "put the dependency in an earlier batch"))

    gate = pathlib.Path(plan.get("gate_script") or "")
    gate_sha = gate_fingerprint(gate, repo) if plan.get("gate_script") else None
    if not gate_sha:
        bad.append(("the gate", "no gate script on disk (%r)" % plan.get("gate_script"),
                    "write your own gate script outside the repo and name it in \"gate_script\""))
    elif _norm(str(gate)).startswith(_norm(repo) + os.sep):
        bad.append(("nothing non-product in the repo", "the gate script is inside the repo",
                    "move it to a scratch folder outside the repo"))

    pre_sha = None
    if any(w.get("lane") in WORKER_LANES for w in workers):
        pre = pathlib.Path(plan.get("preamble") or "")
        pre_sha = _sha(pre) if plan.get("preamble") else None
        if not pre_sha:
            bad.append(("shared preamble", "model workers need one shared preamble file",
                        "write the preamble once and name it in \"preamble\"; the runtime prepends it to every card"))

    decl, cons = plan.get("interfaces_declared") or [], plan.get("interfaces_consumed") or []
    for e in decl + cons:
        if not isinstance(e, dict) or e.get("kind") not in IFACE_KINDS or not e.get("name"):
            bad.append(("interfaces", "interface entry %r is not {kind, name, path}" % (e,),
                        "kind is one of %s" % ", ".join(IFACE_KINDS)))
    made = {(e.get("kind"), e.get("name")) for e in decl if isinstance(e, dict)}
    absent = [e for e in cons if isinstance(e, dict) and (e.get("kind"), e.get("name")) not in made
              and not (e.get("path") and pathlib.Path(repo, e["path"]).exists())]
    if absent:
        warn.append("consumed but neither on disk nor declared: %s"
                    % ", ".join("%s %s" % (e.get("kind"), e.get("name")) for e in absent))
    return bad, warn, {"scale": sv, "gate_sha": gate_sha, "preamble_sha": pre_sha,
                       "absent": absent, "seen": seen}


def freeze(run_id: str, plan: dict) -> dict:
    st = _load(run_id)
    if st["state"] not in ("STARTED", "FROZEN") or any(st["workers"].values()):
        _refuse(run_id, "freeze", None, "plan freeze", "run is %s with work already dispatched" % st["state"],
                "a frozen plan with dispatched work is not re-planned; close this run and start another")
    bad, warn, facts = _check_plan(plan, st["cwd"])
    if bad:
        rule, why, fix = bad[0]
        more = "" if len(bad) == 1 else " (+%d more: %s)" % (len(bad) - 1, "; ".join(b[1] for b in bad[1:6]))
        _refuse(run_id, "freeze", None, rule, why + more, fix)
    nodes, workers = plan["nodes"], plan["workers"]
    lanes = {}
    for w in workers:
        lanes[w["lane"]] = lanes.get(w["lane"], 0) + 1
    edges = [[d, w["id"]] for w in workers for d in (w.get("deps") or [])]
    st.update(state="FROZEN", plan=plan, gate_sha=facts["gate_sha"], gate_fp=2, preamble_sha=facts["preamble_sha"],
              workers={w["id"]: {} for w in workers}, landed=[])
    _save(run_id, st, _event("freeze", True, None, None, "plan frozen: %s, %d workers in %d batches"
                             % (plan["mode"].upper(), len(workers), len(plan["batches"]))))
    ledger.write(
        "plan", run_id, None, path=plan["mode"].upper(), scale_gate_reason=facts["scale"]["line"],
        node_count=len(nodes), lanes_planned=lanes, efforts_planned=plan.get("efforts") or {},
        edges=edges, max_depth=len(plan["batches"]) - 1,
        interfaces_declared=plan.get("interfaces_declared") or [],
        interfaces_consumed=plan.get("interfaces_consumed") or [],
        interfaces_absent_at_dispatch=facts["absent"],
        diffable_sites=sum(int(n.get("sites") or 1) for n in nodes if n.get("diffable")),
        generative_sites=sum(int(n.get("sites") or 1) for n in nodes if not n.get("diffable")),
        apply_tier_nodes=[n for w in workers if w["lane"] == "apply" for n in w.get("nodes") or []],
        gate_script_sha256=facts["gate_sha"], preamble_sha256=facts["preamble_sha"],
        gate_files=[str(f).replace("\\", "/") for f in gate_files(pathlib.Path(plan["gate_script"]), st["cwd"])],
        warnings=warn, counted_by="runtime")
    return {"run_id": run_id, "state": "FROZEN", "gate_line": facts["scale"]["line"],
            "workers": len(workers), "batches": len(plan["batches"]), "warnings": warn,
            "next": _next(st)}


# ---------------------------------------------------------------- dispatch

def _worker(st: dict, wid: str) -> dict:
    for w in st["plan"]["workers"]:
        if w["id"] == wid:
            return w
    raise KeyError(wid)


def _batch_of(st: dict, wid: str) -> int:
    for i, b in enumerate(st["plan"]["batches"]):
        if wid in b:
            return i
    return -1


def _find_applier(repo: str) -> str | None:
    for p in (os.environ.get("ORCH_APPLY_BLOCKS"),
              # beside this package, which is where a plugin install puts it
              os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "orch-apply", "apply_blocks.py"),
              os.path.expanduser(os.path.join("~", ".claude", "tools", "orch-apply", "apply_blocks.py")),
              os.path.join(repo, "tools", "clean", "apply_blocks.py")):
        if p and os.path.isfile(p):
            return p
    return None


def dispatch(run_id: str, wid: str, card: str = "", effort: str = "low", lane_reason: str = "",
             author_model: str | None = None, delta: bool = False) -> dict:
    st = _load(run_id)
    if st["state"] != "FROZEN":
        _refuse(run_id, "dispatch", wid, "plan before work", "run is %s" % st["state"],
                "freeze a plan first" if st["state"] == "STARTED" else "this run is past dispatching")
    if wid not in st["workers"]:
        _refuse(run_id, "dispatch", wid, "plan-as-data", "worker %s is not in the frozen plan" % wid,
                "only planned workers are dispatched: %s" % ", ".join(st["workers"]))
    w, rec, b = _worker(st, wid), st["workers"][wid], _batch_of(st, wid)
    if any(i not in st["landed"] for i in range(b)):
        _refuse(run_id, "dispatch", wid, "batch order", "batch %d has not landed yet" % b,
                "land the earlier batch first: `orch land`")
    if rec.get("status") in ("DISPATCHED", "REPORTED"):
        _refuse(run_id, "dispatch", wid, "one attempt at a time", "%s is already out (%s)" % (wid, rec["status"]),
                "record its report and land the batch before retrying")
    if rec.get("status") == "DONE":
        _refuse(run_id, "dispatch", wid, "done is done", "%s already landed" % wid,
                "if the gate blames it, `orch reopen %s --reason ...`" % wid)
    lane = w["lane"]
    if delta and (lane not in MODEL_LANES or rec.get("status") not in ("FAILED", "BLOCKED")):
        _refuse(run_id, "dispatch", wid, "delta resumes", "%s cannot be resumed with a delta (%s on %s)"
                % (wid, rec.get("status") or "never dispatched", lane),
                "a delta goes only to a model worker that already ran and came back FAILED or BLOCKED")
    if lane != "apply":
        if effort not in EFFORTS:
            _refuse(run_id, "dispatch", wid, "effort", "effort is %r" % effort,
                    "effort is the effort alone: one of %s" % ", ".join(EFFORTS))
        if not (lane_reason or "").strip():
            _refuse(run_id, "dispatch", wid, "lane reason", "no lane reason given",
                    "write the clause that decided the lane, not the tier name")
        if not (card or "").strip():
            _refuse(run_id, "dispatch", wid, "cards are files", "no card text", "pass the card body with --card")
    try:
        got = ladder.attempt(run_id, wid, lane=lane, retry_mode="initial" if not rec.get("attempts")
                             else "resume_delta" if delta else "respawn")
    except ladder.LadderExhausted as e:
        rec["status"] = "LADDER_EXHAUSTED"
        _save(run_id, st)
        ledger.write("outcome", run_id, wid, status="LADDER_EXHAUSTED", blocked_question=None, blocked_cause=None,
                     brief_defect=None, attempts=e.attempts - 1, escalated_to=rec.get("lane_used"),
                     files_touched=None, scope_violation=None, node_check_cmd=w.get("check"),
                     node_check_exit=rec.get("check_exit"), wall_ms=None, counted_by="runtime")
        _refuse(run_id, "dispatch", wid, "three attempts, then a person",
                "%s has used its three attempts" % wid,
                "repair the minimal failing diff yourself and record it with `orch repair %s --note ...`, "
                "or put the decision to the person with `orch close --status HALTED_FOR_DECISION`" % wid)
    n = got["attempt"]
    # Attempt 2 is the same lane with the evidence; attempt 3 goes one lane up.
    # A delta resumes the SAME worker with its context, so it cannot change lane.
    use = (rec.get("lane_used") or lane) if delta else (
        ladder.escalate(lane) if (n == 3 and lane in WORKER_LANES) else lane)
    fallback = None
    if use == "local" and not delta:
        ok, why = local.available(local.config())
        if not ok:                       # availability decides, not the plan: an outage is not a failed attempt
            risk = {n["id"]: n.get("risk") for n in st["plan"]["nodes"]}
            fallback, use = why, "opus" if any(risk.get(x) == "critical" for x in w.get("nodes") or []) else "sonnet"

    if b not in [int(k) for k in st["baselines"]]:
        st["baselines"][str(b)] = scope.snapshot(st["cwd"])

    if lane == "apply":
        text = pathlib.Path(w["blocks"]).read_text(encoding="utf-8", errors="replace")
    elif delta:
        text = card                     # the worker kept its context: it gets the delta alone
    elif lane in WORKER_LANES:
        pre = pathlib.Path(st["plan"]["preamble"])
        if _sha(pre) != st["preamble_sha"]:
            _refuse(run_id, "dispatch", wid, "one shared preamble", "the preamble changed after the plan froze",
                    "restore it; every card of a run carries the byte-identical preamble")
        text = cards.normalise(pre.read_text(encoding="utf-8")).rstrip("\n") + "\n\n" + card
    else:
        text = card
    c = cards.write(run_id, wid, text, attempt=n, is_delta=delta)
    if not c.get("verified"):
        _refuse(run_id, "dispatch", wid, "cards are files", "the card could not be written and verified (%s)"
                % c.get("error", "hash mismatch"), "fix the artifacts folder (<ORCH_HOME>/artifacts) and retry")
    st["replan_pending"] = False
    rec.update(status="DISPATCHED", attempts=n, lane_used=use, card_path=c["path"], card_sha=c["sha256"],
               t_dispatch=time.time(), t_report=None, report=None, check_exit=None,
               session_id=rec.get("session_id") if delta else None)
    _save(run_id, st, _event("dispatch", True, wid, None, "%s attempt %d on %s%s"
                             % (wid, n, "apply" if lane == "apply" else "the session" if lane == "self" else use,
                                " (delta)" if delta else "")))
    ledger.write("dispatch", run_id, wid, worker="self" if lane == "self" else wid, phase="batch-%d" % (b + 1),
                 lane="none" if lane in ("self", "apply") else use, effort=None if lane == "apply" else effort,
                 lane_reason=(lane_reason or ("deterministic apply-tier" if lane == "apply" else None))
                 + (" [local unavailable: %s; fell back to %s]" % (fallback, use) if fallback else ""),
                 brief_path=c["path"].replace("\\", "/"), brief_sha256=c["sha256"],
                 brief_author_model=author_model or st.get("orchestrator_model"),
                 files_owned=w.get("files") or [], review=bool(w.get("review")), spec_sections=w.get("spec"), diffable=lane == "apply",
                 retry_mode=c.get("retry_mode"), pred=None, attempt=n, nodes=w.get("nodes"),
                 orchestrator_model=st.get("orchestrator_model"), counted_by="runtime")
    out = {"run_id": run_id, "worker": wid, "attempt": n, "lane": use, "card_path": c["path"],
           "card_sha256": c["sha256"]}
    if lane == "apply":
        out["apply"] = _apply(run_id, st, wid, w)
    elif use == "local":
        out["local"] = {"run": local.config().get("runner") or "orch run-local %s" % wid}
    if fallback:
        out["fallback"] = "local unavailable (%s); dispatched on %s" % (fallback, use)
    if use in MODEL_LANES and lane != "apply":
        out["model"] = use
        out["description"] = "%s %s" % (wid, " ".join(w.get("nodes") or []))
        # The identity a non-Agent worker (a headless task) must carry, so its
        # reads and requests join this dispatch row.
        out["orch_env"] = {"ORCH_RUN": run_id, "ORCH_NODE": wid,
                           "ORCH_BRIEF_SHA256": c["sha256"]}
        out["prompt"] = ("Your brief is the file %s . Read it completely and follow it exactly. "
                         "Report in the format it specifies." % c["path"].replace("\\", "/"))
    out["next"] = _next(_load(run_id))
    return out


def _apply(run_id: str, st: dict, wid: str, w: dict) -> dict:
    """The apply lane has no model: the one applier runs, atomically, and that is the report."""
    tool = _find_applier(st["cwd"])
    if not tool:
        code, out = 127, "no apply_blocks.py found"
    else:
        try:
            p = subprocess.run([sys.executable, tool, "--atomic", w["blocks"], "--root", st["cwd"]],
                               capture_output=True, text=True, timeout=CHECK_TIMEOUT_S,
                               encoding="utf-8", errors="replace",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            code, out = p.returncode, (p.stdout or "") + (p.stderr or "")
        except (OSError, subprocess.TimeoutExpired) as e:
            code, out = 127, str(e)
    rec = st["workers"][wid]
    rec.update(status="REPORTED", t_report=time.time(),
               report={"status": "DONE" if code == 0 else "BLOCKED", "question": None if code == 0
                       else "apply residue: " + out.strip()[-400:], "blocked_cause": None if code == 0 else "brief",
                       "notes": out.strip()[-400:], "reads": {}, "reads_why": {}, "files": w["files"]})
    _save(run_id, st, _event("report", True, wid, None, "%s applied, exit %d" % (wid, code)))
    ledger.write("apply_blocks", run_id, wid, exit=code, tail=out.strip()[-800:], applier=tool, atomic=True,
                 counted_by="runtime")
    return {"exit": code, "clean": code == 0, "tail": out.strip()[-800:]}


# ---------------------------------------------------------------- report

_STATUS = re.compile(r"^\s*STATUS:\s*(DONE|BLOCKED)\s*(?:\((.*)\))?\s*$", re.M | re.S)


def parse_report(text: str) -> dict | None:
    """The preamble's report format. None when there is no STATUS line to read."""
    m = re.search(r"^\s*STATUS:\s*(DONE|BLOCKED)\b(.*)$", text or "", re.M)
    if not m:
        return None
    q = m.group(2).strip()
    q = q[1:-1].strip() if q.startswith("(") and q.endswith(")") else q.lstrip(":(- ").rstrip(")")

    def line(key):
        mm = re.search(r"^\s*%s:\s*(.*)$" % key, text, re.M)
        return mm.group(1).strip() if mm else None
    reads, why = {}, {}
    for part in re.split(r"[;\n]", line("READS") or ""):
        mm = re.match(r"\s*(.+?)\s*=\s*(used|unused)\b\s*(?:\((.*?)\))?", part)
        if mm:
            reads[mm.group(1)] = mm.group(2)
            if mm.group(3):
                why[mm.group(1)] = mm.group(3)
    return {"status": m.group(1), "question": q or None, "files": line("FILES"), "check": line("CHECK"),
            "notes": line("NOTES"), "reads": reads, "reads_why": why}


def report(run_id: str, wid: str, text: str, blocked_cause: str | None = None,
           brief_defect: dict | None = None, usage: dict | None = None) -> dict:
    st = _load(run_id)
    rec = st["workers"].get(wid)
    if rec is None or rec.get("status") != "DISPATCHED":
        _refuse(run_id, "report", wid, "reports follow dispatches",
                "%s is %s" % (wid, (rec or {}).get("status") or "not dispatched"),
                "dispatch it first; a report with no dispatch row pairs with nothing")
    r = parse_report(text)
    if r is None:
        _refuse(run_id, "report", wid, "report format", "no `STATUS: DONE | BLOCKED(<question>)` line",
                "ask the worker to report in the preamble's format; do not paraphrase it yourself")
    if r["status"] == "BLOCKED" and blocked_cause not in BLOCKED_CAUSES:
        _refuse(run_id, "report", wid, "blocked cause", "a BLOCKED report needs a cause",
                "pass --blocked-cause %s" % "|".join(BLOCKED_CAUSES))
    r["blocked_cause"] = blocked_cause if r["status"] == "BLOCKED" else None
    r["brief_defect"] = brief_defect
    rec.update(status="REPORTED", report=r, t_report=time.time())
    # Per-worker cost, every lane. wall_ms is the runtime's own clock (dispatch -> report); token
    # counts come from the worker's usage when someone supplied it, and stay null otherwise.
    u = dict(usage or {})
    ledger.write("worker_usage", run_id, wid, lane=rec.get("lane_used"), attempt=rec.get("attempts"),
                 wall_ms=int((rec["t_report"] - rec["t_dispatch"]) * 1000) if rec.get("t_dispatch") else None,
                 tokens_in=u.pop("tokens_in", None), tokens_out=u.pop("tokens_out", None),
                 model=u.pop("model", None), usage_source=u.pop("source", None) if usage else "none",
                 extra=u or None, counted_by="runtime")
    _save(run_id, st, _event("report", True, wid, None, "%s reported %s%s"
                             % (wid, r["status"], ": " + r["question"] if r["status"] == "BLOCKED"
                                and r.get("question") else "")))
    return {"run_id": run_id, "worker": wid, "claimed": r["status"], "next": _next(st)}


def run_local(run_id: str, wid: str, override: dict | None = None) -> dict:
    """Run a dispatched local-lane worker here, then record its report with measured usage."""
    st = _load(run_id)
    rec = st["workers"].get(wid) or {}
    if rec.get("status") != "DISPATCHED" or rec.get("lane_used") != "local":
        _refuse(run_id, "run-local", wid, "local lane", "%s is %s on %s" % (wid, rec.get("status"), rec.get("lane_used")),
                "dispatch it first; only a worker dispatched on the local lane runs here")
    cfg = local.config(override)
    w = _worker(st, wid)
    card = pathlib.Path(rec["card_path"]).read_text(encoding="utf-8")
    ctx = cfg.get("context", "outline")
    if ctx == "outline":  # read from the worktree before the worker runs: pre-task state, earlier batches included
        card += local.outline(local.disk_reader(st["cwd"]), w.get("files") or [])
    res = local.run_worker(card, st["cwd"], w.get("files") or [], w.get("check") or "true", cfg, _sh,
                           CHECK_TIMEOUT_S, log=lambda row: ledger.write(
                               "local_call", run_id, wid, model=cfg["model"], counted_by="runtime", **row))
    r = parse_report(res["report"])
    out = report(run_id, wid, res["report"] if r else "STATUS: BLOCKED(no STATUS line in the local report)\n" + res["report"],
                 blocked_cause="brief" if (not r or r["status"] == "BLOCKED") else None,
                 usage={"tokens_in": res["prompt_tokens"], "tokens_out": res["completion_tokens"],
                        "model": res["model"], "source": "endpoint-usage", "turns": res["turns"],
                        "model_ms": res["model_ms"], "stop": res["stop"], "check_runs": res["check_runs"],
                        "context": local.OUTLINE_VERSION if ctx == "outline" else ctx})
    out["local"] = {k: res[k] for k in ("stop", "turns", "prompt_tokens", "completion_tokens", "model_ms", "wall_ms")}
    out["local"]["context"] = local.OUTLINE_VERSION if ctx == "outline" else ctx
    return out


# ---------------------------------------------------------------- land

def _current_batch(st: dict) -> int | None:
    for i in range(len(st["plan"]["batches"])):
        if i not in st["landed"]:
            return i
    return None


def land(run_id: str, accept_scope: dict | None = None) -> dict:
    st = _load(run_id)
    if st["state"] != "FROZEN":
        _refuse(run_id, "land", None, "landing", "run is %s" % st["state"], "there is no batch to land")
    b = _current_batch(st)
    if b is None:
        _refuse(run_id, "land", None, "landing", "every batch has landed", "run the gate: `orch gate`")
    batch = st["plan"]["batches"][b]
    out_still = [w for w in batch if st["workers"][w].get("status") in (None, "DISPATCHED")]
    if out_still:
        _refuse(run_id, "land", None, "land the whole batch",
                "batch %d is not all back: %s" % (b + 1, ", ".join(
                    "%s (%s)" % (w, st["workers"][w].get("status") or "not dispatched") for w in out_still)),
                "dispatch and report every worker of the batch first; to judge one that has reported while "
                "the others run, `orch land --only <W>`")
    again = [w for w in batch if st["workers"][w].get("status") in ("FAILED", "BLOCKED")]
    if again:
        # Found in the log, 2026-11-23: a session with one FAILED worker was told to "land the whole
        # batch" twice. The batch was back; the worker needed another attempt.
        w0 = again[0]
        _refuse(run_id, "land", None, "retry before landing",
                "%s" % ", ".join("%s %s" % (w, "failed its check" if st["workers"][w]["status"] == "FAILED"
                                             else "is blocked on a question") for w in again),
                "dispatch %s again with the evidence in its card (attempt %d of 3); or record your own fix "
                "with `orch repair %s --note ...`; or close HALTED_FOR_DECISION"
                % (w0, st["workers"][w0].get("attempts", 0) + 1, w0))
    for path, reason in (accept_scope or {}).items():
        st["accepted_scope"][path] = reason

    owned = [f for i in range(b + 1) for w in st["plan"]["batches"][i]
             for f in _worker(st, w).get("files") or []]
    sw = scope.sweep(st["cwd"], owned + list(st["accepted_scope"]), before=st["baselines"].get(str(b)))
    scope.record(run_id, None, st["cwd"], sw)
    violations = sw["violations"] if sw.get("observable") else None

    results = []
    for wid in batch:
        rec, w = st["workers"][wid], _worker(st, wid)
        if rec.get("status") != "REPORTED":
            results.append({"worker": wid, "status": rec.get("status"), "check_exit": rec.get("check_exit")})
            continue
        r = rec["report"]
        code, tail = None, ""
        if r["status"] == "BLOCKED":
            status = "BLOCKED"
        elif w.get("review"):
            status = "DONE"            # a review changes nothing and gates nothing; its check stays null
        else:
            code, tail = _sh(w["check"], st["cwd"], CHECK_TIMEOUT_S)
            status = "DONE" if code == 0 else "GATE_FAIL"
        rec.update(status={"DONE": "DONE", "BLOCKED": "BLOCKED", "GATE_FAIL": "FAILED"}[status],
                   check_exit=code, check_tail=tail.strip()[-600:])
        rec["touched"] = sorted(p for p in (sw.get("changed") or [])
                                if scope._owned(p, st["cwd"], w.get("files") or []))[:TOUCHED_MAX] \
            if sw.get("observable") else None
        touched = sorted(p for p in (sw.get("changed") or []) if scope._owned(p, st["cwd"], w.get("files") or []))
        ledger.write(
            "outcome", run_id, wid, status=status, blocked_question=r.get("question") if status == "BLOCKED" else None,
            blocked_cause=r.get("blocked_cause"), brief_defect=r.get("brief_defect"), attempts=rec["attempts"],
            escalated_to=rec["lane_used"] if rec["lane_used"] != w["lane"] else None, files_touched=touched,
            scope_violation=None if violations is None else bool(violations), node_check_cmd=w.get("check"),
            node_check_exit=code, review=bool(w.get("review")), reads_verdict=r.get("reads") or None, reads_why=r.get("reads_why") or None,
            wall_ms=int(1000 * (rec.get("t_report", time.time()) - rec.get("t_dispatch", time.time()))),
            report_status=r["status"], report_notes=r.get("notes"), counted_by="runtime")
        results.append({"worker": wid, "status": status, "claimed": r["status"], "check_exit": code,
                        "check_tail": tail.strip()[-600:] if code else "", "question": r.get("question"),
                        "attempts": rec["attempts"]})
    all_done = all(st["workers"][w].get("status") == "DONE" for w in batch)
    landed = all_done and not violations
    if landed:
        st["landed"].append(b)
        detail = "batch %d landed" % (b + 1)
    else:
        why = ["%s %s" % (x["worker"], x["status"]) for x in results if x["status"] != "DONE"]
        if violations:
            why.append("scope violation: " + ", ".join(violations))
        detail = "batch %d not landed: %s" % (b + 1, "; ".join(why))
    _save(run_id, st, _event("land", True, None, None, detail))
    return {"run_id": run_id, "batch": b + 1, "landed": landed, "results": results,
            "scope_observable": bool(sw.get("observable")), "scope_violations": violations or [],
            "revert_plan": scope.propose_revert(st["cwd"], violations)["plan"] if violations else [],
            "next": _next(st)}


def settle(run_id: str, wid: str) -> dict:
    """Judge ONE reported worker now, while the rest of its batch is still out.

    A batch lands as a whole, because the scope sweep needs every writer to be finished. But a
    worker that came back blocked, or that failed its check, had to wait for its slowest sibling
    before it could be retried (measured 2026-11-22: a card contradiction found in 10 seconds sat
    for 8 minutes behind two long workers). Settling runs that worker's check, writes its outcome
    and frees it for another attempt. It lands nothing: the batch still needs `land`.
    """
    st = _load(run_id)
    b = _current_batch(st) if st["state"] == "FROZEN" else None
    rec = st["workers"].get(wid) if st.get("plan") else None
    if b is None or rec is None or wid not in st["plan"]["batches"][b] or rec.get("status") != "REPORTED":
        _refuse(run_id, "settle", wid, "settle",
                "%s is %s" % (wid, "not in the batch that is out" if (rec is None or b is None
                              or wid not in st["plan"]["batches"][b]) else (rec.get("status") or "not dispatched")),
                "only a worker of the batch that is out, whose report is recorded, can be settled")
    w, r = _worker(st, wid), rec["report"]
    code, tail = None, ""
    if r["status"] == "BLOCKED":
        status = "BLOCKED"
    elif w.get("review"):
        status = "DONE"
    else:
        code, tail = _sh(w["check"], st["cwd"], CHECK_TIMEOUT_S)
        status = "DONE" if code == 0 else "GATE_FAIL"
    now = _changed_now(st, b) if str(b) in st["baselines"] else None
    touched = None if now is None else sorted(p for p in now if scope._owned(p, st["cwd"], w.get("files") or []))
    rec.update(status={"DONE": "DONE", "BLOCKED": "BLOCKED", "GATE_FAIL": "FAILED"}[status],
               check_exit=code, check_tail=tail.strip()[-600:],
               touched=None if touched is None else touched[:TOUCHED_MAX])
    ledger.write(
        "outcome", run_id, wid, status=status, blocked_question=r.get("question") if status == "BLOCKED" else None,
        blocked_cause=r.get("blocked_cause"), brief_defect=r.get("brief_defect"), attempts=rec["attempts"],
        escalated_to=rec["lane_used"] if rec["lane_used"] != w["lane"] else None, files_touched=touched,
        scope_violation=None, node_check_cmd=w.get("check"), node_check_exit=code, review=bool(w.get("review")),
        reads_verdict=r.get("reads") or None, reads_why=r.get("reads_why") or None,
        wall_ms=int(1000 * (rec.get("t_report", time.time()) - rec.get("t_dispatch", time.time()))),
        report_status=r["status"], report_notes=r.get("notes"), settled_early=True, counted_by="runtime")
    _save(run_id, st, _event("land", True, wid, None, "%s settled before its batch: %s" % (wid, status)))
    return {"run_id": run_id, "worker": wid, "status": status, "claimed": r["status"], "check_exit": code,
            "check_tail": tail.strip()[-600:] if code else "", "question": r.get("question"),
            "attempts": rec["attempts"], "next": _next(st)}


_SAME = ("lane", "files", "check", "nodes", "review", "read_only", "blocks", "plan_only")


def replan(run_id: str, plan: dict, reason: str) -> dict:
    """The outer loop: the orchestrator rejects its own graph and draws a new one, with the reason.

    `freeze` refuses a second plan once work is out, so a wrong plan used to mean closing the run
    and losing its history. Re-planning keeps the run. A worker that is unchanged in the new plan
    (same lane, files, check and nodes) keeps its state and its attempts; a changed or new worker
    starts over with a fresh three attempts. Batches that are wholly DONE stay landed. Any gate
    result is dropped: a new graph has not been gated.
    """
    st = _load(run_id)
    if st["state"] not in ("FROZEN", "GATED") or not (reason or "").strip():
        _refuse(run_id, "replan", None, "re-plan",
                "run is %s" % st["state"] if st["state"] not in ("FROZEN", "GATED") else "a re-plan needs a reason",
                "re-plan an open run that has a frozen plan, with --reason saying what was wrong with the graph")
    bad, warn, facts = _check_plan(plan, st["cwd"])
    if bad:
        rule, why, fix = bad[0]
        _refuse(run_id, "replan", None, rule, why, fix)
    old = {w["id"]: w for w in st["plan"]["workers"]}
    keep, fresh = {}, []
    for w in plan["workers"]:
        o = old.get(w["id"])
        same = o is not None and all((o.get(k) or None) == (w.get(k) or None) for k in _SAME)
        if same and st["workers"].get(w["id"]):
            keep[w["id"]] = st["workers"][w["id"]]
        else:
            keep[w["id"]] = {}
            fresh.append(w["id"])
    landed = []
    for i, batch in enumerate(plan["batches"]):
        if all(keep[x].get("status") == "DONE" for x in batch):
            landed.append(i)
        else:
            break
    n = len(st.get("replans") or []) + 1
    st.setdefault("replans", []).append({"t": time.time(), "reason": reason.strip()})
    st.update(state="FROZEN", plan=plan, workers=keep, landed=landed, gate=None, gate_sha=facts["gate_sha"],
              gate_fp=2, preamble_sha=facts["preamble_sha"], replan_pending=True,
              baselines={k: v for k, v in st["baselines"].items() if int(k) in landed})

    def forget(state):                    # a changed worker gets a fresh three attempts
        lad = state.get("ladder") or {}
        for wid in fresh:
            lad.pop(wid, None)
        gone = [k for k in lad if k not in keep]
        for k in gone:
            lad.pop(k, None)
        state["ladder"] = lad
        return state
    store.update(run_id, forget)
    _save(run_id, st, _event("replan", True, None, None, "re-planned (%d): %s" % (n, reason.strip())))
    lanes = {}
    for w in plan["workers"]:
        lanes[w["lane"]] = lanes.get(w["lane"], 0) + 1
    ledger.write(
        "plan", run_id, None, path=plan["mode"].upper(), scale_gate_reason=facts["scale"]["line"],
        node_count=len(plan["nodes"]), lanes_planned=lanes, efforts_planned=plan.get("efforts") or {},
        edges=[[d, w["id"]] for w in plan["workers"] for d in (w.get("deps") or [])],
        max_depth=len(plan["batches"]) - 1, interfaces_declared=plan.get("interfaces_declared") or [],
        interfaces_consumed=plan.get("interfaces_consumed") or [], interfaces_absent_at_dispatch=facts["absent"],
        diffable_sites=sum(int(x.get("sites") or 1) for x in plan["nodes"] if x.get("diffable")),
        generative_sites=sum(int(x.get("sites") or 1) for x in plan["nodes"] if not x.get("diffable")),
        apply_tier_nodes=[x for w in plan["workers"] if w["lane"] == "apply" for x in w.get("nodes") or []],
        gate_script_sha256=facts["gate_sha"], preamble_sha256=facts["preamble_sha"], warnings=warn,
        replan=n, replan_reason=reason.strip(), workers_kept=sorted(set(keep) - set(fresh)),
        workers_restarted=sorted(fresh), counted_by="runtime")
    return {"run_id": run_id, "state": "FROZEN", "replan": n, "gate_line": facts["scale"]["line"],
            "workers": len(plan["workers"]), "batches": len(plan["batches"]),
            "kept": sorted(set(keep) - set(fresh)), "restarted": sorted(fresh), "warnings": warn,
            "next": _next(st)}


def reopen(run_id: str, wid: str, reason: str) -> dict:
    """The gate blamed a landed worker: its batch is un-landed and it may be dispatched again."""
    st = _load(run_id)
    rec = st["workers"].get(wid)
    if rec is None or rec.get("status") != "DONE" or not (reason or "").strip():
        _refuse(run_id, "reopen", wid, "reopen", "%s is not a landed worker, or no reason was given" % wid,
                "reopen only a DONE worker, with --reason naming the gate failure")
    rec["status"] = "FAILED"
    b = _batch_of(st, wid)
    st["landed"] = [i for i in st["landed"] if i < b]
    st["state"], st["gate"] = "FROZEN", None
    _save(run_id, st, _event("reopen", True, wid, None, "%s reopened: %s" % (wid, reason.strip())))
    ledger.write("orch_reopen", run_id, wid, reason=reason, counted_by="runtime")
    return {"run_id": run_id, "worker": wid, "next": _next(st)}


def repair(run_id: str, note: str, wid: str | None = None) -> dict:
    """The session fixed something itself. Counted, so the log can see the orchestrator's hand."""
    st = _load(run_id)
    if not (note or "").strip():
        _refuse(run_id, "repair", wid, "orchestrator repairs", "a repair needs a note", "say what you changed and why")
    st["repairs"].append({"worker": wid, "note": note})
    if wid and st["workers"].get(wid, {}).get("status") in ("LADDER_EXHAUSTED", "FAILED", "BLOCKED"):
        w = _worker(st, wid)
        code, tail = _sh(w["check"], st["cwd"], CHECK_TIMEOUT_S)
        st["workers"][wid].update(check_exit=code, status="DONE" if code == 0 else st["workers"][wid]["status"])
        b = _batch_of(st, wid)
        if code == 0 and all(st["workers"][x].get("status") == "DONE" for x in st["plan"]["batches"][b]) \
                and b not in st["landed"]:
            st["landed"].append(b)
    _save(run_id, st, _event("repair", True, wid, None, "repair%s: %s" % (" " + wid if wid else "", note.strip())))
    ledger.write("orch_repair", run_id, wid, note=note, check_exit=st["workers"].get(wid, {}).get("check_exit")
                 if wid else None, counted_by="runtime")
    return {"run_id": run_id, "repairs": len(st["repairs"]), "next": _next(st)}


# ---------------------------------------------------------------- gate

def gate(run_id: str, changed_reason: str | None = None) -> dict:
    st = _load(run_id)
    if st["state"] not in ("FROZEN", "GATED"):
        _refuse(run_id, "gate", None, "the gate", "run is %s" % st["state"], "freeze a plan and land its batches first")
    if _current_batch(st) is not None:
        _refuse(run_id, "gate", None, "land before the gate", "batch %d has not landed" % (_current_batch(st) + 1),
                "`orch land` until every batch is in")
    script = pathlib.Path(st["plan"]["gate_script"])
    sha = _gate_now(st)
    if sha is None:
        _refuse(run_id, "gate", None, "the gate", "the gate script is gone (%s)" % script, "restore it")
    if sha != st["gate_sha"]:
        if not (changed_reason or "").strip():
            _refuse(run_id, "gate", None, "the gate is not answerable to the implementation",
                    "the gate script, or a file it calls, changed after the plan froze",
                    "restore it, or pass --changed-reason with independent evidence the check itself was malformed")
        st["repairs"].append({"worker": None, "note": "gate script changed: " + changed_reason})
        ledger.write("orch_gate_changed", run_id, None, old=st["gate_sha"], new=sha, reason=changed_reason,
                     counted_by="runtime")
        st["gate_sha"] = sha
    ext = script.suffix.lower()
    cmd = ('"%s" "%s"' % (sys.executable, script) if ext == ".py"
           else 'bash "%s"' % str(script).replace("\\", "/") if ext == ".sh" else '"%s"' % script)
    t = time.time()
    code, out = _sh(cmd.replace("\\", "/"), st["cwd"], GATE_TIMEOUT_S)
    tail = "\n".join(out.strip().splitlines()[-25:])
    st["gate"] = {"exit": code, "tail": tail, "sha": sha, "ts": time.time()}
    st["state"] = "GATED" if code == 0 else "FROZEN"
    _save(run_id, st, _event("gate", True, None, None, "gate exit %d" % code))
    ledger.write("orch_gate", run_id, None, gate_exit=code, gate_script_sha256=sha, tail=tail[-1500:],
                 wall_ms=int(1000 * (time.time() - t)), counted_by="runtime")
    return {"run_id": run_id, "gate_exit": code, "passed": code == 0, "tail": tail, "next": _next(st)}


# ---------------------------------------------------------------- close

def _uncalled(st: dict) -> list:
    """One grep per declared interface: built but never wired survives green reports and a green gate."""
    out = []
    for e in (st.get("plan") or {}).get("interfaces_declared") or []:
        name = str(e.get("name", "")).split(".")[-1].split("(")[0].strip()
        if not name:
            continue
        code, text = scope._git(st["cwd"], "grep", "-l", "-F", name)
        files = [f for f in text.splitlines() if f.strip()] if code == 0 else []
        own = (e.get("path") or "").replace("\\", "/")
        if code in (0, 1) and not [f for f in files if f.replace("\\", "/") != own]:
            out.append(e)
    return out


def close(run_id: str, status: str, evidence: str | None = None, verified: str | None = None,
          repair_notes: str | None = None) -> dict:
    st = _load(run_id)
    if status not in CLOSE_STATUSES:
        _refuse(run_id, "close", None, "closing row", "status is %r" % status, "one of %s" % ", ".join(CLOSE_STATUSES))
    g = st.get("gate") or {}
    if status == "COMPLETED":
        if st["state"] != "GATED" or g.get("exit") != 0:
            _refuse(run_id, "close", None, "exit code decides",
                    "no passing gate on record (%s)" % ("last exit %s" % g.get("exit") if g else "the gate never ran"),
                    "run `orch gate`; a run is COMPLETED only after the registered gate exits 0")
        if _gate_now(st) != g.get("sha"):
            _refuse(run_id, "close", None, "exit code decides", "the gate script changed since it passed",
                    "run the gate again")
        if verified not in VERIFIED:
            _refuse(run_id, "close", None, "a gate nobody has seen fail",
                    "say whether the gate was run against the reintroduced defect",
                    "pass --verified true|false|not-reproducible-in-harness")
    elif not (evidence or "").strip():
        _refuse(run_id, "close", None, "closing row", "%s needs a reason" % status,
                "pass --evidence: the answer, the question for the person, or why the run stopped")
    if status == "ANSWERED":
        wrote = [wid for wid, rec in st["workers"].items()
                 if rec.get("attempts") and (_worker(st, wid).get("files") or [])]
        if wrote:
            _refuse(run_id, "close", None, "an answer changes nothing",
                    "%s was sent to change files" % ", ".join(sorted(wrote)),
                    "a run that sent out work on files ends COMPLETED after its gate, or HALTED_FOR_DECISION, "
                    "or ABANDONED; ANSWERED is for a question that needed no change")
    uncalled = _uncalled(st) if st.get("plan") else []
    notes = "; ".join(x["note"] for x in st["repairs"]) or None
    if repair_notes:
        notes = (notes + "; " if notes else "") + repair_notes
    # Rule 2: a run closed short of COMPLETED keeps the stage it was in. Taken before CLOSED is set.
    st["close_stage"] = _stage(st)
    st["close_status"] = status
    st["close_evidence"] = (evidence or "").strip()[:600] or None
    st["state"] = "CLOSED"
    ev = _event("close", True, None, None, "closed %s" % status)
    ev["close_status"] = status          # machine-readable, so a client never parses `detail`
    _save(run_id, st, ev)
    ledger.write(
        "run", run_id, "RUN", status=status, gate_exit=g.get("exit"),
        gate_failing_check=None if g.get("exit") in (0, None) else (g.get("tail") or "").splitlines()[-1:],
        gate_evidence=evidence or g.get("tail"),
        gate_verified_against_defect={"true": True, "false": False}.get(verified, verified) if status == "COMPLETED" else False,
        interfaces_declared_uncalled_at_landing=uncalled, orchestrator_repairs=len(st["repairs"]),
        orchestrator_repair_notes=notes, wall_ms=int(1000 * (time.time() - st["t0"])),
        orchestrator_model=st.get("orchestrator_model"), counted_by="runtime")
    return {"run_id": run_id, "status": status, "gate_exit": g.get("exit"), "uncalled_interfaces": uncalled,
            "orchestrator_repairs": len(st["repairs"]), "next": "closed"}


# ---------------------------------------------------------------- status

def _next(st: dict) -> str:
    """The one next legal move, in words. This is what a session reads back to a person."""
    s = st["state"]
    if s == "STARTED":
        return "count the work, write plan.json and a gate script, then `orch freeze plan.json`"
    if s == "CLOSED":
        return "closed"
    if s == "GATED":
        return "the gate passed: `orch close --status COMPLETED --verified ...`"
    b = _current_batch(st)
    if b is None:
        g = st.get("gate")
        if g and g.get("exit"):
            return ("the gate failed (exit %s): reopen the worker it blames with `orch reopen <W> --reason ...`, "
                    "or record your own fix with `orch repair --note ...` and run the gate again" % g["exit"])
        return "every batch has landed: `orch gate`"
    todo, wait, retry, dead = [], [], [], []
    for wid in st["plan"]["batches"][b]:
        stt = st["workers"][wid].get("status")
        (todo if stt is None else wait if stt == "DISPATCHED" else retry if stt in ("FAILED", "BLOCKED")
         else dead if stt == "LADDER_EXHAUSTED" else []).append(wid)
    if dead:
        return ("%s used all three attempts: repair it yourself (`orch repair %s --note ...`) or ask the person "
                "(`orch close --status HALTED_FOR_DECISION --evidence ...`)" % (", ".join(dead), dead[0]))
    if todo:
        return "dispatch batch %d in one go: %s" % (b + 1, ", ".join(todo))
    if wait:
        back = [x for x in st["plan"]["batches"][b] if st["workers"][x].get("status") == "REPORTED"]
        return "waiting on %s: record each report with `orch report <W>`%s" % (
            ", ".join(wait), ("; %s has reported and can be judged now with `orch land --only %s`"
                              % (back[0], back[0])) if back else "")
    if retry:
        return "retry with the evidence in the card: `orch dispatch %s ...` (attempt %d of 3)" % (
            retry[0], st["workers"][retry[0]].get("attempts", 0) + 1)
    return "land batch %d: `orch land`" % (b + 1)


def _iso(t) -> str | None:
    return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds") if t else None


def _open_batch(st: dict) -> int | None:
    """0-based index of the first batch not landed; None with no plan or when every batch landed."""
    return _current_batch(st) if st.get("plan") else None


def _stage(st: dict) -> str:
    """The pinned stage rules, first match wins."""
    if st["state"] == "CLOSED":
        if st.get("close_status") == "COMPLETED":
            return "ship"
        if st.get("close_stage"):
            return st["close_stage"]
        # closed before stages were recorded
        return "final" if (st.get("gate") or {}).get("exit") == 0 else "build"
    if st["state"] == "STARTED" or not st.get("plan"):
        return "build"
    b = _open_batch(st)
    if b is None:
        return "final"
    batch = st["plan"]["batches"][b]
    if batch and all(_worker(st, w).get("review") for w in batch):
        return "validate"
    sts = [(st["workers"].get(w) or {}).get("status") for w in batch]
    # "gate" (checks) only once nothing in the batch is out or still to be sent. Before re-plans
    # and early settling a batch was always dispatched whole; now one worker can be judged or
    # replaced while a sibling has not been dispatched yet, and that is still "workers".
    if "DISPATCHED" not in sts and None not in sts             and any(s in ("REPORTED", "FAILED", "BLOCKED", "LADDER_EXHAUSTED") for s in sts):
        return "gate"
    return "workers"


def _loop(st: dict) -> str | None:
    if st["state"] == "CLOSED":
        return None
    if st.get("replan_pending"):
        return "replan"
    b = _open_batch(st)
    if b is None:
        return None
    for wid in st["plan"]["batches"][b]:
        rec = st["workers"].get(wid) or {}
        n, s = rec.get("attempts") or 0, rec.get("status")
        if (n >= 1 and s in ("FAILED", "BLOCKED", "LADDER_EXHAUSTED")) or (n >= 2 and s != "DONE"):
            return "retry"
    return None


def _risk(nodes: list[dict]) -> str | None:
    for r in RISKS:                       # critical > workhorse > mundane
        if any(n.get("risk") == r for n in nodes):
            return r
    return None


def recent_runs(limit: int = 30, session: str | None = None) -> list[dict]:
    """Open and closed runs, newest first. Scans the store folder: closed runs are not in the index."""
    out = []
    d = store.root()
    for p in (d.glob("*.json") if d.is_dir() else []):
        data = None
        for _ in range(store.SHARING_RETRIES):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                break
            except PermissionError:
                time.sleep(store.LOCK_POLL_S)
            except (OSError, ValueError):
                break
        o = data.get("orch") if isinstance(data, dict) else None
        if not isinstance(o, dict) or not o.get("run_id"):
            continue
        if session is not None and o.get("session") != session:
            continue
        out.append({"run_id": o["run_id"], "cwd": o.get("cwd"), "state": o.get("state"), "t0": o.get("t0"),
                    "session": o.get("session")})
    out.sort(key=lambda r: r.get("t0") or 0, reverse=True)
    return out[:max(0, int(limit))]


def events_since(since: int = 0, limit: int = 200) -> dict:
    """The global feed: entries with id > since, oldest first, at most limit."""
    since = int(since or 0)
    evs = store.read(FEED).get("events") or []
    got = [e for e in evs if int(e.get("id") or 0) > since][:max(0, int(limit))]
    got = [dict(e, session_name=None) for e in got]
    return {"events": got, "cursor": got[-1]["id"] if got else since}


TOUCHED_MAX = 12
_LIVE: dict = {}                  # run_id -> (time, changed paths): one git status per run per 2 s at most


def _changed_now(st: dict, b: int) -> list | None:
    """Paths changed since batch `b` was dispatched, or None when git cannot say."""
    hit = _LIVE.get(st["run_id"])
    if hit and time.time() - hit[0] < hit[2]:
        return hit[1]
    t = time.time()
    sw = scope.sweep(st["cwd"], [], before=st["baselines"].get(str(b)))
    out = sw["changed"] if sw.get("observable") else None
    if len(_LIVE) > 200:
        _LIVE.clear()
    # A slow tree (a huge untracked folder) must not stall every status read: the slower git was,
    # the longer its answer is reused. Two seconds when it is quick, up to a minute when it is not.
    took = time.time() - t
    _LIVE[st["run_id"]] = (time.time(), out, min(60.0, max(2.0, 20.0 * took)))
    return out


def status(run_id: str) -> dict:
    st = _load(run_id)
    plan = st.get("plan") or {}
    by_node = {n.get("id"): n for n in plan.get("nodes") or []}
    live_b = _open_batch(st) if st["state"] != "CLOSED" else None
    workers = []
    for i, batch in enumerate(plan.get("batches") or []):
        for wid in batch:
            rec, w = st["workers"].get(wid, {}), _worker(st, wid)
            review = bool(w.get("review"))
            nids = list(w.get("nodes") or [])
            lane = rec.get("lane_used") or w["lane"]
            files = [] if review else list(w.get("files") or [])
            touched = rec.get("touched")
            if i == live_b and rec.get("status") in ("DISPATCHED", "REPORTED") and str(i) in st["baselines"]:
                now = _changed_now(st, i)       # live: what it has touched so far, before it reports
                touched = None if now is None else sorted(
                    p for p in now if scope._owned(p, st["cwd"], files))[:TOUCHED_MAX]
            code = rec.get("check_exit")
            notes = (rec.get("report") or {}).get("notes")
            workers.append({"worker": wid, "batch": i + 1, "lane": rec.get("lane_used") or w["lane"],
                            "status": rec.get("status") or "WAITING", "attempts": rec.get("attempts", 0),
                            "claimed": (rec.get("report") or {}).get("status"),
                            "check_exit": rec.get("check_exit"),
                            "question": (rec.get("report") or {}).get("question"),
                            "review": bool(w.get("review")), "session_id": rec.get("session_id"),
                            "card_path": rec.get("card_path"), "started_at": _iso(rec.get("t_dispatch")),
                            "ended_at": _iso(rec.get("t_report")),
                            "risk": None if review else _risk([by_node[x] for x in nids if x in by_node]),
                            "nodes": nids, "files": files,
                            "session_name": None,
                            "model": lane if lane in MODEL_LANES else None,
                            "read_only": bool(w.get("read_only")), "check": w.get("check"),
                            "check_tail": (rec.get("check_tail") or None) if code not in (0, None) else None,
                            "notes": (str(notes)[:300] if notes else None), "touched": touched})
    b = _open_batch(st)
    return {"run_id": run_id, "state": st["state"], "task": st["task"], "cwd": st["cwd"],
            "stage": _stage(st), "loop": _loop(st), "close_status": st.get("close_status"),
            "close_evidence": st.get("close_evidence"),
            "current_batch": None if b is None else b + 1, "events": list(st.get("events") or []),
            "orchestrator_session_id": st.get("session"),
            "orchestrator_session_name": None,
            "orchestrator_parent_id": None,
            "orchestrator_model": st.get("orchestrator_model"), "started_at": _iso(st.get("t0")),
            "updated_at": _iso(st.get("updated")),
            "mode": (plan.get("mode") or "").upper() or None, "workers": workers,
            "batches_landed": len(st["landed"]), "batches": len(plan.get("batches") or []),
            "gate": st.get("gate"), "repairs": len(st["repairs"]),
            "replans": len(st.get("replans") or []), "next": _next(st)}
