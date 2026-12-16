"""Running jobs: refresh usage, pick an account, run the CLI, fail over.

Every job gets a folder $LB_HOME/jobs/<job id>/ holding:
  request.json   what the caller asked for
  status.json    queued | running | done | error, plus pid and choice
  stdout.log / stderr.log   raw CLI output
  result.json    the final result (also what `lb result` prints)
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import state as st
from .adapters import ADAPTERS, JobOptions, Outcome
from .config import Config, lb_home, load_config
from .router import Candidate, plan, split_model

# Variables that tie a child CLI to the calling session or IDE.
SCRUB_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")
HEADER = "[lb]"


@dataclass
class JobRequest:
    prompt: str
    cwd: str
    prefs: dict | None = None            # platform -> [model[:effort], ...]
    mode: str = "edit"                   # edit | review
    strategy: str | None = None          # balance | ordered
    timeout_sec: int | None = None
    allowed_tools: list[str] = field(default_factory=list)
    max_budget_usd: float | None = None
    account: str | None = None           # pin to one account
    resume_session: str | None = None    # needs account
    failover: bool = True


class LBError(Exception):
    pass


# --------------------------------------------------------------------------- job folders

def jobs_dir() -> Path:
    d = lb_home() / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    st.atomic_replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def running_jobs() -> list[dict]:
    out = []
    for d in sorted(jobs_dir().iterdir(), reverse=True)[:500]:
        s = read_json(d / "status.json")
        if s and s.get("state") in ("queued", "running") and _pid_alive(s.get("pid")):
            out.append(s)
    return out


def running_by_group(cfg: Config) -> dict[tuple[str, str], int]:
    """Running jobs per (account id, quota group). The group comes from the job's model, so a
    Gemini job on an Antigravity account does not count against its Claude or GPT group."""
    accounts = {a.id: a for a in cfg.accounts}
    counts: dict[tuple[str, str], int] = {}
    for s in running_jobs():
        acct = accounts.get(s.get("account") or "")
        if acct:
            key = (acct.id, acct.quota_group(s.get("model")))
            counts[key] = counts.get(key, 0) + 1
    return counts


# --------------------------------------------------------------------------- usage refresh

LIVE_TAIL_BYTES = 256 * 1024


def refresh_live_usage(cfg: Config, platforms: list[str] | None = None) -> list[str]:
    """Record usage that running jobs have already printed (no extra prompt).

    A Claude job prints a rate_limit_event with every API response, but the job
    itself records usage only when it ends, so a long job would leave its
    account's usage stale. Read the tail of each running job's newest log.
    """
    notes = []
    accts = {a.id: a for a in cfg.accounts
             if a.enabled and not (platforms and a.platform not in platforms)}
    for s in running_jobs():
        acct = accts.get(s.get("account") or "")
        adapter = ADAPTERS.get(acct.platform) if acct else None
        if not adapter or not getattr(adapter, "live_usage", False):
            continue
        logs = sorted((jobs_dir() / s["job_id"]).glob(f"*-{acct.id}.stdout.log"),
                      key=lambda p: p.stat().st_mtime)
        if not logs:
            continue
        log = logs[-1]
        try:
            observed = log.stat().st_mtime
            with open(log, "rb") as f:
                f.seek(max(0, log.stat().st_size - LIVE_TAIL_BYTES))
                text = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        windows = adapter.live_windows(text)
        if windows:
            group = acct.quota_group(s.get("model"))
            st.record_windows(acct.id, group, windows, "running job", observed)
            notes.append(f"{acct.id}/{group}: running job {s['job_id']}")
    return notes


def refresh_usage(cfg: Config, platforms: list[str] | None = None, probe: bool | None = None,
                  force: bool = False) -> list[str]:
    """Update state.json from each account's cheapest usage source.

    probe=None means "probe only accounts with probe_when_stale and stale data".
    Returns human-readable notes about what was refreshed.
    """
    notes = refresh_live_usage(cfg, platforms)
    now = time.time()
    current = st.read_state().get("accounts", {})
    for acct in cfg.accounts:
        if not acct.enabled or (platforms and acct.platform not in platforms):
            continue
        groups = current.get(acct.id, {}).get("groups", {})
        newest = max((g.get("updated_at", 0) for g in groups.values()), default=0)
        age = now - newest
        if not force and age < cfg.settings.poll_cache_sec:
            continue
        # An explicit refresh (force) also probes accounts whose usage is stale,
        # such as an idle ChatGPT/Codex account whose session logs are old.
        do_probe = probe if probe is not None else (
            (acct.probe_when_stale or force) and age > cfg.settings.stale_after_sec)
        try:
            results = ADAPTERS[acct.platform].refresh(acct, probe=bool(do_probe))
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"{acct.id}: refresh failed ({exc})")
            continue
        for group, windows, source, observed in results:
            if not acct.uses_group(group):
                continue
            st.record_windows(acct.id, group, windows, source, observed)
            notes.append(f"{acct.id}/{group}: {source}")
    return notes


# --------------------------------------------------------------------------- locking

@contextlib.contextmanager
def cwd_lock(cwd: Path, job_id: str):
    """One edit job per working directory at a time."""
    locks = lb_home() / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(str(cwd.resolve()).encode()).hexdigest()[:16]
    path = locks / f"{key}.lock"
    holder_path = locks / f"{key}.holder"
    f = open(path, "a+b")
    try:
        if os.name == "nt" and path.stat().st_size == 0:
            f.write(b"\0")
            f.flush()
        try:
            st._lock_file(f, blocking=False)
        except BlockingIOError:
            holder = ""
            with contextlib.suppress(OSError):
                holder = holder_path.read_text(encoding="utf-8").strip()
            if not holder and os.name != "nt":
                with contextlib.suppress(OSError):
                    f.seek(0)
                    holder = f.read().decode("utf-8", errors="replace").strip()
            raise LBError(f"{cwd} is in use by {holder or 'another job'}; edit jobs in one folder run one at a time")
        with contextlib.suppress(OSError):
            holder_path.write_text(job_id, encoding="utf-8")
        yield
    finally:
        with contextlib.suppress(OSError):
            st._unlock_file(f)
        f.close()


# --------------------------------------------------------------------------- execution

def _child_env(acct_env: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in SCRUB_ENV}
    env.update(acct_env)
    env["LB_DEPTH"] = str(int(os.environ.get("LB_DEPTH", "0")) + 1)
    return env


def _kill_proc_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15)
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=15)
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def _run_cli(argv: list[str], stdin_text: str | None, cwd: Path, env: dict,
             job_dir: Path, timeout: int, tag: str) -> tuple[str, str, int, bool]:
    out_path, err_path = job_dir / f"{tag}.stdout.log", job_dir / f"{tag}.stderr.log"
    popen_kw: dict = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with open(out_path, "w", encoding="utf-8", errors="replace") as out, \
            open(err_path, "w", encoding="utf-8", errors="replace") as err:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=err,
                                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                                text=True, encoding="utf-8", errors="replace", **popen_kw)
        if stdin_text is not None:
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except BrokenPipeError:
                pass
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_proc_tree(proc)
    return (out_path.read_text(encoding="utf-8", errors="replace"),
            err_path.read_text(encoding="utf-8", errors="replace"),
            proc.returncode, timed_out)


def _choose(cfg: Config, req: JobRequest) -> tuple[list[Candidate], str]:
    platforms = list(req.prefs) if req.prefs else None
    if req.account:
        acct = cfg.account(req.account)
        platforms = [acct.platform]
    refresh_usage(cfg, platforms)
    prefs = req.prefs
    if req.account:
        # Pinned: keep only that account's platform preferences.
        acct = cfg.account(req.account)
        prefs = {acct.platform: (req.prefs or {}).get(acct.platform, [])}
    p = plan(cfg, st.read_state(), prefs, running_by_group(cfg), req.strategy,
             only_accounts=[req.account] if req.account else None)
    if not p.candidates:
        why = "; ".join(f"{s.account_id}/{s.model or 'default'}: {s.reason}" for s in p.skipped)
        raise LBError(f"no account available ({why or 'no account matches the preferences'})")
    return p.candidates, p.explain(p.candidates[0])


def execute(req: JobRequest, job_id: str | None = None, cfg: Config | None = None) -> dict:
    cfg = cfg or load_config()
    job_id = job_id or new_job_id()
    job_dir = jobs_dir() / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    _write_json(job_dir / "request.json", asdict(req))
    started = time.time()

    def status(**kw):
        cur = read_json(job_dir / "status.json") or {"job_id": job_id}
        cur.update(kw, pid=os.getpid(), updated_at=time.time())
        _write_json(job_dir / "status.json", cur)

    status(state="running")
    result: dict = {"job_id": job_id, "ok": False, "attempts": []}
    try:
        depth = int(os.environ.get("LB_DEPTH", "0"))
        if depth >= cfg.settings.max_depth:
            raise LBError(f"refusing nested job (LB_DEPTH={depth}); jobs may not start further balancer jobs")
        if req.mode not in ("edit", "review"):
            raise LBError("mode must be 'edit' or 'review'")
        if req.resume_session and not req.account:
            raise LBError("resume_session needs account (the account that ran the session)")
        cwd = Path(req.cwd).expanduser()
        if not cwd.is_dir():
            raise LBError(f"working directory does not exist: {cwd}")

        timeout = req.timeout_sec or cfg.settings.default_timeout_sec
        opts = JobOptions(mode=req.mode, allowed_tools=req.allowed_tools,
                          max_budget_usd=req.max_budget_usd, timeout_sec=timeout,
                          resume_session=req.resume_session)

        lock = cwd_lock(cwd, job_id) if req.mode == "edit" else contextlib.nullcontext()
        with lock:
            candidates, why = _choose(cfg, req)
            result["why"] = why
            for n, cand in enumerate(candidates):
                acct, adapter = cand.account, ADAPTERS[cand.account.platform]
                if req.resume_session and not (req.prefs or {}).get(acct.platform):
                    # Resuming without a model preference: keep the session's own model.
                    cand.model, cand.effort = None, None
                status(account=acct.id, platform=acct.platform, model=cand.model, effort=cand.effort)
                spec = adapter.build(acct, cand.model, cand.effort, req.prompt, cwd, job_dir, opts)
                t0 = time.time()
                stdout, stderr, rc, timed_out = _run_cli(
                    spec.argv, spec.stdin_text, cwd, _child_env(acct.resolved_env()),
                    job_dir, timeout, tag=f"{n}-{acct.id}")
                outcome: Outcome = adapter.parse(acct, cand.model, stdout, stderr, rc, job_dir)
                if timed_out:
                    outcome.ok, outcome.error = False, f"timed out after {timeout}s"
                group = acct.quota_group(cand.model)
                if outcome.windows:
                    st.record_windows(acct.id, group, outcome.windows, "job")
                if outcome.rate_limited and outcome.retry_at:
                    for a in cfg.same_login(acct, group):
                        st.set_cooldown(a.id, group, outcome.retry_at, outcome.error or "rate limited")
                attempt = {"account": acct.id, "platform": acct.platform, "model": cand.model,
                           "effort": cand.effort, "ok": outcome.ok, "error": outcome.error,
                           "rate_limited": outcome.rate_limited, "returncode": rc,
                           "elapsed_sec": round(time.time() - t0, 1),
                           "session_id": outcome.session_id, "usage": outcome.usage}
                result["attempts"].append(attempt)
                retry = (not outcome.ok and outcome.rate_limited and not outcome.started_work
                         and req.failover and not req.account and n + 1 < len(candidates))
                if retry:
                    continue
                result.update(ok=outcome.ok, text=outcome.text, error=outcome.error,
                              account=acct.id, platform=acct.platform, model=cand.model,
                              effort=cand.effort, session_id=outcome.session_id)
                break
    except LBError as exc:
        result["error"] = str(exc)
    except Exception as exc:  # keep a record even on bugs
        result["error"] = f"internal error: {type(exc).__name__}: {exc}"
    result["elapsed_sec"] = round(time.time() - started, 1)
    _write_json(job_dir / "result.json", result)
    status(state="done" if result.get("ok") else "error")
    return result


# --------------------------------------------------------------------------- async

def submit(req: JobRequest) -> str:
    """Start a job in the background and return its id immediately."""
    job_id = new_job_id()
    job_dir = jobs_dir() / job_id
    job_dir.mkdir(parents=True)
    _write_json(job_dir / "request.json", asdict(req))
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env = {**os.environ, "PYTHONPATH": pkg_parent + os.pathsep + os.environ.get("PYTHONPATH", "")}
    popen_kw: dict = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
        if os.name == "nt" else {"start_new_session": True}
    )
    with open(job_dir / "worker.log", "w", encoding="utf-8", errors="replace") as log:
        proc = subprocess.Popen([sys.executable, "-m", "lb", "_worker", job_id], env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, **popen_kw)
    _write_json(job_dir / "status.json", {"job_id": job_id, "state": "queued", "pid": proc.pid,
                                          "updated_at": time.time()})
    # Reap even crashed workers so pid checks cannot wait forever on a zombie.
    threading.Thread(target=proc.wait, daemon=True).start()
    return job_id


def run_worker(job_id: str) -> None:
    raw = read_json(jobs_dir() / job_id / "request.json")
    if raw is None:
        raise SystemExit(f"no request for job {job_id}")
    execute(JobRequest(**raw), job_id=job_id)


def job_result(job_id: str, wait_sec: float = 0) -> dict:
    job_dir = jobs_dir() / job_id
    if not job_dir.is_dir():
        raise LBError(f"unknown job {job_id}")
    deadline = time.time() + wait_sec
    while True:
        res = read_json(job_dir / "result.json")
        if res is not None:
            return res
        s = read_json(job_dir / "status.json") or {}
        if not _pid_alive(s.get("pid")):
            # Worker may have atomically published its result just before exiting.
            res = read_json(job_dir / "result.json")
            if res is not None:
                return res
            return {"job_id": job_id, "ok": False, "state": "lost",
                    "error": "the job's process exited without writing a result; see worker.log"}
        if time.time() >= deadline:
            return {"job_id": job_id, "ok": None, "state": s.get("state", "queued"),
                    "account": s.get("account"), "model": s.get("model")}
        time.sleep(min(2.0, max(0.1, deadline - time.time())))


# --------------------------------------------------------------------------- output

def format_response(res: dict) -> str:
    """Header lines for the calling agent, then the CLI's response."""
    if res.get("ok") is None:
        return (f"{HEADER} job={res['job_id']} status={res.get('state', 'running')}"
                f" account={res.get('account') or '-'} model={res.get('model') or '-'}\n")
    model = res.get("model") or "default"
    if res.get("effort"):
        model += f":{res['effort']}"
    lines = [f"{HEADER} job={res['job_id']} status={'ok' if res.get('ok') else 'error'}"
             f" platform={res.get('platform', '-')} account={res.get('account', '-')}"
             f" model={model} session={res.get('session_id') or '-'}"
             f" elapsed={res.get('elapsed_sec', 0):.0f}s"]
    if res.get("why"):
        lines.append(f"{HEADER} why: {res['why']}")
    for a in res.get("attempts", [])[:-1]:
        lines.append(f"{HEADER} failed over from {a['account']}/{a.get('model') or 'default'}: "
                     f"{(a.get('error') or '')[:200]}")
    if not res.get("ok") and res.get("error"):
        lines.append(f"{HEADER} error: {res['error'][:2000]}")
    lines.append("---")
    body = res.get("text") or ""
    return "\n".join(lines) + "\n" + body + ("\n" if body and not body.endswith("\n") else "")
