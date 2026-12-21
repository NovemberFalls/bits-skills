#!/usr/bin/env python3
"""Verify PLAN.md, QA_PLAN.md and QA_PASSED.md against each other. Exit 1 on drift.

Three files that make claims about each other, with nothing failing when they disagree —
the same shape as the skills page publishing a checksum for a file that had moved on. That
one was caught by a human reading carefully; this one would not be, because the
disagreements are numeric and buried.

What it catches:

  ORPHAN-QA    a PLAN node cites a QA ID that QA_PLAN.md does not define
  UNCLAIMED    a QA item no plan node is responsible for
  GHOST-PASS   a ledger row for an ID that no longer exists in the master list
  RETIRED-PASS a ledger row added AFTER its item was retired
  NO-ACCEPT    a plan node with no deterministic accept command (a wish, not a node)
  DUP-ACCEPT   two nodes sharing an accept command (the altitude neighbour test)
  AUTH-VIOLATION  an auto-recorded pass whose evidence carries no command + exit code
  NO-PATHS     a ledger row with no exercised paths — it can never invalidate itself,
               which makes it a comment rather than a record
  MILESTONE-GAP   a milestone with no QA items at all

Run it in the repo being planned:

    python ~/.claude/tools/verify/verify_artifacts.py            # report
    python ~/.claude/tools/verify/verify_artifacts.py --json     # machine-readable
    python ~/.claude/tools/verify/verify_artifacts.py --strict   # warnings fail too

Exit 0 clean · 1 drift · 2 no artifacts found (nothing to check is not success).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------- artifact grammar
#
# Deliberately loose: these are documents humans edit, and a verifier that fails on
# formatting is a verifier people delete. Anchor on the few tokens the skills mandate.

# PLAN.md node:   A1  [CRITICAL / GENERATIVE]  session token contract
#
# The trailing [a-z]* matters. Node IDs and decision IDs share a letter space, so a plan
# with a section D and a decision D1 has two different things called "D1". A real plan
# solved this by naming the nodes D1n/D2n — a sensible convention this parser did not
# anticipate, so all eleven D items came back UNCLAIMED and M4 looked like it had no QA
# at all. The plan was right and the regex was wrong.
NODE_RE = re.compile(r"^\s*([A-Z]{1,3}\d+[a-z]*)\s+\[([^\]]+)\]\s*(.*)$")
# continuation lines: "    accept:  cmd" / "    QA:  A.1 A.2 (AUTO) · A.7 (OWNER)"
FIELD_RE = re.compile(r"^\s+(accept|QA|depends|risk|decides|milestone)\s*:\s*(.*)$", re.I)
# ### M1 · A user can log in                [MILESTONE — QA gate]
MILESTONE_RE = re.compile(r"^#+\s*(M\d+)\s*[·:.\-]\s*(.+?)\s*(?:\[.*\])?$")

# A heading that opens a list of things the plan has deliberately decided NOT to build.
# Nodes under it are scope EXCLUSIONS, and they correctly carry no accept command —
# there is nothing to accept, because nothing will be built. A real plan wrote
# "### Speculative — kept, unbuilt (P3, re-decide at M4)" and this parser read its four
# entries as four wishes, i.e. as the plan's own failure to specify work it had in fact
# explicitly refused. Recording what you are not building is good planning, and a
# verifier that punishes it teaches planners to stop doing it.
SCOPE_EXCLUDE_RE = re.compile(
    r"specul|unbuilt|out[- ]of[- ]scope|scope boundary|non[- ]goal|not building|"
    r"won'?t build|deferred|explicitly not|excluded", re.I)

# QA_PLAN.md item, legacy checklist shape:  - [ ] **A.1** Expired token is rejected
# The status often sits INSIDE the bold — the skill's own example writes
# "**B.2 RETEST** Session survives a restart". The old pattern required `**` right
# after the ID, so every such item was dropped and then reported as an ORPHAN-QA
# against a plan that was correct. Found 2026-08-09 by a test written from the
# skill's own sample.
QA_ITEM_RE = re.compile(
    r"^\s*[-*]\s*\[( |x|X)\]\s*\*\*([A-Z]{1,3}\.\d+)([^*]*)\*\*\s*(.*)$")
# QA_PLAN.md item, master table shape (§2). Same ID space as the ledger, different columns.
QA_TABLE_ROW_RE = re.compile(r"^\s*\|\s*\*?\*?([A-Z]{1,3}\.\d+)\*?\*?\s*\|")
QA_STATE_RE = re.compile(r"\b(PENDING|PASS|FAIL|RETEST|BLOCKED|REGRESSION-DUE|RETIRED)\b")

# QA_PASSED.md row: | A.1 | test | MACHINE | AUTO | 2026-08-05 | orch-qa | 5ed1c9b | paths | evidence |
LEDGER_ROW_RE = re.compile(r"^\s*\|\s*([A-Z]{1,3}\.\d+)\s*\|(.+)$")
QA_ID_RE = re.compile(r"\b([A-Z]{1,3}\.\d+)\b")
EXIT_EVIDENCE_RE = re.compile(r"(exit\s*(code\s*)?[-=]?\s*\d+|→\s*\d+\b|\bexit\s+0\b)", re.I)


class Finding:
    def __init__(self, kind: str, detail: str, warn: bool = False) -> None:
        self.kind, self.detail, self.warn = kind, detail, warn

    def __str__(self) -> str:
        return f"{'warn' if self.warn else 'FAIL'}  {self.kind}: {self.detail}"


# ------------------------------------------------------------------------ parsing

def parse_plan(text: str) -> dict:
    nodes: dict[str, dict] = {}
    milestones: dict[str, dict] = {}
    current_node = None
    current_ms = None
    current_field = None

    out_of_scope = False

    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            out_of_scope = bool(SCOPE_EXCLUDE_RE.search(line))

        ms = MILESTONE_RE.match(line)
        if ms and "MILESTONE" in line.upper() or (ms and ms.group(1).startswith("M")):
            current_ms = ms.group(1)
            milestones.setdefault(current_ms, {"name": ms.group(2), "nodes": [], "accept": None})
            current_node, current_field = None, None
            continue

        # A milestone's own accept. It was previously read only BEFORE the milestone's
        # first node, so a plan that writes it after its nodes had none as far as this
        # parser was concerned. Placement cannot disambiguate on its own, but INDENT can,
        # and the plans already use it: node fields are indented (FIELD_RE requires
        # leading whitespace), milestone accepts sit at column 0. So a column-0 accept
        # belongs to the milestone even with a node open.
        if current_ms and (not current_node or not line[:1].isspace()):
            mf = re.match(r"^\s*accept\s*:\s*(.*)$", line, re.I)
            if mf:
                milestones[current_ms]["accept"] = mf.group(1).strip()
                continue

        node = NODE_RE.match(line)
        if node:
            nid, tags, title = node.group(1), node.group(2), node.group(3)
            nodes[nid] = {"tags": tags, "title": title.strip(), "accept": None, "depends": "",
                          "qa": [], "milestone": current_ms, "out_of_scope": out_of_scope}
            current_node, current_field = nid, None
            if current_ms:
                milestones[current_ms]["nodes"].append(nid)
            continue

        if current_node:
            field = FIELD_RE.match(line)
            if field:
                key, val = field.group(1).lower(), field.group(2).strip()
                current_field = key
                if key == "accept":
                    nodes[current_node]["accept"] = val
                elif key == "qa":
                    nodes[current_node]["qa"] = QA_ID_RE.findall(val)
                elif key == "depends":
                    nodes[current_node]["depends"] = val
                continue

            # Continuation of a multi-line field. A real plan wrote
            #
            #     accept:
            #       node -e 'const R=…
            #       …'
            #
            # which is the natural shape for the long `node -e` one-liners these accept
            # commands actually are. The parser only understood the inline form, so it
            # read the empty value and reported all 21 of that plan's nodes as wishes —
            # a plan that had forgotten its entire purpose. It had not. The scorer was
            # wrong and the plan was right, which is the second time that has happened
            # here, and it is why a flagged plan gets read before the flag is believed.
            if current_field == "accept" and line.strip() and line[:1].isspace():
                nodes[current_node]["accept"] = (
                    (nodes[current_node]["accept"] or "") + " " + line.strip()).strip()

    # §3.10 procurement rows: | P2 | a rented server | why | cost | who | lead | A2, B1 |
    # The last cell is what the item BLOCKS. This is the plan stating, in data, which
    # nodes a human must buy something to unlock — read it rather than inferring it from
    # prose, which is what two earlier versions of the reachability check tried and failed.
    procurement = {"blocks": set()}
    for line in text.splitlines():
        if not re.match(r"^\s*\|\s*P\d+\s*\|", line):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        tail = cells[-1] if cells else ""
        procurement["blocks"] |= set(re.findall(r"\b([A-Z]{1,3}\d+[a-z]*)\b", tail))

    return {"nodes": nodes, "milestones": milestones, "procurement": procurement}


def parse_qa_plan(text: str) -> dict:
    """Read the QA master.

    Two shapes are accepted on purpose. The master is now a TABLE (§2) carrying a Status
    and a Commit per item, because the master is the registrar of pass/fail and a verdict
    with no build attached cannot be aged. The older checklist shape is still parsed:
    live projects have checklist plans on disk, and a verifier that fails the artifacts it
    was written to protect just gets deleted. Both are read; neither is rewritten here.
    """
    items: dict[str, dict] = {}

    for line in text.splitlines():
        # Master table row: | A.1 | Auth | test | MACHINE | AUTO | PASS | date | sha | how |
        row = QA_TABLE_ROW_RE.match(line)
        if row:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if set("".join(cells)) <= set("-: "):     # the header underline
                continue
            state = QA_STATE_RE.search(" ".join(cells[1:]))
            items[row.group(1)] = {
                "title": cells[2] if len(cells) > 2 else "",
                "state": state.group(1) if state else "PENDING",
                "commit": cells[7].strip("`") if len(cells) > 7 else "",
            }
            continue

        m = QA_ITEM_RE.match(line)
        if not m:
            continue
        checked, qid = m.group(1).strip().lower() == "x", m.group(2)
        rest = f"{m.group(3)} {m.group(4)}".strip()
        state = QA_STATE_RE.search(rest)
        items[qid] = {
            "title": rest.strip(),
            "state": state.group(1) if state else ("PASS" if checked else "PENDING"),
            "commit": "",
        }
    return items


def parse_ledger(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        m = LEDGER_ROW_RE.match(line)
        if not m:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4 or set(cells[0]) <= set("-: "):
            continue
        rows.append({"id": m.group(1), "cells": cells, "raw": line})
    return rows


# ------------------------------------------------------------------------- checks

def check(plan: dict, qa: dict, ledger: list[dict], have: dict) -> list[Finding]:
    out: list[Finding] = []
    nodes, milestones = plan["nodes"], plan["milestones"]

    if have["plan"] and have["qa"]:
        cited = {q for n in nodes.values() for q in n["qa"]}
        for nid, n in sorted(nodes.items()):
            for q in n["qa"]:
                if q not in qa:
                    out.append(Finding("ORPHAN-QA",
                        f"PLAN node {nid} cites {q}, which QA_PLAN.md does not define"))
        for qid in sorted(qa):
            if qid not in cited and qa[qid]["state"] != "RETIRED":
                out.append(Finding("UNCLAIMED",
                    f"{qid} is defined but no plan node is responsible for it", warn=True))

    if have["ledger"] and have["qa"]:
        for row in ledger:
            if row["id"] not in qa:
                out.append(Finding("GHOST-PASS",
                    f"ledger row for {row['id']}, which is not in QA_PLAN.md — "
                    f"the item was deleted instead of retired, or the ID was reissued"))
            elif qa[row["id"]]["state"] == "RETIRED":
                out.append(Finding("RETIRED-PASS",
                    f"{row['id']} is RETIRED but has a ledger row", warn=True))

    if have["ledger"]:
        for row in ledger:
            cells, rid = row["cells"], row["id"]
            joined = " | ".join(cells)
            auto = any(c.upper() == "AUTO" for c in cells)
            if auto and not EXIT_EVIDENCE_RE.search(joined):
                out.append(Finding("AUTH-VIOLATION",
                    f"{rid} is AUTO-recorded but its evidence carries no command + exit "
                    f"code — an auto pass must be a fact a script produced"))
            # exercised-paths column: a row that cannot invalidate itself is a comment
            if len(cells) >= 8 and not cells[-2].strip():
                out.append(Finding("NO-PATHS",
                    f"{rid} has no exercised paths — it can never expire, so it is "
                    f"invisible to regression selection"))

    if have["plan"]:
        seen_accept: dict[str, str] = {}
        for nid, n in sorted(nodes.items()):
            if n.get("out_of_scope"):
                continue  # a thing the plan decided not to build has nothing to accept
            acc = (n["accept"] or "").strip()
            if not acc or acc == "—":
                out.append(Finding("NO-ACCEPT",
                    f"node {nid} ({n['title'][:40]}) has no accept command — "
                    f"that is a wish, not a node"))
                continue
            if acc in seen_accept:
                out.append(Finding("DUP-ACCEPT",
                    f"nodes {seen_accept[acc]} and {nid} share an accept command "
                    f"({acc[:40]}) — the altitude neighbour test says that is one node"))
            else:
                seen_accept[acc] = nid
        # UNREACHABLE-BACKLOG — WITHDRAWN 2026-08-06, after six failed versions.
        #
        # The property is real: a loop halted after 1 of 27 nodes because the backlog was
        # gated on renting a server. The check for it is not computable from the plan as
        # structured, and each attempt failed differently:
        #   v1 "is a root executable" — false positive on a plan that ran 17 nodes, false
        #      negative on the one that walled (its root was fine, its second node was not)
        #   v2 regex for procurement words — the blocker was semantic ("a >=10-minute
        #      3-participant call"), not syntactic; nothing fired
        #   v3 read the right data out of scope — NameError every run, and the floor test's
        #      `grep || echo clean` reported the crash as a pass
        #   v4 read §3.10's Blocks column — worked on the four known plans
        #   v5 short-circuited on the substring "everything" ("everything deployed"), so it
        #      failed a compliant plan and skipped the walk entirely
        #   v6 dropped the shortcut — and still failed the compliant plan, because the
        #      Blocks column names nodes an item RELATES to, not nodes impossible without
        #      it. The loop ran A2 while this check called A2 blocked.
        #
        # Withdrawn rather than tuned again: a check that fails compliant plans teaches
        # planners to write worse procurement tables, which is the opposite of the point.
        # §3.12 stays as a rule in the skill; enforcing it needs the plan to distinguish
        # "blocked by" from "related to", which is a plan-format change, not a regex.

        # MILESTONE-ALL-UNIT-ACCEPTS — §3.7. Replaces MILESTONE-NO-INTEGRATION, which was
        # INVERTED against the skill it enforced: it demanded a milestone-level accept,
        # and §3.7/§4 tell planners in as many words to put the composed check on a NODE,
        # because milestone-level composed accepts get written and then refused by the
        # loop that was supposed to run them. So the old check warned on the COMPLIANT
        # plan (a compliant plan, whose composed drive is node C2's accept) and stayed silent on a
        # plan that satisfied it with prose. A check that punishes compliance is worse
        # than no check.
        #
        # This one does not try to recognise a composed accept — "drives the product as a
        # user would" is semantic, and guessing at semantics with a regex is exactly how
        # UNREACHABLE-BACKLOG died six times above. It recognises the one shape that was
        # actually measured failing: a milestone where EVERY accept is a bare unit-test
        # runner, so a plan can be fully green while the product's main endpoint does nothing.
        #
        # Deliberately silent on accepts it cannot read. A plan whose accepts are opaque
        # local shell functions (`gate_a11y`, `gate_network`) fires nothing, because this
        # check cannot tell whether those drive the product and will not pretend to. It
        # under-reports on purpose; the alternative is tuning until it agrees with four
        # known plans, which is not evidence that it works.
        UNIT_RUNNER = re.compile(
            r"\b(pytest|jest|vitest|mocha|nose2|go\s+test|cargo\s+test|"
            r"(npm|pnpm|yarn|bun)\s+(run\s+)?test\b|python\s+-m\s+unittest)", re.I)
        OUT_OF_PROCESS = re.compile(
            r"\b(e2e|playwright|cypress|selenium|curl|wget|http://|https://|"
            r"docker\s+(compose\s+)?(up|run)|reboot|drill|smoke|"
            r"(npm|pnpm|yarn|bun)\s+(run\s+)?(start|package|serve|build\b.*\bstart))", re.I)
        if have["plan"]:
            for mid, ms in sorted(milestones.items()):
                accepts = [nodes[n]["accept"] for n in ms["nodes"]
                           if nodes.get(n, {}).get("accept")]
                # A milestone-level accept still counts as evidence the composed product
                # is checked SOMEWHERE, even though §3.7 asks for it on a node.
                if ms.get("accept"):
                    accepts.append(ms["accept"])
                if not accepts:
                    continue
                if any(OUT_OF_PROCESS.search(a) for a in accepts):
                    continue
                if all(UNIT_RUNNER.search(a) for a in accepts):
                    out.append(Finding("MILESTONE-ALL-UNIT-ACCEPTS",
                        f"{mid} ({ms['name'][:40]}) — every accept under it is a unit "
                        f"suite ({len(accepts)} nodes). Its parts can all pass against "
                        f"stubs while the composed product does not run (§3.7)",
                        warn=True))

        if have["qa"]:
            for mid, ms in sorted(milestones.items()):
                if not any(nodes.get(n, {}).get("qa") for n in ms["nodes"]):
                    out.append(Finding("MILESTONE-GAP",
                        f"{mid} ({ms['name'][:40]}) has no QA items on any of its nodes — "
                        f"it cannot be a QA gate", warn=True))
    return out


# --------------------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=".", help="repo root holding the artifacts")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true", help="warnings fail too")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    paths = {"plan": root / "PLAN.md",
             "qa": root / "QA_PLAN.md",
             "ledger": root / "QA_PASSED.md"}
    have = {k: p.is_file() for k, p in paths.items()}

    if not any(have.values()):
        print(f"no PLAN.md / QA_PLAN.md / QA_PASSED.md under {root}", file=sys.stderr)
        return 2

    text = {k: (paths[k].read_text(encoding="utf-8", errors="replace") if have[k] else "")
            for k in paths}
    plan = parse_plan(text["plan"])
    qa = parse_qa_plan(text["qa"])
    ledger = parse_ledger(text["ledger"])
    findings = check(plan, qa, ledger, have)

    fails = [f for f in findings if not f.warn]
    warns = [f for f in findings if f.warn]

    if args.json:
        print(json.dumps({
            "root": str(root),
            "present": have,
            "counts": {"nodes": len(plan["nodes"]), "milestones": len(plan["milestones"]),
                       "qa_items": len(qa), "ledger_rows": len(ledger)},
            "findings": [{"kind": f.kind, "detail": f.detail, "warn": f.warn}
                         for f in findings],
        }, indent=2))
    else:
        present = " ".join(f"{k}={'y' if v else '-'}" for k, v in have.items())
        print(f"artifacts: {present} · nodes={len(plan['nodes'])} "
              f"milestones={len(plan['milestones'])} qa={len(qa)} ledger={len(ledger)}")
        for f in findings:
            print(f)
        print(f"\nVERIFY-ARTIFACTS: fail={len(fails)} warn={len(warns)}")

    return 1 if (fails or (args.strict and warns)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
