<#
.SYNOPSIS
    PowerShell companion launcher for the FC M30 Sweep Bot (works seamlessly on BOTH DEMO and REAL accounts).
.DESCRIPTION
    Automatically detects the connected MT5 account (DEMO or REAL), runs read-only preflight,
    or runs live execution while hot-reloading the symbol checklist, lot sizes, and batch counts
    saved by the Local Web Journal in config.journal.overrides.json.
.EXAMPLE
    .\Start-Bot.ps1 -Mode Preflight
    .\Start-Bot.ps1 -Mode Paper
    .\Start-Bot.ps1 -Mode Live
#>
[CmdletBinding()]
param(
    [ValidateSet("Preflight", "Paper", "Live", "Demo", "Real")]
    [string]$Mode = "Paper",
    [string]$Config = "",
    [string[]]$Symbols = @(),
    [long]$Login = 0,
    [string]$Server = "",
    [double]$PollSeconds = 1.5
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not $Config) {
    if (Test-Path (Join-Path $PSScriptRoot "config.live.local.yaml")) {
        $Config = ".\config.live.local.yaml"
    } elseif (Test-Path (Join-Path $PSScriptRoot "config.demo.local.yaml")) {
        $Config = ".\config.demo.local.yaml"
    } else {
        $Config = ".\config.yaml"
    }
}

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$py = if (Test-Path $venvPy) { $venvPy } else { "python" }
$env:PYTHONPATH = Join-Path $PSScriptRoot "src"
$env:PYTHONUNBUFFERED = "1"

if ($Mode -eq "Preflight") {
    $cliArgs = @("-m", "lrbot.cli", "preflight", "--config", $Config)
    if ($Symbols.Count -gt 0) { $cliArgs += @("--symbols") + $Symbols }
    if ($Login -gt 0) { $cliArgs += @("--login", "$Login") }
    if ($Server) { $cliArgs += @("--server", $Server) }
    Write-Host "Running Read-Only MT5 Preflight — DEMO or REAL auto-detect (Config: $Config) ..." -ForegroundColor Cyan
    & $py @cliArgs
    exit $LASTEXITCODE
}

$cliArgs = @("-m", "lrbot.cli", "run", "--config", $Config, "--poll-seconds", "$PollSeconds")
if ($Symbols.Count -gt 0) { $cliArgs += @("--symbols") + $Symbols }
if ($Login -gt 0) { $cliArgs += @("--login", "$Login") }
if ($Server) { $cliArgs += @("--server", $Server) }
if ($Mode -in @("Live", "Demo", "Real")) {
    $cliArgs += "--arm"
    Write-Host "Starting FC M30 Sweep Bot in ARMED LIVE mode — auto-detects connected DEMO or REAL MT5 account (Config: $Config)" -ForegroundColor Green
    Write-Host "Tip: Keep http://127.0.0.1:8765/ open to adjust checklist/lots/batches & watch closed trades live!" -ForegroundColor Yellow
} else {
    Write-Host "Starting FC M30 Sweep Bot in PAPER SHADOW mode (zero orders sent) (Config: $Config)" -ForegroundColor Cyan
}

& $py @cliArgs
