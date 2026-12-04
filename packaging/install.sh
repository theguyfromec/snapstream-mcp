#!/usr/bin/env bash
# Installs or upgrades SnapStream MCP for Claude Desktop on macOS (also works on Linux).
#
# Run from the unzipped package folder:
#
#     bash install.sh [--no-wait] [--wait-minutes N] [--config-path PATH] [--skip-register] [--no-open]
#
# Steps:
#   1. Finds Python 3.11 or newer (python3.13, python3.12, python3.11, python3). Without one,
#      uses uv if it is installed (uv fetches a Python). With neither, explains what to install.
#   2. Creates (or reuses) a private Python environment in
#      ~/Library/Application Support/SnapStream MCP/venv and installs the bundled wheel into it.
#      Dependencies come from PyPI.
#   3. Runs "setup": creates config.yaml in the same folder from a template (an existing file is
#      never overwritten), readable only by you, and opens it in TextEdit. You type the
#      credentials into that file; they never go through chat.
#   4. Waits until the file is filled in and saved (checked every 5 seconds, up to
#      --wait-minutes, default 15), unless --no-wait is given.
#   5. Runs "check" (token, API user, instance) and then "register" (adds the snapstream entry to
#      the Claude Desktop config, after backing it up).
#
# Running it again upgrades the program and keeps config.yaml.
#
# --no-wait        do not wait for the config file; print the commands to run afterwards
#                  (use this when Claude runs the installer for you)
# --config-path    the claude_desktop_config.json to edit, when more than one is found
# --skip-register  install and check, but do not touch the Claude Desktop config
# --no-open        do not open config.yaml in an editor

set -u

NO_WAIT=0
WAIT_MINUTES=15
CONFIG_PATH=""
SKIP_REGISTER=0
NO_OPEN=0

while [ $# -gt 0 ]; do
    case "$1" in
        --no-wait) NO_WAIT=1 ;;
        --wait-minutes) shift; WAIT_MINUTES="${1:-15}" ;;
        --config-path) shift; CONFIG_PATH="${1:-}" ;;
        --skip-register) SKIP_REGISTER=1 ;;
        --no-open) NO_OPEN=1 ;;
        -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
        *) echo "Unknown option: $1 (see --help)"; exit 2 ;;
    esac
    shift
done

say() { printf '%s\n' "$*"; }
stop_install() {
    printf '\nSTOPPED: %s\n' "$1"
    exit "$2"
}

HERE="$(cd "$(dirname "$0")" && pwd)"

# ------------------------------------------------------------------------- the wheel
# (No arrays: macOS ships bash 3.2.)
WHEEL=""
WHEEL_COUNT=0
for w in "$HERE"/snapstream_mcp-*.whl; do
    if [ -f "$w" ]; then
        WHEEL="$w"
        WHEEL_COUNT=$((WHEEL_COUNT + 1))
    fi
done
if [ "$WHEEL_COUNT" -eq 0 ]; then
    stop_install "No snapstream_mcp-*.whl next to install.sh. Unzip the whole package and run install.sh from that folder." 2
fi
if [ "$WHEEL_COUNT" -gt 1 ]; then
    stop_install "More than one wheel in $HERE. Keep only the newest." 2
fi
say "SnapStream MCP installer: $(basename "$WHEEL")"

# ---------------------------------------------------------------------- the folders
if [ "$(uname -s)" = "Darwin" ]; then
    PROGRAM_DIR="$HOME/Library/Application Support/SnapStream MCP"
else
    PROGRAM_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/snapstream-mcp"
fi
VENV="$PROGRAM_DIR/venv"
VENV_PY="$VENV/bin/python"

# ----------------------------------------------------------------------- find Python
py_ok() {
    # Exit 0 only for Python 3.11 or newer.
    "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 3)' >/dev/null 2>&1
}
py_version() {
    "$1" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null
}
find_python() {
    for c in python3.13 python3.12 python3.11 python3; do
        if command -v "$c" >/dev/null 2>&1 && py_ok "$c"; then
            command -v "$c"
            return 0
        fi
    done
    return 1
}
find_uv() {
    if command -v uv >/dev/null 2>&1; then command -v uv; return 0; fi
    for p in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
        if [ -x "$p" ]; then echo "$p"; return 0; fi
    done
    return 1
}

UV="$(find_uv || true)"

if [ -x "$VENV_PY" ]; then
    if py_ok "$VENV_PY"; then
        say "Upgrading the existing environment in $VENV (Python $(py_version "$VENV_PY"))."
    else
        say "The environment in $VENV does not work; rebuilding it."
        rm -rf "$VENV"
    fi
fi

if [ ! -x "$VENV_PY" ]; then
    mkdir -p "$PROGRAM_DIR"
    chmod 700 "$PROGRAM_DIR" 2>/dev/null || true
    PY="$(find_python || true)"
    if [ -n "$PY" ]; then
        say "Using Python $(py_version "$PY") ($PY) to create $VENV"
        "$PY" -m venv "$VENV" || stop_install "Could not create the Python environment in $VENV." 1
    elif [ -n "$UV" ]; then
        say "No Python 3.11+ found; using uv to create $VENV (uv downloads a Python if needed)."
        "$UV" venv --python ">=3.11" "$VENV" || stop_install "uv could not create the Python environment in $VENV." 1
    else
        stop_install "SnapStream MCP needs Python 3.11 or newer, and none was found (uv was not found either).
Install one of these, then run install.sh again:
  * Python from https://www.python.org/downloads/macos/ (the macOS installer),
    or with Homebrew: brew install python@3.12
  * uv (it fetches Python for you): brew install uv, or see https://docs.astral.sh/uv/getting-started/installation/
(The python3 that ships with the macOS developer tools is 3.9, which is too old.)" 3
    fi
    [ -x "$VENV_PY" ] || stop_install "The Python environment in $VENV was not created." 1
fi

# ----------------------------------------------------------------- install the wheel
HAS_PIP=0
"$VENV_PY" -m pip --version >/dev/null 2>&1 && HAS_PIP=1
if [ "$HAS_PIP" -eq 0 ] && [ -z "$UV" ]; then
    "$VENV_PY" -m ensurepip --upgrade >/dev/null 2>&1
    "$VENV_PY" -m pip --version >/dev/null 2>&1 && HAS_PIP=1
fi
say "Installing the package and its dependencies (this can take a minute)..."
if [ "$HAS_PIP" -eq 1 ]; then
    "$VENV_PY" -m pip install --disable-pip-version-check --upgrade "$WHEEL" \
        || stop_install "pip could not install the package (see the messages above)." 1
    # Same version again (a repaired or rebuilt package): replace the package files themselves.
    "$VENV_PY" -m pip install --disable-pip-version-check --force-reinstall --no-deps "$WHEEL" \
        || stop_install "pip could not reinstall the package (see the messages above)." 1
elif [ -n "$UV" ]; then
    "$UV" pip install --python "$VENV_PY" --reinstall-package snapstream-mcp "$WHEEL" \
        || stop_install "uv could not install the package (see the messages above)." 1
else
    stop_install "The environment in $VENV has no pip. Delete that folder and run install.sh again." 1
fi

"$VENV_PY" -m snapstream_mcp --version || stop_install "The installed program does not start (see the messages above)." 1
# Load the server module too: it needs the MCP SDK version the package requires.
"$VENV_PY" -c 'import snapstream_mcp.server' || stop_install "The installed server does not load; its MCP SDK may be too old (see the messages above)." 1

# --------------------------------------------------------------------------- setup
if [ "$NO_OPEN" -eq 1 ]; then
    "$VENV_PY" -m snapstream_mcp setup --no-open || stop_install "setup did not complete (see the messages above)." 1
else
    "$VENV_PY" -m snapstream_mcp setup || stop_install "setup did not complete (see the messages above)." 1
fi

CHECK_CMD="\"$VENV_PY\" -m snapstream_mcp check"
REGISTER_CMD="\"$VENV_PY\" -m snapstream_mcp register"
if [ -n "$CONFIG_PATH" ]; then
    REGISTER_CMD="$REGISTER_CMD --config-path \"$CONFIG_PATH\""
fi

if ! "$VENV_PY" -m snapstream_mcp check --offline --quiet; then
    if [ "$NO_WAIT" -eq 1 ]; then
        say ""
        say "NEXT: fill in the config file named above (values from 1Password or another secure channel), save it, then run:"
        say "  $CHECK_CMD"
        say "  $REGISTER_CMD"
        say "Never paste the credential values into Claude or chat."
        exit 0
    fi
    say ""
    say "Fill in the config file that just opened, then save it. Waiting up to $WAIT_MINUTES minutes (checked every 5 seconds)..."
    DEADLINE=$(( $(date +%s) + WAIT_MINUTES * 60 ))
    READY=0
    while [ "$READY" -eq 0 ] && [ "$(date +%s)" -lt "$DEADLINE" ]; do
        sleep 5
        if "$VENV_PY" -m snapstream_mcp check --offline --quiet; then READY=1; fi
    done
    if [ "$READY" -eq 0 ]; then
        "$VENV_PY" -m snapstream_mcp check --offline
        stop_install "The config file is not filled in yet. Finish it, save it, and run install.sh again (or run: $CHECK_CMD, then $REGISTER_CMD)." 2
    fi
    say "The config file is filled in."
fi

# --------------------------------------------------------------------------- check
say ""
"$VENV_PY" -m snapstream_mcp check
CHECK_EXIT=$?
if [ "$CHECK_EXIT" -ne 0 ]; then
    stop_install "The check failed (see above). Fix config.yaml and run: $CHECK_CMD" "$CHECK_EXIT"
fi

# ------------------------------------------------------------------------ register
if [ "$SKIP_REGISTER" -eq 1 ]; then
    say ""
    say "Installed and checked. Claude Desktop was not changed (--skip-register). To register later: $REGISTER_CMD"
    exit 0
fi
say ""
if [ -n "$CONFIG_PATH" ]; then
    "$VENV_PY" -m snapstream_mcp register --config-path "$CONFIG_PATH" \
        || stop_install "Registration did not complete (see above). When it is sorted out, run: $REGISTER_CMD" 2
else
    "$VENV_PY" -m snapstream_mcp register \
        || stop_install "Registration did not complete (see above). When it is sorted out, run: $REGISTER_CMD" 2
fi
say ""
say "SnapStream MCP is installed. Quit Claude Desktop (Claude > Quit Claude) and open it again."
exit 0
