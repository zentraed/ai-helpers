"""A minimal MCP server (stdio, newline-delimited JSON-RPC), standard library only.

Tools:
  run_job       start a job and wait up to wait_sec for it; if it is still
                running, return its job id so the caller can use job_result
  job_result    check on (or wait for) a job
  job_wait      wait for the first finished job among several ids
  usage_status  usage per account
  route_preview which account a job with these preferences would go to

Jobs always run in a separate worker process, so a slow job never blocks the
server and a long one survives an MCP tool-call timeout.
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import traceback
from contextlib import redirect_stdout

from . import __version__
from .runner import JobRequest, LBError, format_response, job_result, submit

PROTOCOL_VERSION = "2025-06-18"

# How long run_job / job_result wait before handing back a job id. Set per client
# (LB_MCP_WAIT_SEC) to stay inside that client's MCP tool-call timeout.
DEFAULT_WAIT = float(os.environ.get("LB_MCP_WAIT_SEC", "540"))

INSTRUCTIONS = (
    "Load balancer for the user's Claude Code, Codex and Antigravity accounts. Use run_job to hand a "
    "prompt to another agent: give cwd, mode (edit or review) and prefs (platform -> models in "
    "order of preference). The reply starts with '[lb]' header lines (job id, platform, account, "
    "model, session, and why that account was chosen), then '---', then the agent's answer. "
    "Use wait_sec=0 to submit asynchronously. For queued or running jobs, an enabled lb Claude "
    "channel sends one completion event. On that event fetch job_result(job_id). Without a channel, "
    "use job_wait(job_ids) to resume on the first completion, repeating on timeout. "
    "For a follow-up in the same "
    "conversation, pass account and resume_session from the header.")


def _nested() -> bool:
    """True inside a job the balancer started: its tools are hidden there."""
    try:
        return int(os.environ.get("LB_DEPTH", "0")) >= 1
    except ValueError:
        return False


# Claude Code hosts that run the CLI headless: they drop channel events even when
# the session loads the channel, so lb must not promise one there.
_HEADLESS_ENTRYPOINTS = {"claude-vscode"}


def _channel_capable(client: str) -> bool:
    return (not _nested() and client in {"claude-code", "claude code", "claude-cli"}
            and os.environ.get("CLAUDE_CODE_ENTRYPOINT", "") not in _HEADLESS_ENTRYPOINTS)

PREFS_SCHEMA = {
    "type": "object",
    "description": ("Platform -> models in order of preference; a model may end in :effort "
                    "(claude, codex). Antigravity model ids already include the effort. "
                    "Omitted platforms are not used; an empty list means the default model. "
                    'Example: {"claude": ["claude-opus-5-5:high", "claude-sonnet-5-5"], '
                    '"codex": ["gpt-6.2-sol:high"], "antigravity": ["gemini-4-neon-high"]}'),
    "additionalProperties": {"type": "array", "items": {"type": "string"}},
}

TOOLS = [
    {
        "name": "run_job",
        "description": (
            "Run a prompt with Claude Code, Codex or Antigravity on whichever of the user's accounts has "
            "the most room. The reply starts with '[lb]' header lines naming the job id, platform, "
            "account, model and session, and why it was chosen, then '---', then the agent's "
            "response. If the job is still running after wait_sec (0 for async), "
            "use job_wait unless lb channel delivery is enabled."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "cwd": {"type": "string", "description": "Absolute working directory for the agent."},
                "prefs": PREFS_SCHEMA,
                "mode": {"type": "string", "enum": ["edit", "review"],
                         "description": "edit may change files in cwd; review is read-only. Default edit."},
                "strategy": {"type": "string", "enum": ["balance", "ordered"],
                             "description": "balance: least-used account wins (default). "
                                            "ordered: first listed platform wins while it has room."},
                "timeout_sec": {"type": "integer"},
                "allowed_tools": {"type": "array", "items": {"type": "string"},
                                  "description": "Claude only: extra --allowedTools rules."},
                "max_budget_usd": {"type": "number", "description": "Claude only."},
                "account": {"type": "string", "description": "Pin to one account id."},
                "resume_session": {"type": "string",
                                   "description": "Continue an earlier session; needs account."},
                "wait_sec": {"type": "number", "description": "How long to wait before returning "
                                                              "a job id instead (default set per client)."},
            },
            "required": ["prompt", "cwd"],
        },
    },
    {
        "name": "job_result",
        "description": "Get a job's result, waiting up to wait_sec if it is still running.",
        "inputSchema": {"type": "object",
                        "properties": {"job_id": {"type": "string"}, "wait_sec": {"type": "number"}},
                        "required": ["job_id"]},
    },
    {
        "name": "job_wait",
        "description": "Return the first finished job's full result (including failures). "
                       "On timeout retry with the same ids. Remove finished ids before waiting again.",
        "inputSchema": {"type": "object", "required": ["job_ids"], "properties": {
            "job_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "wait_sec": {"type": "number", "minimum": 0}}},
    },
    {
        "name": "usage_status",
        "description": "Usage per account and quota group, with cooldowns and running jobs. "
                       "Always reads running jobs' logs; refresh=true also re-reads usage sources "
                       "and probes Claude accounts whose usage is stale.",
        "inputSchema": {"type": "object", "properties": {"refresh": {"type": "boolean"}}},
    },
    {
        "name": "route_preview",
        "description": "Show which account and model a job with these preferences would use, without running it.",
        "inputSchema": {"type": "object", "properties": {"prefs": PREFS_SCHEMA,
                                                         "strategy": {"type": "string",
                                                                      "enum": ["balance", "ordered"]}}},
    },
]

_write_lock = threading.Lock()
_capture_lock = threading.Lock()
# redirect_stdout changes sys.stdout process-wide, including in notification threads.
_wire = sys.stdout
_channel = False


def _notify_completion(job_id: str) -> None:
    """Watch only jobs submitted on this stdio connection. Never inject worker text."""
    try:
        while True:
            res = job_result(job_id, wait_sec=60)
            if res.get("ok") is not None:
                status = "ok" if res["ok"] else "error"
                break
    except LBError:
        status = "unavailable"
    try:
        _send({"jsonrpc": "2.0", "method": "notifications/claude/channel",
               "params": {"content": f"lb job {job_id} finished ({status}). Fetch job_result for this id.",
                          "meta": {"job_id": job_id, "status": status}}})
    except BrokenPipeError:
        pass  # caller disconnected, result remains on disk


def _wait_any(ids: list[str], wait: float) -> tuple[str, bool]:
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
        raise LBError("job_ids must be a nonempty list of job ids")
    deadline = time.monotonic() + wait
    while True:
        for job_id in ids:
            res = job_result(job_id)
            if res.get("ok") is not None:
                return format_response(res), not res["ok"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "[lb] status=running wait timed out. Repeat job_wait with the same ids.\n", False
        time.sleep(min(0.5, remaining))


def _send(msg: dict) -> None:
    with _write_lock:
        _wire.write(json.dumps(msg) + "\n")
        _wire.flush()


def _capture(fn, *args) -> str:
    buf = io.StringIO()
    with _capture_lock, redirect_stdout(buf):
        fn(*args)
    return buf.getvalue()


def call_tool(name: str, args: dict, *, pending: list[str] | None = None) -> tuple[str, bool]:
    """-> (text, is_error)"""
    from . import cli  # late import keeps startup fast

    if name == "run_job":
        wait = float(args.pop("wait_sec", DEFAULT_WAIT))
        fields = JobRequest.__dataclass_fields__
        req = JobRequest(**{k: v for k, v in args.items() if k in fields})
        job_id = submit(req)
        res = job_result(job_id, wait_sec=wait)
        if res.get("ok") is None and pending is not None:
            pending.append(job_id)
        return format_response(res), res.get("ok") is False
    if name == "job_wait":
        return _wait_any(args["job_ids"], float(args.get("wait_sec", DEFAULT_WAIT)))
    if name == "job_result":
        res = job_result(args["job_id"], wait_sec=float(args.get("wait_sec", DEFAULT_WAIT)))
        return format_response(res), res.get("ok") is False
    if name == "usage_status":
        ns = type("A", (), {"refresh": bool(args.get("refresh")), "probe": None})()
        return _capture(cli.cmd_status, ns), False
    if name == "route_preview":
        prefs = args.get("prefs")
        ns = type("A", (), {"pref": None, "strategy": args.get("strategy"),
                            "prefs_json": json.dumps(prefs) if prefs else None})()
        return _capture(cli.cmd_route, ns), False
    raise LBError(f"unknown tool {name}")


def _handle(msg: dict) -> None:
    global _channel
    pending = []
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return  # notification
    try:
        if method == "initialize":
            caps = {"tools": {}}
            client = (params.get("clientInfo") or {}).get("name", "").lower()
            _channel = _channel_capable(client)
            if _channel:
                caps["experimental"] = {"claude/channel": {}}
            result = {"protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                      "capabilities": caps,
                      "serverInfo": {"name": "load-balancer", "version": __version__},
                      "instructions": "" if _nested() else INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [] if _nested() else TOOLS}
        elif method == "tools/call":
            try:
                text, is_error = call_tool(params.get("name"), dict(params.get("arguments") or {}),
                                           pending=pending if _channel else None)
            except (LBError, KeyError, TypeError, ValueError, FileNotFoundError) as exc:
                text, is_error = f"[lb] status=error\n[lb] error: {exc}\n---\n", True
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
        else:
            _send({"jsonrpc": "2.0", "id": mid,
                   "error": {"code": -32601, "message": f"method not found: {method}"}})
            return
        _send({"jsonrpc": "2.0", "id": mid, "result": result})
        # Flush the tool response before even a very fast completion can be sent.
        for job_id in pending:
            threading.Thread(target=_notify_completion, args=(job_id,), daemon=True).start()
    except Exception as exc:  # never kill the server
        traceback.print_exc(file=sys.stderr)
        _send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(exc)}})


def serve() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if msg.get("method") == "tools/call":
            threading.Thread(target=_handle, args=(msg,), daemon=True).start()
        else:
            _handle(msg)
