"""Usage state shared by every balancer process (CLI, MCP server, workers).

Stored as JSON in $LB_HOME/state.json and guarded by an fcntl lock so
concurrent jobs can update it safely.

Shape:
{
  "accounts": {
    "<account id>": {
      "groups": {
        "<quota group>": {
          "windows": {"5h": {"pct": 12.0, "resets_at": 1796694000, "disabled": false},
                      "weekly": {...}},
          "updated_at": 1765150000.0,
          "source": "job" | "poll" | "probe" | "log"
        }
      },
      "cooldowns": {"<quota group>": {"until": 1765160000.0, "reason": "..."}}
    }
  }
}
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from pathlib import Path

from .config import lb_home


def _state_path() -> Path:
    return lb_home() / "state.json"


@contextlib.contextmanager
def locked_state():
    """Yield the state dict under an exclusive lock; it is saved on exit."""
    home = lb_home()
    home.mkdir(parents=True, exist_ok=True)
    lock_path = home / "state.lock"
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            state = read_state()
            yield state
            tmp = _state_path().with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
            os.replace(tmp, _state_path())
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def read_state() -> dict:
    p = _state_path()
    if not p.exists():
        return {"accounts": {}}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"accounts": {}}


def _acct(state: dict, account_id: str) -> dict:
    return state.setdefault("accounts", {}).setdefault(account_id, {"groups": {}, "cooldowns": {}})


def record_windows(account_id: str, group: str, windows: dict, source: str,
                   observed_at: float | None = None) -> None:
    """Store a usage snapshot unless we already hold a newer one."""
    observed_at = observed_at or time.time()
    with locked_state() as state:
        g = _acct(state, account_id)["groups"]
        current = g.get(group)
        if current and current.get("updated_at", 0) > observed_at:
            return
        g[group] = {"windows": windows, "updated_at": observed_at, "source": source}
        # Cooldowns set from an explicit rate-limit error are left alone: they
        # expire on their own at the reset time the platform reported.


def set_cooldown(account_id: str, group: str, until: float, reason: str) -> None:
    with locked_state() as state:
        _acct(state, account_id)["cooldowns"][group] = {"until": until, "reason": reason}


def clear_cooldown(account_id: str, group: str | None = None) -> None:
    with locked_state() as state:
        cds = _acct(state, account_id)["cooldowns"]
        if group is None:
            cds.clear()
        else:
            cds.pop(group, None)
