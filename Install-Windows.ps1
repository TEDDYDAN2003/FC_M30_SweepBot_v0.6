<#
.SYNOPSIS
    One-time Windows setup for FC M30 Sweep Bot & Local Web Journal (v0.6.0).
.DESCRIPTION
    Creates a local Python virtual environment (.venv), installs dependencies + MetaTrader5,
    prepares config.live.local.yaml (run.mode: live — works seamlessly on BOTH DEMO and REAL MT5 accounts),
    validates configuration, and runs the test suite.
#>
[CmdletBinding()]
param(
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "=== FC M30 Sweep Bot v0.6.0 — Windows Setup (DEMO & REAL Ready) ===" -ForegroundColor Cyan

# Locate Python 3.11+
$pyCmd = $null
foreach ($candidate in @("py -3.12", "py -3.11", "py -3.13", "py -3", "python")) {
    try {
        $parts = $candidate -split " "
        $exe = $parts[0]
        $args = if ($parts.Length -gt 1) { $parts[1..($parts.Length - 1)] } else { @() }
        $ver = & $exe @args -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
        if ($LASTEXITCODE -eq 0 -and $ver) {
            $pyCmd = @{ Exe = $exe; Args = $args; Version = $ver.Trim() }
            break
        }
    } catch {}
}

if (-not $pyCmd) {
    throw "Python 3.11+ not found. Install Python 3.11 or 3.12 from https://www.python.org/downloads/windows/ and check 'Add Python to PATH'."
}
Write-Host "Using Python $($pyCmd.Version) ($($pyCmd.Exe) $($pyCmd.Args -join ' '))" -ForegroundColor Green

if (-not (Test-Path ".venv")) {
    Write-Host "Creating virtual environment .venv ..." -ForegroundColor Yellow
    & $pyCmd.Exe @($pyCmd.Args) -m venv .venv
}

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    throw "Virtual environment creation failed — missing $venvPy"
}

Write-Host "Upgrading pip and installing fc-line-reaction-bot + MetaTrader5 + pytest ..." -ForegroundColor Yellow
& $venvPy -m pip install --upgrade pip
& $venvPy -m pip install -e ".[live,test]"

# Create config.live.local.yaml from config.yaml if missing (supports BOTH DEMO and REAL accounts)
$liveCfg = Join-Path $PSScriptRoot "config.live.local.yaml"
if (-not (Test-Path $liveCfg)) {
    Write-Host "Creating config.live.local.yaml (run.mode: live — DEMO & REAL enabled) ..." -ForegroundColor Yellow
    $raw = Get-Content (Join-Path $PSScriptRoot "config.yaml") -Raw -Encoding UTF8
    $updated = $raw -replace "(?m)^(\s*mode:\s*)paper\b", '${1}live'
    Set-Content -Path $liveCfg -Value $updated -Encoding UTF8
}

Write-Host "Validating config.yaml and config.live.local.yaml ..." -ForegroundColor Yellow
& $venvPy -m lrbot.cli validate-config --config config.yaml
& $venvPy -m lrbot.cli validate-config --config config.live.local.yaml

if (-not $SkipTests) {
    Write-Host "Running automated unit & integration tests ..." -ForegroundColor Yellow
    & $venvPy -m pytest -v
}

Write-Host ""
Write-Host "Setup complete!" -ForegroundColor Green
Write-Host "Next steps:" -ForegroundColor Cyan
Write-Host "  1. Open MetaTrader 5 logged into your Exness DEMO or REAL account with Algo Trading ON."
Write-Host "  2. Run .\Start-Bot.ps1 -Mode Preflight  -> verifies connected account (DEMO or REAL) & symbols."
Write-Host "  3. Run .\Start-Journal.ps1  (or double-click Start-Journal.cmd) -> opens http://127.0.0.1:8765/"
Write-Host "  4. Select symbols, lot size, and batch entries (e.g. 5) in the checklist table and click Save & Apply."
Write-Host "  5. Run .\Start-Bot.ps1 -Mode Paper, then -Mode Live (or launch both via .\Start-All.ps1 -BotMode Live)."
