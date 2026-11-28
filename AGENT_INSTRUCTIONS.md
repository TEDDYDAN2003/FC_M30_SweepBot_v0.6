# Local Agent Deployment & Operations Guide — FC M30 Sweep Bot Bundle (v0.6.0)

> **Scope:** This bundle contains **ONLY the Exness-validated 30-minute (`M30`) Pullback Liquidity-Sweep + EMA 9/21 MT5 Bot**, its **Local Web Journal & Batch Control Desk (`http://127.0.0.1:8765/`)**, Windows PowerShell companion launchers, and the standalone MT5 Strategy Tester EA + `.set` presets.

---

## 1. What Is Inside This Bundle

| Path | Purpose |
|---|---|
| `src/lrbot/` | Python MT5 M30 Sweep-Reaction bot (`v0.6.0`), batch execution desk (`1..20` entries/signal), atomic overrides hot-reloader, real-time SQLite MT5 journal engine, and loopback web server (`127.0.0.1:8765`). |
| `src/lrbot/ui/journal.html` | 100% offline dark-theme Web Journal & Control Desk UI (table-like multi-symbol checklist, lot size & batch count controls, live MT5 quotes & H1/H4 bias, open positions, real-time closed batches/tickets ledger, inline SVG equity curve, PowerShell command helper). |
| `config.yaml` | Safe baseline configuration (`run.mode: paper`, zero orders sent; `allow_real_accounts: true`, `require_usd_hedging_demo: false`) preloaded with Exness-validated M30 per-symbol presets (`XAUUSD` + `EURUSD` enabled, `AUDUSD` optional, plus experimental & retired symbols cleanly tagged). |
| `Install-Windows.ps1` | One-time Windows installer: creates `.venv`, installs dependencies + `MetaTrader5` + `pytest`, generates `config.live.local.yaml` (`run.mode: live` — works seamlessly on **BOTH DEMO and REAL** MT5 accounts), validates configs, and runs the test suite. |
| `Start-Journal.ps1` / `Start-Journal.cmd` | Launches the Local Web Journal at **`http://127.0.0.1:8765/`** and opens it in the browser. |
| `Start-Bot.ps1` | PowerShell companion launcher for `Preflight`, `Paper` (shadow), or `Live` (armed execution on whichever MT5 account — **DEMO or REAL** — is connected; `Demo`/`Real` aliases also work). Automatically loads and live-hot-reloads settings saved in `http://127.0.0.1:8765/`. |
| `Start-All.ps1` | Launches the Local Web Journal in a dedicated PowerShell window AND runs the bot in the current PowerShell window together. |
| `mt5_tester/FC_SweepLineReaction_Tester.mq5` | Standalone MT5 Strategy Tester EA (`v1.00`, `InpServerUtcMode = 0` for Exness `UTC+0`, pure MQL5 Wilder RMA). |
| `mt5_tester/FC_Exness_*_M30_v1.0.set` | Validated Exness MT5 Strategy Tester `.set` presets (`XAUUSDm`, `EURUSDm`, optional `AUDUSDm`, plus baseline `v0.5.set`). |
| `tests/` | Automated unit & integration tests covering strategy, orders, N-ticket batch execution, hot-reload overrides, SQLite real-time deal sync & partial exits, and HTTP journal endpoints. |

---

## 2. Exness-Validated M30 Per-Symbol Defaults (Already Configured)

Each symbol in `config.yaml` carries its own validated M30 settings (which can be tuned live from `http://127.0.0.1:8765/`):

| Symbol | Tier | Broker Aliases | Default Sessions (Editable Dropdown) | H4 Filter | Sweep LB | TP (R) | BE (R) |
|---|---|---|---|---|---|---|---|
| **XAUUSD** | `VALIDATED` (Checked) | `XAUUSDm`, `GOLDm` | `Asia + London + Overlap` | `ON` | `10` | `2.25R` | `1.00R` |
| **EURUSD** | `VALIDATED` (Checked) | `EURUSDm` | `London + Overlap` | `ON` | `12` | `1.75R` | `0.00R` |
| **AUDUSD** | `OPTIONAL` (Unchecked) | `AUDUSDm` | `London + Overlap` | `ON` | `12` | `1.75R` | `0.00R` |
| **USDCAD** | `OPTIONAL` (Unchecked) | `USDCADm` | `London + Overlap` | `ON` | `12` | `1.75R` | `0.00R` |
| **EURJPY** | `OPTIONAL` (Unchecked) | `EURJPYm` | `London + Overlap` | `ON` | `12` | `1.75R` | `0.00R` |

> **Note:** Unsupported indices (`US30`, `NAS100`), crypto (`BTCUSD`), and retired pairs have been removed so the Web Desk (`http://127.0.0.1:8765/`) only displays supported Gold & FX instruments. The Web Desk features a persistent sidebar, Light/Dark theme switcher, an executive Overview dashboard (Equity curve, Daily PnL & Side Attribution, Active Watchlist), per-symbol **Sessions Included** dropdowns with `(Default)` clearly labeled, and a live **"When Not to Trade"** warning banner. Rollover spread blackout (`21:55–23:05 UTC`) and broker maintenance (`23:45–01:05 America/New_York`) always remain active.

---

## 3. Step-by-Step Setup Instructions for the Local Agent (Windows)

Execute these steps in order from PowerShell inside the unzipped bundle folder:

### Step 1 — Verify Prerequisites
1. Confirm **Python 3.11 or 3.12** (64-bit) is installed (`py -3 --version` or `python --version`).
2. Confirm **MetaTrader 5** is open on Windows and logged into your **Exness DEMO or REAL account** (both are auto-detected and supported seamlessly with zero config changes):
   - **Hedging mode** is recommended when using `batch_count > 1` (e.g., 5 independent tickets per signal). On a Netting account, the bot still runs without blocking (preflight displays an informational warning that broker netting combines legs into a single position).
   - Enable **Algo Trading** in MT5 toolbar (green play icon) and ensure `Tools -> Options -> Expert Advisors -> Allow algorithmic trading` is checked.
   - Ensure the broker symbols (`XAUUSDm`, `EURUSDm`, `AUDUSDm`, etc.) are visible in MT5 **Market Watch**.

### Step 2 — Run the One-Time Installer
```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\Install-Windows.ps1
```
What this does automatically:
- Creates `.venv` and installs `fc-line-reaction-bot` in editable mode along with `MetaTrader5` and `pytest`.
- Creates `config.live.local.yaml` with `run.mode: live`, `safety.allow_real_accounts: true`, and `safety.require_usd_hedging_demo: false` (so it runs smoothly on **BOTH DEMO and REAL** accounts without hesitation, while leaving `config.yaml` untouched as a safe paper template).
- Validates both configs and runs the full `pytest` suite. Confirm **all tests pass** before continuing.

> If MT5 is installed in a non-default folder or multiple terminals are installed, edit `mt5.terminal_path` in `config.live.local.yaml` to point to the exact `terminal64.exe` path (e.g., `C:\Program Files\MetaTrader 5 EXNESS\terminal64.exe`).

### Step 3 — Run Read-Only MT5 Preflight (Checks DEMO or REAL Account — Zero Orders Sent)
```powershell
.\Start-Bot.ps1 -Mode Preflight
```
Verify the JSON output shows:
- `"status": "ok"`
- `"account.account_type"`: **`"DEMO"`** or **`"REAL"`** (auto-detected) along with `login`, `server`, `currency`, `margin_mode`, `balance`, `equity`, `"ready_to_trade": true`, and `"can_execute_live": true`
- Every checked symbol resolved cleanly to its Exness broker name (e.g. `XAUUSDm`, `EURUSDm`) with fresh Bid/Ask quotes, valid lot steps, and live `H1`/`H4` EMA bias.

If a broker symbol fails to match (e.g. broker uses a custom suffix like `XAUUSDc`), set `strategy.symbols.<KEY>.broker_symbol` explicitly in `config.live.local.yaml` and re-run Preflight.

### Step 4 — Start the Local Web Journal (`http://127.0.0.1:8765/`)
```powershell
.\Start-Journal.ps1
```
(Or double-click `Start-Journal.cmd`.)
Verify:
1. `http://127.0.0.1:8765/` loads in the browser and shows the persistent sidebar **Terminal Status** card:
   - Green badge **`DEMO`** or Purple badge **`REAL`** with live equity, login `#`, and server.
   - **Available MT5 Accounts selector** (`#acctSelect`): automatically lists available MT5 accounts discovered from the active terminal, MT5 `config/common.ini` & `logs/*.log`, saved journals, and `known_accounts.json`.
   - Select any account to **Switch MT5 Account** immediately (uses MetaTrader 5's own saved password via `mt5.login(login, server=...)` — zero passwords stored), click **`+`** to connect any other saved MT5 login `#`, or click **Start Paper** / **Start Armed** directly to switch and launch the bot on that exact account.
   - Runtime state (`state_demo.json`/`demo.jsonl` vs `state_real.json`/`real.jsonl`) and SQLite journal (`data/journal/<login>_<hash>/journal.sqlite3`) are automatically isolated per account so switching MT5 between DEMO and REAL never mixes trade histories!
2. Open **Instruments & Sessions** in the sidebar:
   - Check/uncheck any of the 5 supported Gold & FX instruments (`XAUUSD`, `EURUSD`, `AUDUSD`, `USDCAD`, `EURJPY`) and pick per-symbol trading sessions from the dropdown.
   - Set **Lots / Entry** (e.g., `0.02`) and **Batch Entries / Signal** (`1` to `20`, e.g., `5` entries per signal) per symbol or via the **Quick Batch Apply** bar at the top.
   - Verify **Max Total Positions** is `>=` the sum of batch counts across checked symbols (the UI automatically warns you and offers a 1-click button if it's too low).
   - Click **Save & Apply to Bot**. This writes atomically to `config.journal.overrides.json` without modifying `config.live.local.yaml`.

### Step 5 — Run the Bot Alongside the Web Journal (DEMO or REAL)
Choose either workflow (both work identically on DEMO and REAL and read the exact same `config.journal.overrides.json`):

- **Option A — Two PowerShell windows (recommended for visibility):**
  ```powershell
  # Window 1: Local Web Journal (http://127.0.0.1:8765/)
  .\Start-Journal.ps1

  # Window 2: Optional Paper Shadow check first, then Armed Live (add -Login <num> to target a specific saved MT5 account):
  .\Start-Bot.ps1 -Mode Paper
  # Armed execution on connected DEMO or REAL MT5 account (or add -Login 77889900):
  .\Start-Bot.ps1 -Mode Live
  ```
- **Option B — One-command dual launch:**
  ```powershell
  .\Start-All.ps1 -BotMode Paper   # Shadow observer
  .\Start-All.ps1 -BotMode Live    # Armed execution (DEMO or REAL)
  ```
- **Option C — Select MT5 account & Start/Stop directly inside `http://127.0.0.1:8765/`:**
  - Pick your target MT5 account in the sidebar **Available MT5 Accounts** dropdown, then click **Start Paper** or **Start Armed** in the top bar (the server automatically switches MT5 to that account and passes `--login` / `--server` to the bot; live stdout streams in **Live Positions & Ops**).

---

## 4. How Batch Entries, Hot-Reload & Real-Time Journaling Work

### A. Multi-Ticket Batch Execution (`1..20` entries per signal)
- When a checked symbol triggers a valid M30 Sweep-Reaction entry, `Desk.execute_entry()` checks lane occupancy ONCE (`max_positions_per_lane: 1` means one active batch per symbol/M30 lane).
- Inside the per-account OS order lock (`order.lock`), it executes `batch_count` sequential market orders (`1..20`), refreshing quotes on legs `2..N` and tagging each ticket with a compact MT5-safe comment (`<= 31` chars):
  - Example: `LR6_M30_456789_1of5`, `LR6_M30_456789_2of5`, ..., `LR6_M30_456789_5of5`
- All legs share one `batch_id` (e.g. `B1780001400_XAUUSD_M30_BUY`) and each leg is tracked individually for **1.0R Breakeven** (Gold) and **Early Sweep-Failure Close** protection.

### B. Live Hot-Reload Without Stopping the Bot
- Whenever you click **Save & Apply to Bot** in `http://127.0.0.1:8765/`, `config.journal.overrides.json` is atomically replaced.
- A running `Start-Bot.ps1` process detects the file `mtime` change within ~1.5 seconds, emits `config_hot_reloaded`, and immediately adopts the new symbol checklist, lot sizes, batch counts, and limits.
- **Safety guarantee:** If you uncheck a symbol that already has open positions, the bot stops taking NEW entries on that symbol while continuing to monitor and protect its existing open positions until closed.

### C. Real-Time Closed-Trade Journal (Modeled on `HullJournal`)
- Every ~2 seconds, `JournalService` polls MT5 `positions_get()` and `history_deals_get()`.
- Deals are deduplicated by `deal_ticket` into an account-scoped SQLite database:
  - `data/journal/<login>_<hash>/journal.sqlite3` (protected by a single-writer OS lock `journal.lock`).
- **Partial-exit safe:** A ticket only enters the Closed Tickets table once the MT5 `position_id` is no longer open AND cumulative exit volume matches entry volume.
- **Batch aggregation:** All legs sharing a `batch_id` roll up into a **Completed Batch / Setup** row once all sibling legs close.
- **Atomic CSV exports:** Every new closed trade updates `tickets.csv` and `setups.csv` atomically (also downloadable from Tab 2 in `http://127.0.0.1:8765/`).
- **Persistent trade notes:** Notes edited on any closed ticket are stored in SQLite (`ticket_notes`) and preserved across re-syncs.

### D. Emergency Kill Switch
- Clicking **Kill Switch** in `http://127.0.0.1:8765/` (or manually creating a file named `KILL_SWITCH` in the bot root folder) immediately triggers any armed bot to flatten ALL bot-owned open positions and halt new entries until cleared.

---

## 5. Local Agent Verification Checklist

Before handing off the running system to the user, verify every box:

- [ ] `.\Install-Windows.ps1` completed with `0` failed tests.
- [ ] `.\Start-Bot.ps1 -Mode Preflight` returned `"status": "ok"`, detected the connected account (`DEMO` or `REAL`) accurately, and reported `"ready_to_trade": true` and `"can_execute_live": true`.
- [ ] `http://127.0.0.1:8765/` opens and displays live MT5 account type (`DEMO` or `REAL`), equity, green broker symbol match dots (`●`), and live Bid/Ask spreads.
- [ ] User's chosen symbols, lot size, and batch count (e.g. `5`) are saved in `config.journal.overrides.json` and `max_total_positions` is high enough for concurrent batches.
- [ ] Confirmed Paper Shadow mode runs cleanly with zero errors before switching to Armed Live (`-Mode Live`).
- [ ] Confirmed **do NOT** commit or expose `config.live.local.yaml`, `config.demo.local.yaml`, `data/journal/`, or `reports/lrbot_runtime/` to any public repository.

---

## 6. Troubleshooting Quick Reference

| Symptom | Cause & Fix |
|---|---|
| `Failed to initialize MetaTrader5 terminal` | Open MT5 desktop terminal first, or set `mt5.terminal_path` in `config.live.local.yaml` to the exact `terminal64.exe`. |
| `MT5 algorithmic trading is disabled` | Click **Algo Trading** in MT5 toolbar (green icon) and check `Tools -> Options -> Expert Advisors -> Allow algorithmic trading`. |
| `expected 1 broker symbol match, found []` | Add the broker symbol in MT5 Market Watch or set `strategy.symbols.<KEY>.broker_symbol: "<exact_name>"` in `config.live.local.yaml`. |
| `illegal_lot_size_...` | Lot size violates broker `volume_min` / `volume_step` (e.g. `0.01` step on Gold/FX). Check `Preflight` or quote specs and adjust in **Instruments & Sessions**. |
| `MT5 could not switch to account #...` | Make sure **"Save password"** is ticked for that account in MetaTrader 5 Navigator (or log into it once inside MT5), then click **Rescan (↻)** in the sidebar. |
| Closed trade not appearing in Journal | Confirm the position is **100% closed** (not partially open) and check whether the trade used magic `26112840`; toggle **"All Magics"** in **Trade Journal** to also inspect manual/EA trades. |
| Port `8765` already in use | Another journal instance is running, or launch with `.\Start-Journal.ps1 -Port 8766`. |
