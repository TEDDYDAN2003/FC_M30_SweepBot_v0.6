<#
.SYNOPSIS
    Starts the Local Web Journal & Batch Control Desk at http://127.0.0.1:8765/
.EXAMPLE
    .\Start-Journal.ps1
    .\Start-Journal.ps1 -Config .\config.live.local.yaml -Port 8765
#>
[CmdletBinding()]
param(
    [string]$Config = "",
    [int]$Port = 8765,
    [switch]$NoOpen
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

$cliArgs = @("-m", "lrbot.cli", "journal", "--config", $Config, "--host", "127.0.0.1", "--port", "$Port")
if ($NoOpen) { $cliArgs += "--no-open" }

Write-Host "Launching FC M30 Web Journal on http://127.0.0.1:$Port/ (Config: $Config)" -ForegroundColor Cyan
& $py @cliArgs
