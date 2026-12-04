<#
.SYNOPSIS
Installs or upgrades SnapStream MCP for Claude Desktop on Windows.

.DESCRIPTION
Run from the unzipped package folder:

    powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1

Steps:
  1. Finds Python 3.11 or newer (the py launcher, python, python3). Without one, uses uv if it
     is installed (uv fetches a Python). With neither, explains what to install and stops.
  2. Creates (or reuses) a private Python environment in %LOCALAPPDATA%\SnapStream MCP\venv and
     installs the bundled wheel into it. Dependencies come from PyPI.
  3. Runs "setup": creates %APPDATA%\SnapStream MCP\config.yaml from a template (an existing file
     is never overwritten) and opens it in Notepad. You type the credentials into that file;
     they never go through chat.
  4. Waits until the file is filled in and saved (checked every 5 seconds, up to -WaitMinutes),
     unless -NoWait is given.
  5. Runs "check" (token, API user, instance) and then "register" (adds the snapstream entry to
     the Claude Desktop config, after backing it up).

Running it again upgrades the program and keeps config.yaml.

.PARAMETER NoWait
Do not wait for the config file. If it is not filled in yet, print the commands to run
afterwards and stop. Use this when Claude runs the installer for you.

.PARAMETER WaitMinutes
How long to wait for the config file (default 15).

.PARAMETER ConfigPath
The claude_desktop_config.json to edit, when more than one is found.

.PARAMETER SkipRegister
Install and check, but do not touch the Claude Desktop config.

.PARAMETER NoOpen
Do not open config.yaml in Notepad.
#>
[CmdletBinding()]
param(
    [switch]$NoWait,
    [int]$WaitMinutes = 15,
    [string]$ConfigPath = "",
    [switch]$SkipRegister,
    [switch]$NoOpen
)

$ErrorActionPreference = 'Continue'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Say([string]$msg) { Write-Host $msg }

function Stop-Install([string]$msg, [int]$code) {
    Write-Host ""
    Write-Host "STOPPED: $msg" -ForegroundColor Yellow
    exit $code
}

# --------------------------------------------------------------------------- the wheel
$wheels = @(Get-ChildItem -Path $here -Filter 'snapstream_mcp-*.whl' -File -ErrorAction SilentlyContinue)
if ($wheels.Count -eq 0) {
    Stop-Install "No snapstream_mcp-*.whl next to install.ps1. Unzip the whole package and run install.ps1 from that folder." 2
}
if ($wheels.Count -gt 1) {
    Stop-Install ("More than one wheel in " + $here + ": " + (($wheels | ForEach-Object { $_.Name }) -join ', ') + ". Keep only the newest.") 2
}
$wheel = $wheels[0].FullName
Say "SnapStream MCP installer: $($wheels[0].Name)"

# ------------------------------------------------------------------------ the folders
$localBase = $env:LOCALAPPDATA
if (-not $localBase) { $localBase = Join-Path $env:USERPROFILE 'AppData\Local' }
$programDir = Join-Path $localBase 'SnapStream MCP'
$venv = Join-Path $programDir 'venv'
$venvPy = Join-Path $venv 'Scripts\python.exe'

# ------------------------------------------------------------------------- find Python
function Get-PyVersion([string]$exe, [string[]]$pre) {
    # Prints the version and exits 0 only for Python 3.11 or newer. The Microsoft Store
    # "python" alias that only opens the Store fails this test and is skipped.
    try {
        $out = & $exe @pre -c "import sys; print('%d.%d.%d' % sys.version_info[:3]); sys.exit(0 if sys.version_info >= (3, 11) else 3)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { return ([string]($out | Select-Object -Last 1)).Trim() }
    } catch { }
    return $null
}

function Find-Python {
    $candidates = @(
        @{ Exe = 'py'; Pre = @('-3') },
        @{ Exe = 'python'; Pre = @() },
        @{ Exe = 'python3'; Pre = @() }
    )
    foreach ($c in $candidates) {
        if (-not (Get-Command $c.Exe -ErrorAction SilentlyContinue)) { continue }
        $v = Get-PyVersion $c.Exe $c.Pre
        if ($v) { return @{ Exe = $c.Exe; Pre = $c.Pre; Version = $v } }
    }
    return $null
}

function Find-Uv {
    $cmd = Get-Command 'uv' -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @((Join-Path $env:USERPROFILE '.local\bin\uv.exe'), (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe'))) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

$uv = Find-Uv

# Reuse a working environment (upgrade); rebuild a broken one.
if (Test-Path $venvPy) {
    $existing = Get-PyVersion $venvPy @()
    if ($existing) {
        Say "Upgrading the existing environment in $venv (Python $existing)."
    } else {
        Say "The environment in $venv does not work; rebuilding it."
        Remove-Item -Recurse -Force $venv -ErrorAction SilentlyContinue
    }
}

if (-not (Test-Path $venvPy)) {
    New-Item -ItemType Directory -Force -Path $programDir | Out-Null
    $py = Find-Python
    if ($py) {
        Say "Using Python $($py.Version) ($($py.Exe)) to create $venv"
        & $py.Exe @($py.Pre) -m venv $venv
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) { Stop-Install "Could not create the Python environment in $venv." 1 }
    } elseif ($uv) {
        Say "No Python 3.11+ found; using uv to create $venv (uv downloads a Python if needed)."
        & $uv venv --python ">=3.11" $venv
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) { Stop-Install "uv could not create the Python environment in $venv." 1 }
    } else {
        $help = @(
            "SnapStream MCP needs Python 3.11 or newer, and none was found (uv was not found either).",
            "Install one of these, then run install.ps1 again:",
            "  * Python from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH'),",
            "    or from a terminal: winget install Python.Python.3.12",
            "  * uv (it fetches Python for you): https://docs.astral.sh/uv/getting-started/installation/"
        ) -join "`n"
        Stop-Install $help 3
    }
}

# ------------------------------------------------------------------- install the wheel
& $venvPy -m pip --version *> $null
$hasPip = ($LASTEXITCODE -eq 0)
if (-not $hasPip -and -not $uv) {
    & $venvPy -m ensurepip --upgrade *> $null
    & $venvPy -m pip --version *> $null
    $hasPip = ($LASTEXITCODE -eq 0)
}
Say "Installing the package and its dependencies (this can take a minute)..."
if ($hasPip) {
    & $venvPy -m pip install --disable-pip-version-check --upgrade "$wheel"
    if ($LASTEXITCODE -ne 0) { Stop-Install "pip could not install the package (see the messages above)." 1 }
    # Same version again (a repaired or rebuilt package): replace the package files themselves.
    & $venvPy -m pip install --disable-pip-version-check --force-reinstall --no-deps "$wheel"
    if ($LASTEXITCODE -ne 0) { Stop-Install "pip could not reinstall the package (see the messages above)." 1 }
} elseif ($uv) {
    & $uv pip install --python $venvPy --reinstall-package snapstream-mcp "$wheel"
    if ($LASTEXITCODE -ne 0) { Stop-Install "uv could not install the package (see the messages above)." 1 }
} else {
    Stop-Install "The environment in $venv has no pip. Delete that folder and run install.ps1 again." 1
}

$cli = @('-m', 'snapstream_mcp')
& $venvPy @cli --version
if ($LASTEXITCODE -ne 0) { Stop-Install "The installed program does not start (see the messages above)." 1 }
# Load the server module too: it needs the MCP SDK version the package requires.
& $venvPy -c "import snapstream_mcp.server"
if ($LASTEXITCODE -ne 0) { Stop-Install "The installed server does not load; its MCP SDK may be too old (see the messages above)." 1 }

# ----------------------------------------------------------------------------- setup
$setupArgs = @('setup')
if ($NoOpen) { $setupArgs += '--no-open' }
& $venvPy @cli @setupArgs
if ($LASTEXITCODE -ne 0) { Stop-Install "setup did not complete (see the messages above)." 1 }

$checkCmd = "& `"$venvPy`" -m snapstream_mcp check"
$registerCmd = "& `"$venvPy`" -m snapstream_mcp register"
if ($ConfigPath) { $registerCmd += " --config-path `"$ConfigPath`"" }

& $venvPy @cli check --offline --quiet
if ($LASTEXITCODE -ne 0) {
    if ($NoWait) {
        Say ""
        Say "NEXT: fill in the config file named above (values from 1Password or another secure channel), save it, then run:"
        Say "  $checkCmd"
        Say "  $registerCmd"
        Say "Never paste the credential values into Claude or chat."
        exit 0
    }
    Say ""
    Say "Fill in the config file that just opened, then save it. Waiting up to $WaitMinutes minutes (checked every 5 seconds)..."
    $deadline = (Get-Date).AddMinutes($WaitMinutes)
    $ready = $false
    while (-not $ready -and (Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 5
        & $venvPy @cli check --offline --quiet
        $ready = ($LASTEXITCODE -eq 0)
    }
    if (-not $ready) {
        & $venvPy @cli check --offline
        Stop-Install "The config file is not filled in yet. Finish it, save it, and run install.ps1 again (or run: $checkCmd, then $registerCmd)." 2
    }
    Say "The config file is filled in."
}

# ----------------------------------------------------------------------------- check
Say ""
& $venvPy @cli check
$checkExit = $LASTEXITCODE
if ($checkExit -ne 0) {
    Stop-Install "The check failed (see above). Fix config.yaml and run: $checkCmd" $checkExit
}

# -------------------------------------------------------------------------- register
if ($SkipRegister) {
    Say ""
    Say "Installed and checked. Claude Desktop was not changed (-SkipRegister). To register later: $registerCmd"
    exit 0
}
Say ""
$regArgs = @('register')
if ($ConfigPath) { $regArgs += @('--config-path', $ConfigPath) }
& $venvPy @cli @regArgs
if ($LASTEXITCODE -ne 0) {
    Stop-Install "Registration did not complete (see above). When it is sorted out, run: $registerCmd" 2
}
Say ""
Say "SnapStream MCP is installed. Quit Claude Desktop completely (right-click its tray icon > Quit) and open it again."
exit 0
