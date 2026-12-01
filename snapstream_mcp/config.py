"""Load and validate the credentials file plus the tunable runtime settings.

Where the credentials file is found (first match wins):
  1. SNAPSTREAM_MCP_SECRETS, a path (used even when the file is missing, so the error names it)
  2. the per-user config file: config.yaml in the per-user folder (see user_config_dir)
  3. secrets.yaml in the repo root, for developers running from a source checkout

Error messages name keys and files, never values. The Config object hides every secret from
repr() so an accidental log line or traceback cannot print one.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

import yaml

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
DEFAULT_SECRETS_PATH = PROJECT_DIR / "secrets.yaml"
SECRETS_ENV = "SNAPSTREAM_MCP_SECRETS"
HOME_ENV = "SNAPSTREAM_MCP_HOME"
APP_DIR_NAME = "SnapStream MCP"
LINUX_DIR_NAME = "snapstream-mcp"
USER_CONFIG_NAME = "config.yaml"
AUDIT_NAME = "snapstream_writes.audit.jsonl"


# ------------------------------------------------------------------ per-user locations
def _home(env: Mapping[str, str], platform: str) -> Path:
    if platform == "win32":
        return Path(env.get("USERPROFILE") or Path.home())
    return Path(env.get("HOME") or Path.home())


def user_config_dir(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> Path:
    """The per-user folder for config.yaml, the audit log, the daily call counter and the watch
    file. SNAPSTREAM_MCP_HOME overrides it. Windows: %APPDATA%\\SnapStream MCP. macOS:
    ~/Library/Application Support/SnapStream MCP. Other systems: $XDG_CONFIG_HOME/snapstream-mcp
    (default ~/.config/snapstream-mcp)."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    override = (env.get(HOME_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    if platform == "win32":
        base = (env.get("APPDATA") or "").strip()
        return (Path(base) if base else _home(env, platform) / "AppData" / "Roaming") / APP_DIR_NAME
    if platform == "darwin":
        return _home(env, platform) / "Library" / "Application Support" / APP_DIR_NAME
    xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
    return (Path(xdg) if xdg else _home(env, platform) / ".config") / LINUX_DIR_NAME


def install_dir(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> Path:
    """Where the installer puts the program (its venv folder). Windows keeps it out of the
    roaming profile: %LOCALAPPDATA%\\SnapStream MCP. macOS: the per-user folder. Other systems:
    $XDG_DATA_HOME/snapstream-mcp (default ~/.local/share/snapstream-mcp). install.ps1 and
    install.sh use the same folders."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        base = (env.get("LOCALAPPDATA") or "").strip()
        return (Path(base) if base else _home(env, platform) / "AppData" / "Local") / APP_DIR_NAME
    if platform == "darwin":
        return _home(env, platform) / "Library" / "Application Support" / APP_DIR_NAME
    xdg = (env.get("XDG_DATA_HOME") or "").strip()
    return (Path(xdg) if xdg else _home(env, platform) / ".local" / "share") / LINUX_DIR_NAME


def user_config_path(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> Path:
    return user_config_dir(env, platform) / USER_CONFIG_NAME


def is_source_checkout() -> bool:
    """True when the package runs from the repo (a developer checkout or an editable install),
    False when it is installed from the wheel into site-packages."""
    return (PROJECT_DIR / "pyproject.toml").is_file() and (PROJECT_DIR / "snapstream_mcp").is_dir()


def default_audit_file() -> Path:
    """The audit log's default location, which also sets the data folder (see data_dir). A source
    checkout keeps it in the repo root as before; an installed copy keeps it in the per-user folder."""
    return (PROJECT_DIR if is_source_checkout() else user_config_dir()) / AUDIT_NAME


# ------------------------------------------------------------------ owner-only files
Runner = Callable[[List[str]], "subprocess.CompletedProcess[str]"]


def _run(cmd: List[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)


def windows_owner_only_command(path: Path, env: Optional[Mapping[str, str]] = None) -> Optional[List[str]]:
    """The icacls command that removes inherited access and grants only the current user."""
    env = os.environ if env is None else env
    user = (env.get("USERNAME") or "").strip()
    if not user:
        return None
    domain = (env.get("USERDOMAIN") or "").strip()
    who = f"{domain}\\{user}" if domain else user
    return ["icacls", str(path), "/inheritance:r", "/grant:r", f"{who}:(F)"]


def restrict_to_owner(path: Path, platform: Optional[str] = None, runner: Optional[Runner] = None,
                      env: Optional[Mapping[str, str]] = None) -> str:
    """Make a file readable and writable by its owner only. Returns a short description of what
    was done: "0600" on macOS and Linux, "owner-only (icacls)" on Windows, or why it was left as
    is. Never raises."""
    platform = sys.platform if platform is None else platform
    try:
        if platform != "win32":
            os.chmod(path, 0o600)
            return "0600"
        cmd = windows_owner_only_command(path, env)
        if cmd is None:
            return "inherited (USERNAME not set; the folder is already private to your Windows profile)"
        res = (runner or _run)(cmd)
        if res.returncode == 0:
            return "owner-only (icacls)"
        return "inherited (icacls failed; the folder is already private to your Windows profile)"
    except Exception as exc:  # noqa: BLE001 - permissions are best effort
        return f"unchanged ({type(exc).__name__})"


def permission_problem(path: Path, platform: Optional[str] = None) -> Optional[str]:
    """On macOS and Linux, a warning when the file can be read by group or others. None when it is
    private or missing, and on Windows (where the per-user folder's ACL already limits access)."""
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return None
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return None
    if mode & 0o077:
        return f"{Path(path).name} can be read by other users (mode {mode:04o}); fix it with: chmod 600 \"{path}\""
    return None


def write_private_file(path: Path, text: str, platform: Optional[str] = None, runner: Optional[Runner] = None,
                       env: Optional[Mapping[str, str]] = None) -> str:
    """Create a new file that only its owner can read (fails with FileExistsError if it exists).
    Returns the restrict_to_owner description."""
    platform = sys.platform if platform is None else platform
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if platform != "win32":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(text.encode("utf-8"))
    return restrict_to_owner(path, platform, runner, env)

REQUIRED_KEYS = ("base_url", "token_endpoint", "client_id", "client_secret", "api_key")
OPTIONAL_KEYS = ("instance", "scopes")
SECRET_KEYS = ("client_id", "client_secret", "api_key")
PLACEHOLDER = "replace_me"


class ConfigError(Exception):
    """Configuration problem. The message never contains a configured value."""


def _env_float(name: str, default: float, minimum: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        raise ConfigError(f"Environment variable {name} must be a number.") from None


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        raise ConfigError(f"Environment variable {name} must be an integer.") from None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "on", "true", "yes"):
        return True
    if raw in ("0", "off", "false", "no"):
        return False
    raise ConfigError(f"Environment variable {name} must be on or off.")


# The API gateway gives up after 29 s, so the client timeout stays under it.
DEFAULT_TIMEOUT = 28.0
CALL_COUNTER_NAME = "snapstream_calls.daily.json"
WATCH_FILE_NAME = "snapstream_watches.json"


def data_dir(audit_file: Path) -> Path:
    """The folder for this server's local state: the daily call counter and the topic watch file.
    Today it is the audit file's folder (so SNAPSTREAM_MCP_AUDIT_FILE moves all of it); this is the
    one function to change when the data location moves."""
    return Path(audit_file).parent


@dataclass(frozen=True)
class Settings:
    """Runtime limits. Each can be overridden by an environment variable."""

    timeout_seconds: float = DEFAULT_TIMEOUT  # SNAPSTREAM_MCP_TIMEOUT
    max_concurrency: int = 4               # SNAPSTREAM_MCP_MAX_CONCURRENCY
    write_min_interval: float = 5.0        # SNAPSTREAM_MCP_WRITE_MIN_INTERVAL (seconds between write calls)
    max_response_chars: int = 40000        # SNAPSTREAM_MCP_MAX_RESPONSE_CHARS
    stage_ttl_seconds: int = 600           # fixed: staged writes expire after 10 minutes
    audit_file: Path = field(default_factory=default_audit_file)  # SNAPSTREAM_MCP_AUDIT_FILE (default: repo root in a checkout, else the per-user folder)
    empty_auth_ticket: bool = True         # SNAPSTREAM_MCP_EMPTY_AUTH_TICKET (on|off)
    rate_per_sec: float = 8.0              # SNAPSTREAM_MCP_RATE_PER_SEC (token bucket refill, all calls)
    burst: int = 16                        # SNAPSTREAM_MCP_BURST (token bucket size)
    daily_budget: int = 20000              # SNAPSTREAM_MCP_DAILY_BUDGET (soft cap on API calls per UTC day)
    read_attempts: int = 3                 # fixed: a read is tried at most 3 times on 429/503
    server_tz: str = ""                    # SNAPSTREAM_SERVER_TZ (IANA name or fixed offset; "" = learn from /Date offsets)
    write_profile: str = ""                # SNAPSTREAM_MCP_WRITE_PROFILE ("" = clipping,scheduling,topic_watch; see writepolicy)
    write_allowlist: str = ""              # SNAPSTREAM_MCP_WRITE_ALLOWLIST (Service/Method list that narrows the profile)
    schedule_scan_limit: int = 600         # SNAPSTREAM_MCP_SCHEDULE_SCAN_LIMIT (recordings and jobs read per schedule check; 50..5000)
    watch_file: Optional[Path] = None      # SNAPSTREAM_MCP_WATCH_FILE (topic watch definitions; default in data_dir)

    @property
    def call_counter_file(self) -> Path:
        """The UTC-day call counter, kept in the data folder (beside the audit file)."""
        return data_dir(self.audit_file) / CALL_COUNTER_NAME

    @property
    def watch_store_file(self) -> Path:
        """The local topic watch file: SNAPSTREAM_MCP_WATCH_FILE, or snapstream_watches.json in the data folder."""
        return Path(self.watch_file) if self.watch_file else data_dir(self.audit_file) / WATCH_FILE_NAME

    @classmethod
    def from_env(cls) -> "Settings":
        audit = os.environ.get("SNAPSTREAM_MCP_AUDIT_FILE", "").strip()
        watch = os.environ.get("SNAPSTREAM_MCP_WATCH_FILE", "").strip()
        return cls(
            timeout_seconds=_env_float("SNAPSTREAM_MCP_TIMEOUT", DEFAULT_TIMEOUT, 1.0),
            max_concurrency=_env_int("SNAPSTREAM_MCP_MAX_CONCURRENCY", 4, 1),
            write_min_interval=_env_float("SNAPSTREAM_MCP_WRITE_MIN_INTERVAL", 5.0, 0.0),
            max_response_chars=_env_int("SNAPSTREAM_MCP_MAX_RESPONSE_CHARS", 40000, 2000),
            audit_file=Path(audit).expanduser() if audit else default_audit_file(),
            empty_auth_ticket=_env_bool("SNAPSTREAM_MCP_EMPTY_AUTH_TICKET", True),
            rate_per_sec=_env_float("SNAPSTREAM_MCP_RATE_PER_SEC", 8.0, 0.1),
            burst=_env_int("SNAPSTREAM_MCP_BURST", 16, 1),
            daily_budget=_env_int("SNAPSTREAM_MCP_DAILY_BUDGET", 20000, 1),
            server_tz=os.environ.get("SNAPSTREAM_SERVER_TZ", "").strip(),
            write_profile=os.environ.get("SNAPSTREAM_MCP_WRITE_PROFILE", "").strip(),
            write_allowlist=os.environ.get("SNAPSTREAM_MCP_WRITE_ALLOWLIST", "").strip(),
            schedule_scan_limit=min(_env_int("SNAPSTREAM_MCP_SCHEDULE_SCAN_LIMIT", 600, 50), 5000),
            watch_file=Path(watch).expanduser() if watch else None,
        )


@dataclass(frozen=True)
class Config:
    """Validated credentials for one SnapStream instance. Secrets are excluded from repr()."""

    base_url: str
    token_endpoint: str = field(repr=False)
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    api_key: str = field(repr=False)
    instance: str = ""
    scopes: str = ""
    source_path: str = ""

    @property
    def base_host(self) -> str:
        return urlparse(self.base_url).hostname or ""

    @property
    def token_host(self) -> str:
        return urlparse(self.token_endpoint).hostname or ""

    def secret_values(self) -> List[str]:
        """Every credential value that must never appear in output."""
        vals = [self.client_id, self.client_secret, self.api_key]
        return [v for v in vals if v]


def config_candidates() -> List[Tuple[str, Path]]:
    """The credentials file locations in search order, as (source, path). source is env, repo or
    user. With SNAPSTREAM_MCP_SECRETS set it is the only candidate. A source checkout looks at the
    repo secrets.yaml first, so a per-user config.yaml written by an installed copy (for another
    instance, say) never silently redirects the developer server; an installed copy looks only at
    the per-user file."""
    override = os.environ.get(SECRETS_ENV, "").strip()
    if override:
        return [("env", Path(override).expanduser())]
    out: List[Tuple[str, Path]] = []
    if is_source_checkout():
        out.append(("repo", DEFAULT_SECRETS_PATH))
    out.append(("user", user_config_path()))
    return out


def find_config() -> Tuple[str, Path]:
    """The credentials file to use, as (source, path): the first candidate that exists, or, when
    none does, the place one should be created (the per-user file, or the env path)."""
    cands = config_candidates()
    for source, path in cands:
        if path.is_file():
            return source, path
    return next((c for c in cands if c[0] in ("env", "user")), cands[0])


def shadowed_configs() -> List[Tuple[str, Path]]:
    """Credentials files that exist but are not used because an earlier candidate wins (for
    example a per-user config.yaml next to a source checkout's secrets.yaml). Shown as a warning by
    `check` and logged at server start, so nobody is surprised by which instance is used."""
    source, used = find_config()
    if not used.is_file():
        return []
    return [(s, p) for s, p in config_candidates() if p.is_file() and p != used]


def secrets_path() -> Path:
    return find_config()[1]


def _is_placeholder(value: str) -> bool:
    return PLACEHOLDER in value.lower()


def _require_https(key: str, value: str) -> None:
    parsed = urlparse(value)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ConfigError(f"secrets.yaml key '{key}' must be an https:// URL with a host name.")
    if parsed.username or parsed.password:
        raise ConfigError(f"secrets.yaml key '{key}' must not embed credentials in the URL.")


def parse_config(data: Any, source: str = "secrets.yaml") -> Config:
    """Validate a parsed secrets mapping. Raises ConfigError naming the key, never the value."""
    if not isinstance(data, dict):
        raise ConfigError(f"{source} must be a YAML mapping of keys to values.")
    clean: Dict[str, str] = {}
    for key in REQUIRED_KEYS + OPTIONAL_KEYS:
        raw = data.get(key)
        if raw is None:
            value = ""
        elif isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
            value = str(raw).strip()
        else:
            raise ConfigError(f"{source} key '{key}' must be a plain string.")
        if key in REQUIRED_KEYS and not value:
            raise ConfigError(f"{source} is missing required key '{key}' (or it is empty).")
        if value and _is_placeholder(value):
            raise ConfigError(f"{source} key '{key}' still holds the REPLACE_ME placeholder. Fill it in with the value from your instance's API credentials.")
        clean[key] = value
    _require_https("base_url", clean["base_url"])
    _require_https("token_endpoint", clean["token_endpoint"])
    return Config(
        base_url=clean["base_url"].rstrip("/"),
        token_endpoint=clean["token_endpoint"],
        client_id=clean["client_id"],
        client_secret=clean["client_secret"],
        api_key=clean["api_key"],
        instance=clean["instance"],
        scopes=" ".join(clean["scopes"].split()),
        source_path=source,
    )


def load_config(path: Optional[Path] = None) -> Config:
    """Read and validate the credentials file (see find_config for the search order)."""
    p = Path(path) if path else secrets_path()
    if not p.is_file():
        looked = str(p) if path else ", ".join(str(c) for _, c in config_candidates())
        raise ConfigError(
            f"Credentials file not found (looked for {looked}). Run `snapstream-mcp setup` (or "
            f"`python -m snapstream_mcp setup`) to create the per-user config file and fill it in, "
            f"or point {SECRETS_ENV} at a file."
        )
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        # The YAML error text can quote file content, so it is not passed through.
        raise ConfigError(f"Secrets file {p.name} is not valid YAML.") from None
    except OSError as exc:
        raise ConfigError(f"Secrets file {p.name} could not be read ({type(exc).__name__}).") from None
    return parse_config(data, source=p.name)
