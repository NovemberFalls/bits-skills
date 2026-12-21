"""Which session did a row come from?

The runtime is never asked to guess. A row carries a session id only when the caller
sets ORCH_SESSION_ID in the environment; otherwise the field is None. A missing id is
better than a wrong one.
"""
from __future__ import annotations

import os


def session_id(cwd: str | None = None) -> str | None:
    return (os.environ.get("ORCH_SESSION_ID") or "").strip() or None
