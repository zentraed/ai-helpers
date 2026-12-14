"""Tests for the load balancer. Run: python3 -m unittest discover -s tests

No real CLI is called: adapters get recorded output, and end-to-end tests use
small fake CLI scripts.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lb import state as st  # noqa: E402
from lb.adapters import (AntigravityAdapter, ClaudeAdapter, CodexAdapter, JobOptions,  # noqa: E402
                         _sandbox_as_config, codex_windows, parse_resets_in)
from lb.config import Account, Config, Settings  # noqa: E402
from lb.router import plan  # noqa: E402
from lb.runner import JobRequest, execute, format_response  # noqa: E402

NOW = 1_800_000_000.0

CLAUDE_OK = "\n".join(json.dumps(x) for x in [
    {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.02, "resetsAt": NOW + 3600, "status": "allowed"},
        "seven_day": {"utilization": 0.4, "resetsAt": NOW + 86400, "status": "allowed"}}}},
    {"type": "system", "subtype": "init", "model": "claude-haiku-5-5"},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "ok", "num_turns": 1,
     "session_id": "sess-1", "total_cost_usd": 0.003},
])

AGY_LIMIT_STDOUT = (
    "error: Third-party quota reached. Resets in 98h13m1s.\n"
    'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Third-party quota reached. Resets in 98h13m1s.",'
    '"status":"RESOURCE_EXHAUSTED","error_code":429}\n'
    '{"conversation_id":"c1","status":"ERROR","response":"","error":"Third-party quota reached. '
    'Resets in 98h13m1s.","num_turns":1,"usage":{"output_tokens":0}}\n'
)

AGY_USAGE = {"command": {"data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.6, "reset_time": "2026-12-13T05:07:19Z"},
        {"window": "5h", "remaining_fraction": 0.98, "reset_time": "2026-12-08T01:31:47Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0, "reset_time": "2026-12-11T23:09:55Z"},
        {"window": "5h", "disabled": True, "remaining_fraction": 1}]}]}}}


def acct(id_, platform, **kw):
    return Account(id=id_, platform=platform, command=kw.pop("command", platform), **kw)


def cfg_of(*accounts, **settings):
    return Config(settings=Settings(**settings), accounts=list(accounts))


def windows(pct5, pctw, resets=NOW + 3600):
    return {"5h": {"pct": pct5, "resets_at": resets}, "weekly": {"pct": pctw, "resets_at": resets}}


def state_of(**groups):
    """state_of(acct_id={"default": windows(...)})"""
    return {"accounts": {a: {"groups": {g: {"windows": w, "updated_at": NOW} for g, w in gs.items()},
                             "cooldowns": {}} for a, gs in groups.items()}}


class AdapterTests(unittest.TestCase):
    def test_claude_success_and_windows(self):
        out = ClaudeAdapter().parse(acct("c", "claude"), None, CLAUDE_OK, "", 0, Path("."))
        self.assertTrue(out.ok)
        self.assertEqual(out.text, "ok")
        self.assertEqual(out.session_id, "sess-1")
        self.assertEqual(out.windows["5h"]["pct"], 2.0)
        self.assertEqual(out.windows["weekly"]["pct"], 40.0)

    def test_claude_rejected_is_rate_limited(self):
        lines = [
            {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": NOW + 600}},
            {"type": "result", "subtype": "success", "is_error": True,
             "result": "You've hit your limit", "num_turns": 1},
        ]
        out = ClaudeAdapter().parse(acct("c", "claude"), None,
                                    "\n".join(map(json.dumps, lines)), "", 1, Path("."))
        self.assertFalse(out.ok)
        self.assertTrue(out.rate_limited)
        self.assertEqual(out.retry_at, NOW + 600)
        self.assertFalse(out.started_work)

    def test_claude_build_review_mode(self):
        a = acct("c", "claude", mode_args={"review": ["--permission-mode", "plan"]})
        spec = ClaudeAdapter().build(a, "claude-opus-5-5", "high", "hi", Path("."), Path("."),
                                     JobOptions(mode="review", allowed_tools=["Bash(git status*)"],
                                                max_budget_usd=2))
        self.assertIn("plan", spec.argv)
        self.assertEqual(spec.argv[-2:], ["--allowedTools", "Bash(git status*)"])
        self.assertIn("--effort", spec.argv)
        self.assertEqual(spec.stdin_text, "hi")

    def test_agy_quota_error(self):
        out = AntigravityAdapter().parse(acct("a", "antigravity"), None, AGY_LIMIT_STDOUT, "", 0, Path("."))
        self.assertFalse(out.ok)
        self.assertTrue(out.rate_limited)
        self.assertFalse(out.started_work)
        self.assertAlmostEqual(out.retry_at - time.time(), 98 * 3600 + 13 * 60 + 1, delta=5)

    def test_agy_denied_permissions_is_failure(self):
        stdout = '{"conversation_id":"c","status":"SUCCESS","response":"","denied_actions":["read_file"]}\n'
        out = AntigravityAdapter().parse(acct("a", "antigravity"), None, stdout, "", 0, Path("."))
        self.assertFalse(out.ok)
        self.assertIn("dangerously-skip-permissions", out.error)

    def test_agy_build_never_passes_effort(self):
        spec = AntigravityAdapter().build(acct("a", "antigravity"), "gemini-4-neon-high", "high",
                                          "hi", Path("."), Path("."), JobOptions())
        self.assertNotIn("--effort", spec.argv)
        self.assertEqual(spec.argv[-2:], ["-p", "hi"])

    def test_agy_usage_groups(self):
        groups = dict(AntigravityAdapter.windows_from_usage(AGY_USAGE))
        self.assertAlmostEqual(groups["Gemini Models"]["weekly"]["pct"], 40.0)
        self.assertEqual(groups["Claude and GPT models"]["weekly"]["pct"], 100.0)
        self.assertTrue(groups["Claude and GPT models"]["5h"]["disabled"])

    def test_codex_windows(self):
        w, reached = codex_windows({"primary": {"used_percent": 24.0, "window_minutes": 10080,
                                                "resets_at": 5}, "secondary": None,
                                    "rate_limit_reached_type": None})
        self.assertEqual(w, {"weekly": {"pct": 24.0, "resets_at": 5, "disabled": False}})
        self.assertFalse(reached)

    def test_codex_resume_uses_config_sandbox(self):
        self.assertEqual(_sandbox_as_config(["-s", "workspace-write", "--x"]),
                         ["-c", 'sandbox_mode="workspace-write"', "--x"])
        a = acct("x", "codex", mode_args={"edit": ["-s", "workspace-write"]})
        spec = CodexAdapter().build(a, None, None, "p", Path("/w"), Path("/j"),
                                    JobOptions(resume_session="S1"))
        self.assertEqual(spec.argv[:4], ["codex", "exec", "resume", "S1"])
        self.assertNotIn("-s", spec.argv)
        self.assertNotIn("-C", spec.argv)

    def test_resets_in(self):
        self.assertAlmostEqual(parse_resets_in("Resets in 2h5m") - time.time(), 7500, delta=5)
        self.assertIsNone(parse_resets_in("no time here"))


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.cfg = cfg_of(
            acct("claude-main", "claude"),
            acct("codex-main", "codex"),
            acct("agy", "antigravity", quota_groups={"gemini": "Gemini", "*": "3p"}))

    def test_balance_picks_least_used(self):
        s = state_of(**{"claude-main": {"default": windows(10, 60)},
                        "codex-main": {"default": windows(5, 24)}})
        p = plan(self.cfg, s, {"claude": ["opus"], "codex": ["gpt-6.2-sol"]}, {}, now=NOW)
        self.assertEqual(p.candidates[0].account.id, "codex-main")
        self.assertIn("claude-main/opus", p.explain(p.candidates[0]))

    def test_ordered_prefers_first_platform(self):
        s = state_of(**{"claude-main": {"default": windows(10, 60)},
                        "codex-main": {"default": windows(5, 24)}})
        p = plan(self.cfg, s, {"claude": ["opus"], "codex": []}, {}, strategy="ordered", now=NOW)
        self.assertEqual(p.candidates[0].account.id, "claude-main")

    def test_agy_falls_back_within_platform_by_quota_group(self):
        s = state_of(agy={"3p": windows(0, 100), "Gemini": windows(2, 39)})
        p = plan(self.cfg, s, {"antigravity": ["claude-opus-5-5-high", "gemini-4-neon-high"]}, {}, now=NOW)
        self.assertEqual(p.candidates[0].model, "gemini-4-neon-high")
        self.assertEqual(p.skipped[0].model, "claude-opus-5-5-high")

    def test_cooldown_blocks(self):
        s = state_of(**{"codex-main": {"default": windows(1, 1)}})
        s["accounts"]["codex-main"]["cooldowns"]["default"] = {"until": NOW + 60, "reason": "429"}
        p = plan(self.cfg, s, {"codex": []}, {}, now=NOW)
        self.assertEqual(p.candidates, [])
        self.assertIn("cooling down", p.skipped[0].reason)

    def test_reset_window_counts_as_zero_and_unknown_is_estimate(self):
        s = state_of(**{"codex-main": {"default": windows(99, 99, resets=NOW - 1)}})
        p = plan(self.cfg, s, {"codex": [], "claude": []}, {}, now=NOW)
        self.assertEqual(p.candidates[0].account.id, "codex-main")
        self.assertFalse(p.candidates[1].known)

    def test_running_jobs_add_penalty(self):
        s = state_of(**{"claude-main": {"default": windows(10, 10)},
                        "codex-main": {"default": windows(12, 12)}})
        p = plan(self.cfg, s, {"claude": [], "codex": []}, {("claude-main", "default"): 1}, now=NOW)
        self.assertEqual(p.candidates[0].account.id, "codex-main")

    def test_sooner_weekly_reset_wins_at_equal_usage(self):
        # Same 40% used; claude's week resets in 1 day, codex's in 6: use claude's before it's lost.
        s = state_of(**{"claude-main": {"default": {"weekly": {"pct": 40, "resets_at": NOW + 86400}}},
                        "codex-main": {"default": {"weekly": {"pct": 40, "resets_at": NOW + 6 * 86400}}}})
        p = plan(self.cfg, s, {"codex": [], "claude": []}, {}, now=NOW)
        self.assertEqual(p.candidates[0].account.id, "claude-main")
        self.assertAlmostEqual(p.candidates[0].room, 0.6 * 7, places=2)

    def test_bigger_plan_wins_at_equal_usage(self):
        cfg = cfg_of(acct("claude-main", "claude"), acct("codex-main", "codex", capacity=5))
        s = state_of(**{"claude-main": {"default": windows(30, 30)},
                        "codex-main": {"default": windows(30, 30)}})
        p = plan(cfg, s, {"claude": [], "codex": []}, {}, now=NOW)
        self.assertEqual(p.candidates[0].account.id, "codex-main")
        self.assertIn("5x plan", p.candidates[0].detail)

    def test_tightest_window_decides(self):
        # Plenty of weekly room, but the 5h window is nearly spent with hours to go.
        s = state_of(**{"claude-main": {"default": {
            "5h": {"pct": 90, "resets_at": NOW + 4 * 3600},
            "weekly": {"pct": 10, "resets_at": NOW + 86400}}},
            "codex-main": {"default": windows(50, 50, resets=NOW + 3 * 86400)}})
        p = plan(self.cfg, s, {"claude": [], "codex": []}, {}, now=NOW)
        self.assertEqual(p.candidates[0].account.id, "codex-main")

    def test_capacity_per_quota_group(self):
        a = acct("agy", "antigravity", quota_groups={"gemini": "Gemini", "*": "3p"},
                 capacity={"Gemini": 2, "*": 1})
        self.assertEqual((a.capacity_for("Gemini"), a.capacity_for("3p")), (2.0, 1.0))

    def test_effort_suffix(self):
        p = plan(self.cfg, state_of(), {"codex": ["gpt-6.2-sol:high"]}, {}, now=NOW)
        self.assertEqual((p.candidates[0].model, p.candidates[0].effort), ("gpt-6.2-sol", "high"))

    def test_windows_listed_5h_then_weekly_with_na(self):
        s = state_of(**{"codex-main": {"default": {"weekly": {"pct": 36, "resets_at": None}}},
                        "agy": {"Gemini": {"weekly": {"pct": 45}, "5h": {"pct": 0}}}})
        p = plan(self.cfg, s, {"codex": [], "antigravity": ["gemini-4-neon-high"]}, {}, now=NOW)
        details = {c.account.id: c.detail for c in p.candidates}
        self.assertTrue(details["codex-main"].startswith("5h N/A / weekly 36%"))
        self.assertTrue(details["agy"].startswith("5h 0% / weekly 45%"))

    def test_per_window_caps(self):
        cfg = cfg_of(acct("claude-main", "claude", caps={"5h": 95, "weekly": 95}),
                     acct("claude-z", "claude", caps={"5h": 80}), cap_pct=99)
        s = state_of(**{"claude-main": {"default": windows(10, 95)},
                        "claude-z": {"default": windows(85, 10)}})
        p = plan(cfg, s, {"claude": []}, {}, now=NOW)
        self.assertEqual(p.candidates, [])
        self.assertEqual({k.account_id for k in p.skipped}, {"claude-main", "claude-z"})
        s = state_of(**{"claude-main": {"default": windows(10, 94)},
                        "claude-z": {"default": windows(79, 98)}})   # weekly falls back to cap_pct 99
        p = plan(cfg, s, {"claude": []}, {}, now=NOW)
        self.assertEqual(len(p.candidates), 2)

    def test_explicit_only_account_needs_pin(self):
        cfg = cfg_of(
            acct("antigravity-main", "antigravity", models=["gemini-*"], quota_groups={"*": "Gemini"}),
            acct("claude-antigravity", "antigravity", models=["claude-*", "gpt-*"],
                 explicit_only=True, default_model="claude-sonnet-5-5-high",
                 quota_groups={"*": "3p"}))
        p = plan(cfg, state_of(), {"antigravity": ["claude-opus-5-5-high", "gemini-4-neon-high"]},
                 {}, now=NOW)
        self.assertEqual([c.label for c in p.candidates], ["antigravity-main/gemini-4-neon-high"])
        p = plan(cfg, state_of(), None, {}, now=NOW)
        self.assertEqual([c.account.id for c in p.candidates], ["antigravity-main"])
        p = plan(cfg, state_of(), {"antigravity": []}, {}, now=NOW,
                 only_accounts=["claude-antigravity"])
        self.assertEqual([c.label for c in p.candidates], ["claude-antigravity/claude-sonnet-5-5-high"])
        p = plan(cfg, state_of(), {"antigravity": ["gemini-4-neon-high"]}, {}, now=NOW,
                 only_accounts=["claude-antigravity"])
        self.assertEqual(p.candidates, [])


FAKE_AGY_LIMITED = r"""
import sys
print('AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429,"short_error":"quota. Resets in 1h"}')
print('{"conversation_id":"c","status":"ERROR","response":"","error":"quota reached. Resets in 1h","usage":{"output_tokens":0}}')
"""

FAKE_CLAUDE = r"""
import json, os, sys
prompt = sys.stdin.read()
print('{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","unifiedWindows":{"five_hour":{"utilization":0.1,"resetsAt":9999999999}}}}')
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": f"echo: {prompt} cwd={os.getcwd()}", "num_turns": 1, "session_id": "s9"}))
"""

FAKE_SLOW = r"""
import sys, time
sys.stdin.read()
time.sleep(30)
"""


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        os.environ["LB_HOME"] = str(self.home / "lbhome")
        os.environ.pop("LB_DEPTH", None)
        self.work = self.home / "work"
        self.work.mkdir()

    def tearDown(self):
        os.environ.pop("LB_HOME", None)
        self.tmp.cleanup()

    def fake(self, name, body):
        py = self.home / f"{name}.py"
        py.write_text(textwrap.dedent(body), encoding="utf-8")
        if os.name == "nt":
            p = self.home / f"{name}.cmd"
            p.write_text(f'@echo off\n"{sys.executable}" "{py}" %*\n', encoding="utf-8")
            return str(p)
        p = self.home / name
        p.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return str(p)

    def test_failover_from_rate_limited_account(self):
        cfg = cfg_of(acct("agy", "antigravity", command=self.fake("agy", FAKE_AGY_LIMITED)),
                     acct("claude-main", "claude", command=self.fake("claude", FAKE_CLAUDE)),
                     poll_cache_sec=10**9)
        # Make agy look emptier so it is tried first.
        st.record_windows("agy", "default", windows(0, 0, resets=time.time() + 3600), "test")
        st.record_windows("claude-main", "default", windows(30, 30, resets=time.time() + 3600), "test")
        res = execute(JobRequest(prompt="hello", cwd=str(self.work),
                                 prefs={"antigravity": [], "claude": []}), cfg=cfg)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["account"], "claude-main")
        self.assertEqual(len(res["attempts"]), 2)
        self.assertIn("echo: hello", res["text"])
        self.assertIn("cwd=" + str(self.work).replace("/private", ""), res["text"].replace("/private", ""))
        cds = st.read_state()["accounts"]["agy"]["cooldowns"]
        self.assertGreater(cds["default"]["until"], time.time() + 3000)
        header = format_response(res)
        self.assertTrue(header.startswith("[lb] job="))
        self.assertIn("account=claude-main", header)
        self.assertIn("failed over from agy", header)
        # usage seen during the job was recorded
        self.assertEqual(st.read_state()["accounts"]["claude-main"]["groups"]["default"]["source"], "job")

    def test_nested_jobs_refused(self):
        os.environ["LB_DEPTH"] = "1"
        try:
            res = execute(JobRequest(prompt="x", cwd=str(self.work)), cfg=cfg_of(acct("c", "claude")))
        finally:
            os.environ.pop("LB_DEPTH")
        self.assertFalse(res["ok"])
        self.assertIn("nested", res["error"])

    def test_timeout_kills_job(self):
        cfg = cfg_of(acct("c", "claude", command=self.fake("slow", FAKE_SLOW)), poll_cache_sec=10**9)
        t0 = time.time()
        res = execute(JobRequest(prompt="x", cwd=str(self.work), timeout_sec=1), cfg=cfg)
        self.assertLess(time.time() - t0, 15)
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["error"])

    def test_edit_lock_blocks_second_job_in_same_folder(self):
        from lb.runner import LBError, cwd_lock
        with cwd_lock(self.work, "job-A"):
            with self.assertRaises(LBError) as ctx:
                with cwd_lock(self.work, "job-B"):
                    pass
            self.assertIn("job-A", str(ctx.exception))


def _rate_event(util5, utilw):
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": util5, "resetsAt": NOW + 3600, "status": "allowed"},
        "seven_day": {"utilization": utilw, "resetsAt": NOW + 86400, "status": "allowed"}}}})


class LiveUsageTests(unittest.TestCase):
    """Usage printed by a still-running job is recorded without a probe."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["LB_HOME"] = str(Path(self.tmp.name) / "lbhome")

    def tearDown(self):
        os.environ.pop("LB_HOME", None)
        self.tmp.cleanup()

    def running_job(self, job_id, account, stdout, pid=None):
        from lb.runner import jobs_dir
        d = jobs_dir() / job_id
        d.mkdir(parents=True)
        (d / "status.json").write_text(json.dumps(
            {"job_id": job_id, "state": "running", "pid": pid or os.getpid(),
             "account": account, "platform": "claude", "model": "claude-opus-5-5"}), encoding="utf-8")
        (d / f"0-{account}.stdout.log").write_text(stdout, encoding="utf-8")
        return d

    def test_latest_event_of_running_job_is_recorded(self):
        from lb.runner import refresh_live_usage
        cfg = cfg_of(acct("claude-a", "claude"), acct("claude-b", "claude"))
        st.record_windows("claude-a", "default", windows(1, 1), "probe", time.time() - 3600)
        # The tail read can start mid-line: a partial first line is skipped.
        log = '"partial": 1}\n' + _rate_event(0.10, 0.02) + "\n" + _rate_event(0.14, 0.05) + "\n"
        self.running_job("20260101-000000-aaaa", "claude-a", log)
        notes = refresh_live_usage(cfg)
        self.assertEqual(len(notes), 1)
        g = st.read_state()["accounts"]["claude-a"]["groups"]["default"]
        self.assertEqual(g["source"], "running job")
        self.assertEqual(g["windows"]["5h"]["pct"], 14.0)
        self.assertEqual(g["windows"]["weekly"]["pct"], 5.0)
        self.assertNotIn("claude-b", st.read_state().get("accounts", {}))

    def test_finished_jobs_are_ignored(self):
        from lb.runner import refresh_live_usage
        cfg = cfg_of(acct("claude-a", "claude"))
        d = self.running_job("20260101-000000-bbbb", "claude-a", _rate_event(0.5, 0.5) + "\n")
        s = json.loads((d / "status.json").read_text())
        s["state"] = "done"
        (d / "status.json").write_text(json.dumps(s))
        self.assertEqual(refresh_live_usage(cfg), [])

    def test_running_jobs_count_per_quota_group(self):
        from lb.runner import running_by_group
        agy = acct("agy-a", "antigravity",
                   quota_groups={"gemini": "Gemini Models", "*": "Claude and GPT models"})
        cfg = cfg_of(agy, acct("claude-a", "claude"))
        for job_id, account, model in [("20260101-000000-cccc", "agy-a", "gemini-4-neon-high"),
                                       ("20260101-000000-dddd", "agy-a", "gemini-4-neon-medium"),
                                       ("20260101-000000-eeee", "agy-a", "claude-opus-5-5-high"),
                                       ("20260101-000000-ffff", "claude-a", "claude-opus-5-5")]:
            d = self.running_job(job_id, account, "")
            s = json.loads((d / "status.json").read_text())
            s["model"] = model
            (d / "status.json").write_text(json.dumps(s))
        self.assertEqual(running_by_group(cfg), {("agy-a", "Gemini Models"): 2,
                                                 ("agy-a", "Claude and GPT models"): 1,
                                                 ("claude-a", "default"): 1})

    def test_running_penalty_applies_to_own_group_only(self):
        agy = acct("agy-a", "antigravity",
                   quota_groups={"gemini": "Gemini Models", "*": "Claude and GPT models"})
        cfg = cfg_of(agy)
        s = {"accounts": {"agy-a": {"groups": {
            "Gemini Models": {"windows": windows(10, 10), "updated_at": NOW},
            "Claude and GPT models": {"windows": windows(10, 10), "updated_at": NOW}}}}}
        idle = plan(cfg, s, {"antigravity": ["gemini-4-neon-high"]}, {}, now=NOW).candidates[0].room
        other = plan(cfg, s, {"antigravity": ["gemini-4-neon-high"]},
                     {("agy-a", "Claude and GPT models"): 1}, now=NOW).candidates[0].room
        same = plan(cfg, s, {"antigravity": ["gemini-4-neon-high"]},
                    {("agy-a", "Gemini Models"): 1}, now=NOW).candidates[0].room
        self.assertEqual(idle, other)
        self.assertLess(same, idle)

    def test_usage_status_refresh_may_probe_stale_claude(self):
        from unittest import mock

        from lb import mcp_server
        seen = {}

        def fake_refresh(cfg, platforms=None, probe=False, force=False):
            seen["probe"] = probe
            return []
        with mock.patch("lb.cli.refresh_usage", fake_refresh), \
                mock.patch("lb.cli.load_config", lambda: cfg_of(acct("claude-a", "claude"))):
            mcp_server.call_tool("usage_status", {"refresh": True})
        # None = "probe accounts with probe_when_stale whose usage is stale"
        self.assertIsNone(seen["probe"])

    def test_shared_login_records_only_own_groups(self):
        from unittest import mock

        from lb import runner
        cfg = cfg_of(acct("antigravity-main", "antigravity", quota_groups={"*": "Gemini Models"}),
                     acct("claude-antigravity", "antigravity",
                          quota_groups={"*": "Claude and GPT models"}))
        both = [(g, windows(1, 2), "poll", time.time())
                for g in ("Gemini Models", "Claude and GPT models")]
        fake = mock.Mock(refresh=lambda a, probe=False: both)
        with mock.patch.dict(runner.ADAPTERS, {"antigravity": fake}):
            runner.refresh_usage(cfg, force=True)
        accts = st.read_state()["accounts"]
        self.assertEqual(list(accts["antigravity-main"]["groups"]), ["Gemini Models"])
        self.assertEqual(list(accts["claude-antigravity"]["groups"]), ["Claude and GPT models"])

    def test_same_login_shares_cooldowns_by_group(self):
        g, c = (acct("antigravity-main", "antigravity", quota_groups={"*": "Gemini Models"}),
                acct("claude-antigravity", "antigravity", quota_groups={"*": "3p"}))
        other = acct("agy-2", "antigravity", quota_groups={"*": "3p"}, env={"HOME": "/x"})
        cfg = cfg_of(g, c, other)
        self.assertEqual([a.id for a in cfg.same_login(g, "3p")], ["antigravity-main", "claude-antigravity"])
        self.assertEqual([a.id for a in cfg.same_login(c, "Gemini Models")],
                         ["antigravity-main", "claude-antigravity"])
        self.assertEqual([a.id for a in cfg.same_login(other, "3p")], ["agy-2"])


if __name__ == "__main__":
    unittest.main()
