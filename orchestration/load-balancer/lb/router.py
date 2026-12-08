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

  strategy "balance" (default): lowest load wins; ties go to the higher
      preference rank, then to the platform listed first.
  strategy "ordered": platform listed first wins; load only breaks ties
      between accounts on the same platform.

Load = the busiest window (5h or weekly) of the model's quota group, plus a
small penalty per job already running on that account. Unknown or stale
usage counts as settings.unknown_pct.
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
    load_pct: float
    known: bool
    detail: str             # e.g. "5h 12% / weekly 40%"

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
        parts = [f"{chosen.label} load {chosen.load_pct:.0f}% ({chosen.detail})"]
        others = [c for c in self.candidates if c is not chosen]
        if others:
            parts.append("over " + ", ".join(f"{c.label} {c.load_pct:.0f}%" for c in others))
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


def group_load(state: dict, cfg: Config, account: Account, group: str,
               running: dict[str, int], now: float) -> tuple[float | None, bool, str]:
    """-> (load pct or None if blocked, known?, detail text)."""
    acct_state = state.get("accounts", {}).get(account.id, {})
    cd = acct_state.get("cooldowns", {}).get(group)
    if cd and cd.get("until", 0) > now:
        mins = int((cd["until"] - now) / 60)
        return None, True, f"cooling down {mins} min: {cd.get('reason', '')[:80]}"

    g = acct_state.get("groups", {}).get(group)
    penalty = running.get(account.id, 0) * cfg.settings.inflight_penalty_pct
    if not g or now - g.get("updated_at", 0) > cfg.settings.stale_after_sec:
        return cfg.settings.unknown_pct + penalty, False, "usage unknown"

    worst = 0.0
    bits = []
    for name, w in g.get("windows", {}).items():
        if w.get("disabled"):
            continue
        pct = float(w.get("pct", 0.0))
        # A window that has already reset no longer counts.
        if w.get("resets_at") and float(w["resets_at"]) < now:
            pct = 0.0
        bits.append(f"{name} {pct:.0f}%")
        worst = max(worst, pct)
    detail = " / ".join(bits) or "no windows"
    if worst >= cfg.settings.cap_pct:
        return None, True, f"at cap ({detail})"
    return worst + penalty, True, detail


def plan(cfg: Config, state: dict, prefs: dict | None, running: dict[str, int],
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
        wanted = prefs_n[acct.platform] or [acct.default_model or ""]
        for rank, spec in enumerate(wanted):
            model, effort = split_model(spec) if spec else (None, None)
            if model and acct.models and model not in acct.models:
                skipped.append(Skipped(acct.id, model, "model not offered by this account"))
                continue
            load, known, detail = group_load(state, cfg, acct, acct.quota_group(model), running, now)
            if load is None:
                skipped.append(Skipped(acct.id, model, detail))
                continue
            cands.append(Candidate(acct, model or None, effort, rank, order[acct.platform],
                                   load, known, detail))
            break  # best available model for this account found

    if strategy == "ordered":
        cands.sort(key=lambda c: (c.platform_order, c.load_pct, c.rank))
    else:
        cands.sort(key=lambda c: (round(c.load_pct, 1), c.rank, c.platform_order))
    return Plan(candidates=cands, skipped=skipped)
