"""One adapter per CLI: how to run a prompt, read the result, and learn usage.

Usage sources (no undocumented web endpoints are called):
  claude       -> the `rate_limit_event` Claude Code prints in stream-json mode
  codex        -> the `rate_limits` block Codex writes to its session log
  antigravity  -> `agy usage --json`
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import Account, lb_home

TINY_PROMPT = "Reply with just: ok"
DEFAULT_COOLDOWN_SEC = 3600


@dataclass
class JobOptions:
    mode: str = "edit"                    # "edit" or "review"
    allowed_tools: list[str] = field(default_factory=list)   # claude only
    max_budget_usd: float | None = None                      # claude only
    timeout_sec: int = 1800
    resume_session: str | None = None    # continue an earlier conversation


def mode_args(acct: Account, opts: JobOptions) -> list[str]:
    return list(acct.mode_args.get(opts.mode, [])) + list(acct.extra_args)


@dataclass
class RunSpec:
    argv: list[str]
    stdin_text: str | None = None


@dataclass
class Outcome:
    ok: bool
    text: str = ""
    error: str | None = None
    rate_limited: bool = False
    retry_at: float | None = None      # epoch seconds when the limit resets
    started_work: bool = True          # False => safe to retry elsewhere
    session_id: str | None = None
    usage: dict = field(default_factory=dict)
    # (quota group, windows) observed during the run, if any
    windows: dict | None = None


def _json_lines(text: str):
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def _iso_to_epoch(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_DURATION_RE = re.compile(r"(?:(\d+)d)?\s*(?:(\d+)h)?\s*(?:(\d+)m(?!s))?\s*(?:(\d+)s)?")


def parse_resets_in(text: str) -> float | None:
    """'Resets in 98h13m1s' -> epoch seconds."""
    m = re.search(r"[Rr]esets? in\s+([0-9dhms ]+)", text)
    if not m:
        return None
    d = _DURATION_RE.fullmatch(m.group(1).strip())
    if not d or not any(d.groups()):
        return None
    days, hours, mins, secs = (int(x or 0) for x in d.groups())
    return time.time() + days * 86400 + hours * 3600 + mins * 60 + secs


def _run_quiet(argv: list[str], env: dict, cwd: Path, stdin_text: str | None = None,
               timeout: int = 120) -> subprocess.CompletedProcess:
    full_env = {**os.environ, **env}
    return subprocess.run(argv, cwd=cwd, env=full_env, input=stdin_text, text=True,
                          encoding="utf-8", errors="replace", capture_output=True, timeout=timeout)


def _probe_dir() -> Path:
    d = lb_home() / "probe"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- claude

class ClaudeAdapter:
    platform = "claude"
    live_usage = True  # a running job's log already holds current usage
    RATE_LIMIT_RE = re.compile(r"usage limit|hit your limit|rate.?limit|limit reached", re.I)

    def build(self, acct: Account, model: str | None, effort: str | None,
              prompt: str, cwd: Path, job_dir: Path, opts: JobOptions) -> RunSpec:
        argv = [acct.command, "-p", "--output-format", "stream-json", "--verbose"]
        if opts.resume_session:
            argv += ["--resume", opts.resume_session]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if opts.max_budget_usd is not None:
            argv += ["--max-budget-usd", str(opts.max_budget_usd)]
        argv += mode_args(acct, opts)
        if opts.allowed_tools:
            argv += ["--allowedTools", *opts.allowed_tools]
        return RunSpec(argv=argv, stdin_text=prompt)

    @staticmethod
    def windows_from_event(info: dict) -> dict:
        names = {"five_hour": "5h", "seven_day": "weekly"}
        out = {}
        for key, w in (info.get("unifiedWindows") or {}).items():
            util = float(w.get("utilization", 0.0))
            # Claude Code reports utilization as a 0-1 fraction.
            out[names.get(key, key)] = {"pct": round(util * 100, 2),
                                        "resets_at": w.get("resetsAt"),
                                        "disabled": False}
        return out

    def live_windows(self, text: str) -> dict | None:
        """Latest usage windows in (part of) a running job's stdout."""
        windows = None
        for ev in _json_lines(text):
            if ev.get("type") == "rate_limit_event":
                windows = self.windows_from_event(ev.get("rate_limit_info") or {}) or windows
        return windows

    def parse(self, acct: Account, model: str | None, stdout: str, stderr: str,
              returncode: int, job_dir: Path) -> Outcome:
        windows = None
        rejected_until = None
        result = None
        tool_used = False
        last_text = ""
        for ev in _json_lines(stdout):
            t = ev.get("type")
            if t == "rate_limit_event":
                info = ev.get("rate_limit_info") or {}
                windows = self.windows_from_event(info) or windows
                if info.get("status") == "rejected":
                    rejected_until = float(info.get("resetsAt") or time.time() + DEFAULT_COOLDOWN_SEC)
            elif t == "assistant":
                for block in (ev.get("message") or {}).get("content") or []:
                    if block.get("type") == "tool_use":
                        tool_used = True
                    elif block.get("type") == "text":
                        last_text = block.get("text", "")
            elif t == "result":
                result = ev

        if result is None:
            err = (stderr.strip() or stdout.strip()[-2000:] or f"exit code {returncode}")
            limited = bool(self.RATE_LIMIT_RE.search(err)) or rejected_until is not None
            return Outcome(ok=False, error=err, rate_limited=limited,
                           retry_at=rejected_until or (time.time() + DEFAULT_COOLDOWN_SEC if limited else None),
                           started_work=tool_used, windows=windows)

        text = result.get("result") or last_text
        is_error = bool(result.get("is_error")) or result.get("subtype") != "success"
        usage = {"cost_usd": result.get("total_cost_usd"), "num_turns": result.get("num_turns"),
                 "duration_ms": result.get("duration_ms")}
        if not is_error:
            return Outcome(ok=True, text=text, session_id=result.get("session_id"),
                           usage=usage, windows=windows)
        limited = rejected_until is not None or bool(self.RATE_LIMIT_RE.search(text or ""))
        return Outcome(ok=False, text=text, error=text or result.get("subtype"),
                       rate_limited=limited,
                       retry_at=rejected_until or (time.time() + DEFAULT_COOLDOWN_SEC if limited else None),
                       started_work=tool_used or (result.get("num_turns") or 0) > 1,
                       session_id=result.get("session_id"), usage=usage, windows=windows)

    def refresh(self, acct: Account, probe: bool) -> list[tuple[str, dict, str, float]]:
        """Claude has no usage command; only a tiny probe prompt reveals usage."""
        if not probe:
            return []
        argv = [acct.command, "-p", "--output-format", "stream-json", "--verbose",
                "--model", acct.probe_model or "haiku", "--no-session-persistence",
                "--strict-mcp-config"]
        proc = _run_quiet(argv, acct.resolved_env(), _probe_dir(), stdin_text=TINY_PROMPT)
        out = self.parse(acct, None, proc.stdout, proc.stderr, proc.returncode, _probe_dir())
        if out.windows:
            return [("default", out.windows, "probe", time.time())]
        return []


# --------------------------------------------------------------------------- codex

def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def codex_windows(rate_limits: dict) -> tuple[dict, bool]:
    """Normalize a Codex rate_limits block -> (windows, limit_reached)."""
    out = {}
    for slot in ("primary", "secondary"):
        w = rate_limits.get(slot)
        if not w:
            continue
        mins = w.get("window_minutes")
        name = {300: "5h", 10080: "weekly"}.get(mins, f"{mins}m")
        out[name] = {"pct": float(w.get("used_percent", 0.0)),
                     "resets_at": w.get("resets_at"), "disabled": False}
    return out, bool(rate_limits.get("rate_limit_reached_type"))


def _last_rate_limits(path: Path) -> dict | None:
    found = None
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"rate_limits"' not in line:
                    continue
                try:
                    rl = _find_key(json.loads(line), "rate_limits")
                except json.JSONDecodeError:
                    continue
                if rl:
                    found = rl
    except OSError:
        return None
    return found


def _newest_rollouts(sessions: Path, limit: int = 20) -> list[Path]:
    """Newest rollout files, walking year/month/day folders newest-first."""
    files: list[Path] = []
    if not sessions.is_dir():
        return files

    def subdirs(p: Path):
        return sorted((d for d in p.iterdir() if d.is_dir()), reverse=True)

    for y in subdirs(sessions):
        for m in subdirs(y):
            for d in subdirs(m):
                files += sorted(d.glob("rollout-*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
                if len(files) >= limit:
                    return files[:limit]
    return files


def _sandbox_as_config(args: list[str]) -> list[str]:
    out, i = [], 0
    while i < len(args):
        if args[i] in ("-s", "--sandbox") and i + 1 < len(args):
            out += ["-c", f'sandbox_mode="{args[i + 1]}"']
            i += 2
        else:
            out.append(args[i])
            i += 1
    return out


CODEX_LOG_STALE_SEC = 1800


class CodexAdapter:
    platform = "codex"
    RATE_LIMIT_RE = re.compile(r"usage limit|rate.?limit|429|quota", re.I)

    def build(self, acct: Account, model: str | None, effort: str | None,
              prompt: str, cwd: Path, job_dir: Path, opts: JobOptions) -> RunSpec:
        extra = mode_args(acct, opts)
        if opts.resume_session:
            # `exec resume` has no -s or -C: express the sandbox as a config
            # override and rely on the process working directory.
            argv = [acct.command, "exec", "resume", opts.resume_session]
            extra = _sandbox_as_config(extra)
        else:
            argv = [acct.command, "exec", "-C", str(cwd)]
        argv += ["--json", "--skip-git-repo-check", "-o", str(job_dir / "codex_last_message.txt")]
        if model:
            argv += ["-m", model]
        if effort:
            argv += ["-c", f'model_reasoning_effort="{effort}"']
        argv += extra
        argv += ["-"]  # read the prompt from stdin
        return RunSpec(argv=argv, stdin_text=prompt)

    def _rollout_for(self, acct: Account, thread_id: str) -> Path | None:
        for f in _newest_rollouts(acct.config_home() / "sessions", limit=200):
            if thread_id in f.name:
                return f
        return None

    def parse(self, acct: Account, model: str | None, stdout: str, stderr: str,
              returncode: int, job_dir: Path) -> Outcome:
        thread_id = None
        last_msg = ""
        errors: list[str] = []
        worked = False
        usage = {}
        for ev in _json_lines(stdout):
            t = ev.get("type", "")
            if t == "thread.started":
                thread_id = ev.get("thread_id")
            elif t == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message":
                    last_msg = item.get("text", "")
                else:
                    worked = True
            elif t == "turn.completed":
                usage = ev.get("usage") or {}
            elif t in ("turn.failed", "error"):
                errors.append((ev.get("error") or {}).get("message") or ev.get("message") or json.dumps(ev))

        last_file = job_dir / "codex_last_message.txt"
        if last_file.exists():
            last_msg = last_file.read_text(encoding="utf-8", errors="replace").strip() or last_msg

        windows, reached, retry_at = None, False, None
        if thread_id:
            rollout = self._rollout_for(acct, thread_id)
            rl = _last_rate_limits(rollout) if rollout else None
            if rl:
                windows, reached = codex_windows(rl)
                if reached:
                    full = [w["resets_at"] for w in windows.values() if w["pct"] >= 100 and w["resets_at"]]
                    retry_at = float(min(full)) if full else None

        ok = returncode == 0 and not errors
        if ok:
            return Outcome(ok=True, text=last_msg, session_id=thread_id, usage=usage, windows=windows)
        err = "; ".join(errors) or stderr.strip()[-2000:] or f"exit code {returncode}"
        limited = reached or bool(self.RATE_LIMIT_RE.search(err))
        return Outcome(ok=False, text=last_msg, error=err, rate_limited=limited,
                       retry_at=retry_at or (time.time() + DEFAULT_COOLDOWN_SEC if limited else None),
                       started_work=worked, session_id=thread_id, usage=usage, windows=windows)

    def refresh(self, acct: Account, probe: bool) -> list[tuple[str, dict, str, float]]:
        # Free: read the newest session log, including your interactive sessions.
        # When probing (a forced refresh or --probe), a log older than the stale
        # limit is not trusted: an idle ChatGPT account would otherwise keep
        # showing old numbers, so one tiny prompt reads the live ones.
        for f in _newest_rollouts(acct.config_home() / "sessions"):
            rl = _last_rate_limits(f)
            if rl:
                windows, _ = codex_windows(rl)
                if windows:
                    if probe and time.time() - f.stat().st_mtime > CODEX_LOG_STALE_SEC:
                        break
                    return [("default", windows, "log", f.stat().st_mtime)]
        if not probe:
            return []
        argv = [acct.command, "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only"]
        if acct.probe_model:
            argv += ["-m", acct.probe_model, "-c", 'model_reasoning_effort="low"']
        argv += ["-"]
        proc = _run_quiet(argv, acct.resolved_env(), _probe_dir(), stdin_text=TINY_PROMPT)
        out = self.parse(acct, None, proc.stdout, proc.stderr, proc.returncode, _probe_dir())
        return [("default", out.windows, "probe", time.time())] if out.windows else []


# --------------------------------------------------------------------------- antigravity

class AntigravityAdapter:
    platform = "antigravity"

    def build(self, acct: Account, model: str | None, effort: str | None,
              prompt: str, cwd: Path, job_dir: Path, opts: JobOptions) -> RunSpec:
        argv = [acct.command, "--output-format", "json",
                "--print-timeout", f"{max(opts.timeout_sec - 30, 60)}s"]
        if opts.resume_session:
            argv += ["--resume", opts.resume_session]
        if model:
            # Effort is part of Antigravity model ids (e.g. gemini-4-neon-high);
            # --effort is not passed because it caused rejections on Claude models.
            argv += ["--model", model]
        argv += mode_args(acct, opts)
        argv += ["-p", prompt]
        return RunSpec(argv=argv)

    def parse(self, acct: Account, model: str | None, stdout: str, stderr: str,
              returncode: int, job_dir: Path) -> Outcome:
        combined = stdout + "\n" + stderr
        final = None
        agy_error = None
        for line in combined.splitlines():
            if line.startswith("AGY_ERROR:"):
                try:
                    agy_error = json.loads(line.split(":", 1)[1])
                except json.JSONDecodeError:
                    pass
        for ev in _json_lines(stdout):
            if "status" in ev:
                final = ev
        denied = re.search(r'"denied_actions"\s*:\s*\[\s*[^\]\s]|auto-denied', combined)
        if denied:
            return Outcome(ok=False, text=(final or {}).get("response") or "",
                           error="Antigravity auto-denied a tool permission; headless jobs need "
                                 "--dangerously-skip-permissions in this account's edit mode_args",
                           session_id=(final or {}).get("conversation_id"))
        if final and final.get("status") == "SUCCESS":
            return Outcome(ok=True, text=(final.get("response") or "").rstrip(),
                           session_id=final.get("conversation_id"), usage=final.get("usage") or {})
        err = (final or {}).get("error") or (agy_error or {}).get("short_error") \
            or stderr.strip()[-2000:] or f"exit code {returncode}"
        limited = bool(agy_error and (agy_error.get("error_code") == 429
                                      or agy_error.get("status") == "RESOURCE_EXHAUSTED")) \
            or "quota" in err.lower()
        out_tokens = ((final or {}).get("usage") or {}).get("output_tokens") or 0
        return Outcome(ok=False, text=(final or {}).get("response") or "", error=err,
                       rate_limited=limited,
                       retry_at=(parse_resets_in(err) or time.time() + DEFAULT_COOLDOWN_SEC) if limited else None,
                       started_work=out_tokens > 0,
                       session_id=(final or {}).get("conversation_id"),
                       usage=(final or {}).get("usage") or {})

    @staticmethod
    def windows_from_usage(data: dict) -> list[tuple[str, dict]]:
        groups = ((data.get("command") or {}).get("data") or {}).get("groups") or []
        out = []
        for g in groups:
            windows = {}
            for b in g.get("buckets") or []:
                remaining = float(b.get("remaining_fraction", 1.0))
                windows[b.get("window", b.get("id"))] = {
                    "pct": round((1.0 - remaining) * 100, 2),
                    "resets_at": _iso_to_epoch(b.get("reset_time")),
                    "disabled": bool(b.get("disabled")),
                }
            out.append((g.get("name", "default"), windows))
        return out

    def refresh(self, acct: Account, probe: bool) -> list[tuple[str, dict, str, float]]:
        proc = _run_quiet([acct.command, "usage", "--json"], acct.resolved_env(), _probe_dir(), timeout=60)
        for ev in _json_lines(proc.stdout):
            now = time.time()
            return [(name, w, "poll", now) for name, w in self.windows_from_usage(ev)]
        return []


ADAPTERS = {a.platform: a for a in (ClaudeAdapter(), CodexAdapter(), AntigravityAdapter())}
