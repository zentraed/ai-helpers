"""Configuration loading.

The config file is TOML. Lookup order:
  1. $LB_CONFIG
  2. ~/.config/lb/config.toml
  3. config.toml next to this package (the repo copy)
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

PLATFORMS = ("claude", "codex", "antigravity")

REPO_DIR = Path(__file__).resolve().parent.parent


def lb_home() -> Path:
    """Where state, job records and locks live."""
    return Path(os.environ.get("LB_HOME", Path.home() / ".lb")).expanduser()


def keychain_get(service: str) -> str | None:
    """Read a generic password from the macOS login Keychain; None if missing or non-macOS."""
    import subprocess
    import sys
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


@dataclass
class Account:
    id: str
    platform: str
    command: str
    env: dict[str, str] = field(default_factory=dict)
    # Environment variables read from the macOS Keychain at run time:
    # VAR -> Keychain service name (e.g. CLAUDE_CODE_OAUTH_TOKEN = "lb-claude-main").
    env_keychain: dict[str, str] = field(default_factory=dict)
    default_model: str | None = None
    # Models this account may run. Empty means "anything the caller asks for".
    models: list[str] = field(default_factory=list)
    # Always added to the command line.
    extra_args: list[str] = field(default_factory=list)
    # Added per job mode ("edit" or "review"): permission / sandbox flags.
    mode_args: dict[str, list[str]] = field(default_factory=dict)
    # Model-name prefix -> quota group name (Antigravity meters Gemini and
    # third-party models separately). "*" is the fallback.
    quota_groups: dict[str, str] = field(default_factory=dict)
    # How big this account's plan is next to a base paid plan (Claude Pro,
    # ChatGPT Plus, Google AI Pro = 1). A 5x plan is 5: the same % used leaves
    # five times as much work. A table sets it per quota group ("*" = fallback).
    capacity: float | dict[str, float] = 1.0
    probe_model: str | None = None
    probe_when_stale: bool = False
    enabled: bool = True
    # Used only when a job names this account (--account / account=); never
    # chosen by balancing, even when its platform is in the preferences.
    explicit_only: bool = False
    # Per-window usage caps in % ("5h", "weekly"; "*" = any other window).
    # A window missing here uses settings.cap_pct.
    caps: dict[str, float] = field(default_factory=dict)

    def cap_for(self, window: str, default: float) -> float:
        return float(self.caps.get(window, self.caps.get("*", default)))

    def offers(self, model: str) -> bool:
        """Whether `models` allows this model; entries may use shell wildcards (gemini-*)."""
        from fnmatch import fnmatchcase
        return not self.models or any(fnmatchcase(model, pat) for pat in self.models)

    def capacity_for(self, group: str) -> float:
        if isinstance(self.capacity, dict):
            return float(self.capacity.get(group, self.capacity.get("*", 1.0)))
        return float(self.capacity)

    def quota_group(self, model: str | None) -> str:
        if not self.quota_groups:
            return "default"
        name = (model or self.default_model or "").lower()
        for prefix, group in self.quota_groups.items():
            if prefix != "*" and name.startswith(prefix.lower()):
                return group
        return self.quota_groups.get("*", "default")

    def uses_group(self, group: str) -> bool:
        """Whether this account draws on a quota group. Accounts that share one login
        (antigravity-main, claude-antigravity) each see every group in the usage report."""
        if not self.quota_groups:
            return True
        return group in set(self.quota_groups.values())

    def resolved_env(self) -> dict[str, str]:
        env = {k: os.path.expanduser(str(v)) for k, v in self.env.items()}
        for var, service in self.env_keychain.items():
            secret = keychain_get(service)
            if secret:
                env[var] = secret
        return env

    def config_home(self) -> Path:
        """The CLI's own data folder for this account (used to find logs)."""
        env = self.resolved_env()
        if self.platform == "codex":
            return Path(env.get("CODEX_HOME", Path.home() / ".codex"))
        if self.platform == "claude":
            return Path(env.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
        return Path.home() / ".antigravity"


@dataclass
class Settings:
    cap_pct: float = 95.0
    stale_after_sec: int = 1800
    unknown_pct: float = 50.0
    inflight_penalty_pct: float = 5.0
    default_timeout_sec: int = 1800
    poll_cache_sec: int = 120
    max_depth: int = 1
    strategy: str = "balance"


@dataclass
class Config:
    settings: Settings
    accounts: list[Account]
    path: Path | None = None

    def same_login(self, account: Account, group: str) -> list[Account]:
        """Accounts that run the same CLI login as `account` and draw on `group`
        (itself included): a rate limit on one applies to all of them."""
        def login(a: Account):
            return (a.platform, a.command, sorted(a.env.items()), sorted(a.env_keychain.items()))
        return [a for a in self.accounts
                if a is account or (login(a) == login(account) and a.uses_group(group))]

    def account(self, account_id: str) -> Account:
        for a in self.accounts:
            if a.id == account_id:
                return a
        raise KeyError(f"unknown account: {account_id}")


def config_path() -> Path:
    candidates = []
    if os.environ.get("LB_CONFIG"):
        candidates.append(Path(os.environ["LB_CONFIG"]).expanduser())
    candidates += [Path.home() / ".config" / "lb" / "config.toml", REPO_DIR / "config.toml"]
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError(
        "No config found. Copy config.example.toml to config.toml (or ~/.config/lb/config.toml)."
    )


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    s = raw.get("settings", {})
    known = Settings.__dataclass_fields__
    settings = Settings(**{k: v for k, v in s.items() if k in known})
    accounts = []
    seen = set()
    for a in raw.get("accounts", []):
        if a.get("platform") not in PLATFORMS:
            raise ValueError(f"account {a.get('id')!r}: platform must be one of {PLATFORMS}")
        if a["id"] in seen:
            raise ValueError(f"duplicate account id {a['id']!r}")
        seen.add(a["id"])
        accounts.append(Account(**{k: v for k, v in a.items() if k in Account.__dataclass_fields__}))
    return Config(settings=settings, accounts=accounts, path=path)
