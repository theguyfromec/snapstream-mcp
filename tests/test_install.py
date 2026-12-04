"""Area 5: per-user config and data locations, the snapstream-mcp command line (setup, check,
register, unregister, uninstall), and the install package build.

Offline: every path points into tmp_path (the autouse guard in conftest also moves APPDATA,
LOCALAPPDATA, XDG_* and SNAPSTREAM_MCP_HOME there), the repo's secrets.yaml is replaced by a temp
path before anything looks for it, and the API is an httpx.MockTransport."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from snapstream_mcp import __version__, cli, config, desktop, server
from snapstream_mcp.config import ConfigError, Settings, data_dir, load_config

from .conftest import BASE_URL, FAKE_API_KEY, FAKE_CLIENT_ID, FAKE_CLIENT_SECRET, TOKEN_URL, MockApi, no_secrets

ROOT = Path(__file__).resolve().parent.parent

GOOD_YAML = "\n".join([
    'instance: "unit.example.test"',
    f'base_url: "{BASE_URL}"',
    f'token_endpoint: "{TOKEN_URL}"',
    f'client_id: "{FAKE_CLIENT_ID}"',
    f'client_secret: "{FAKE_CLIENT_SECRET}"',
    f'api_key: "{FAKE_API_KEY}"',
    'scopes: ""',
]) + "\n"


@pytest.fixture
def paths(tmp_path, monkeypatch):
    """No SNAPSTREAM_MCP_SECRETS, a temp per-user folder and a temp stand-in for the repo's
    secrets.yaml (so the real one is never looked at)."""
    monkeypatch.delenv("SNAPSTREAM_MCP_SECRETS", raising=False)
    home = tmp_path / "userhome"
    monkeypatch.setenv("SNAPSTREAM_MCP_HOME", str(home))
    repo = tmp_path / "repo" / "secrets.yaml"
    monkeypatch.setattr(config, "DEFAULT_SECRETS_PATH", repo)
    monkeypatch.setattr(config, "is_source_checkout", lambda: True)
    return {"home": home, "user": home / "config.yaml", "repo": repo}


@pytest.fixture
def no_stdin(monkeypatch):
    class Boom(io.StringIO):
        def read(self, *a):  # noqa: D401
            raise AssertionError("a command read stdin")

        readline = read

    monkeypatch.setattr(sys, "stdin", Boom())


def _write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# ------------------------------------------------------------------ config search order
def test_env_path_wins_even_when_missing(paths, monkeypatch, tmp_path):
    _write(paths["user"], GOOD_YAML)
    _write(paths["repo"], GOOD_YAML)
    target = tmp_path / "elsewhere.yaml"
    monkeypatch.setenv("SNAPSTREAM_MCP_SECRETS", str(target))
    assert config.find_config() == ("env", target)
    with pytest.raises(ConfigError, match="not found"):
        load_config()


def test_repo_secrets_beat_user_config_in_a_checkout(paths):
    # A per-user config.yaml (written by an installed copy, maybe for another instance) must never
    # silently redirect the developer server away from the checkout's secrets.yaml.
    _write(paths["user"], GOOD_YAML.replace("unit.example.test", "user.example.test"))
    _write(paths["repo"], GOOD_YAML)
    assert config.find_config() == ("repo", paths["repo"])
    assert load_config().instance == "unit.example.test"
    assert config.shadowed_configs() == [("user", paths["user"])]


def test_check_warns_about_a_shadowed_config(paths, capsys, no_stdin):
    _write(paths["user"], GOOD_YAML)
    _write(paths["repo"], GOOD_YAML)
    rep = cli.run_check(offline=True)
    assert rep["exit_code"] == 0 and rep["config"]["source"].startswith("repo")
    assert len(rep["config"]["shadowed"]) == 1 and str(paths["user"]) in rep["config"]["shadowed"][0]
    assert cli.main(["check", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "warning:" in out and "is not used" in out and str(paths["user"]) in out
    assert no_secrets(out)
    paths["user"].unlink()
    assert "shadowed" not in cli.run_check(offline=True)["config"]


def test_server_start_logs_the_config_source_and_shadowing(paths, caplog):
    _write(paths["user"], GOOD_YAML)
    _write(paths["repo"], GOOD_YAML)
    with caplog.at_level("WARNING", logger="snapstream_mcp"):
        server.log_config_source()
    text = caplog.text
    assert f"credentials from {paths['repo']}" in text
    assert f"{paths['user']} (user) exists but is NOT used" in text
    assert no_secrets(text)


def test_repo_secrets_is_the_developer_fallback(paths):
    _write(paths["repo"], GOOD_YAML)
    assert config.find_config() == ("repo", paths["repo"])
    assert load_config().api_key == FAKE_API_KEY


def test_installed_copy_never_looks_in_package_folder(paths, monkeypatch):
    monkeypatch.setattr(config, "is_source_checkout", lambda: False)
    _write(paths["repo"], GOOD_YAML)
    assert [s for s, _ in config.config_candidates()] == ["user"]
    assert config.find_config() == ("user", paths["user"])


def test_missing_everywhere_names_setup_and_locations(paths):
    assert config.find_config() == ("user", paths["user"])
    with pytest.raises(ConfigError) as ei:
        load_config()
    msg = str(ei.value)
    assert "setup" in msg and str(paths["user"]) in msg and str(paths["repo"]) in msg


@pytest.mark.parametrize("platform,env,expected", [
    ("win32", {"APPDATA": r"C:\Users\u\AppData\Roaming"}, Path(r"C:\Users\u\AppData\Roaming") / "SnapStream MCP"),
    ("darwin", {"HOME": "/Users/u"}, Path("/Users/u/Library/Application Support/SnapStream MCP")),
    ("linux", {"HOME": "/home/u"}, Path("/home/u/.config/snapstream-mcp")),
    ("linux", {"HOME": "/home/u", "XDG_CONFIG_HOME": "/x/cfg"}, Path("/x/cfg/snapstream-mcp")),
    ("darwin", {"HOME": "/Users/u", "SNAPSTREAM_MCP_HOME": "/custom"}, Path("/custom")),
])
def test_user_config_dir_per_os(platform, env, expected):
    assert config.user_config_dir(env, platform) == expected
    assert config.user_config_path(env, platform) == expected / "config.yaml"


@pytest.mark.parametrize("platform,env,expected", [
    ("win32", {"LOCALAPPDATA": r"C:\Users\u\AppData\Local"}, Path(r"C:\Users\u\AppData\Local") / "SnapStream MCP"),
    ("darwin", {"HOME": "/Users/u"}, Path("/Users/u/Library/Application Support/SnapStream MCP")),
    ("linux", {"HOME": "/home/u"}, Path("/home/u/.local/share/snapstream-mcp")),
])
def test_install_dir_per_os(platform, env, expected):
    assert config.install_dir(env, platform) == expected


def test_installed_copy_keeps_data_in_user_folder(paths, monkeypatch):
    monkeypatch.delenv("SNAPSTREAM_MCP_AUDIT_FILE", raising=False)
    monkeypatch.setattr(config, "is_source_checkout", lambda: False)
    s = Settings.from_env()
    assert s.audit_file == paths["home"] / "snapstream_writes.audit.jsonl"
    assert data_dir(s.audit_file) == paths["home"]
    assert s.call_counter_file.parent == paths["home"]
    assert s.watch_store_file == paths["home"] / "snapstream_watches.json"
    assert Settings().audit_file.parent == paths["home"]


def test_source_checkout_keeps_data_in_repo(monkeypatch):
    monkeypatch.delenv("SNAPSTREAM_MCP_AUDIT_FILE", raising=False)
    assert config.is_source_checkout()  # the test suite runs from the repo
    assert Settings.from_env().audit_file == config.PROJECT_DIR / "snapstream_writes.audit.jsonl"


# ------------------------------------------------------------------------- permissions
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_private_file_is_0600_and_flagged_when_loose(tmp_path):
    p = tmp_path / "d" / "config.yaml"
    assert config.write_private_file(p, "x: 1\n") == "0600"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert config.permission_problem(p) is None
    os.chmod(p, 0o644)
    assert "chmod 600" in config.permission_problem(p)


@pytest.mark.skipif(sys.platform != "win32" or shutil.which("icacls") is None, reason="Windows ACLs")
def test_private_file_drops_inherited_access_on_windows(tmp_path):
    p = tmp_path / "config.yaml"
    assert config.write_private_file(p, "x: 1\n") == "owner-only (icacls)"
    out = subprocess.run(["icacls", str(p)], capture_output=True, text=True, check=False).stdout
    assert "(I)" not in out  # no inherited entries left
    assert os.environ["USERNAME"].lower() in out.lower()


def test_windows_owner_only_command_and_fallbacks(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("x", encoding="utf-8")
    env = {"USERNAME": "pat", "USERDOMAIN": "CORP"}
    assert config.windows_owner_only_command(p, env) == ["icacls", str(p), "/inheritance:r", "/grant:r", "CORP\\pat:(F)"]
    assert config.windows_owner_only_command(p, {}) is None
    calls = []

    def ok(cmd):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def bad(cmd):
        return subprocess.CompletedProcess(cmd, 5, "", "denied")

    assert config.restrict_to_owner(p, "win32", ok, env) == "owner-only (icacls)"
    assert calls and calls[0][0] == "icacls"
    assert config.restrict_to_owner(p, "win32", bad, env).startswith("inherited")
    assert config.permission_problem(p, "win32") is None


# ------------------------------------------------------------------------------- setup
def test_setup_creates_template_and_opens_it(paths, monkeypatch, capsys, no_stdin):
    opened = []
    monkeypatch.setattr(cli, "open_in_editor", lambda p: opened.append(p) or True)
    assert cli.main(["setup"]) == 0
    p = paths["user"]
    assert p.is_file() and opened == [p]
    text = p.read_text(encoding="utf-8")
    assert "REPLACE_ME" in text and "1Password" in text and "Never paste" in text
    assert "\u2014" not in text
    with pytest.raises(ConfigError, match="base_url"):
        load_config(p)  # the untouched template is refused
    out = capsys.readouterr().out
    assert "Created it from the template" in out and "check" in out


def test_setup_never_overwrites(paths, monkeypatch, capsys, no_stdin):
    monkeypatch.setattr(cli, "open_in_editor", lambda p: pytest.fail("editor opened on a valid existing config"))
    _write(paths["user"], GOOD_YAML)
    before = paths["user"].read_bytes()
    assert cli.main(["setup", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["action"] == "exists" and rep["config_valid"] is True
    assert rep["opened_in_editor"] is False
    assert paths["user"].read_bytes() == before
    assert no_secrets(json.dumps(rep))
    assert cli.main(["setup"]) == 0  # the upgrade path: no editor, so no credentials on screen
    assert "Opened it" not in capsys.readouterr().out


def test_setup_opens_an_existing_config_that_is_not_filled_in(paths, monkeypatch, capsys, no_stdin):
    opened = []
    monkeypatch.setattr(cli, "open_in_editor", lambda p: opened.append(p) or True)
    _write(paths["user"], GOOD_YAML.replace(FAKE_API_KEY, "REPLACE_ME"))
    assert cli.main(["setup", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["action"] == "exists" and rep["config_valid"] is False and rep["opened_in_editor"] is True
    assert opened == [paths["user"]]


def test_follow_up_commands_parse_in_the_users_shell(monkeypatch):
    monkeypatch.setattr(cli, "_python", lambda: r"C:\Users\u\AppData\Local\SnapStream MCP\venv\Scripts\python.exe")
    win = cli._self_command("check", "win32")
    assert win == '& "C:\\Users\\u\\AppData\\Local\\SnapStream MCP\\venv\\Scripts\\python.exe" -m snapstream_mcp check'
    assert cli._self_command("check", "darwin").startswith('"') and "&" not in cli._self_command("check", "darwin")
    steps = cli.uninstall_steps("win32")["steps"]
    assert steps[0].split(": ", 1)[1].startswith("& ") and "Remove-Item" in steps[2]
    guide = (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    assert '& "$env:LOCALAPPDATA\\SnapStream MCP\\venv\\Scripts\\python.exe" -m snapstream_mcp <command>' in guide
    assert "%LOCALAPPDATA%\\SnapStream MCP\\venv\\Scripts" not in guide


@pytest.mark.skipif(not (shutil.which("pwsh") or shutil.which("powershell")), reason="PowerShell not available")
def test_windows_follow_up_command_parses_in_powershell(monkeypatch):
    monkeypatch.setattr(cli, "_python", lambda: r"C:\Program Files\x\python.exe")
    line = cli._self_command("check", "win32").replace("'", "''")
    cmd = (
        "$e = $null; $t = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseInput('{line}', [ref]$t, [ref]$e) | Out-Null; "
        "if ($e.Count) { $e | ForEach-Object { $_.Message }; exit 1 } else { exit 0 }"
    )
    shell = shutil.which("pwsh") or shutil.which("powershell")
    res = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr


def test_setup_no_open(paths, monkeypatch, no_stdin):
    monkeypatch.setattr(cli, "open_in_editor", lambda p: pytest.fail("editor opened"))
    assert cli.main(["setup", "--no-open"]) == 0
    assert paths["user"].is_file()


def test_setup_follows_env_path(paths, monkeypatch, tmp_path, no_stdin):
    target = tmp_path / "team" / "snap.yaml"
    monkeypatch.setenv("SNAPSTREAM_MCP_SECRETS", str(target))
    assert cli.main(["setup", "--no-open"]) == 0
    assert target.is_file() and not paths["user"].exists()


def test_setup_leaves_developer_checkout_alone(paths, capsys, no_stdin):
    _write(paths["repo"], GOOD_YAML)
    assert cli.main(["setup", "--no-open"]) == 0
    assert not paths["user"].exists()
    assert "source checkout" in capsys.readouterr().out
    assert cli.main(["setup", "--no-open", "--path", str(paths["user"])]) == 0
    assert paths["user"].is_file()


# ------------------------------------------------------------------------------- check
def test_check_offline_exit_codes(paths, capsys, no_stdin):
    assert cli.main(["check", "--offline", "--quiet"]) == 2
    assert capsys.readouterr().out == ""
    _write(paths["user"], GOOD_YAML.replace(FAKE_API_KEY, "REPLACE_ME"))
    assert cli.main(["check", "--offline"]) == 2
    out = capsys.readouterr().out
    assert "api_key" in out and no_secrets(out)
    _write(paths["user"], GOOD_YAML)
    assert cli.main(["check", "--offline", "--quiet"]) == 0


def _mock_runtime(api: MockApi, settings):
    def factory(cfg):
        return server.Runtime(config=cfg, settings=settings, transport=api.transport())
    return factory


def test_check_online_reports_identity_without_secrets(paths, monkeypatch, capsys, settings, no_stdin):
    _write(paths["user"], GOOD_YAML)
    api = MockApi()
    api.routes[("AuthenticationManager", "GetUserEmail")] = {"GetUserEmailResult": "api.user@example.test"}
    api.routes[("Library", "GetMediaItems")] = {"GetMediaItemsResult": [{"Id": "x", "FolderPathMachineId": "m-1"}]}
    api.routes[("Config", "GetPublicMachineName")] = {"GetPublicMachineNameResult": "server999.example.test"}
    monkeypatch.setattr(cli, "_make_runtime", _mock_runtime(api, settings))
    assert cli.main(["check"]) == 0
    out = capsys.readouterr().out
    assert "api.user@example.test" in out and "server999.example.test" in out
    assert "token: OK" in out and "result: OK" in out and "catalog:" in out
    assert no_secrets(out, ("tok-1-abcdefgh",))
    assert api.paths() == ["AuthenticationManager/GetUserEmail", "Library/GetMediaItems", "Config/GetPublicMachineName"]
    assert api.token_count == 1


def test_check_online_token_failure(paths, monkeypatch, capsys, settings):
    _write(paths["user"], GOOD_YAML)
    api = MockApi()
    api.token_status = 400
    monkeypatch.setattr(cli, "_make_runtime", _mock_runtime(api, settings))
    assert cli.main(["check", "--json"]) == 1
    rep = json.loads(capsys.readouterr().out)
    assert rep["token"]["ok"] is False and rep["result"] == "FAILED"
    assert "whoami" not in rep and api.api_requests == []
    assert no_secrets(json.dumps(rep))


def test_check_reports_desktop_registration(paths, monkeypatch, capsys, settings):
    _write(paths["user"], GOOD_YAML)
    api = MockApi()
    api.routes[("AuthenticationManager", "GetUserEmail")] = {"GetUserEmailResult": "api.user@example.test"}
    monkeypatch.setattr(cli, "_make_runtime", _mock_runtime(api, settings))
    dcfg = desktop.standard_path()
    _write(dcfg, json.dumps({"mcpServers": {"snapstream": {"command": "py", "args": ["-m", "snapstream_mcp"]}}}))
    assert cli.main(["check", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["instance_machine"] is None  # empty library: unknown, not a failure
    assert rep["claude_desktop"]["registered_in"][0]["path"] == str(dcfg)


# ------------------------------------------------------------------ desktop config edits
OTHER = {
    "globalShortcut": "Ctrl+Space",
    "mcpServers": {
        "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\x"]},
        "other": {"command": "node", "args": ["srv.js"], "env": {"A": "1"}},
    },
}


def _backups(p: Path):
    return sorted(p.parent.glob(p.name + ".bak-*"))


def test_register_backs_up_and_keeps_everything_else(tmp_path):
    p = _write(tmp_path / "claude_desktop_config.json", json.dumps(OTHER, indent=2))
    original = p.read_bytes()
    entry = desktop.server_entry()
    res = desktop.register(p, entry)
    assert res.action == "added" and res.backup is not None
    assert res.backup.read_bytes() == original
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["globalShortcut"] == "Ctrl+Space"
    assert data["mcpServers"]["filesystem"] == OTHER["mcpServers"]["filesystem"]
    assert data["mcpServers"]["other"] == OTHER["mcpServers"]["other"]
    assert data["mcpServers"]["snapstream"] == {"command": os.path.abspath(sys.executable), "args": ["-m", "snapstream_mcp"]}
    assert sorted(res.other_servers) == ["filesystem", "other"]


def test_register_is_idempotent(tmp_path):
    p = _write(tmp_path / "claude_desktop_config.json", json.dumps(OTHER))
    desktop.register(p, desktop.server_entry())
    after_first = p.read_bytes()
    n = len(_backups(p))
    res = desktop.register(p, desktop.server_entry())
    assert res.action == "unchanged" and res.backup is None
    assert p.read_bytes() == after_first and len(_backups(p)) == n


def test_register_updates_command_and_keeps_entry_env(tmp_path):
    cfg = {"mcpServers": {"snapstream": {"command": "C:\\old\\python.exe", "args": ["-m", "snapstream_mcp"], "env": {"SNAPSTREAM_MCP_WRITE_PROFILE": "none"}}}}
    p = _write(tmp_path / "c.json", json.dumps(cfg))
    res = desktop.register(p, desktop.server_entry("/new/venv/bin/python"))
    assert res.action == "updated"
    got = json.loads(p.read_text(encoding="utf-8"))["mcpServers"]["snapstream"]
    assert got["command"] == os.path.abspath("/new/venv/bin/python")
    assert got["env"] == {"SNAPSTREAM_MCP_WRITE_PROFILE": "none"}


def test_register_merges_env_per_key_and_reports_changes(tmp_path):
    p = tmp_path / "c.json"
    desktop.register(p, desktop.server_entry("py", {"SNAPSTREAM_MCP_WRITE_PROFILE": "none", "SNAPSTREAM_MCP_WRITE_ALLOWLIST": "Library/*"}))
    res = desktop.register(p, desktop.server_entry("py", {"SNAPSTREAM_SERVER_TZ": "America/Chicago"}))
    assert res.action == "updated"
    env = json.loads(p.read_text(encoding="utf-8"))["mcpServers"]["snapstream"]["env"]
    assert env == {
        "SNAPSTREAM_MCP_WRITE_PROFILE": "none", "SNAPSTREAM_MCP_WRITE_ALLOWLIST": "Library/*",
        "SNAPSTREAM_SERVER_TZ": "America/Chicago",
    }
    assert res.to_dict()["env_changes"] == {"added": ["SNAPSTREAM_SERVER_TZ"], "changed": [], "removed": []}
    res = desktop.register(p, desktop.server_entry("py", {"SNAPSTREAM_MCP_WRITE_PROFILE": "clipping"}))
    assert res.env_changed == ["SNAPSTREAM_MCP_WRITE_PROFILE"] and res.env_added == [] and res.env_removed == []
    assert json.loads(p.read_text(encoding="utf-8"))["mcpServers"]["snapstream"]["env"]["SNAPSTREAM_MCP_WRITE_ALLOWLIST"] == "Library/*"


def test_register_installed_copy_drops_a_stale_checkout_pythonpath(tmp_path):
    p = tmp_path / "c.json"
    desktop.register(p, desktop.server_entry("C:/repo/.venv/python.exe", {"PYTHONPATH": "C:/repo", "SNAPSTREAM_MCP_WRITE_PROFILE": "none"}))
    res = desktop.register(p, desktop.server_entry("C:/installed/venv/python.exe"))
    got = json.loads(p.read_text(encoding="utf-8"))["mcpServers"]["snapstream"]
    assert got["command"] == os.path.abspath("C:/installed/venv/python.exe")
    assert got["env"] == {"SNAPSTREAM_MCP_WRITE_PROFILE": "none"}
    assert res.env_removed == ["PYTHONPATH"]
    desktop.register(p, desktop.server_entry("py", {"PYTHONPATH": "C:/repo"}))
    desktop.register(p, desktop.server_entry("py"))
    desktop.unregister(p)
    desktop.register(p, desktop.server_entry("py", {"PYTHONPATH": "C:/repo"}))
    res = desktop.register(p, desktop.server_entry("py"))
    assert "env" not in json.loads(p.read_text(encoding="utf-8"))["mcpServers"]["snapstream"]
    assert res.env_removed == ["PYTHONPATH"]


def test_cli_register_prints_removed_env_keys(paths, monkeypatch, tmp_path, capsys):
    p = tmp_path / "c.json"
    monkeypatch.setattr(cli, "importable_elsewhere", lambda py: False)
    assert cli.main(["register", "--config-path", str(p)]) == 0
    capsys.readouterr()
    monkeypatch.setattr(cli, "importable_elsewhere", lambda py: True)
    assert cli.main(["register", "--config-path", str(p)]) == 0
    out = capsys.readouterr().out
    assert "env removed: PYTHONPATH" in out
    assert "env" not in json.loads(p.read_text(encoding="utf-8"))["mcpServers"]["snapstream"]


@pytest.mark.parametrize("text", ["{ not json", "[1, 2]", '{"mcpServers": []}', '{"mcpServers": "x"}'])
def test_register_refuses_bad_files_without_writing(tmp_path, text):
    p = _write(tmp_path / "c.json", text)
    with pytest.raises(desktop.DesktopConfigError, match="Nothing was changed"):
        desktop.register(p, desktop.server_entry())
    assert p.read_text(encoding="utf-8") == text
    assert _backups(p) == [] and sorted(x.name for x in tmp_path.iterdir()) == ["c.json"]
    with pytest.raises(desktop.DesktopConfigError):
        desktop.unregister(p)
    assert p.read_text(encoding="utf-8") == text


def test_register_creates_missing_file_and_handles_empty_and_bom(tmp_path):
    p = tmp_path / "Claude" / "claude_desktop_config.json"
    res = desktop.register(p, desktop.server_entry())
    assert res.created and res.backup is None and res.action == "added"
    assert list(json.loads(p.read_text(encoding="utf-8"))["mcpServers"]) == ["snapstream"]
    e = _write(tmp_path / "empty.json", "  \n")
    assert desktop.register(e, desktop.server_entry()).action == "added"
    b = tmp_path / "bom.json"
    b.write_bytes(b"\xef\xbb\xbf" + json.dumps(OTHER).encode("utf-8"))
    desktop.register(b, desktop.server_entry())
    assert "other" in json.loads(b.read_text(encoding="utf-8"))["mcpServers"]


def test_dry_run_writes_nothing(tmp_path):
    p = _write(tmp_path / "c.json", json.dumps(OTHER))
    before = p.read_bytes()
    assert desktop.register(p, desktop.server_entry(), dry_run=True).action == "added"
    desktop.register(p, desktop.server_entry())
    after = p.read_bytes()
    n = len(_backups(p))
    assert desktop.unregister(p, dry_run=True).action == "removed"
    assert p.read_bytes() == after and len(_backups(p)) == n and before != after


def test_unregister_removes_only_the_entry(tmp_path):
    p = _write(tmp_path / "c.json", json.dumps(OTHER))
    desktop.register(p, desktop.server_entry())
    res = desktop.unregister(p)
    assert res.action == "removed" and res.backup is not None
    assert json.loads(p.read_text(encoding="utf-8")) == OTHER
    n = len(_backups(p))
    before = p.read_bytes()
    assert desktop.unregister(p).action == "absent"
    assert p.read_bytes() == before and len(_backups(p)) == n


def test_candidate_paths_cover_store_and_profile_variants(tmp_path):
    local = tmp_path / "Local"
    env = {"APPDATA": str(tmp_path / "Roaming"), "LOCALAPPDATA": str(local)}
    pkg = _write(local / "Packages" / "Claude_abc123" / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json", "{}")
    prof = _write(local / "Claude-Data" / "claude_profile1" / "claude_desktop_config.json", "{}")
    cands = desktop.candidate_paths(env, "win32")
    assert cands[0] == tmp_path / "Roaming" / "Claude" / "claude_desktop_config.json"
    assert pkg in cands and prof in cands
    assert desktop.existing_paths(env, "win32") == [pkg, prof]
    with pytest.raises(desktop.DesktopConfigError) as ei:
        desktop.resolve_config_path(None, env, "win32")
    assert str(pkg) in str(ei.value) and str(prof) in str(ei.value) and "--config-path" in str(ei.value)
    assert desktop.resolve_config_path(str(prof), env, "win32") == prof
    pkg.unlink()
    assert desktop.resolve_config_path(None, env, "win32") == prof
    prof.unlink()
    assert desktop.resolve_config_path(None, env, "win32") == cands[0]
    assert desktop.standard_path({"HOME": "/Users/u"}, "darwin") == Path("/Users/u/Library/Application Support/Claude/claude_desktop_config.json")


def test_resolve_prefers_the_one_config_that_already_holds_the_entry(tmp_path):
    local = tmp_path / "Local"
    env = {"APPDATA": str(tmp_path / "Roaming"), "LOCALAPPDATA": str(local)}
    std = _write(tmp_path / "Roaming" / "Claude" / "claude_desktop_config.json", "{}")
    prof = _write(local / "Claude-Data" / "p1" / "claude_desktop_config.json",
                  json.dumps({"mcpServers": {"snapstream": {"command": "py", "args": ["-m", "snapstream_mcp"]}}}))
    assert desktop.resolve_config_path(None, env, "win32") == prof
    # Under another entry name neither file holds it, so the choice cannot be guessed.
    with pytest.raises(desktop.DesktopConfigError, match="more than one"):
        desktop.resolve_config_path(None, env, "win32", name="other")
    # Both hold it: still ambiguous.
    std.write_text(prof.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(desktop.DesktopConfigError, match="more than one"):
        desktop.resolve_config_path(None, env, "win32")
    # A broken file never counts as the holder.
    std.write_text("{oops", encoding="utf-8")
    assert desktop.resolve_config_path(None, env, "win32") == prof


def test_paste_prompt_covers_every_installer_ending():
    prompt = (ROOT / "packaging" / "PASTE-THIS-PROMPT.txt").read_text(encoding="utf-8")
    ps = (ROOT / "packaging" / "install.ps1").read_text(encoding="utf-8")
    sh = (ROOT / "packaging" / "install.sh").read_text(encoding="utf-8")
    for ending in ("NEXT: fill in the config file", "SnapStream MCP is installed", "The check failed", "Registration did not complete"):
        assert ending in prompt and ending in ps and ending in sh, ending


# ----------------------------------------------------------------- register via the CLI
def test_cli_register_and_unregister(paths, monkeypatch, tmp_path, capsys, no_stdin):
    monkeypatch.setattr(cli, "importable_elsewhere", lambda py: True)
    p = _write(tmp_path / "desk" / "claude_desktop_config.json", json.dumps(OTHER))
    assert cli.main(["register", "--config-path", str(p), "--dry-run"]) == 0
    assert json.loads(p.read_text(encoding="utf-8")) == OTHER
    assert "Dry run" in capsys.readouterr().out
    assert cli.main(["register", "--config-path", str(p)]) == 0
    out = capsys.readouterr().out
    assert "Added mcpServers.snapstream" in out and "backup" in out and "Quit Claude Desktop" in out
    entry = json.loads(p.read_text(encoding="utf-8"))["mcpServers"]["snapstream"]
    assert entry == {"command": os.path.abspath(sys.executable), "args": ["-m", "snapstream_mcp"]}
    assert os.path.isabs(entry["command"])
    assert cli.main(["register", "--config-path", str(p)]) == 0
    assert "Already registered" in capsys.readouterr().out
    assert cli.main(["unregister", "--config-path", str(p), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "removed"
    assert json.loads(p.read_text(encoding="utf-8")) == OTHER


def test_cli_register_sets_pythonpath_for_uninstalled_checkout(paths, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "importable_elsewhere", lambda py: False)
    p = tmp_path / "c.json"
    assert cli.main(["register", "--config-path", str(p), "--env", "SNAPSTREAM_MCP_WRITE_PROFILE=none", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["entry"]["env"] == {"SNAPSTREAM_MCP_WRITE_PROFILE": "none", "PYTHONPATH": str(config.PROJECT_DIR)}
    assert any("credentials are not ready" in n for n in rep["notes"])


def test_cli_register_refuses(paths, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "importable_elsewhere", lambda py: True)
    assert cli.main(["register", "--config-path", str(tmp_path / "c.json"), "--env", "PATH=x"]) == 2
    assert not (tmp_path / "c.json").exists()
    bad = _write(tmp_path / "bad.json", "{oops")
    assert cli.main(["register", "--config-path", str(bad)]) == 2
    assert bad.read_text(encoding="utf-8") == "{oops"
    capsys.readouterr()
    # Two Claude Desktop configs found and no --config-path: list them, write neither.
    a = _write(desktop.standard_path(), json.dumps(OTHER))
    local = Path(os.environ["LOCALAPPDATA"])
    b = _write(local / "Claude-Data" / "prof" / "claude_desktop_config.json", json.dumps(OTHER))
    if sys.platform != "win32":
        pytest.skip("the packaged-variant search is Windows only")
    assert cli.main(["register"]) == 2
    out = capsys.readouterr().out
    assert str(a) in out and str(b) in out
    assert json.loads(a.read_text(encoding="utf-8")) == OTHER and json.loads(b.read_text(encoding="utf-8")) == OTHER


def test_uninstall_only_prints(paths, capsys):
    assert cli.main(["uninstall", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert any("unregister" in s for s in info["steps"])
    assert info["program_folder"].endswith("venv") and "Nothing was deleted" in info["note"]
    assert info["data_folder"] == str(paths["home"])
    assert not paths["home"].exists()


def test_parser_defaults_to_serve_and_reports_version(capsys):
    assert cli.build_parser().parse_args([]).command is None
    assert cli.COMMANDS[None] is cli.cmd_serve and cli.COMMANDS["serve"] is cli.cmd_serve
    with pytest.raises(SystemExit) as ei:
        cli.main(["--version"])
    assert ei.value.code == 0 and __version__ in capsys.readouterr().out
    main_src = (ROOT / "snapstream_mcp" / "__main__.py").read_text(encoding="utf-8")
    assert "from .cli import main" in main_src


def test_version_is_021_everywhere():
    import tomllib

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert __version__ == "0.2.1" == pyproject["project"]["version"]
    assert pyproject["project"]["scripts"]["snapstream-mcp"] == "snapstream_mcp.cli:entry"


# --------------------------------------------------------------------- package build
@pytest.fixture(scope="module")
def build_mod():
    spec = importlib.util.spec_from_file_location("build_package", ROOT / "tools" / "build_package.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_package_zip_contents(build_mod, tmp_path):
    z = build_mod.build_package(tmp_path / "dist")
    assert z.name == f"snapstream-mcp-{__version__}.zip"
    folder = f"snapstream-mcp-{__version__}/"
    wheel_name = f"snapstream_mcp-{__version__}-py3-none-any.whl"
    with zipfile.ZipFile(z) as zf:
        names = sorted(zf.namelist())
        assert names == sorted(folder + n for n in (wheel_name, "install.ps1", "install.sh", "INSTALL.md", "PASTE-THIS-PROMPT.txt"))
        sh = zf.getinfo(folder + "install.sh")
        assert (sh.external_attr >> 16) & 0o111
        sh_bytes = zf.read(folder + "install.sh")
        ps_bytes = zf.read(folder + "install.ps1")
        prompt = zf.read(folder + "PASTE-THIS-PROMPT.txt").decode("utf-8")
        wheel_bytes = zf.read(folder + wheel_name)
    assert b"\r\n" not in sh_bytes and sh_bytes.startswith(b"#!/usr/bin/env bash\n")
    assert b"\r\n" in ps_bytes and b"\n" not in ps_bytes.replace(b"\r\n", b"")
    ps_bytes.decode("ascii")  # Windows PowerShell 5.1 reads BOM-less scripts as ANSI
    sh_bytes.decode("ascii")
    assert "@VERSION@" not in prompt and f"snapstream-mcp-{__version__}.zip" in prompt
    assert "Never ask me for" in prompt and "1Password" in prompt

    with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as wf:
        wnames = set(wf.namelist())
        dist_info = f"snapstream_mcp-{__version__}.dist-info"
        modules = {f"snapstream_mcp/{p.name}" for p in (ROOT / "snapstream_mcp").glob("*.py")}
        assert modules <= wnames and "snapstream_mcp/cli.py" in wnames and "snapstream_mcp/desktop.py" in wnames
        assert "snapstream_mcp/data/api_catalog.json" in wnames
        assert {f"{dist_info}/{n}" for n in ("METADATA", "WHEEL", "RECORD", "entry_points.txt")} <= wnames
        assert not any("__pycache__" in n or n.endswith((".pyc", ".jsonl")) or "secrets" in n or n.startswith("tests") for n in wnames)
        meta = wf.read(f"{dist_info}/METADATA").decode("utf-8")
        assert f"Version: {__version__}" in meta and "Requires-Python: >=3.11" in meta
        for dep in ("mcp>=2.3,<3", "httpx>=0.27", "pyyaml>=6.0", "pydantic>=2.0", "tzdata>=2024.1; sys_platform == 'win32'"):
            assert f"Requires-Dist: {dep}" in meta
        assert "snapstream-mcp = snapstream_mcp.cli:entry" in wf.read(f"{dist_info}/entry_points.txt").decode("utf-8")
        record = wf.read(f"{dist_info}/RECORD").decode("utf-8").splitlines()
        listed = set()
        for line in record:
            name, digest, size = line.rsplit(",", 2)
            listed.add(name)
            if name.endswith("RECORD"):
                assert digest == "" and size == ""
                continue
            data = wf.read(name)
            assert digest == "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            assert int(size) == len(data)
        assert listed == wnames


def test_package_build_is_reproducible(build_mod, tmp_path):
    a = build_mod.build_package(tmp_path / "a").read_bytes()
    b = build_mod.build_package(tmp_path / "b").read_bytes()
    assert a == b


def test_package_build_refuses_version_mismatch(build_mod, tmp_path):
    root = tmp_path / "root"
    (root / "snapstream_mcp").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "snapstream-mcp"\nversion = "9.9.9"\n', encoding="utf-8")
    (root / "snapstream_mcp" / "__init__.py").write_text('__version__ = "0.2.0"\n', encoding="utf-8")
    with pytest.raises(build_mod.BuildError, match="mismatch"):
        build_mod.read_project(root)


def test_installers_use_the_same_folders_as_the_package():
    ps = (ROOT / "packaging" / "install.ps1").read_text(encoding="utf-8")
    sh = (ROOT / "packaging" / "install.sh").read_text(encoding="utf-8")
    assert "Join-Path $localBase 'SnapStream MCP'" in ps and "$env:LOCALAPPDATA" in ps
    assert config.install_dir({"LOCALAPPDATA": r"C:\L"}, "win32") == Path(r"C:\L") / "SnapStream MCP"
    assert '"$HOME/Library/Application Support/SnapStream MCP"' in sh
    assert config.install_dir({"HOME": "/Users/u"}, "darwin") == Path("/Users/u/Library/Application Support/SnapStream MCP")
    for text in (ps, sh):
        assert "-m snapstream_mcp" in text or "@cli" in text
        assert "check --offline --quiet" in text and "register" in text and "setup" in text
        assert "3, 11" in text  # the version gate
        assert "import snapstream_mcp.server" in text  # the SDK load check after install
    assert "-NoWait" in (ROOT / "packaging" / "PASTE-THIS-PROMPT.txt").read_text(encoding="utf-8")


def _powershell() -> str:
    return shutil.which("pwsh") or shutil.which("powershell") or ""


@pytest.mark.skipif(not _powershell(), reason="PowerShell not available")
def test_install_ps1_parses():
    script = ROOT / "packaging" / "install.ps1"
    cmd = (
        "$e = $null; $t = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{script}', [ref]$t, [ref]$e) | Out-Null; "
        "if ($e.Count) { $e | ForEach-Object { $_.Message }; exit 1 } else { exit 0 }"
    )
    res = subprocess.run([_powershell(), "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr


def _bash() -> str:
    """A bash that runs (on Windows the WSL stub in System32 may have no distribution; Git Bash
    works)."""
    cands = [shutil.which("bash") or ""]
    if sys.platform == "win32":
        cands += [r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"]
    for c in cands:
        if not c or not Path(c).exists():
            continue
        try:
            res = subprocess.run([c, "-c", "echo ok"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if res.returncode == 0 and res.stdout.strip() == "ok":
            return c
    return ""


@pytest.mark.skipif(not _bash(), reason="bash not available")
def test_install_sh_parses(tmp_path):
    src = (ROOT / "packaging" / "install.sh").read_bytes().replace(b"\r\n", b"\n")
    p = tmp_path / "install.sh"
    p.write_bytes(src)
    res = subprocess.run([_bash(), "-n", p.as_posix()], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr


def test_docs_and_packaging_text_rules():
    files = [ROOT / "docs" / "INSTALL.md", *sorted((ROOT / "packaging").iterdir())]
    for f in files:
        text = f.read_text(encoding="utf-8")
        assert "\u2014" not in text, f.name
    guide = (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    assert "1Password" in guide and "Your own API credentials" in guide and "shared credential set" not in guide and "PASTE-THIS-PROMPT.txt" in guide
