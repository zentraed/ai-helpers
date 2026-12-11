# Windows setup and remote Windows accounts over SSH

`lb` runs natively on both macOS and Windows (Python 3.11+, standard library only). You can also add a Windows machine's CLI account as a remote account in a macOS `lb` config over SSH, sharing project folders through a NAS.

---

## Running `lb` natively on Windows

1. **Config.** Copy `config.example.toml` to `config.toml` (or `%USERPROFILE%\.config\lb\config.toml`) and set absolute `.exe` paths for each enabled account (e.g. `command = 'C:\Users\<win-user>\.local\bin\claude.exe'`). Set `enabled = false` on platforms not yet installed.
2. **`lb` on `PATH`.** Add `bin\` to your user `PATH`, or place a shim in `%USERPROFILE%\.local\bin\lb.cmd`:
   ```bat
   @echo off
   call "C:\path\to\load-balancer\bin\lb.cmd" %*
   ```
   Set `LB_PYTHON` if `python` on `PATH` is not Python 3.11+.
3. **MCP server.** Register `bin\lb-mcp.cmd` with each installed CLI:
   ```powershell
   claude mcp add -e LB_MCP_WAIT_SEC=540 --scope user lb -- "C:\path\to\load-balancer\bin\lb-mcp.cmd"
   ```
   Add `"mcp__lb"` to `permissions.allow` in `%USERPROFILE%\.claude\settings.json`.
4. **Long-lived Claude token.** Run `claude setup-token` and store `CLAUDE_CODE_OAUTH_TOKEN` as a Windows user environment variable (macOS Keychain `env_keychain` entries are ignored on Windows).
5. **Check:** `lb doctor`, then `lb status --probe`.

---

## Using a Windows CLI account from macOS `lb` via SSH + NAS

This lets macOS `lb` route jobs to a separate CLI account signed in on a Windows PC, with every SSH session automatically mounting the shared NAS drive (e.g. `Z:` on Windows ↔ `/Volumes/<share>` on macOS).

### 1. Install and start OpenSSH Server (Windows)

Run in **Terminal (Admin)**:

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
```

If the install reports `RestartNeeded : True`, the `sshd` service will not exist until Windows restarts. **Restart the PC**, then:

```powershell
Start-Service sshd; Set-Service -Name sshd -StartupType Automatic
Get-Service sshd   # should show Running
```

### 2. Allow SSH through the firewall

The installer's firewall rule `OpenSSH-Server-In-TCP` only applies to the **Private** network profile. If the Ethernet/LAN connection is classified as **Public**, SSH connections will hang silently even though ping works.

Mark the trusted LAN as Private (Admin):

```powershell
Set-NetConnectionProfile -InterfaceAlias "Ethernet" -NetworkCategory Private
```

*(The alternative, `Set-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -Profile Any`, also opens SSH on public networks and is not recommended.)*

### 3. Key-based login from macOS

Generate a key on macOS if you don't have one, and copy the public key:

```bash
ssh-keygen -t ed25519          # only if ~/.ssh/id_ed25519.pub doesn't exist
pbcopy < ~/.ssh/id_ed25519.pub
```

If `<win-user>` is a member of **Administrators**, Windows OpenSSH ignores `C:\Users\<win-user>\.ssh\authorized_keys` and reads `C:\ProgramData\ssh\administrators_authorized_keys` instead (see the `Match Group administrators` block in `C:\ProgramData\ssh\sshd_config`).

On Windows (Admin):

```powershell
Add-Content -Path "C:\ProgramData\ssh\administrators_authorized_keys" -Value "<public key line>" -Encoding ascii
icacls "C:\ProgramData\ssh\administrators_authorized_keys" /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F"
```

`sshd` ignores the file if permissions are broader, so the `icacls` step is required.

### 4. macOS SSH config

If your macOS username differs from `<win-user>`, set it explicitly in `~/.ssh/config`:

```sshconfig
Host <win-host> <win-host>.local
    HostName <win-host>.local
    User <win-user>
```

Listing both the short name and `.local` on `Host` ensures `ssh <win-host>.local` also sends `<win-user>` rather than falling back to the macOS username.

### 5. Automatic NAS mount in SSH sessions

#### Why it's needed
- Drives mapped on the Windows desktop are not visible in SSH sessions; each logon session has its own drive letters.
- A **key-based** SSH session has no Windows password behind it, so it cannot pass credentials to the NAS, and Credential Manager / DPAPI (`cmdkey`, `Export-Clixml`) do not work in it.
- Keeping Windows OpenSSH's default shell as `cmd.exe` (rather than PowerShell) allows using `cmd` **AutoRun** so the mount runs automatically for both interactive sessions and `ssh <win-host> <command>`.

#### 5a. Password file

Store the NAS password in plain text at `%USERPROFILE%\.nas\.nas` and restrict the folder to the user and `SYSTEM`:

```powershell
icacls "$env:USERPROFILE\.nas" /inheritance:r /grant "${env:USERNAME}:(OI)(CI)F" /grant "SYSTEM:(OI)(CI)F"
```

> **Note:** Anything running as `<win-user>` (or as an administrator) can read this file. If the NAS password changes, update `%USERPROFILE%\.nas\.nas`.

#### 5b. Mount script

Create `%USERPROFILE%\.nas\ssh-nas.cmd`:

```bat
@setlocal
@if not defined SSH_CONNECTION goto :eof
@if exist Z:\ goto :eof
@set /p NASPW=<"%USERPROFILE%\.nas\.nas"
@net use Z: \\<nas-host>\<share> "%NASPW%" /user:<nas-user> /persistent:no >nul 2>&1
```

Why each line is written this way:
- **`SSH_CONNECTION` check:** only runs in SSH sessions; ordinary `cmd` windows are untouched.
- **`if exist Z:\`:** skips remounting in nested `cmd` processes.
- **`setlocal`:** keeps `NASPW` out of the session environment.
- **`>nul 2>&1` and no output:** keeps stdout clean for `lb` and other tools invoked over SSH.
- **`@` per line instead of `@echo off`:** `@echo off` in an AutoRun script would suppress the prompt in every interactive `cmd` window.

#### 5c. Register as `cmd` AutoRun

In normal (non-admin) PowerShell:

```powershell
if (-not (Test-Path "HKCU:\Software\Microsoft\Command Processor")) { New-Item "HKCU:\Software\Microsoft\Command Processor" | Out-Null }
New-ItemProperty "HKCU:\Software\Microsoft\Command Processor" -Name AutoRun -Value "`"$env:USERPROFILE\.nas\ssh-nas.cmd`"" -PropertyType String -Force | Out-Null
```

### 6. Wire the remote account into macOS `lb`

Point a `[[accounts]]` block in macOS `config.toml` at an SSH wrapper (see `bin/claude-zentoffice` for an example) that maps `/Volumes/<share>/...` → `Z:\...`, runs the remote CLI over `ssh -q -o BatchMode=yes`, and uses the Windows account's own `CLAUDE_CODE_OAUTH_TOKEN`:

```toml
[[accounts]]
id = "claude-win"
platform = "claude"
capacity = 1
command = "/path/to/load-balancer/bin/claude-zentoffice"
default_model = "claude-sonnet-5-5"
probe_model = "haiku"
probe_when_stale = true
[accounts.mode_args]
edit = ["--permission-mode", "auto"]
review = ["--permission-mode", "plan"]
```

### 7. Verify

From macOS:

```bash
ssh <win-host> "dir Z:\\"
lb status --probe
lb doctor
```

On Windows, recent SSH sign-ins appear in the event log (`Accepted publickey for <win-user>` confirms key login):

```powershell
Get-WinEvent -LogName 'OpenSSH/Operational' -MaxEvents 10 | Format-Table TimeCreated,Message -Wrap
```

### Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Start-Service : Cannot find any service with service name 'sshd'` | Restart Windows after installing OpenSSH Server. |
| `ssh` hangs, ping works | Firewall: network profile is Public, but the SSH rule is Private-only (step 2). |
| Asked for a password despite the key | Wrong username sent (`ssh -G <win-host>.local \| grep '^user '`), key not in `administrators_authorized_keys`, or wrong `icacls` permissions on that file. |
| Log shows `Invalid user <mac-user>` | The `~/.ssh/config` `Host` line does not match the hostname used (step 4). |
| `Z:` missing in an SSH session | Run the `net use` line by hand without `>nul 2>&1` to see the error code: `53` = name not resolving (try the NAS IP), `86`/`1326` = bad credentials, `1219` = conflicting connection (`net use * /delete`). |

### Undo

```powershell
Remove-ItemProperty "HKCU:\Software\Microsoft\Command Processor" -Name AutoRun   # stop the auto-mount
Remove-Item -Recurse "$env:USERPROFILE\.nas"                                     # delete script and password
Stop-Service sshd; Set-Service sshd -StartupType Disabled                        # (Admin) turn off SSH server
```
