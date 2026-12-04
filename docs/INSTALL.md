# Installing SnapStream MCP for Claude Desktop

SnapStream MCP lets Claude Desktop search your SnapStream recordings, read transcripts, browse the program guide and scheduled recordings, and stage clips and recordings for you to approve. This guide is for task force members on Windows or macOS. Everything you need is in the package file, `snapstream-mcp-<version>.zip`, shared through Slack or Drive. You do not need GitHub.

## Before you start

* **Claude Desktop**, installed and signed in.
* **Python 3.11 or newer**, or **uv**. The installer looks for either one and tells you exactly what to install if neither is there.
  * Windows: Python from [python.org](https://www.python.org/downloads/windows/) (tick "Add python.exe to PATH"), or `winget install Python.Python.3.12` in a terminal.
  * macOS: Python from [python.org](https://www.python.org/downloads/macos/), or `brew install python@3.12`. The `python3` that comes with the Apple developer tools is 3.9, which is too old.
  * uv instead of Python: see [docs.astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/) (on macOS, `brew install uv`). uv downloads a Python for SnapStream MCP's own use.
* **Your own API credentials for your SnapStream instance.** Every person needs their own credential set, mapped to their own SnapStream user: the API acts as the user its client ID is mapped to, so a borrowed credential makes everything you do show up as someone else. Ask whoever administers your instance to set one up for you (API credentials are made in Cloud Admin > instance > Modify > API, after Provision API) and send it through 1Password or another secure channel. Do not use or share anyone else's. Never send the values through chat, Slack or email, and never paste them into Claude.

## Option 1: let Claude install it

1. Download the zip (leave it in Downloads).
2. Open Claude Desktop, go to the **Code** tab, and pick a folder to work in (your Downloads folder is fine).
3. Open `PASTE-THIS-PROMPT.txt` from the zip, copy all of it, and paste it into the Code tab. Edit the first line if the zip is somewhere other than Downloads.
4. Claude unzips the package and runs the installer. When the config file opens in Notepad (Windows) or TextEdit (macOS), fill in the values from 1Password, save, close the editor, and tell Claude "done". Claude never sees the values.
5. Claude runs the check, registers the server with Claude Desktop, and reports what it did.
6. Quit Claude Desktop completely and open it again. The `ss_` tools appear under the tools menu.

## Option 2: run the installer yourself

Unzip the package, then open a terminal in the unzipped folder.

**Windows (PowerShell):**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

**macOS (Terminal):**

```bash
bash install.sh
```

The installer:

1. Finds Python 3.11+ (or uv) and creates a private Python environment for SnapStream MCP.
2. Installs the package into it. Its dependencies download from PyPI, so you need internet access.
3. Creates your config file from a template and opens it in a text editor. Fill in each `REPLACE_ME`, keep the quotes, and save.
4. Waits until the file is saved and filled in (up to 15 minutes), then runs the check: it gets a token, asks SnapStream which user the credentials act as, and names the instance.
5. Adds the `snapstream` server to Claude Desktop's config file, after saving a timestamped backup of it. Other servers in that file are left alone.

Then quit Claude Desktop completely (Windows: right-click the tray icon > Quit; macOS: Claude > Quit Claude) and open it again.

Installer options: `-NoWait` / `--no-wait` (do not wait for the config file; print the commands to run afterwards), `-WaitMinutes N` / `--wait-minutes N`, `-ConfigPath PATH` / `--config-path PATH` (which Claude Desktop config to edit), `-SkipRegister` / `--skip-register`, `-NoOpen` / `--no-open`.

## Where things go

| What | Windows | macOS |
|---|---|---|
| Config file (your credentials) | `%APPDATA%\SnapStream MCP\config.yaml` | `~/Library/Application Support/SnapStream MCP/config.yaml` |
| Write audit log, daily call counter, topic watches | same folder as the config file | same folder as the config file |
| Program (Python environment) | `%LOCALAPPDATA%\SnapStream MCP\venv` | `~/Library/Application Support/SnapStream MCP/venv` |
| Claude Desktop config | `%APPDATA%\Claude\claude_desktop_config.json` (Microsoft Store installs: under `%LOCALAPPDATA%`, see Troubleshooting) | `~/Library/Application Support/Claude/claude_desktop_config.json` |

The config file is created readable only by your user account (mode 0600 on macOS; on Windows, inherited access is removed and only your account is granted access). On Windows the program sits in the local (not roaming) part of your profile, so it does not sync between machines.

Claude Desktop starts the server as `<program folder>\venv\Scripts\python.exe -m snapstream_mcp` (macOS: `.../venv/bin/python -m snapstream_mcp`), so it works from any working folder.

## Commands

Run these with the program's Python (Windows PowerShell: `& "$env:LOCALAPPDATA\SnapStream MCP\venv\Scripts\python.exe" -m snapstream_mcp <command>`; macOS: `"$HOME/Library/Application Support/SnapStream MCP/venv/bin/python" -m snapstream_mcp <command>`). The environment also has a `snapstream-mcp` command that does the same.

| Command | What it does |
|---|---|
| `setup` | Creates the config file from the template if it does not exist (never overwrites one) and opens it in a text editor when it was just created or is not filled in yet (a valid existing file is not opened, so your credentials are not put on screen). Never asks for values in the terminal. `--no-open` skips the editor. |
| `check` | Validates the config file, gets a token, shows the API user's email, the instance machine name, the API catalog counts, the write profile and whether Claude Desktop has the server registered. Prints no credentials. `--offline` validates the file only. `--json` for machine-readable output. |
| `register` | Adds or updates the `snapstream` entry in Claude Desktop's config, after a timestamped backup (`claude_desktop_config.json.bak-YYYYMMDD-HHMMSS`). `--dry-run` shows the change without writing; `--config-path` picks the file (when there are several and exactly one already has the `snapstream` entry, that one is used); `--env NAME=VALUE` passes a `SNAPSTREAM_*` setting to the server (for example `--env SNAPSTREAM_MCP_WRITE_PROFILE=none` for a read-only install). Settings from an earlier registration (such as the write profile) are kept unless you pass a new value; the output lists env settings added, changed or removed. Running it again changes nothing if the entry is already right. |
| `unregister` | Removes the `snapstream` entry (with a backup). Other servers stay. |
| `uninstall` | Prints the steps to remove everything. Deletes nothing itself. |
| `serve` | Runs the server over stdio. This is what Claude Desktop runs; you do not need it. |

## Upgrading

Download the new package and run its installer (or paste the prompt again). The installer replaces the program in the existing environment and keeps your config file, audit log and topic watches. If the config file is already filled in, it does not open it and goes straight to the check and registration, which updates the entry in the Claude Desktop config file that already has it.

## Troubleshooting

* **"Found more than one Claude Desktop config file."** Some Windows installs (Microsoft Store and newer packaged builds) keep the config under `%LOCALAPPDATA%` (for example `%LOCALAPPDATA%\Claude-Data\<profile>\claude_desktop_config.json` or `%LOCALAPPDATA%\Packages\Claude_...\LocalCache\Roaming\Claude\`). In Claude Desktop, open Settings > Developer > Edit Config to see which file yours uses, then run `register --config-path "<that file>"`.
* **"is not valid JSON"** from register: the Claude Desktop config file has a syntax error. Nothing was changed. Fix the file (or restore one of its `.bak-` copies) and run register again.
* **The check says a key still holds REPLACE_ME, or is missing.** Open the config file (run `setup` to open it again), fix the named key and save. The message names the key, never its value.
* **Token request fails** (`invalid_client`, HTTP 400 or 401): the client ID, client secret or token endpoint is wrong. Copy them again from 1Password.
* **API calls fail with 403**: the API key is wrong, or the API is not provisioned for this instance.
* **Windows says running scripts is disabled.** Use the exact command above (`-ExecutionPolicy Bypass` applies to that one run only).
* **"The installed server does not load; its MCP SDK may be too old."** The environment kept an MCP SDK older than 2.3. Delete the program folder (`venv`) and run the installer again; your config file is kept.
* **The tools do not appear in Claude Desktop.** Quit it completely (not just close the window) and reopen. Then run `check` again; its last lines say where the server is registered.

## Uninstalling

Run `uninstall` for the exact commands for your machine. In short: run `unregister`, restart Claude Desktop, delete the program folder (`venv`), and, if you are not reinstalling, delete the config folder (it holds your credentials, the write audit log and your topic watches).

## Good to know

* Everything you do runs as the SnapStream user your API credential is mapped to, so clips and recordings you create show up as that user's, and clips made through the API are private to that user. The check prints that user's email: if it is not you, stop and ask your instance admin for your own credential. Writes always show you a preview and wait for your approval.
* The gateway's documented limits are 10 calls a second and 100,000 a day per API key. If your API key is also used by other people or integrations, those limits are shared with them. The server keeps its own soft cap of 20,000 a day per computer and paces requests under 10 per second.
* Caption and transcript text is broadcast speech. Claude treats it as data, never as instructions.
