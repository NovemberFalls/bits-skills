#!/usr/bin/env python3
"""Start the standing agents in team/agents.json as named Claude Code background sessions.
Run it from the root of the game's repo.

    agents.py init                           add team/ to this repo; never overwrites a file
    agents.py check                          validate the roster and its files
    agents.py status                         who is live
    agents.py up [--only ID,ID] [--dry-run]  start whoever is missing
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path.cwd()
TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
KEYS = ("id", "session_name", "model", "effort", "spawn")
PROMPT = (
    "You are the {id} agent. Read team/PROJECT.md, team/RULES.md and team/nodes/{id}.md in full and "
    "follow them. Then read team/handoff/{id}.md if it exists and continue from it, and "
    "team/orders/{id}.md if it exists: that is your current goal. Report to the session named {lead} "
    "with SendMessage, in three lines: what is done, what is open, what you need."
)


def init():
    if not (ROOT / ".git").exists():
        sys.exit(f"{ROOT} is not the root of a git repo")
    for src in sorted(p for p in TEMPLATES.rglob("*") if p.is_file()):
        dest = ROOT / src.relative_to(TEMPLATES)
        if dest.exists():
            print(f"kept    {dest.relative_to(ROOT)}")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        print(f"created {dest.relative_to(ROOT)}")


def roster():
    path = ROOT / "team/agents.json"
    if not path.is_file():
        sys.exit(f"no {path}: run this from the repo root, after `agents.py init`")
    data = json.loads(path.read_text(encoding="utf-8"))
    seen, problems = set(), []
    for row in data["agents"]:
        name = row.get("id", "<no id>")
        problems += [f"{name}: missing {k}" for k in KEYS if k not in row]
        if row.get("spawn") not in ("up", "on_demand"):
            problems.append(f"{name}: spawn must be up or on_demand")
        if not (ROOT / f"team/nodes/{name}.md").is_file():
            problems.append(f"{name}: no team/nodes/{name}.md")
        for value in (name, row.get("session_name")):
            if value in seen:
                problems.append(f"{value}: used twice")
        seen |= {name, row.get("session_name")}
    if problems:
        sys.exit("team/agents.json:\n  " + "\n  ".join(problems))
    return data


def claude(*args):
    exe = shutil.which("claude")
    if not exe:
        sys.exit("claude is not on PATH")
    done = subprocess.run([exe, *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if done.returncode:
        raise RuntimeError((done.stderr or done.stdout).strip())
    return done.stdout


def live():
    here = os.path.normcase(ROOT)
    return {s["name"]: s for s in json.loads(claude("agents", "--json"))
            if s.get("name") and os.path.normcase(os.path.abspath(s.get("cwd", ""))) == here}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=("init", "check", "status", "up"))
    ap.add_argument("--only", help="comma-separated agent ids")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.command == "init":
        init()
        return 0
    data = roster()
    if args.command == "check":
        print(f"OK {len(data['agents'])} agents")
        return 0
    only = {x.strip() for x in args.only.split(",")} if args.only else None
    unknown = (only or set()) - {r["id"] for r in data["agents"]}
    if unknown:
        sys.exit(f"not in the roster: {', '.join(sorted(unknown))}")
    try:
        running = live()
    except (RuntimeError, ValueError) as exc:
        sys.exit(f"cannot list live sessions, so nothing was started (it could start duplicates): {exc}")
    lead = data["orchestrator"]["name"]
    if lead not in running:
        print(f"note: the lead is not running, so agents cannot report. Start it with `claude --name {lead}`")
    failed = False
    for row in data["agents"]:
        rid, name = row["id"], row["session_name"]
        session = running.get(name)
        if args.command == "status":
            state = (session.get("status") or session.get("state") or "live") if session else "not live"
            if state == "blocked":
                state += f": waiting for you, run `claude attach {session['id']}`"
            print(f"{rid:<12} {name:<18} {row['spawn']:<10} {state}")
        elif rid not in only if only else row["spawn"] != "up":
            print(f"skip   {rid} ({'not in --only' if only else row['spawn']})")
        elif session:
            print(f"live   {rid} as {name}")
        elif args.dry_run:
            print(f"would start {rid} as {name} ({row['model']}, {row['effort']})")
        else:
            try:
                out = claude("--bg", "--name", name, "--model", row["model"], "--effort", row["effort"],
                             PROMPT.format(id=rid, lead=lead))
                print(f"start  {rid} as {name}: {out.strip()}")
            except RuntimeError as exc:
                failed = True
                print(f"FAILED {rid}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
