"""Command line for snapstream-mcp (console script `snapstream-mcp`, or `python -m snapstream_mcp`).

Subcommands:
  serve        run the MCP server over stdio (the default when no subcommand is given)
  setup        create the per-user config file from a template and open it in a text editor
  check        validate the config, get a token, and confirm who and what the credentials reach
  register     add or update the "snapstream" entry in the Claude Desktop config (with a backup)
  unregister   remove that entry (with a backup)
  uninstall    print how to remove the program, the registration and the data

Nothing here reads credentials from stdin or prints them: setup opens the file so the user types
the values into it, and check prints only labels, host names, the API user's email address and
counts. None of the subcommands prompts on stdin.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import __version__
from . import desktop
from .config import (
    SECRETS_ENV,
    ConfigError,
    Settings,
    config_candidates,
    data_dir,
    find_config,
    install_dir,
    is_source_checkout,
    load_config,
    permission_problem,
    shadowed_configs,
    user_config_dir,
    user_config_path,
    write_private_file,
)

EXIT_OK = 0
EXIT_FAILED = 1   # check: the config is valid but the token or API call failed
EXIT_ACTION = 2   # the user has to do something first (fill in the config, pick a Desktop config, fix a file)

SOURCE_LABELS = {
    "env": f"{SECRETS_ENV}",
    "user": "per-user config",
    "repo": "repo secrets.yaml (developer checkout)",
}

CONFIG_TEMPLATE = """\
# SnapStream MCP configuration: the API credentials for one SnapStream instance.
#
# How to fill this in
#   1. Get the values from the person who holds your instance's API credentials, through
#      1Password or another secure channel. Today each instance has ONE shared credential set
#      (Cloud Admin > instance > Modify > API, shown after Provision API), and every call made
#      with it runs as the single SnapStream user mapped to that API client.
#   2. Replace each REPLACE_ME below with the matching value. Keep the quotes.
#   3. Save this file and close the editor.
#   4. Run the check:  snapstream-mcp check   (or: python -m snapstream_mcp check)
#
# Keep these values private
#   * Never paste them into Claude, chat, Slack or email. Claude never needs to see them.
#   * This file is readable only by your user account. Do not copy it to a shared folder.

# Optional label shown by ss_status, for example yourstation.cloud.snapstream.com
instance: ""

# "Base URL" on the Provision API screen (https only)
base_url: "https://REPLACE_ME"

# Cognito token endpoint (https only)
token_endpoint: "https://REPLACE_ME"

# Cognito app client
client_id: "REPLACE_ME"
client_secret: "REPLACE_ME"

# Sent as the x-api-key header
api_key: "REPLACE_ME"

# Space-separated scopes, only if the Provision API screen lists any; otherwise leave empty
scopes: ""
"""


def _print(text: str = "") -> None:
    print(text, flush=True)


def _emit_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str), flush=True)


def _python() -> str:
    return os.path.abspath(sys.executable)


def _self_command(sub: str, platform: Optional[str] = None) -> str:
    """A follow-up command line to show the user. On Windows it is PowerShell's call-operator form
    (the terminal INSTALL.md and install.ps1 use; a bare quoted path followed by arguments is a
    PowerShell parse error), elsewhere a POSIX shell line."""
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return f'& "{_python()}" -m snapstream_mcp {sub}'
    return f'"{_python()}" -m snapstream_mcp {sub}'


# ------------------------------------------------------------------------------ serve
def cmd_serve(_args: argparse.Namespace) -> int:
    from .server import main as serve_main

    serve_main()
    return EXIT_OK


# ------------------------------------------------------------------------------ setup
def open_in_editor(path: Path, platform: Optional[str] = None) -> bool:
    """Open the file in a plain text editor without waiting for it. Returns False if none could
    be started (the caller then tells the user to open the file)."""
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        cmd = ["notepad.exe", str(path)]
    elif platform == "darwin":
        cmd = ["open", "-t", str(path)]
    else:
        cmd = ["xdg-open", str(path)]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def setup_target(explicit: Optional[str]) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    override = os.environ.get(SECRETS_ENV, "").strip()
    return Path(override).expanduser() if override else user_config_path()


def cmd_setup(args: argparse.Namespace) -> int:
    report: Dict[str, Any] = {}
    if not args.path and not os.environ.get(SECRETS_ENV, "").strip():
        source, found = find_config()
        if source == "repo" and found.is_file():
            msg = (f"This copy runs from a source checkout and uses {found}, which takes precedence over a "
                   f"per-user config file, so none was created (it would not be used). Pass --path to create one anyway.")
            if args.json:
                _emit_json({"action": "skipped", "reason": msg, "config_path": str(found)})
            else:
                _print(msg)
            return EXIT_OK
    target = setup_target(args.path)
    report["config_path"] = str(target)
    if target.exists():
        report["action"] = "exists"
        report["note"] = "The config file already exists and was not changed."
    else:
        try:
            report["permissions"] = write_private_file(target, CONFIG_TEMPLATE)
        except FileExistsError:
            report["action"] = "exists"
        except OSError as exc:
            msg = f"Could not create {target} ({type(exc).__name__})."
            if args.json:
                _emit_json({"action": "error", "error": msg, "config_path": str(target)})
            else:
                _print(msg)
            return EXIT_ACTION
        else:
            report["action"] = "created"
    perm = permission_problem(target)
    if perm:
        report["permission_warning"] = perm
    try:
        load_config(target)
        report["config_valid"] = True
    except ConfigError as exc:
        report["config_valid"] = False
        report["needs"] = str(exc)
    # Open the editor only when there is something to fill in: a valid existing file (an upgrade)
    # would otherwise put the filled-in credentials on screen.
    opened = False
    needs_editing = report["action"] == "created" or not report["config_valid"]
    if not args.no_open and needs_editing:
        opened = open_in_editor(target)
    report["opened_in_editor"] = opened
    if report["config_valid"]:
        report["next"] = [f"Next, run: {_self_command('check')}"]
    else:
        report["next"] = [
            "Fill in the values (from 1Password or another secure channel), save the file and close the editor.",
            "Never paste the values into Claude or chat.",
            f"Then run: {_self_command('check')}",
        ]
    if args.json:
        _emit_json(report)
        return EXIT_OK
    _print(f"Config file: {target}")
    if report["action"] == "created":
        _print(f"Created it from the template (permissions: {report.get('permissions')}).")
    else:
        _print("It already exists; it was not changed.")
    if perm:
        _print(f"Warning: {perm}")
    if report["config_valid"]:
        _print("It is filled in and valid.")
    else:
        _print(f"Still to do: {report['needs']}")
    if args.no_open or not needs_editing:
        pass
    elif opened:
        _print("Opened it in a text editor.")
    else:
        _print("Could not open an editor; open the file above yourself.")
    for line in report["next"]:
        _print(line)
    return EXIT_OK


# ------------------------------------------------------------------------------ check
async def instance_machine_name(rt: Any) -> str:
    """The machine name that serves the tenant's Library: first media item -> its machine id ->
    Configuration/GetPublicMachineName. Read-only; "" when it cannot be determined (for example an
    empty library)."""
    try:
        client = rt.client()
        raw = await client.call("Library", "GetMediaItems", {"index": 0, "count": 1})
        items = raw.get("GetMediaItemsResult") if isinstance(raw, dict) else raw
        if not items or not isinstance(items, list) or not isinstance(items[0], dict):
            return ""
        mid = items[0].get("FolderPathMachineId") or items[0].get("MachineId")
        if not mid:
            return ""
        name = await client.call("Configuration", "GetPublicMachineName", {"machineId": mid})
        name = name.get("GetPublicMachineNameResult") if isinstance(name, dict) else name
        return str(name or "").strip()
    except Exception:  # noqa: BLE001 - informational only
        return ""


def _make_runtime(cfg: Any) -> Any:
    from . import server

    return server.Runtime(config=cfg, settings=Settings.from_env())


async def collect_online(rt: Any) -> Dict[str, Any]:
    """Token, whoami, machine name and catalog counts for an existing runtime. Read-only: one
    token request and at most three read calls (AuthenticationManager/GetUserEmail,
    Library/GetMediaItems with count 1, Configuration/GetPublicMachineName)."""
    from . import server
    from .client import SnapStreamError

    server.set_runtime(rt)
    out: Dict[str, Any] = {}
    try:
        client = rt.client()
        await client.get_token()
        out["token"] = {"ok": True, "expires_in_seconds": client.token_seconds_left()}
    except SnapStreamError as exc:
        d = exc.to_dict()
        out["token"] = {"ok": False, "error": rt.redact(str(d.get("error") or d.get("message") or exc)),
                        "kind": d.get("kind"), "http_status": d.get("http_status")}
    except Exception as exc:  # noqa: BLE001
        out["token"] = {"ok": False, "error": rt.redact(f"{type(exc).__name__}: {exc}")}
    if out["token"]["ok"]:
        who = await server.ss_whoami()
        if isinstance(who, dict) and "error" not in who and isinstance(who.get("result"), str):
            out["whoami"] = {"ok": True, "email": who["result"]}
        else:
            err = who.get("error") if isinstance(who, dict) else "unexpected response"
            out["whoami"] = {"ok": False, "error": rt.redact(str(err)),
                             "kind": who.get("kind") if isinstance(who, dict) else None}
        out["instance_machine"] = await instance_machine_name(rt) or None
    counts = rt.catalog.counts()
    out["catalog"] = {k: counts[k] for k in ("services", "methods", "read", "write", "blocked")}
    out["write_profile"] = rt.policy.describe().get("profile")
    out["data_folder"] = str(data_dir(rt.settings.audit_file))
    return rt.redact.scrub(out)


def run_check(offline: bool = False, runtime_factory: Optional[Callable[[Any], Any]] = None) -> Dict[str, Any]:
    """Everything `check` reports, as a dict with an exit_code. Never contains credential values."""
    source, path = find_config()
    rep: Dict[str, Any] = {
        "version": __version__,
        "config": {"path": str(path), "source": SOURCE_LABELS.get(source, source)},
        "searched": [str(p) for _, p in config_candidates()],
    }
    shadowed = shadowed_configs()
    if shadowed:
        rep["config"]["shadowed"] = [
            f"{p} ({SOURCE_LABELS.get(s, s)}) exists but is not used; {path} takes precedence"
            for s, p in shadowed
        ]
    try:
        cfg = load_config()
    except ConfigError as exc:
        rep["config"].update({"ok": False, "error": str(exc)})
        rep["exit_code"] = EXIT_ACTION
        rep["result"] = "config needs attention"
        return rep
    rep["config"].update({"ok": True, "instance_label": cfg.instance or None,
                          "api_host": cfg.base_host, "token_host": cfg.token_host})
    perm = permission_problem(path)
    if perm:
        rep["config"]["permission_warning"] = perm
    if offline:
        rep["exit_code"] = EXIT_OK
        rep["result"] = "config valid (no network check)"
        return rep
    rt = (runtime_factory or _make_runtime)(cfg)

    async def go() -> Dict[str, Any]:
        try:
            return await collect_online(rt)
        finally:
            await rt.aclose()

    try:
        rep.update(asyncio.run(go()))
    finally:
        try:
            from . import server

            server.set_runtime(None)
        except Exception:  # noqa: BLE001
            pass
    try:
        rep["claude_desktop"] = desktop.registration_status()
    except Exception as exc:  # noqa: BLE001 - informational only
        rep["claude_desktop"] = {"error": type(exc).__name__}
    ok = rep.get("token", {}).get("ok") and rep.get("whoami", {}).get("ok")
    rep["exit_code"] = EXIT_OK if ok else EXIT_FAILED
    rep["result"] = "OK" if ok else "FAILED"
    return rep


def _print_check(rep: Dict[str, Any]) -> None:
    c = rep["config"]
    _print(f"SnapStream MCP {rep['version']}")
    _print(f"config: {c['path']} ({c['source']})")
    for line in c.get("shadowed") or []:
        _print(f"  warning: {line}")
    if not c.get("ok"):
        _print(f"  problem: {c.get('error')}")
        _print(f"result: {rep['result']}")
        return
    _print(f"  valid; instance label: {c.get('instance_label') or '(none)'}; API host: {c.get('api_host')}; token host: {c.get('token_host')}")
    if c.get("permission_warning"):
        _print(f"  warning: {c['permission_warning']}")
    tok = rep.get("token")
    if tok is not None:
        if tok.get("ok"):
            _print(f"token: OK (expires in {tok.get('expires_in_seconds')} s)")
        else:
            _print(f"token: FAILED ({tok.get('kind') or ''} {tok.get('http_status') or ''} {tok.get('error') or ''})".replace("  ", " "))
    who = rep.get("whoami")
    if who is not None:
        _print(f"API user: {who['email']}" if who.get("ok") else f"API user: FAILED ({who.get('error')})")
    if "instance_machine" in rep:
        _print(f"instance machine: {rep['instance_machine'] or '(unknown; the library may be empty)'}")
    if "catalog" in rep:
        cat = rep["catalog"]
        _print(f"catalog: {cat['methods']} methods in {cat['services']} services (read {cat['read']}, write {cat['write']}, blocked {cat['blocked']})")
    if "write_profile" in rep:
        _print(f"write profile: {rep['write_profile']}")
    if "data_folder" in rep:
        _print(f"data folder: {rep['data_folder']}")
    cd = rep.get("claude_desktop")
    if isinstance(cd, dict) and "config_files" in cd:
        if cd.get("registered_in"):
            for r in cd["registered_in"]:
                _print(f"Claude Desktop: registered in {r['path']}")
        else:
            _print(f"Claude Desktop: not registered (run: {_self_command('register')})")
    _print(f"result: {rep['result']}")


def cmd_check(args: argparse.Namespace) -> int:
    rep = run_check(offline=args.offline)
    if args.json:
        _emit_json(rep)
    elif not args.quiet:
        _print_check(rep)
    return int(rep["exit_code"])


# --------------------------------------------------------------------------- register
def importable_elsewhere(python: str) -> bool:
    """True if `python -m snapstream_mcp` imports from a folder outside the repo (an installed
    copy). Runs the interpreter once with a temp working folder and no PYTHONPATH."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        res = subprocess.run(
            [python, "-c", "import snapstream_mcp"], cwd=tempfile.gettempdir(), env=env,
            capture_output=True, text=True, timeout=60, check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _parse_env(items: Sequence[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in items or []:
        name, sep, value = item.partition("=")
        name = name.strip()
        if not sep or not name:
            raise ValueError(f"--env takes NAME=VALUE (got {name or 'an empty name'}).")
        if not name.startswith("SNAPSTREAM_"):
            raise ValueError(f"--env only sets SNAPSTREAM_* settings (got {name}).")
        out[name] = value
    return out


def _restart_note() -> str:
    if sys.platform == "darwin":
        return "Quit Claude Desktop (Claude > Quit Claude) and open it again to load the change."
    return "Quit Claude Desktop completely (right-click its tray icon > Quit) and open it again to load the change."


def cmd_register(args: argparse.Namespace) -> int:
    try:
        env_vars = _parse_env(args.env)
        path = desktop.resolve_config_path(args.config_path, name=args.name)
    except (ValueError, desktop.DesktopConfigError) as exc:
        if args.json:
            _emit_json({"action": "error", "error": str(exc)})
        else:
            _print(str(exc))
        return EXIT_ACTION
    python = os.path.abspath(args.python) if args.python else _python()
    notes: List[str] = []
    if is_source_checkout() and not importable_elsewhere(python):
        from .config import PROJECT_DIR

        env_vars.setdefault("PYTHONPATH", str(PROJECT_DIR))
        notes.append("This copy runs from a source checkout that is not installed, so PYTHONPATH is set to the repo.")
    entry = desktop.server_entry(python, env_vars or None)
    try:
        res = desktop.register(path, entry, name=args.name, dry_run=args.dry_run)
    except (desktop.DesktopConfigError, OSError) as exc:
        msg = str(exc) if isinstance(exc, desktop.DesktopConfigError) else f"Could not write {path} ({type(exc).__name__}). Nothing was changed."
        if args.json:
            _emit_json({"action": "error", "error": msg, "config_path": str(path)})
        else:
            _print(msg)
        return EXIT_ACTION
    try:
        load_config()
    except ConfigError as exc:
        notes.append(f"The credentials are not ready yet: {exc}")
    if args.json:
        out = res.to_dict()
        out["notes"] = notes
        if res.changed and not args.dry_run:
            out["next"] = _restart_note()
        _emit_json(out)
        return EXIT_OK
    verb = {"added": "Added", "updated": "Updated", "unchanged": "Already registered, nothing changed:"}[res.action]
    prefix = "Dry run, would have: " if args.dry_run and res.changed else ""
    _print(f"{prefix}{verb} mcpServers.{args.name} in {path}")
    _print(f"  command: {entry['command']}")
    _print(f"  args: {' '.join(entry['args'])}")
    final_env = (res.entry or {}).get("env") or {}
    if final_env:
        _print(f"  env: {', '.join(sorted(final_env))}")
    for label, keys in (("added", res.env_added), ("changed", res.env_changed), ("removed", res.env_removed)):
        if keys:
            _print(f"  env {label}: {', '.join(keys)}")
    if res.created and not args.dry_run:
        _print("  (the file did not exist and was created)")
    if res.backup:
        _print(f"  backup of the previous file: {res.backup}")
    if res.other_servers:
        _print(f"  other servers left as they were: {', '.join(res.other_servers)}")
    for n in notes:
        _print(f"Note: {n}")
    if res.changed and not args.dry_run:
        _print(_restart_note())
    return EXIT_OK


def cmd_unregister(args: argparse.Namespace) -> int:
    try:
        path = desktop.resolve_config_path(args.config_path, name=args.name)
        res = desktop.unregister(path, name=args.name, dry_run=args.dry_run)
    except (desktop.DesktopConfigError, OSError) as exc:
        msg = str(exc) if isinstance(exc, desktop.DesktopConfigError) else f"Could not update the Claude Desktop config ({type(exc).__name__}). Nothing was changed."
        if args.json:
            _emit_json({"action": "error", "error": msg})
        else:
            _print(msg)
        return EXIT_ACTION
    if args.json:
        _emit_json(res.to_dict())
        return EXIT_OK
    if res.action == "absent":
        _print(f"mcpServers.{args.name} is not in {path}; nothing changed.")
        return EXIT_OK
    prefix = "Dry run, would have removed" if args.dry_run else "Removed"
    _print(f"{prefix} mcpServers.{args.name} from {path}")
    if res.backup:
        _print(f"  backup of the previous file: {res.backup}")
    if not args.dry_run:
        _print(_restart_note())
    return EXIT_OK


# -------------------------------------------------------------------------- uninstall
def uninstall_steps(platform: Optional[str] = None) -> Dict[str, Any]:
    platform = sys.platform if platform is None else platform
    prog = install_dir(platform=platform)
    venv = prog / "venv"
    data = user_config_dir(platform=platform)
    if platform == "win32":
        rm_prog = f'Remove-Item -Recurse -Force "{venv}"'
        rm_data = f'Remove-Item -Recurse -Force "{data}"'
    else:
        rm_prog = f'rm -rf "{venv}"'
        rm_data = f'rm -rf "{data}"'
    return {
        "steps": [
            f"1. Remove the Claude Desktop entry: {_self_command('unregister', platform)}",
            "2. Quit Claude Desktop completely and open it again.",
            f"3. Remove the program (its Python environment): {rm_prog}",
            f"4. Optional, removes your credentials file, write audit log, call counter and topic watches: {rm_data}",
        ],
        "program_folder": str(venv),
        "data_folder": str(data),
        "note": "Keep the data folder if you plan to reinstall; the installer reuses config.yaml. Nothing was deleted.",
    }


def cmd_uninstall(args: argparse.Namespace) -> int:
    info = uninstall_steps()
    if args.json:
        _emit_json(info)
        return EXIT_OK
    _print("To uninstall SnapStream MCP (this command only prints the steps):")
    for s in info["steps"]:
        _print(s)
    _print(info["note"])
    return EXIT_OK


# ------------------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="snapstream-mcp",
        description="SnapStream MCP server and its setup commands. With no command, runs the server over stdio.",
    )
    p.add_argument("--version", action="version", version=f"snapstream-mcp {__version__}")
    sub = p.add_subparsers(dest="command", metavar="command")

    sub.add_parser("serve", help="run the MCP server over stdio (default)")

    s = sub.add_parser("setup", help="create the per-user config file from a template and open it in an editor")
    s.add_argument("--no-open", action="store_true", help="do not open the file in an editor")
    s.add_argument("--path", help="create the config file here instead of the per-user location")
    s.add_argument("--json", action="store_true", help="print the result as JSON")

    c = sub.add_parser("check", help="validate the config, get a token, and confirm the API user and instance")
    c.add_argument("--offline", action="store_true", help="only validate the config file (no network)")
    c.add_argument("--quiet", action="store_true", help="print nothing; the exit code is the result")
    c.add_argument("--json", action="store_true", help="print the result as JSON")

    def desktop_opts(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--config-path", help="the claude_desktop_config.json to edit (required when several are found)")
        sp.add_argument("--dry-run", action="store_true", help="show what would change without writing")
        sp.add_argument("--name", default=desktop.DEFAULT_ENTRY, help="the mcpServers entry name (default: snapstream)")
        sp.add_argument("--json", action="store_true", help="print the result as JSON")

    r = sub.add_parser("register", help="add or update the entry in the Claude Desktop config")
    desktop_opts(r)
    r.add_argument("--python", help="interpreter to register (default: the one running this command)")
    r.add_argument("--env", action="append", default=[], metavar="NAME=VALUE",
                   help="a SNAPSTREAM_* setting to pass to the server (repeatable), e.g. SNAPSTREAM_MCP_WRITE_PROFILE=none")

    u = sub.add_parser("unregister", help="remove the entry from the Claude Desktop config")
    desktop_opts(u)

    x = sub.add_parser("uninstall", help="print the steps to uninstall (deletes nothing)")
    x.add_argument("--json", action="store_true", help="print the steps as JSON")
    return p


COMMANDS = {
    None: cmd_serve,
    "serve": cmd_serve,
    "setup": cmd_setup,
    "check": cmd_check,
    "register": cmd_register,
    "unregister": cmd_unregister,
    "uninstall": cmd_uninstall,
}


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    return COMMANDS[args.command](args)


def entry() -> None:
    """Console script entry point."""
    sys.exit(main())
