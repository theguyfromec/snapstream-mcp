"""Claude Desktop registration: find claude_desktop_config.json and add, update or remove the
"snapstream" entry under mcpServers.

Every write keeps all other keys and servers as they were, makes a timestamped backup of the old
file first, and replaces the file in one step (write to a temp file, then rename). A file that is
not valid JSON (or whose mcpServers is not an object) is refused without writing anything. When
nothing would change, nothing is written and no backup is made.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

CONFIG_NAME = "claude_desktop_config.json"
DEFAULT_ENTRY = "snapstream"
MODULE_ARGS = ["-m", "snapstream_mcp"]


class DesktopConfigError(Exception):
    """The Claude Desktop config cannot be used as is. Nothing was written."""


def _home(env: Mapping[str, str], platform: str) -> Path:
    key = "USERPROFILE" if platform == "win32" else "HOME"
    return Path(env.get(key) or Path.home())


def standard_path(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> Path:
    """Where Claude Desktop keeps its config for a standard install on this OS."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        base = (env.get("APPDATA") or "").strip()
        root = Path(base) if base else _home(env, platform) / "AppData" / "Roaming"
        return root / "Claude" / CONFIG_NAME
    if platform == "darwin":
        return _home(env, platform) / "Library" / "Application Support" / "Claude" / CONFIG_NAME
    xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
    return (Path(xdg) if xdg else _home(env, platform) / ".config") / "Claude" / CONFIG_NAME


def candidate_paths(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> List[Path]:
    """Every location Claude Desktop may read its config from, standard path first. On Windows this
    adds the Microsoft Store (packaged) locations under %LOCALAPPDATA%: the redirected roaming
    folder Packages\\Claude_*\\LocalCache\\Roaming\\Claude and the per-profile folders
    Claude-Data\\<profile>. Not all of them exist."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    out = [standard_path(env, platform)]
    if platform == "win32":
        local = (env.get("LOCALAPPDATA") or "").strip()
        lroot = Path(local) if local else _home(env, platform) / "AppData" / "Local"
        for pattern in ("Packages/Claude_*/LocalCache/Roaming/Claude/" + CONFIG_NAME, "Claude-Data/*/" + CONFIG_NAME):
            try:
                out.extend(sorted(lroot.glob(pattern)))
            except OSError:
                pass
    seen, uniq = set(), []
    for p in out:
        key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def existing_paths(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> List[Path]:
    return [p for p in candidate_paths(env, platform) if p.is_file()]


def _holds_entry(path: Path, name: str) -> bool:
    try:
        servers = _load(path).get("mcpServers") or {}
    except DesktopConfigError:
        return False
    return name in servers


def resolve_config_path(config_path: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
                        platform: Optional[str] = None, name: str = DEFAULT_ENTRY) -> Path:
    """The config file to edit: --config-path when given; else the one existing file; else, when
    several exist, the one file that already holds mcpServers[name] (an upgrade); else the standard
    path (created on write). Several existing files with no single holder of the entry raise
    DesktopConfigError listing them, because the right one cannot be guessed."""
    if config_path:
        return Path(config_path).expanduser()
    found = existing_paths(env, platform)
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        holders = [p for p in found if _holds_entry(p, name)]
        if len(holders) == 1:
            return holders[0]
        listing = "\n".join(f"  {p}" for p in found)
        raise DesktopConfigError(
            "Found more than one Claude Desktop config file:\n" + listing + "\n"
            "Pick the one your Claude Desktop uses (Claude Desktop > Settings > Developer > Edit Config "
            "opens it) and run again with --config-path \"<that path>\"."
        )
    return standard_path(env, platform)


def server_entry(python: Optional[str] = None, env_vars: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The mcpServers entry: the absolute path of this interpreter (the venv's python; not
    resolved, so a venv symlink on macOS stays the venv's) with -m snapstream_mcp, which runs the
    server over stdio from any working directory."""
    entry: Dict[str, Any] = {"command": os.path.abspath(python or sys.executable), "args": list(MODULE_ARGS)}
    if env_vars:
        entry["env"] = dict(env_vars)
    return entry


def _load(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise DesktopConfigError(f"Cannot read {path} ({type(exc).__name__}). Nothing was changed.") from None
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DesktopConfigError(
            f"{path} is not valid JSON (line {exc.lineno}, column {exc.colno}). Nothing was changed. "
            "Fix the file (or restore a backup) and run again."
        ) from None
    if not isinstance(data, dict):
        raise DesktopConfigError(f"{path} does not hold a JSON object at the top level. Nothing was changed.")
    servers = data.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        raise DesktopConfigError(f"In {path}, mcpServers is not a JSON object. Nothing was changed.")
    return data


def _dump(data: Dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _backup(path: Path, now: _dt.datetime) -> Path:
    stamp = now.strftime("%Y%m%d-%H%M%S")
    target = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while target.exists():
        target = path.with_name(f"{path.name}.bak-{stamp}-{n}")
        n += 1
    shutil.copy2(path, target)
    return target


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".snapstream-tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# env keys the installer itself owns: carried over from an existing entry only when this run sets
# them again. A PYTHONPATH left by an earlier source-checkout registration would otherwise make an
# installed copy import the repo instead of its own package.
MANAGED_ENV_KEYS = ("PYTHONPATH",)


@dataclass
class EditResult:
    action: str                     # added | updated | unchanged | removed | absent
    path: Path
    backup: Optional[Path] = None
    dry_run: bool = False
    created: bool = False
    entry: Optional[Dict[str, Any]] = None
    other_servers: List[str] = field(default_factory=list)
    env_added: List[str] = field(default_factory=list)
    env_changed: List[str] = field(default_factory=list)
    env_removed: List[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.action in ("added", "updated", "removed")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "config_path": str(self.path),
            "backup": str(self.backup) if self.backup else None,
            "dry_run": self.dry_run,
            "created_file": self.created,
            "entry": self.entry,
            "other_servers": self.other_servers,
            "env_changes": {"added": self.env_added, "changed": self.env_changed, "removed": self.env_removed},
        }


def merge_env(old: Any, new: Any) -> Dict[str, str]:
    """The env of a re-registered entry: the old entry's keys, then this run's keys on top (per key,
    so SNAPSTREAM_MCP_WRITE_PROFILE or WRITE_ALLOWLIST set earlier are never dropped silently). A
    MANAGED_ENV_KEYS key from the old entry is dropped unless this run sets it."""
    old_env = old if isinstance(old, dict) else {}
    new_env = new if isinstance(new, dict) else {}
    merged = {k: v for k, v in old_env.items() if k not in MANAGED_ENV_KEYS}
    merged.update(new_env)
    return merged


def register(path: Path, entry: Dict[str, Any], name: str = DEFAULT_ENTRY, dry_run: bool = False,
             now: Optional[_dt.datetime] = None) -> EditResult:
    """Add or update mcpServers[name]. An existing entry keeps its other keys unless the new entry
    sets them. env is merged per key (see merge_env); the result lists env keys added, changed and
    removed."""
    path = Path(path)
    data = _load(path)
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    old = servers.get(name)
    new = dict(old) if isinstance(old, dict) else {}
    new.update(entry)
    old_env = old.get("env") if isinstance(old, dict) and isinstance(old.get("env"), dict) else {}
    env = merge_env(old_env, entry.get("env"))
    if env:
        new["env"] = env
    else:
        new.pop("env", None)
    servers[name] = new
    others = [k for k in servers if k != name]
    changes = {
        "env_added": sorted(k for k in env if k not in old_env),
        "env_changed": sorted(k for k in env if k in old_env and old_env[k] != env[k]),
        "env_removed": sorted(k for k in old_env if k not in env),
    }
    if isinstance(old, dict) and old == new and path.exists():
        return EditResult("unchanged", path, dry_run=dry_run, entry=new, other_servers=others)
    action = "added" if old is None else "updated"
    res = EditResult(action, path, dry_run=dry_run, created=not path.exists(), entry=new, other_servers=others, **changes)
    if dry_run:
        return res
    if path.exists():
        res.backup = _backup(path, now or _dt.datetime.now())
    _write(path, _dump(data))
    return res


def unregister(path: Path, name: str = DEFAULT_ENTRY, dry_run: bool = False,
               now: Optional[_dt.datetime] = None) -> EditResult:
    """Remove mcpServers[name]; everything else stays."""
    path = Path(path)
    data = _load(path)
    servers = data.get("mcpServers") or {}
    others = [k for k in servers if k != name]
    if name not in servers:
        return EditResult("absent", path, dry_run=dry_run, other_servers=others)
    old = servers.pop(name)
    res = EditResult("removed", path, dry_run=dry_run, entry=old if isinstance(old, dict) else None, other_servers=others)
    if dry_run:
        return res
    res.backup = _backup(path, now or _dt.datetime.now())
    _write(path, _dump(data))
    return res


def registration_status(name: str = DEFAULT_ENTRY, env: Optional[Mapping[str, str]] = None,
                        platform: Optional[str] = None) -> Dict[str, Any]:
    """Read-only: which Claude Desktop config files exist and which of them hold the entry."""
    found = existing_paths(env, platform)
    out: Dict[str, Any] = {"config_files": [str(p) for p in found], "registered_in": []}
    for p in found:
        try:
            servers = _load(p).get("mcpServers") or {}
        except DesktopConfigError as exc:
            out.setdefault("errors", []).append(str(exc))
            continue
        if name in servers:
            entry = servers[name] if isinstance(servers[name], dict) else {}
            out["registered_in"].append({"path": str(p), "command": entry.get("command"), "args": entry.get("args")})
    return out
