"""The ledger. The runtime writes it; the agent never does.

A1n needs only enough of this to record a denial. A2n hardens it against the full
§10 schema. The three rules below are not provisional — every one of them is a
measured failure from real runs, and they hold from the first line written.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib

from . import session as session_mod

from . import paths


def log_dir() -> pathlib.Path:
    """The user's log folder (paths.log_dir): <ORCH_HOME or ~/.orch>/log.

    Always a native path: `/c/Code/...` under MSYS *creates a directory* no Windows
    tool can open, and the first pilot lost three appends that way.
    """
    return paths.log_dir()


def now_ts() -> str:
    """ISO-8601 WITH a UTC offset, always.

    40 of 91 rows on 2026-09-21 carried no offset, and the host's zone changed
    mid-day — so some naive stamps are UTC and later ones are local, in the same
    field. A timestamp without an offset is not a timestamp.
    """
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def write(event: str, run_id: str, node_id: str | None = None, **fields) -> None:
    """Append one row. Never raises into the caller.

    Logging failure is never run failure — a run that dies because telemetry failed
    is worse than a run with no telemetry.
    """
    try:
        row = {"ts": now_ts(), "event": event, "run_id": run_id, "node_id": node_id}
        # Which session did this come from? Only when ORCH_SESSION_ID says so.
        if "session_id" not in fields:
            sid = session_mod.session_id(fields.get("cwd") or os.getcwd())
            if sid:
                row["session_id"] = sid
        row.update(fields)
        d = log_dir()
        d.mkdir(parents=True, exist_ok=True)
        path = d / ("dispatch-%s.jsonl" % datetime.date.today().isoformat())
        # json.dumps, never string concatenation: `C:\Code` hand-written into a JSON
        # string is an invalid escape that silently corrupts the line.
        line = json.dumps(row, default=str) + "\n"
        # Append one line and close. Never read-modify-write: concurrent spawns append.
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    except Exception:
        return


# The pinned row schema: event -> required keys, plus enums. `required` = the key must be
# present (null is allowed where null is meaningful). Rows may carry extra keys.
_SCHEMA = {
    "version": "ledger-schema-6 (2026-11-23)",
    "common": [
        "ts",
        "event",
        "run_id",
        "node_id"
    ],
    "events": {
        "run_start": [
            "skill",
            "skill_version",
            "cwd",
            "task_summary"
        ],
        "plan": [
            "path",
            "scale_gate_reason",
            "node_count",
            "lanes_planned",
            "efforts_planned",
            "edges",
            "max_depth",
            "interfaces_declared",
            "interfaces_consumed",
            "interfaces_absent_at_dispatch",
            "diffable_sites",
            "generative_sites",
            "apply_tier_nodes",
            "gate_script_sha256",
            "preamble_sha256"
        ],
        "dispatch": [
            "worker",
            "phase",
            "lane",
            "effort",
            "lane_reason",
            "brief_path",
            "brief_sha256",
            "brief_author_model",
            "files_owned",
            "spec_sections",
            "diffable",
            "retry_mode",
            "pred"
        ],
        "outcome": [
            "status",
            "blocked_question",
            "blocked_cause",
            "brief_defect",
            "attempts",
            "escalated_to",
            "files_touched",
            "scope_violation",
            "node_check_cmd",
            "node_check_exit",
            "wall_ms"
        ],
        "run": [
            "status",
            "gate_exit",
            "gate_failing_check",
            "gate_evidence",
            "gate_verified_against_defect",
            "interfaces_declared_uncalled_at_landing",
            "orchestrator_repairs",
            "orchestrator_repair_notes",
            "wall_ms"
        ],
        "orch_refused": [
            "step",
            "rule",
            "why",
            "fix"
        ],
        "orch_gate": [
            "gate_exit",
            "gate_script_sha256",
            "tail",
            "wall_ms"
        ],
        "orch_attach": [
            "worker_session_id",
            "brief_sha256"
        ],
        "orch_repair": [
            "note",
            "check_exit"
        ],
        "orch_reopen": [
            "reason"
        ],
        "review": [
            "stage",
            "reviewer_model",
            "subject_node",
            "subject_model",
            "hop",
            "attempt",
            "verdict",
            "judgement",
            "feedback",
            "evidence",
            "wall_ms"
        ],
        "task_review": [
            "verdict",
            "by",
            "note",
            "at",
            "gate_exit",
            "state"
        ],
        "qa_result": [
            "case_id",
            "case_class",
            "ai_verdict",
            "human_verdict",
            "agree",
            "by"
        ]
    },
    "enums": {
        "outcome.status": [
            "DONE",
            "BLOCKED",
            "GATE_FAIL",
            "LADDER_EXHAUSTED"
        ],
        "run.status": [
            "COMPLETED",
            "ANSWERED",
            "HALTED_FOR_DECISION",
            "ABANDONED"
        ],
        "outcome.blocked_cause": [
            None,
            "brief",
            "orchestrator-broken",
            "orchestrator-misleading",
            "environment"
        ],
        "run.gate_verified_against_defect": [
            True,
            False,
            "not-reproducible-in-harness"
        ],
        "review.stage": [
            "verifier",
            "approver",
            "human"
        ],
        "review.verdict": [
            "pass",
            "fail",
            "approve",
            "reject",
            "error"
        ],
        "task_review.verdict": [
            "merged",
            "rejected",
            "rework"
        ],
        "qa_result.human_verdict": [
            "PASS",
            "FAIL",
            "BLOCKED"
        ],
        "qa_result.case_class": [
            "AUTO",
            "VISUAL",
            "MANUAL"
        ]
    }
}


def schema() -> dict:
    """The pinned row schema. One table every writer tests against."""
    return _SCHEMA


def validate(row: dict) -> list[str]:
    """Problems with one row, as readable strings. [] means the row conforms.

    Unknown events and extra keys are allowed (rows grow); missing required keys and
    out-of-vocabulary enum values are not.
    """
    s, out = schema(), []
    ev = row.get("event")
    for k in s["common"] + s["events"].get(ev, []):
        if k not in row:
            out.append("%s: missing %s" % (ev, k))
    for key, allowed in s["enums"].items():
        e, field = key.split(".", 1)
        if e == ev and field in row and row[field] not in allowed:
            out.append("%s.%s=%r not in %r" % (ev, field, row[field], allowed))
    return out
