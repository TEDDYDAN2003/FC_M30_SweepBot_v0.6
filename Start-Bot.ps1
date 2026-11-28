<#
.SYNOPSIS
    PowerShell companion launcher for the FC M30 Sweep Bot (works live alongside http://127.0.0.1:8765/).
.DESCRIPTION
    Automatically loads and hot-reloads the symbol checklist, lot sizes, and batch entry counts
    saved by the Local Web Journal in config.journal.overrides.json.
.EXAMPLE
    .\Start-Bot.ps1 -Mode Preflight
    .\Start-Bot.ps1 -Mode Paper
    .\Start-Bot.ps1 -Mode Demo
#>
[CmdletBinding()]
param(
    [ValidateSet("Preflight", "Paper", "Demo")]
    [string]$Mode = "Paper",
    [string]$Config = "",
    [string[]]$Symbols = @(),
    [double]$PollSeconds = 1.5
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not $Config) {
    if ($Mode -eq "Demo" -and (Test-Path (Join-Path $PSScriptRoot "config.demo.local.yaml"))) {
        $Config = ".\config.demo.local.yaml"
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
    Write-Host "Running Read-Only MT5 Preflight (Config: $Config) ..." -ForegroundColor Cyan
    & $py @cliArgs
    exit $LASTEXITCODE
}

$cliArgs = @("-m", "lrbot.cli", "run", "--config", $Config, "--poll-seconds", "$PollSeconds")
if ($Symbols.Count -gt 0) { $cliArgs += @("--symbols") + $Symbols }
if ($Mode -eq "Demo") {
    $cliArgs += "--arm-demo"
    Write-Host "Starting FC M30 Sweep Bot in ARMED MT5 DEMO mode (Config: $Config)" -ForegroundColor Green
    Write-Host "Tip: Keep http://127.0.0.1:8765/ open to adjust checklist/lots/batches & watch closed trades live!" -ForegroundColor Yellow
} else {
    Write-Host "Starting FC M30 Sweep Bot in PAPER SHADOW mode (zero orders sent) (Config: $Config)" -ForegroundColor Cyan
}

& $py @cliArgs
