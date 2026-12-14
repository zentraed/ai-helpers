"""`lb doctor`: check every piece of setup and say how to fix what is missing."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import tomllib
from datetime import datetime
from pathlib import Path

from . import state as st
from .config import REPO_DIR, keychain_get, load_config

OK, WARN, BAD = "ok  ", "warn", "FAIL"
IS_WIN = os.name == "nt"
LB_BIN = REPO_DIR / "bin" / ("lb.cmd" if IS_WIN else "lb")
MCP_CMD = str(REPO_DIR / "bin" / ("lb-mcp.cmd" if IS_WIN else "lb-mcp"))


def _run(argv: list[str], timeout: int = 60) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _platform_configured(cfg, platform: str) -> bool:
    return bool(cfg and any(a.enabled and a.platform == platform for a in cfg.accounts))


def _path_in(needle: str, haystack: str) -> bool:
    return needle.lower() in haystack.lower() if IS_WIN else needle in haystack


class Report:
    def __init__(self):
        self.rows: list[tuple[str, str, str, str]] = []

    def add(self, level: str, what: str, detail: str = "", fix: str = ""):
        self.rows.append((level, what, detail, fix))

    def print(self) -> int:
        for level, what, detail, fix in self.rows:
            print(f"[{level}] {what}" + (f": {detail}" if detail else ""))
            if fix and level != OK:
                for line in fix.splitlines():
                    print(f"         fix: {line}" if line == fix.splitlines()[0] else f"              {line}")
        bad = sum(1 for r in self.rows if r[0] == BAD)
        warn = sum(1 for r in self.rows if r[0] == WARN)
        print(f"\n{len(self.rows) - bad - warn} ok, {warn} warnings, {bad} failures")
        return 1 if bad else 0


def check_config(r: Report):
    try:
        cfg = load_config()
    except Exception as exc:  # noqa: BLE001
        r.add(BAD, "config", str(exc), "cp config.example.toml config.toml")
        return None
    r.add(OK, "config", str(cfg.path))
    for a in cfg.accounts:
        if not a.enabled:
            r.add(OK, f"{a.id}: command", "disabled")
            continue
        exe = a.command if os.path.isabs(a.command) else shutil.which(a.command)
        if not exe or not (os.path.isfile(exe) if IS_WIN else os.access(exe, os.X_OK)):
            r.add(BAD, f"{a.id}: command", f"{a.command} not found",
                  "set an absolute path for `command` in the config")
            continue
        ver = _run([exe, "--version"], timeout=30)
        r.add(OK, f"{a.id}: command", f"{exe} ({(ver.stdout.strip().splitlines() or ['?'])[0] if ver else '?'})")
    return cfg


def check_path(r: Report):
    found = shutil.which("lb")
    if found:
        same = Path(found).resolve() == LB_BIN.resolve()
        if not same and IS_WIN:
            try:
                same = _path_in(str(LB_BIN), Path(found).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
        if same:
            r.add(OK, "lb on PATH", found)
        else:
            r.add(WARN, "lb on PATH", f"{found} is not this checkout's {LB_BIN.name}")
    else:
        fix = (f'add "{REPO_DIR / "bin"}" to PATH or put a shim in %USERPROFILE%\\.local\\bin\\lb.cmd'
               if IS_WIN else f'ln -s "{REPO_DIR}/bin/lb" ~/.local/bin/lb')
        r.add(WARN, "lb on PATH", "not found", fix)


def check_claude(r: Report, cfg):
    if not _platform_configured(cfg, "claude") and not shutil.which("claude"):
        r.add(OK, "Claude Code", "not installed / not configured (skipped)")
        return
    got = _run(["claude", "mcp", "get", "lb"], timeout=60)
    text = (got.stdout + got.stderr) if got else ""
    if got and got.returncode == 0 and _path_in(MCP_CMD, text):
        level = OK if "Connected" in text else WARN
        r.add(level, "Claude Code: MCP server lb", "connected" if level == OK else "registered, not connected")
    else:
        r.add(BAD, "Claude Code: MCP server lb", "not registered",
              f'claude mcp add -e LB_MCP_WAIT_SEC=540 --scope user lb -- "{MCP_CMD}"')

    settings = Path.home() / ".claude" / "settings.json"
    try:
        allow = json.loads(settings.read_text(encoding="utf-8")).get("permissions", {}).get("allow", [])
    except (OSError, json.JSONDecodeError):
        allow = []
    if any(x in ("mcp__lb", "mcp__lb__*") for x in allow):
        r.add(OK, "Claude Code: lb tools allowed without prompting")
    else:
        r.add(WARN, "Claude Code: lb tools allowed without prompting", "no",
              'add "mcp__lb" to permissions.allow in ~/.claude/settings.json')

    for a in (cfg.accounts if cfg else []):
        if a.platform != "claude" or not a.enabled:
            continue
        svc = a.env_keychain.get("CLAUDE_CODE_OAUTH_TOKEN")
        if svc and keychain_get(svc):
            r.add(OK, f"{a.id}: long-lived token", f"Keychain item {svc}")
        elif svc and not IS_WIN:
            r.add(BAD, f"{a.id}: long-lived token", f"config names Keychain item {svc}, which is missing",
                  f"claude setup-token, copy the token, then:\nsecurity add-generic-password -U -a lb -s {svc} -w")
        elif "CLAUDE_CONFIG_DIR" not in a.env:
            acct_status = _run([a.command, "auth", "status"], timeout=30)
            acct_expires = None
            acct_method = None
            if acct_status and acct_status.returncode == 0:
                try:
                    info = json.loads(acct_status.stdout)
                    acct_expires = info.get("loginExpiresAt")
                    acct_method = info.get("authMethod")
                except json.JSONDecodeError:
                    pass
            if acct_expires:
                days = (datetime.fromisoformat(acct_expires.replace("Z", "+00:00")).timestamp() - time.time()) / 86400
                level = WARN if days < 14 else OK
                r.add(level, f"{a.id}: sign-in", f"expires {acct_expires[:10]} ({days:.1f} days)",
                      f"claude setup-token, then\nsecurity add-generic-password -U -a lb -s lb-{a.id} -w\n"
                      f'and set env_keychain = {{ CLAUDE_CODE_OAUTH_TOKEN = "lb-{a.id}" }} for {a.id}')
            elif acct_method == "oauth_token":
                r.add(OK, f"{a.id}: long-lived token", "oauth_token")


def check_codex(r: Report, cfg):
    if not _platform_configured(cfg, "codex") and not shutil.which("codex"):
        r.add(OK, "Codex", "not installed / not configured (skipped)")
        return
    path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    try:
        lb = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {}).get("lb")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        r.add(BAD, "Codex: config", str(exc))
        return
    if not lb or not _path_in(MCP_CMD, str(lb.get("command") or "")):
        r.add(BAD, "Codex: MCP server lb", "not registered",
              f'codex mcp add --env LB_MCP_WAIT_SEC=540 lb -- "{MCP_CMD}"')
        return
    r.add(OK, "Codex: MCP server lb", "registered")
    wait = float((lb.get("env") or {}).get("LB_MCP_WAIT_SEC", 540))
    timeout = lb.get("tool_timeout_sec", 60)
    if timeout >= wait + 30:
        r.add(OK, "Codex: tool timeout", f"{timeout}s (run_job waits {wait:.0f}s)")
    else:
        r.add(BAD, "Codex: tool timeout", f"{timeout}s is shorter than run_job's {wait:.0f}s wait",
              f"set tool_timeout_sec = {int(wait) + 60} under [mcp_servers.lb] in {path}")
    if lb.get("default_tools_approval_mode") == "approve":
        r.add(OK, "Codex: lb tools pre-approved (needed by codex exec)")
    else:
        r.add(WARN, "Codex: lb tools pre-approved (needed by codex exec)", "no",
              f'add default_tools_approval_mode = "approve" under [mcp_servers.lb] in {path}')


def check_agy(r: Report, cfg):
    if not _platform_configured(cfg, "antigravity") and not shutil.which("agy"):
        r.add(OK, "Antigravity", "not installed / not configured (skipped)")
        return
    got = _run(["agy", "mcp", "list"], timeout=60)
    line = next((l for l in (got.stdout.splitlines() if got else []) if l.split()[:1] == ["lb"]), None)
    if line and "enabled" in line and _path_in(MCP_CMD, line):
        r.add(OK, "Antigravity: MCP server lb", "enabled")
    else:
        r.add(BAD, "Antigravity: MCP server lb", "not registered" if not line else line.strip(),
              f'agy mcp add --env LB_MCP_WAIT_SEC=50 lb "{MCP_CMD}"')
    settings = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        allow = json.loads(settings.read_text(encoding="utf-8")).get("permissions", {}).get("allow", [])
    except (OSError, json.JSONDecodeError):
        allow = []
    if "mcp(lb/*)" in allow:
        r.add(OK, "Antigravity: lb tools allowed without prompting")
    else:
        r.add(WARN, "Antigravity: lb tools allowed without prompting", "no",
              f'add "mcp(lb/*)" to permissions.allow in {settings}')


def check_mcp_server(r: Report):
    msgs = ('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
            '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n')
    env = {k: v for k, v in os.environ.items() if k != "LB_DEPTH"}
    try:
        out = subprocess.run([MCP_CMD], input=msgs, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=30, env=env)
        tools = [t["name"] for t in json.loads(out.stdout.splitlines()[-1])["result"]["tools"]]
        r.add(OK, "MCP server starts", ", ".join(tools))
    except Exception as exc:  # noqa: BLE001
        r.add(BAD, "MCP server starts", str(exc)[:200], f"run {MCP_CMD} by hand to see the error")


def check_usage(r: Report, cfg):
    if not cfg:
        return
    accounts = st.read_state().get("accounts", {})
    for a in cfg.accounts:
        if not a.enabled:
            continue
        groups = {k: v for k, v in accounts.get(a.id, {}).get("groups", {}).items()
                  if a.uses_group(k)}
        if not groups:
            r.add(WARN, f"{a.id}: usage", "never read", "lb status --probe")
            continue
        age = time.time() - max(g.get("updated_at", 0) for g in groups.values())
        r.add(OK, f"{a.id}: usage", f"last read {age / 3600:.1f} h ago (refreshed before every job)")


def main() -> int:
    r = Report()
    cfg = check_config(r)
    check_path(r)
    check_mcp_server(r)
    check_claude(r, cfg)
    check_codex(r, cfg)
    check_agy(r, cfg)
    check_usage(r, cfg)
    return r.print()
