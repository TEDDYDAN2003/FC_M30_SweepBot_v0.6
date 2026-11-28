# FC M30 Pullback Liquidity-Sweep Bot & Local Web Journal (v0.6.0)

Exness real-tick validated **M30 Pullback Liquidity-Sweep + EMA 9/21** MT5 companion bot — **works seamlessly on BOTH DEMO and REAL MT5 accounts** with automatic account detection & per-account state/journal isolation:
- **Preflight Account Detection (DEMO & REAL)**: inspects connected account type (`DEMO` / `REAL`), margin mode (`HEDGING` / `NETTING`), balance/equity, Algo Trading permission, symbol matching, spreads & H1/H4 bias without placing orders.
- **Built-In MT5 Account Selector & Direct Launch**: auto-discovers available MT5 accounts (active account, MT5 terminal `config/common.ini` & `logs/*.log`, saved journals, and any saved MT5 login via `mt5.login` with **zero passwords stored**), lets you switch accounts right inside the Web Journal sidebar, and starts the bot directly on the selected account (`--login` / `--server` or `-Login` / `-Server`).
- **Institutional Local Web Desk & Journal** at `http://127.0.0.1:8765/` (persistent sidebar navigation, **Light / Dark theme switcher**, executive Overview dashboard with Equity & Daily PnL charts, loopback-only stdlib HTTP server)
- **Clean Supported Gold & FX Checklist & Per-Symbol Session Dropdown** (`XAUUSD` default: `Asia + London + Overlap`; `EURUSD`, `AUDUSD`, `USDCAD`, `EURJPY` default: `London + Overlap` — unsupported indices/crypto removed)
- **Live "When Not to Trade" Warning Banner** in the Web Journal (clear plain-English alerts during Daily Rollover, Post-London NY Afternoon, Quiet Off-Session Gaps, Weekend Close, and Asia FX hours — automatically displayed in your local timezone)
- **Configurable Lot Size & Batch Entries (`1..20` entries per signal)** with atomic hot-reload (`config.journal.overrides.json`)
- **Real-Time MT5 Closed-Trade Journal** (SQLite + single-writer OS lock + partial-exit aware + batch setup rollup + atomic `tickets.csv` & `setups.csv` exports + inline SVG equity curve)
- **PowerShell Companion Launchers** (`Install-Windows.ps1`, `Start-Journal.ps1`, `Start-Journal.cmd`, `Start-Bot.ps1`, `Start-All.ps1`)
- **Standalone MT5 Strategy Tester EA & Exness `.set` presets** inside `mt5_tester/`

## Quick Start (Windows + Exness MT5 DEMO or REAL)

```powershell
# 1. One-time install (.venv + MetaTrader5 + config.live.local.yaml + tests)
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\Install-Windows.ps1

# 2. Read-only MT5 preflight check (auto-detects DEMO or REAL, zero orders sent)
.\Start-Bot.ps1 -Mode Preflight

# 3. Launch Local Web Journal (http://127.0.0.1:8765/) + Bot together
.\Start-All.ps1 -BotMode Paper   # Shadow observer first
.\Start-All.ps1 -BotMode Live    # Armed execution on connected DEMO or REAL account
```

See **`AGENT_INSTRUCTIONS.md`** for complete setup, verification, batch execution, and troubleshooting instructions.
