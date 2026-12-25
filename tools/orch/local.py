"""The `local` lane: a worker on an OpenAI-compatible endpoint that you run.

The Agent tool can only spawn Claude models, so a local worker is run by the runtime itself:
a small tool loop (read, list, write, replace, run the check, finish) confined to the worker's
owned files. Every model call is timed and its token usage kept, so the lane can be measured
against the Claude lanes on identical cards.

Where the lane sits on the ladder is NOT fixed here. `escalate_to` and `admit` in local.json
are set from measured results (bench/replay.py), not assumed.

Config: <ORCH_HOME>/local.json, every key optional:
    base_url      http://localhost:8000/v1
    model         Qwen/Qwen4-35B-A3B
    key_env       ORCH_LOCAL_KEY        env var holding the key, read first
    key_file      <ORCH_HOME>/local.key read when the env var is empty
    escalate_to   sonnet                where a failed local attempt 3 goes
    admit         {"mundane": true, "workhorse": true, "critical": false}
    max_turns     80
    context_budget 140000               prompt tokens; past it, old tool output is elided
    max_tokens    8192                  per call; the gateway clamps an absent one anyway
    temperature   0.2
    timeout_s     900                   per call
    runner        unset                 what runs waiting workers when sessions hold no key; `orch dispatch` prints it
"""
from __future__ import annotations

import json
import re
import os
import pathlib
import time
import urllib.error
import urllib.request

from . import paths

DEFAULTS = {
    "base_url": "http://localhost:8000/v1",
    "model": "Qwen/Qwen4-35B-A3B",
    "key_env": "ORCH_LOCAL_KEY",
    "key_file": None,
    "escalate_to": "sonnet",
    "admit": {"mundane": True, "workhorse": True, "critical": False},
    "max_turns": 80,
    "context_budget": 140_000,
    "max_tokens": 8192,
    "temperature": 0.2,
    "timeout_s": 900,
    # "outline" (E, promoted llm-NOTE-494) appends a file map of the owned files; "brief" (A2) is the rollback
    "context": "outline",
}

OUTLINE_VERSION = "outline-v1"
_DEF = re.compile(r'^\s*(export\s+)?(async\s+)?(function\s+\w+|(const|let|class|interface|type|enum)\s+\w+|'
                  r'(pub\s+)?(async\s+)?fn\s+\w+|(pub\s+)?(struct|enum|impl|mod)\b|#\[tauri::command\]|'
                  r'<(section|div|nav|main|dialog|template)\b[^>]*\bid="|[.#][\w-]+[^{]*\{\s*$|@media)')


def outline(read, owned: list[str], cap: int = 150) -> str:
    """Deterministic map of the owned files. `read(path)` returns the pre-task text, or None if absent.
    No model, no knowledge of the change."""
    parts = ["\n--- FILE MAP (outline of your owned files at the start; line numbers are 1-based)"]
    for f in owned:
        text = read(f)
        if text is None:
            parts.append("%s: (does not exist yet)" % f); continue
        lines = text.splitlines()
        hits = ["  %d: %s" % (i, l.strip()[:110]) for i, l in enumerate(lines, 1) if _DEF.match(l)]
        if len(hits) > cap:  # shortcut: cap per file; a smarter ranker only if the cap bites accuracy
            hits = hits[:cap] + ["  ... %d more" % (len(hits) - cap)]
        parts.append("%s (%d lines)\n%s" % (f, len(lines), "\n".join(hits)))
    return "\n".join(parts) + "\n"


def disk_reader(root: str):
    def read(f):
        p = pathlib.Path(root) / f
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None
    return read
READ_LINES = 300           # lines returned by one read_file unless the model asks for a range
SEARCH_CAP = 80            # matching lines returned by one search
DOWN_S = 600               # how long a runner's "model is down" note sends new dispatches to the fallback
SKIP_DIRS = {".git", "node_modules", "target", "dist", "build", ".venv", "__pycache__", ".next"}
CHECK_TAIL = 4_000


def config(override: dict | None = None) -> dict:
    cfg = dict(DEFAULTS)
    p = paths.home() / "local.json"
    if p.is_file():
        cfg.update(json.loads(p.read_text(encoding="utf-8")))
    cfg.update({k: v for k, v in (override or {}).items() if v is not None})
    return cfg


def _key(cfg: dict) -> str:
    k = os.environ.get(cfg.get("key_env") or "", "").strip()
    if not k:
        kf = pathlib.Path(cfg.get("key_file") or (paths.home() / "local.key"))
        k = kf.read_text(encoding="utf-8").strip() if kf.is_file() else ""
    if not k:
        raise RuntimeError("no key for the local lane: set %s or write %s"
                           % (cfg.get("key_env"), cfg.get("key_file") or paths.home() / "local.key"))
    return k


def _http(cfg: dict, method: str, path: str, body: dict | None = None, timeout: float | None = None) -> dict:
    req = urllib.request.Request(cfg["base_url"].rstrip("/") + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + _key(cfg),
                                          "Content-Type": "application/json", "User-Agent": "orch-local/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout or cfg["timeout_s"]) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError("HTTP %s from %s: %s" % (e.code, path, e.read().decode("utf-8", "replace")[:400]))


def available(cfg: dict) -> tuple[bool, str]:
    """Is the configured model listed by the endpoint right now?"""
    if cfg.get("runner") and not os.environ.get(cfg.get("key_env") or ""):
        # This session has no key, so it cannot ask. A runner that found the model down says so in this file.
        down = paths.home() / "local.down"
        if down.is_file() and time.time() - down.stat().st_mtime < DOWN_S:
            return False, down.read_text(encoding="utf-8")
        return True, "not checked: the runner checks"
    try:
        data = _http(cfg, "GET", "/models", timeout=15).get("data") or []
    except (RuntimeError, OSError) as e:
        return False, "endpoint unreachable: %s" % e
    for m in data:
        if m.get("id") == cfg["model"]:
            return True, "serving"
    return False, "%s is not listed by %s" % (cfg["model"], cfg["base_url"])


TOOLS = [
    {"type": "function", "function": {"name": n, "description": d, "parameters": {
        "type": "object", "properties": p, "required": list(p)}}}
    for n, d, p in [
        ("search", "Search the repo for a regex (case-insensitive). Returns path:line: text for up to "
                   "80 matches. Optional glob filters file names, e.g. '*.rs'. Use this before reading.",
         {"pattern": {"type": "string"}, "glob": {"type": "string"}}),
        ("read_file", "Read lines of a text file (path relative to the repo root), numbered. Default is "
                      "the first 300 lines; pass start_line/end_line to read a specific range.",
         {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}),
        ("list_dir", "List a directory in the repo (relative path; '.' is the root).",
         {"path": {"type": "string"}}),
        ("write_file", "Replace the whole content of one of YOUR OWNED files.",
         {"path": {"type": "string"}, "content": {"type": "string"}}),
        ("replace_in_file", "Replace one exact, unique occurrence of old_text with new_text in one of "
                            "YOUR OWNED files. Fails if old_text is absent or occurs more than once.",
         {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}),
        ("run_check", "Run the worker's check command in the repo and get its exit code and output tail.",
         {}),
        ("finish", "End the work. report is your report in the exact format the brief asks for "
                   "(it must contain a STATUS: DONE or STATUS: BLOCKED(<question>) line).",
         {"report": {"type": "string"}}),
    ]
]
for _t in TOOLS:
    _f = _t["function"]
    _f["parameters"]["required"] = {"search": ["pattern"], "read_file": ["path"], "list_dir": ["path"]}.get(
        _f["name"], _f["parameters"]["required"])

SYSTEM = ("You are a coding worker. Your brief is the user message: follow it exactly. Work only through "
          "the tools. You may read anything in the repo but may change only the files the brief says you "
          "own. Work efficiently: use `search` to find what you need, read only the line ranges you need, "
          "and start editing early; do not read the whole codebase. Run the check after editing, fix what "
          "it reports, and finish by calling `finish` with your report. Report STATUS: DONE when the "
          "check passes.")


class _Repo:
    def __init__(self, root: str, owned: list[str], check: str, check_timeout: int, sh):
        self.root = pathlib.Path(root).resolve()
        self.owned = {self._rel(f) for f in owned}
        self.check, self.check_timeout, self.sh = check, check_timeout, sh
        self.check_runs, self.last_check = 0, None

    def _rel(self, p: str) -> str:
        s = pathlib.PurePosixPath(str(p).replace("\\", "/")).as_posix()
        while s.startswith("./"):
            s = s[2:]
        return s or "."

    def _path(self, p: str) -> pathlib.Path:
        full = (self.root / p).resolve()
        if full != self.root and self.root not in full.parents:
            raise ValueError("path %s is outside the repo" % p)
        return full

    def call(self, name: str, a: dict) -> str:
        if name == "search":
            import fnmatch, re
            rx = re.compile(a["pattern"], re.I)
            hits = []
            for dp, dns, fns in os.walk(self.root):
                dns[:] = [d for d in dns if d not in SKIP_DIRS]
                for fn in fns:
                    if a.get("glob") and not fnmatch.fnmatch(fn, a["glob"]):
                        continue
                    fp = pathlib.Path(dp) / fn
                    try:
                        if fp.stat().st_size > 2_000_000:
                            continue
                        for i, line in enumerate(fp.read_text(encoding="utf-8", errors="strict").splitlines(), 1):
                            if rx.search(line):
                                hits.append("%s:%d: %s" % (fp.relative_to(self.root).as_posix(), i, line.strip()[:200]))
                                if len(hits) >= SEARCH_CAP:
                                    return "\n".join(hits) + "\n[stopped at %d matches; narrow the pattern]" % SEARCH_CAP
                    except (UnicodeDecodeError, OSError):
                        continue
            return "\n".join(hits) or "no matches"
        if name == "read_file":
            lines = self._path(a["path"]).read_text(encoding="utf-8", errors="replace").splitlines()
            lo = max(1, int(a.get("start_line") or 1))
            hi = min(len(lines), int(a.get("end_line") or (lo + READ_LINES - 1)))
            out = "\n".join("%d\t%s" % (i, lines[i - 1]) for i in range(lo, hi + 1))
            return out + ("\n[file has %d lines; read more with start_line=%d]" % (len(lines), hi + 1)
                          if hi < len(lines) else "")
        if name == "list_dir":
            d = self._path(a.get("path") or ".")
            return "\n".join(sorted((x.name + ("/" if x.is_dir() else "")) for x in d.iterdir()
                                    if x.name != ".git"))[:20_000]
        if name in ("write_file", "replace_in_file"):
            rel = self._rel(a["path"])
            if rel not in self.owned:
                return "REFUSED: %s is not one of your owned files (%s)" % (rel, ", ".join(sorted(self.owned)))
            p = self._path(rel)
            if name == "write_file":
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(a["content"], encoding="utf-8", newline="")
                return "wrote %d chars to %s" % (len(a["content"]), rel)
            text = p.read_text(encoding="utf-8", errors="replace")
            n = text.count(a["old_text"])
            if n != 1:
                return "REFUSED: old_text occurs %d times in %s; it must occur exactly once" % (n, rel)
            p.write_text(text.replace(a["old_text"], a["new_text"]), encoding="utf-8", newline="")
            return "replaced 1 occurrence in %s" % rel
        if name == "run_check":
            self.check_runs += 1
            code, out = self.sh(self.check, str(self.root), self.check_timeout)
            self.last_check = code
            return "exit %d\n%s" % (code, out[-CHECK_TAIL:])
        return "unknown tool %s" % name


# bench ablation: ORCH_LOCAL_EDIT_BY=N tells a worker that has made no edit after N calls to start, truthfully
EDIT_BY = int(os.environ.get("ORCH_LOCAL_EDIT_BY", "0"))


def _elide(msgs: list) -> None:
    """Keep the conversation under the context window: blank all but the 6 newest tool outputs."""
    tools = [m for m in msgs if m.get("role") == "tool"]
    for m in tools[:-6]:
        if not m["content"].startswith("[elided"):
            m["content"] = "[elided to save context; call the tool again if you need it]"


def _arg_summary(a) -> dict | None:
    """Tool args for the profile log, outside the model's context: paths, ranges and patterns only, never file content."""
    if not isinstance(a, dict):
        return None
    out = {k: a[k] for k in ("path", "start_line", "end_line", "pattern", "glob") if k in a}
    for k in ("content", "old_text", "new_text"):
        if k in a:
            out[k + "_chars"] = len(str(a[k]))
    return out


def run_worker(card: str, repo: str, owned: list[str], check: str, cfg: dict, sh,
               check_timeout: int = 900, log=None, system: str | None = None) -> dict:
    """Run one local worker to completion. Returns the report text and every measured number.

    `log(event: dict)` is called once per model call, so a caller can persist per-call rows.
    """
    r = _Repo(repo, owned, check, check_timeout, sh)
    msgs = [{"role": "system", "content": system or SYSTEM}, {"role": "user", "content": card}]
    calls, tools, report, stop = [], [], None, "max_turns"
    t0 = time.time()
    for turn in range(int(cfg["max_turns"])):
        body = {"model": cfg["model"], "messages": msgs, "tools": TOOLS, "tool_choice": "auto",
                "max_tokens": cfg["max_tokens"], "temperature": cfg["temperature"]}
        t = time.time()
        resp, err = None, None
        for attempt in range(3):
            try:
                resp = _http(cfg, "POST", "/chat/completions", body)
                break
            except OSError as e:  # dropped connection / TLS EOF: transient, retry
                err = e
                time.sleep(5 * (attempt + 1))
            except RuntimeError as e:  # an HTTP answer (400 etc.) is not transient
                err = e
                break
        if resp is None:
            stop = "endpoint error: %s" % str(err)[:300]
            break
        ms = int((time.time() - t) * 1000)
        u = resp.get("usage") or {}
        row = {"turn": turn, "t0_ms": int((t - t0) * 1000), "ms": ms, "prompt_tokens": u.get("prompt_tokens"),
               "completion_tokens": u.get("completion_tokens"),
               "cached_tokens": (u.get("prompt_tokens_details") or {}).get("cached_tokens"),
               "n_tool_calls": len(((resp.get("choices") or [{}])[0].get("message") or {}).get("tool_calls") or []),
               "finish_reason": (resp.get("choices") or [{}])[0].get("finish_reason")}
        calls.append(row)
        if log:
            log(row)
        if (row["prompt_tokens"] or 0) > cfg["context_budget"]:
            _elide(msgs)
        left = int(cfg["max_turns"]) - turn - 1
        msg = (resp.get("choices") or [{}])[0].get("message") or {}
        tcs = msg.get("tool_calls") or []
        msgs.append({"role": "assistant", "content": msg.get("content") or "", **({"tool_calls": tcs} if tcs else {})})
        if not tcs:
            # No tool call: the model answered in prose. Accept it as the report if it carries a STATUS line.
            if "STATUS:" in (msg.get("content") or ""):
                report, stop = msg["content"], "prose_report"
                break
            msgs.append({"role": "user", "content": "Use the tools. When done, call finish with your report."})
            continue
        for tc in tcs:
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = None
            if fn.get("name") == "finish" and args is not None:
                report, stop = str(args.get("report") or ""), "finish"
            tt = time.time()
            try:
                out = "bad JSON arguments" if args is None else (
                    "ok" if fn.get("name") == "finish" else r.call(fn.get("name"), args))
            except (OSError, ValueError, KeyError, re.error) as e:  # a bad regex from the model is its error, not ours
                out = "ERROR: %s" % e
            tools.append({"turn": turn, "t0_ms": int((tt - t0) * 1000), "ms": int((time.time() - tt) * 1000),
                          "name": fn.get("name"), "args": _arg_summary(args), "out_chars": len(out),
                          **({"exit": r.last_check} if fn.get("name") == "run_check" else {})})
            msgs.append({"role": "tool", "tool_call_id": tc.get("id"), "content": out})
        if report is not None:
            break
        if EDIT_BY and turn + 1 == EDIT_BY and system is None and not any(
                t["name"] in ("write_file", "replace_in_file") for t in tools):
            msgs.append({"role": "user", "content": "You have made %d calls and no edit yet. You have enough "
                         "to start: make your change now. You still have %d calls to implement, run the "
                         "check and fix." % (EDIT_BY, left)})
        if left in (15, 5) and system is None:
            msgs.append({"role": "user", "content": "%d turns left. If you have not edited yet, make your "
                         "change now, run the check, and finish." % left})
    pt = sum(c["prompt_tokens"] or 0 for c in calls)
    ct = sum(c["completion_tokens"] or 0 for c in calls)
    unknown = any(c["prompt_tokens"] is None for c in calls)
    if report is None:
        report = "STATUS: BLOCKED(local worker stopped without a report: %s)" % stop
    return {"report": report, "stop": stop, "turns": len(calls), "calls": calls,
            "prompt_tokens": None if unknown else pt, "completion_tokens": None if unknown else ct,
            "model_ms": sum(c["ms"] for c in calls), "wall_ms": int((time.time() - t0) * 1000),
            "check_runs": r.check_runs, "tools": tools, "last_check_exit": r.last_check, "model": cfg["model"],
            "base_url": cfg["base_url"]}
