"""Command line: `lb <command>` (or `python -m lb <command>`)."""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import state as st
from .config import load_config
from .router import ordered_windows, plan
from .runner import (JobRequest, LBError, execute, format_response, job_result, jobs_dir,
                     read_json, refresh_live_usage, refresh_usage, run_worker, running_by_group, submit)

PREFS_HELP = """Preferences: repeat --pref PLATFORM=MODEL[:EFFORT][,MODEL...] in order of preference,
or pass --prefs-json '{"claude": ["claude-opus-5-5:high"], "codex": ["gpt-6.2-sol"]}'.
PLATFORM=  (empty) means that platform's default model."""


def parse_prefs(pref_args: list[str] | None, prefs_json: str | None) -> dict | None:
    if prefs_json:
        return json.loads(prefs_json)
    if not pref_args:
        return None
    prefs: dict[str, list[str]] = {}
    for item in pref_args:
        platform, _, models = item.partition("=")
        prefs.setdefault(platform.strip(), []).extend(m.strip() for m in models.split(",") if m.strip())
    return prefs


def _read_prompt(args) -> str:
    if args.prompt_file:
        with open(args.prompt_file, encoding="utf-8") as f:
            return f.read()
    if args.prompt and args.prompt != "-":
        return args.prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise SystemExit("give a prompt, --prompt-file, or pipe the prompt on stdin")


def _request(args) -> JobRequest:
    return JobRequest(
        prompt=_read_prompt(args), cwd=args.cwd,
        prefs=parse_prefs(args.pref, args.prefs_json), mode=args.mode,
        strategy=args.strategy, timeout_sec=args.timeout,
        allowed_tools=args.allowed_tools or [], max_budget_usd=args.max_budget_usd,
        account=args.account, resume_session=args.resume, failover=not args.no_failover)


def _add_job_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("prompt", nargs="?", help="prompt text, or '-' / omit to read stdin")
    p.add_argument("--prompt-file")
    p.add_argument("--cwd", default=".", help="working directory for the agent (default: here)")
    p.add_argument("--pref", action="append", metavar="PLATFORM=MODELS")
    p.add_argument("--prefs-json")
    p.add_argument("--mode", choices=["edit", "review"], default="edit",
                   help="edit: may change files; review: read-only")
    p.add_argument("--strategy", choices=["balance", "ordered"])
    p.add_argument("--timeout", type=int, help="seconds (default from config)")
    p.add_argument("--allowed-tools", nargs="+", help="claude only: extra --allowedTools rules")
    p.add_argument("--max-budget-usd", type=float, help="claude only")
    p.add_argument("--account", help="pin to one account id")
    p.add_argument("--resume", metavar="SESSION_ID", help="continue a session (needs --account)")
    p.add_argument("--no-failover", action="store_true")
    p.add_argument("--json", action="store_true", help="print the result as JSON")


def _fmt_age(sec: float) -> str:
    if sec < 90:
        return f"{sec:.0f}s"
    if sec < 5400:
        return f"{sec / 60:.0f}m"
    return f"{sec / 3600:.1f}h"


def cmd_status(args) -> int:
    cfg = load_config()
    if args.refresh or args.probe:
        notes = refresh_usage(cfg, probe=True if args.probe else None, force=True)
    else:
        notes = refresh_live_usage(cfg)  # cheap: reads running jobs' logs only
    for note in notes:
        print("refreshed", note, file=sys.stderr)
    state = st.read_state()
    now = time.time()
    running = running_by_group(cfg)
    rows = [("account", "group", "windows", "age", "source", "running", "note")]
    for acct in sorted(cfg.accounts, key=lambda x: x.id):
        a = state.get("accounts", {}).get(acct.id, {})
        groups = {k: v for k, v in (a.get("groups") or {}).items() if acct.uses_group(k)}
        groups = groups or {"default": None}
        for gname, g in sorted(groups.items()):
            if g:
                wins = " / ".join(
                    f"{n} {'N/A' if not w or w.get('disabled') else str(round(w.get('pct', 0))) + '%'}"
                    for n, w in ordered_windows(g.get("windows", {})))
                age, source = _fmt_age(now - g.get("updated_at", 0)), g.get("source", "")
            else:
                wins, age, source = "unknown", "-", "-"
            cd = (a.get("cooldowns") or {}).get(gname)
            note = ""
            if cd and cd.get("until", 0) > now:
                note = f"cooldown {_fmt_age(cd['until'] - now)}"
            elif g:
                full = [(n, w.get("resets_at")) for n, w in g.get("windows", {}).items()
                        if not w.get("disabled") and not (w.get("resets_at") and w["resets_at"] < now)
                        and w.get("pct", 0) >= acct.cap_for(n, cfg.settings.cap_pct)]
                if full:
                    n, r = max(full, key=lambda x: x[1] or 0)
                    note = f"at cap ({n})" + (f", resets {_fmt_age(r - now)}" if r else "")
            if not acct.enabled:
                note = "disabled"
            rows.append((acct.id, gname, wins, age, source, str(running.get((acct.id, gname), 0)), note))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    return 0


def cmd_route(args) -> int:
    """Dry run: show what would be chosen, without running anything."""
    cfg = load_config()
    prefs = parse_prefs(args.pref, args.prefs_json)
    refresh_usage(cfg, list(prefs) if prefs else None)
    p = plan(cfg, st.read_state(), prefs, running_by_group(cfg), args.strategy)
    if not p.candidates:
        print("NONE")
    for i, c in enumerate(p.candidates):
        print(f"{'->' if i == 0 else '  '} {c.label:45} room {c.room:5.2f}  {c.detail}"
              + ("" if c.known else "  (estimate)"))
    for s in p.skipped:
        print(f"   x {s.account_id}/{s.model or 'default'}: {s.reason}")
    return 0 if p.candidates else 1


def cmd_run(args) -> int:
    res = execute(_request(args))
    print(json.dumps(res, indent=2) if args.json else format_response(res), end="" if not args.json else "\n")
    return 0 if res.get("ok") else 1


def cmd_submit(args) -> int:
    job_id = submit(_request(args))
    print(job_id)
    return 0


def cmd_result(args) -> int:
    try:
        res = job_result(args.job_id, wait_sec=args.wait)
    except LBError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(json.dumps(res, indent=2) if args.json else format_response(res), end="" if not args.json else "\n")
    return 0 if res.get("ok") else (3 if res.get("ok") is None else 1)


def cmd_jobs(args) -> int:
    dirs = sorted(jobs_dir().iterdir(), reverse=True)[: args.limit]
    for d in dirs:
        s = read_json(d / "status.json") or {}
        r = read_json(d / "result.json") or {}
        req = read_json(d / "request.json") or {}
        first = (req.get("prompt") or "").strip().splitlines()[:1]
        print(f"{d.name}  {s.get('state', '?'):7}  {(r.get('account') or s.get('account') or '-'):18}"
              f"  {(r.get('model') or s.get('model') or '-'):26}  {(first[0] if first else '')[:60]}")
    return 0


def cmd_cooldown(args) -> int:
    if args.clear:
        st.clear_cooldown(args.account, args.group)
        print(f"cleared cooldown for {args.account}" + (f"/{args.group}" if args.group else ""))
        return 0
    until = time.time() + args.minutes * 60
    st.set_cooldown(args.account, args.group or "default", until, "set by hand")
    print(f"{args.account}/{args.group or 'default'} cooling down for {args.minutes} min")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb", description="Route agent jobs across accounts.",
                                 epilog=PREFS_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="run a job and wait for the answer", epilog=PREFS_HELP,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_job_args(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("submit", help="start a job in the background; prints its id")
    _add_job_args(p)
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("result", help="show a job's result (optionally wait for it)")
    p.add_argument("job_id")
    p.add_argument("--wait", type=float, default=0, help="seconds to wait for completion")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_result)

    p = sub.add_parser("status", help="usage per account")
    p.add_argument("--refresh", action="store_true", help="re-read usage sources first")
    p.add_argument("--probe", action="store_true",
                   help="also send a tiny prompt where needed to learn usage (claude)")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("route", help="dry run: show which account would be chosen")
    p.add_argument("--pref", action="append", metavar="PLATFORM=MODELS")
    p.add_argument("--prefs-json")
    p.add_argument("--strategy", choices=["balance", "ordered"])
    p.set_defaults(func=cmd_route)

    p = sub.add_parser("jobs", help="list recent jobs")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_jobs)

    p = sub.add_parser("cooldown", help="pause or unpause an account by hand")
    p.add_argument("account")
    p.add_argument("--group", help="quota group (Antigravity: 'Gemini Models', ...)")
    p.add_argument("--minutes", type=float, default=60)
    p.add_argument("--clear", action="store_true")
    p.set_defaults(func=cmd_cooldown)

    p = sub.add_parser("doctor", help="check the whole setup and show fixes")
    p.set_defaults(func=lambda a: __import__("lb.doctor", fromlist=["main"]).main())

    p = sub.add_parser("mcp", help="serve the balancer as an MCP server on stdio")
    p.set_defaults(func=lambda a: __import__("lb.mcp_server", fromlist=["serve"]).serve() or 0)

    p = sub.add_parser("_worker")
    p.add_argument("job_id")
    p.set_defaults(func=lambda a: run_worker(a.job_id) or 0)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (LBError, FileNotFoundError, ValueError, KeyError) as exc:
        print(f"lb: {exc}", file=sys.stderr)
        return 2
