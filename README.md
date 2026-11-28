# FC M30 Pullback Liquidity-Sweep Bot & Local Web Journal (v0.6.0)

Exness real-tick validated **M30 Pullback Liquidity-Sweep + EMA 9/21** MT5 companion bot with:
- **Local Web Journal & Control Desk** at `http://127.0.0.1:8765/` (100% offline dark-theme UI, loopback-only stdlib HTTP server)
- **Table-like Multi-Symbol Checklist** (`XAUUSD`, `EURUSD`, `AUDUSD`, plus extra symbols with Exness validation badges)
- **Configurable Lot Size & Batch Entries (`1..20` entries per signal)** with atomic hot-reload (`config.journal.overrides.json`)
- **Real-Time MT5 Closed-Trade Journal** (SQLite + single-writer OS lock + partial-exit aware + batch setup rollup + atomic `tickets.csv` & `setups.csv` exports + inline SVG equity curve)
- **PowerShell Companion Launchers** (`Install-Windows.ps1`, `Start-Journal.ps1`, `Start-Journal.cmd`, `Start-Bot.ps1`, `Start-All.ps1`)
- **Standalone MT5 Strategy Tester EA & Exness `.set` presets** inside `mt5_tester/`

## Quick Start (Windows + Exness MT5 DEMO)

```powershell
# 1. One-time install (.venv + MetaTrader5 + config.demo.local.yaml + tests)
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\Install-Windows.ps1

# 2. Read-only MT5 preflight check (zero orders sent)
.\Start-Bot.ps1 -Mode Preflight

# 3. Launch Local Web Journal (http://127.0.0.1:8765/) + Bot together
.\Start-All.ps1 -BotMode Paper   # Shadow observer first
.\Start-All.ps1 -BotMode Demo    # Armed MT5 DEMO when ready
```

See **`AGENT_INSTRUCTIONS.md`** for complete setup, verification, batch execution, and troubleshooting instructions.
