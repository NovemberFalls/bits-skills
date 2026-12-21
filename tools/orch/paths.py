"""Where the runtime keeps things on disk. One place, so a user can always find their data.

    home        $ORCH_HOME, else ~/.orch
    runs        home/runs        run state and counters
    log_dir     home/log         the ledger (one JSONL file per day)
    artifacts   home/artifacts   cards and other run artifacts

Everything stays on the user's own disk. Nothing is sent anywhere.
"""
from __future__ import annotations

import os
import pathlib


def home() -> pathlib.Path:
    if os.environ.get("ORCH_HOME"):
        return pathlib.Path(os.environ["ORCH_HOME"])
    return pathlib.Path.home() / ".orch"


def runs_dir() -> pathlib.Path:
    return home() / "runs"


def log_dir() -> pathlib.Path:
    return home() / "log"


def artifacts_dir() -> pathlib.Path:
    return home() / "artifacts"
