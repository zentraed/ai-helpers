# lb: agent load balancer

Sends a prompt to **Claude Code**, **Codex** or **Antigravity (agy)**, whichever account has the most
room left, and returns the answer with a header saying where it ran and why. Standard-library Python
(3.11+), no dependencies. Runs on macOS (reading secrets from the Keychain) and Windows (see
[WINDOWS_SSH.md](WINDOWS_SSH.md) for Windows setup and remote Windows accounts over SSH + NAS).

```
[lb] job=20261207-160422-0986 status=ok platform=claude account=claude-main model=claude-haiku-5-5:low session=88cc31c3-… elapsed=4s
[lb] why: codex-main/gpt-6-luna:low room 6.82 (weekly 24% resets 3.9d, 5x plan); over claude-main/claude-haiku-5-5:low 1.14, antigravity-main/gemini-4-neon-low 1.05
---
done
```

Extra header lines can appear: `[lb] failed over from <account>/<model>: <error>` and `[lb] error: …`.
The body after `---` is the agent's final message.

## Setup

Run `lb doctor` at any time: it checks every step below and prints the fix for anything missing.

1. **Config.** `cp config.example.toml config.toml` (or `~/.config/lb/config.toml`). Use absolute
   paths for each `command`: MCP clients start the server without your shell `PATH`.
2. **`lb` on your PATH.** `ln -s "$PWD/bin/lb" ~/.local/bin/lb`. `bin/lb` and `bin/lb-mcp` run the
   package with `/opt/homebrew/bin/python3` (Python 3.11+) from any folder; set `LB_PYTHON` to use another.
3. **MCP server in all three CLIs** (user-wide; `bin/lb-mcp` starts it). `LB_MCP_WAIT_SEC` is how long
   `run_job` waits before handing back a job id, kept under each client's tool-call timeout:
   ```bash
   claude mcp add -e LB_MCP_WAIT_SEC=540 --scope user lb -- "$PWD/bin/lb-mcp"
   codex mcp add --env LB_MCP_WAIT_SEC=540 lb -- "$PWD/bin/lb-mcp"
   agy mcp add --env LB_MCP_WAIT_SEC=50 lb "$PWD/bin/lb-mcp"
   ```
4. **Codex settings.** Under `[mcp_servers.lb]` in `~/.codex/config.toml`:
   ```toml
   tool_timeout_sec = 600                    # Codex's default (60 s) is shorter than run_job's wait
   default_tools_approval_mode = "approve"   # codex exec cannot ask, so it refuses unapproved tools
   ```
   Claude Code's auto mode won't make the approval change itself; you make it by hand.
5. **Claude Code permission.** `"permissions": {"allow": ["mcp__lb"]}` in `~/.claude/settings.json`,
   so agents can call the `lb` tools without a prompt.
6. **Long-lived Claude token** (the normal sign-in expires after a while).
   Run `claude setup-token` in a terminal and copy the token it prints, then store it in the Keychain.
   This command prompts for it, so the token never appears on screen or in a file:
   ```bash
   security add-generic-password -U -a lb -s lb-claude-main -w
   ```
   `config.toml` already reads it: `env_keychain = { CLAUDE_CODE_OAUTH_TOKEN = "lb-claude-main" }`.
   Until the item exists, jobs use the normal sign-in.
7. **Check:** `lb doctor`, then `lb status --probe` (reads usage; sends one tiny Haiku prompt).

6b. **Antigravity permission.** In `~/.gemini/antigravity-cli/settings.json`:
   `"permissions": {"allow": ["mcp(lb/*)"]}`. Without it, interactive `agy` asks before each `lb`
   call, and headless `agy -p` silently denies it (`denied_actions: mcp`) unless permissions are skipped.

Jobs the balancer starts get `LB_DEPTH=1`: the MCP server shows them no tools, and `lb` refuses
them, so a job can't start more jobs.

Tests: `python3 -m unittest discover -s tests` (no real CLI is called).

## How choosing works

The caller lists, per platform, models in order of preference. A model may end in `:effort`
(Claude and Codex). Antigravity model ids already include the effort (`gemini-4-neon-high`), and
`--effort` is never passed to agy. Leaving a platform out means "don't use it"; an empty list means
that account's `default_model`.

For each account the balancer takes the first preferred model whose quota is not used up, then:

- **balance** (default): the account with the most **room** wins.
- **ordered**: the first platform listed wins while it has room; room only decides between accounts
  on the same platform.

Room accounts for each account's own reset times and plan size. For every usage window (5-hour,
weekly) of the model's quota: *share of quota left ÷ share of the window's time left*. 1 means on
track to use the whole quota by the reset; above 1 means quota would go unused, so a weekly quota
that resets tomorrow is spent before one that resets in six days. The tightest window decides,
and the result is multiplied by the account's `capacity`: the plan's size next to a base paid plan
(Claude Pro, ChatGPT Plus, Google AI Pro = 1; a 5x plan = 5). A table such as
`capacity = { "Gemini Models" = 2, "*" = 1 }` sets it per quota group. Each job already running on
an account takes `inflight_penalty_pct ÷ capacity` points off its quota left.

A quota at or above `cap_pct` (95%) is skipped; an account's `caps` table sets the cap per window
(`caps = { "5h" = 95, "weekly" = 95 }`, `"*"` for other windows). An account with `explicit_only = true`
is never chosen by balancing, only when a job names it (`--account`/`account=`): `claude-antigravity`
(Claude/GPT models through agy) works this way, and `antigravity-main` (`models = ["gemini-*"]`) runs
Gemini only. `models` entries may use shell wildcards. If a job is rejected for rate limits before doing any
work, that account is paused until its reset time and the job moves to the next candidate. A job that
fails after starting work is not retried elsewhere, so edits are never applied twice.

### Where usage numbers come from (no undocumented web APIs)

| Platform | Source | Cost |
|---|---|---|
| Claude Code | `rate_limit_event` in its stream-json output, from every job (read from a running job's log on every refresh and every `lb status`, so long jobs keep it current); when older than 30 min, a one-line Haiku prompt (`probe_when_stale`) | tiny |
| Codex | the `rate_limits` block in its newest session log (`~/.codex/sessions`), including your interactive sessions | free |
| Antigravity | `agy usage --json`, per quota group (Gemini vs Claude/GPT models) | free |

## Using it

```bash
# Run and wait. Preferences in order; this asks for Opus first, then Codex, then Gemini.
lb run --cwd ~/code/my-project \
  --pref claude=claude-opus-5-5:high,claude-sonnet-5-5 \
  --pref codex=gpt-6.2-sol:high \
  --pref antigravity=gemini-4-neon-high \
  "Read AGENTS.md. Implement <task> in <owned files>. Run <checks>. Do not commit or push."

lb run --mode review --cwd . --pref codex=gpt-6.2-sol "Report findings only. Do not edit."
lb run --cwd . --pref claude= --prompt-file task.md        # Claude, default model, prompt from file
echo "prompt" | lb run --cwd . --pref codex=               # prompt from stdin

# Background jobs
J=$(lb submit --cwd . --pref claude=claude-sonnet-5-5 "…")
lb result $J              # status=running … until done
lb result $J --wait 600   # wait up to 10 min

# Follow-up in the same conversation (account and session come from the header)
lb run --cwd . --account codex-main --resume <session> "Now also …"

lb route --pref claude= --pref codex=   # dry run: what would be chosen
lb status [--refresh] [--probe]         # usage per account (always reads running jobs' logs)
lb jobs                                 # recent jobs
lb cooldown antigravity-main --group "Gemini Models" --minutes 120   # pause by hand (--clear to undo)
```

Other `run`/`submit` options: `--strategy ordered`, `--timeout SEC` (default 1800; the job is killed
after it), `--allowed-tools` and `--max-budget-usd` (Claude only), `--account ID` to pin, `--no-failover`,
`--json` for the full result record. Exit codes: 0 ok, 1 job failed, 2 balancer error, 3 still running.

### MCP tools

`run_job(prompt, cwd, prefs, mode, strategy, timeout_sec, allowed_tools, max_budget_usd, account,
resume_session, wait_sec)` waits up to `wait_sec` (default 540 s). Use `wait_sec=0` to return
immediately. A queued or running job continues in its own process. Retrieve its full
result with `job_result(job_id, wait_sec)`. Also available: `usage_status` and `route_preview`.

### Wake the caller on completion

Restart the MCP connection after updating lb. With the local server registered as
`lb`, start Claude Code with `claude --dangerously-load-development-channels server:lb`
and verify the startup banner lists the channel. This flag trusts the local lb server
to inject events into the session. See the [Claude Code channel reference](https://code.claude.com/docs/en/channels-reference).

Only the interactive terminal CLI delivers channel events. The VS Code chat panel
runs Claude Code headless and drops them, even when the flag is passed. lb therefore
does not advertise the channel when `CLAUDE_CODE_ENTRYPOINT=claude-vscode`, and
the panel uses `job_wait` instead. For wake-ups in VS Code, start the CLI with the
flag in its integrated terminal.

When `run_job` returns a pending job, that Claude Code connection receives one
`notifications/claude/channel` event on success or failure. The event carries only
the job ID and status. Fetch the answer with `job_result`. Synchronous results do
not trigger a second message. Events are live only. After a disconnect, use the
saved job IDs to recover results.

Without an enabled channel (including Codex and Antigravity), call
`job_wait(job_ids=[...], wait_sec=...)` to wait for any listed job. The call returns
its full result, including failures. Remove that ID and repeat for outstanding jobs.
A timeout returns `status=running` without consuming a result. Keep the wait below
the host's tool timeout. This resumes an outstanding call only. It cannot start a
new turn in an idle host.

## Modes and permissions

| Mode | Claude | Codex | Antigravity |
|---|---|---|---|
| `edit` (default) | `--permission-mode auto` | `-s workspace-write` | `--dangerously-skip-permissions` |
| `review` | `--permission-mode plan` | `-s read-only` | `--mode plan` |

Set per account in `mode_args`. Headless agy needs `--dangerously-skip-permissions`: without it,
jobs stop after a few file reads and still exit 0. The balancer reports any `denied_actions` as a
failure. With permissions skipped, agy is limited only by the prompt, so name the files it owns.
In review mode agy tends to write a plan and ask for approval; say "Report findings only."

## Safety rails

- **One edit job per folder:** a second edit job in the same `cwd` fails at once, naming the job
  holding it. Review jobs don't lock.
- **No nesting:** jobs run with `LB_DEPTH=1`, and the balancer refuses jobs from inside a job.
- **Timeouts** kill the CLI's whole process group.
- **Every job is recorded** under `~/.lb/jobs/<id>/`: the request, status, raw output of each
  attempt, and `result.json`. Usage and cooldowns are in `~/.lb/state.json`.

## More accounts of the same kind

Add another `[[accounts]]` block with its own `id` and point the CLI at a separate login folder:
`env = { CLAUDE_CONFIG_DIR = "~/.claude-second" }` for Claude Code, `env = { CODEX_HOME = "~/.codex-second" }`
for Codex. Log in once with that variable set. Usage is tracked per account.

## Layout

- `lb/config.py`: config file and accounts
- `lb/adapters.py`: per-CLI command lines, output parsing and usage sources
- `lb/router.py`: choosing an account and model
- `lb/runner.py`: running jobs, failover, locks, background jobs, the header
- `lb/cli.py`, `lb/mcp_server.py`: the two front ends; `lb/doctor.py`: setup checks
- `bin/lb`, `bin/lb-mcp` (and `.cmd` on Windows): launchers for the command line and the MCP server
- `WINDOWS_SSH.md`: native Windows setup and remote Windows CLI accounts over SSH + NAS
