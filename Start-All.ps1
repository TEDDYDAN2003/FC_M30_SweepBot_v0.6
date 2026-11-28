<#
.SYNOPSIS
    Launches BOTH the Local Web Journal (http://127.0.0.1:8765/) AND the FC M30 Sweep Bot together.
    Works seamlessly on BOTH DEMO and REAL MT5 accounts.
.EXAMPLE
    .\Start-All.ps1
    .\Start-All.ps1 -BotMode Live
#>
[CmdletBinding()]
param(
    [ValidateSet("Paper", "Live", "Demo", "Real", "JournalOnly")]
    [string]$BotMode = "Paper",
    [string]$Config = "",
    [int]$Port = 8765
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

Write-Host "1/2 Launching Local Web Journal in a dedicated PowerShell window (http://127.0.0.1:$Port/) ..." -ForegroundColor Cyan
$jArgs = "-NoExit -ExecutionPolicy Bypass -File `"$PSScriptRoot\Start-Journal.ps1`" -Config `"$Config`" -Port $Port"
Start-Process powershell -ArgumentList $jArgs -WorkingDirectory $PSScriptRoot

Start-Sleep -Seconds 2

if ($BotMode -eq "JournalOnly") {
    Write-Host "Journal launched. Start the bot from http://127.0.0.1:$Port/ or run .\Start-Bot.ps1." -ForegroundColor Green
    exit 0
}

Write-Host "2/2 Starting FC M30 Sweep Bot ($BotMode mode — DEMO & REAL ready) in this PowerShell window ..." -ForegroundColor Green
& "$PSScriptRoot\Start-Bot.ps1" -Mode $BotMode -Config $Config
