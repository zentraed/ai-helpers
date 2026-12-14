"""Choosing an account and model for a job.

Preferences come from the caller as an ordered mapping, platform -> models in
order of preference. A model may carry an effort suffix: "gpt-6.2-sol:high".

    {"claude": ["claude-opus-5-5:high", "claude-sonnet-5-5"],
     "codex": ["gpt-6.2-sol:high"],
     "antigravity": ["gemini-4-neon-high"]}

An empty list means "that platform's default model". Platforms left out are
not used.

For every enabled account on a listed platform, the router takes the first
model whose quota group is not cooling down or at the cap. That gives one
candidate per account. Then:

  strategy "balance" (default): most room wins; ties go to the higher
      preference rank, then to the platform listed first.
  strategy "ordered": platform listed first wins; room only breaks ties
      between accounts on the same platform.

Room measures how much work an account can take before its quotas reset,
so different reset days and plan sizes are compared fairly. For each usage
window (5h, weekly) of the model's quota group:

    pace = share of the quota left / share of the window's time left

1 means on track to use exactly the whole quota by the reset; above 1 means
quota will go unused unless it gets more work (a weekly quota resetting
tomorrow with half left scores about 3.5). The tightest window decides, and
the result is multiplied by the account's plan capacity (a 5x plan has five
times the room at the same pace). Each job already running on the account
takes inflight_penalty_pct / capacity points off the quota left. Unknown or
stale usage counts as unknown_pct used, half way through the window.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from .config import PLATFORMS, Account, Config


@dataclass
class Candidate:
    account: Account
    model: str | None
    effort: str | None
    rank: int               # 0 = caller's first choice on that platform
    platform_order: int
    room: float             # higher = more spare quota before reset (see above)
    known: bool
    detail: str             # e.g. "5h 12% / weekly 40% resets 3.9d"

    @property
    def label(self) -> str:
        m = self.model or "default"
        if self.effort:
            m += f":{self.effort}"
        return f"{self.account.id}/{m}"


@dataclass
class Skipped:
    account_id: str
    model: str | None
    reason: str


@dataclass
class Plan:
    candidates: list[Candidate]          # best first
    skipped: list[Skipped] = field(default_factory=list)

    def explain(self, chosen: Candidate) -> str:
        parts = [f"{chosen.label} room {chosen.room:.2f} ({chosen.detail})"]
        others = [c for c in self.candidates if c is not chosen]
        if others:
            parts.append("over " + ", ".join(f"{c.label} {c.room:.2f}" for c in others))
        if self.skipped:
            parts.append("skipped " + ", ".join(
                f"{s.account_id}/{s.model or 'default'} ({s.reason})" for s in self.skipped))
        return "; ".join(parts)


def split_model(spec: str) -> tuple[str, str | None]:
    if ":" in spec:
        m, e = spec.rsplit(":", 1)
        return m, (e or None)
    return spec, None


def normalize_prefs(prefs: dict | None, cfg: Config) -> dict[str, list[str]]:
    if not prefs:
        # No preference: every platform that has an account, default models.
        seen = []
        for a in cfg.accounts:
            if a.enabled and a.platform not in seen:
                seen.append(a.platform)
        return {p: [] for p in seen}
    out = {}
    for platform, models in prefs.items():
        if platform not in PLATFORMS:
            raise ValueError(f"unknown platform {platform!r}; expected one of {PLATFORMS}")
        if isinstance(models, str):
            models = [models]
        out[platform] = list(models or [])
    return out


WINDOW_SEC = {"5h": 5 * 3600, "weekly": 7 * 86400}
MIN_TIME_LEFT_SEC = 1800   # a reset closer than a typical job doesn't help it


MAIN_WINDOWS = ("5h", "weekly")


def ordered_windows(windows: dict) -> list[tuple[str, dict | None]]:
    """5h, then weekly, then any other window; None for a main window the platform
    does not report (e.g. Codex while its plan has no 5h limit)."""
    out = [(n, windows.get(n)) for n in MAIN_WINDOWS]
    return out + [(n, w) for n, w in sorted(windows.items()) if n not in MAIN_WINDOWS]


def window_seconds(name: str) -> float | None:
    if name in WINDOW_SEC:
        return WINDOW_SEC[name]
    if name.endswith("m") and name[:-1].isdigit():   # Codex: "300m" etc.
        return int(name[:-1]) * 60
    return None


def _fmt_left(sec: float) -> str:
    return f"{sec / 86400:.1f}d" if sec >= 86400 else f"{sec / 3600:.1f}h"


def window_pace(pct: float, resets_at: float | None, length: float | None, now: float,
                penalty_pts: float) -> float:
    left = max(0.0, 100.0 - pct - penalty_pts) / 100.0
    if resets_at and length:
        time_frac = min(1.0, max(float(resets_at) - now, MIN_TIME_LEFT_SEC) / length)
    else:
        time_frac = 1.0   # reset time unknown: assume a full window ahead
    return left / time_frac


def group_load(state: dict, cfg: Config, account: Account, group: str,
               running: dict[tuple[str, str], int], now: float) -> tuple[float | None, bool, str]:
    """-> (room, or None if blocked; known?; detail text)."""
    acct_state = state.get("accounts", {}).get(account.id, {})
    cd = acct_state.get("cooldowns", {}).get(group)
    if cd and cd.get("until", 0) > now:
        mins = int((cd["until"] - now) / 60)
        return None, True, f"cooling down {mins} min: {cd.get('reason', '')[:80]}"

    capacity = account.capacity_for(group)
    penalty_pts = running.get((account.id, group), 0) * cfg.settings.inflight_penalty_pct / capacity
    cap_note = f", {capacity:g}x plan" if capacity != 1 else ""

    g = acct_state.get("groups", {}).get(group)
    if not g or now - g.get("updated_at", 0) > cfg.settings.stale_after_sec:
        pace = max(0.0, 100.0 - cfg.settings.unknown_pct - penalty_pts) / 100.0 / 0.5
        return capacity * pace, False, "usage unknown" + cap_note

    capped = []
    paces = []
    bits = []
    for name, w in ordered_windows(g.get("windows", {})):
        if not w or w.get("disabled"):
            bits.append(f"{name} N/A")
            continue
        pct = float(w.get("pct", 0.0))
        resets_at = w.get("resets_at")
        # A window that has already reset no longer counts; its next reset is unknown.
        if resets_at and float(resets_at) < now:
            pct, resets_at = 0.0, None
        if pct >= account.cap_for(name, cfg.settings.cap_pct):
            capped.append(name)
        paces.append(window_pace(pct, resets_at, window_seconds(name), now, penalty_pts))
        bits.append(f"{name} {pct:.0f}%" + (f" resets {_fmt_left(float(resets_at) - now)}"
                                             if resets_at else ""))
    detail = " / ".join(bits)
    if capped:
        return None, True, f"at cap ({detail})"
    pace = min(paces) if paces else 1.0
    return capacity * pace, True, detail + cap_note


def plan(cfg: Config, state: dict, prefs: dict | None, running: dict[tuple[str, str], int],
         strategy: str | None = None, now: float | None = None,
         only_accounts: list[str] | None = None) -> Plan:
    now = now or time.time()
    strategy = strategy or cfg.settings.strategy
    prefs_n = normalize_prefs(prefs, cfg)
    order = {p: i for i, p in enumerate(prefs_n)}
    cands: list[Candidate] = []
    skipped: list[Skipped] = []

    for acct in cfg.accounts:
        if not acct.enabled or acct.platform not in prefs_n:
            continue
        if only_accounts and acct.id not in only_accounts:
            continue
        if acct.explicit_only and not (only_accounts and acct.id in only_accounts):
            continue
        wanted = prefs_n[acct.platform] or [acct.default_model or ""]
        for rank, spec in enumerate(wanted):
            model, effort = split_model(spec) if spec else (None, None)
            if model and not acct.offers(model):
                skipped.append(Skipped(acct.id, model, "model not offered by this account"))
                continue
            room, known, detail = group_load(state, cfg, acct, acct.quota_group(model), running, now)
            if room is None:
                skipped.append(Skipped(acct.id, model, detail))
                continue
            cands.append(Candidate(acct, model or None, effort, rank, order[acct.platform],
                                   room, known, detail))
            break  # best available model for this account found

    if strategy == "ordered":
        cands.sort(key=lambda c: (c.platform_order, -c.room, c.rank))
    else:
        cands.sort(key=lambda c: (-round(c.room, 2), c.rank, c.platform_order))
    return Plan(candidates=cands, skipped=skipped)
