"""Exercise the real stdio server and workers with an isolated fake CLI."""
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from lb import mcp_server as server


class WakeTests(unittest.TestCase):
    def start(self, client, entrypoint="cli"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        fake = root / "fake.py"
        fake.write_text('import time\ntime.sleep(.25)\nprint(\'{"type":"result","subtype":"success",'
                        '"is_error":false,"result":"private answer"}\')\n')
        config = root / "config.toml"
        config.write_text('[[accounts]]\nid="test"\nplatform="claude"\n'
                          f'command={json.dumps(str(fake))}\n'
                          f'default_model="claude-sonnet-5-5"\n')
        # Use a Python wrapper to discard the CLI flags.
        if os.name == "nt":
            self.skipTest("POSIX fake executable")
        fake.write_text(f"#!{sys.executable}\n" + fake.read_text())
        fake.chmod(0o700)
        self.cwd = str(root)
        self.proc = subprocess.Popen([sys.executable, "-m", "lb", "mcp"], text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     env=dict(os.environ, LB_HOME=str(root), LB_CONFIG=str(config),
                                              LB_DEPTH="0", CLAUDE_CODE_ENTRYPOINT=entrypoint))
        self.addCleanup(self.close)
        self.messages = Queue()

        def read():
            for line in self.proc.stdout:
                self.messages.put(json.loads(line))
        threading.Thread(target=read, daemon=True).start()
        return self.rpc("initialize", {"clientInfo": {"name": client}})["capabilities"]

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=5)
        self.proc.stdout.close()

    def rpc(self, method, params):
        self.proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)) + "\n")
        self.proc.stdin.flush()
        reply = self.messages.get(timeout=10)
        self.assertEqual(reply["id"], 1)
        return reply["result"]

    def run_fake(self, wait, **kwargs):
        args = dict(prompt="test", cwd=self.cwd, mode="review", wait_sec=wait, **kwargs)
        result = self.rpc("tools/call", {"name": "run_job", "arguments": args})
        return result["content"][0]["text"]

    def test_channel(self):
        self.assertIn("claude/channel", self.start("claude-code")["experimental"])
        for expected, opts in [("ok", {}), ("error", {"resume_session": "no-account"})]:
            reply = self.run_fake(0, **opts)
            job = reply.split("job=")[1].split()[0]
            event = self.messages.get(timeout=10)
            self.assertEqual(event["method"], "notifications/claude/channel")
            self.assertEqual(event["params"]["meta"], {"job_id": job, "status": expected})
            self.assertNotIn("private answer", str(event))
            result = self.rpc("tools/call", {"name": "job_result", "arguments": {"job_id": job}})
            self.assertEqual(result["isError"], expected == "error")
        self.assertIn("private answer", self.run_fake(8))
        self.rpc("ping", {})  # no duplicate event for a synchronous result

    def test_vscode_panel(self):
        # The VS Code panel runs Claude Code headless, which drops channel events.
        self.assertNotIn("experimental", self.start("claude-code", entrypoint="claude-vscode"))
        job = self.run_fake(0).split("job=")[1].split()[0]
        result = self.rpc("tools/call", {"name": "job_wait", "arguments": {"job_ids": [job]}})
        self.assertIn("private answer", result["content"][0]["text"])
        self.rpc("ping", {})  # no channel event

    def test_other_client(self):
        self.assertNotIn("experimental", self.start("codex"))
        job = self.run_fake(0).split("job=")[1].split()[0]
        result = self.rpc("tools/call", {"name": "job_wait", "arguments": {"job_ids": [job]}})
        self.assertIn("private answer", result["content"][0]["text"])
        self.rpc("ping", {})

    def test_wait_any(self):
        pending = {"ok": None}
        lost = {"job_id": "b", "ok": False, "error": "lost"}
        with patch.object(server, "job_result", side_effect=[pending, lost, pending]):
            answer, error = server._wait_any(["a", "b"], 0)
            self.assertTrue(error)
            self.assertIn("job=b", answer)
            self.assertIn("status=running", server._wait_any(["a"], 0)[0])
