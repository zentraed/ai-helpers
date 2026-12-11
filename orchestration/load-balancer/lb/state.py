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
import json
import os
import time
from pathlib import Path

from .config import lb_home

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def _lock_file(f, blocking: bool = True) -> None:
    """Acquire an exclusive lock on byte 0 of open file f."""
    if os.name == "nt":
        f.seek(0)
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if not blocking:
                    raise BlockingIOError(str(exc)) from exc
                time.sleep(0.05)
    else:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(f, flags)


def _unlock_file(f) -> None:
    if os.name == "nt":
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(f, fcntl.LOCK_UN)


def atomic_replace(tmp: Path, dst: Path) -> None:
    """Replace dst with tmp, retrying briefly on Windows sharing violations."""
    for i in range(10):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if os.name != "nt" or i == 9:
                raise
            time.sleep(0.05)


def _state_path() -> Path:
    return lb_home() / "state.json"


@contextlib.contextmanager
def locked_state():
    """Yield the state dict under an exclusive lock; it is saved on exit."""
    home = lb_home()
    home.mkdir(parents=True, exist_ok=True)
    lock_path = home / "state.lock"
    with open(lock_path, "a+b") as lf:
        if os.name == "nt" and lock_path.stat().st_size == 0:
            lf.write(b"\0")
            lf.flush()
        _lock_file(lf, blocking=True)
        try:
            state = read_state()
            yield state
            tmp = _state_path().with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
            atomic_replace(tmp, _state_path())
        finally:
            with contextlib.suppress(OSError):
                _unlock_file(lf)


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
