"""Real-time MT5 Closed-Trade Journal Engine (SQLite + Atomic CSV + Batch Grouping).

Inspired by TEDDYDAN2003/moneyprinterbot (HullJournal):
  - Single-writer OS file lock (msvcrt on Windows, fcntl on POSIX).
  - Deduplicates MT5 broker deals by deal_ticket in SQLite.
  - Waits for full position closure (partial-exit aware) before recording a closed ticket.
  - Groups multi-entry batch legs (1..20 entries/signal) into completed Setup/Batch rows.
  - Enriches broker deals with lrbot's demo.jsonl receipts + LR6 MT5 comment metadata.
  - Publishes atomic `tickets.csv` and `setups.csv` exports on every change.
  - Preserves user-written trade notes across re-syncs.
"""

from __future__ import annotations

from contextlib import contextmanager
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any, Iterator

from .desk import parse_batch_comment

if os.name == "nt":
    import msvcrt
else:
    import fcntl


# MT5 deal entry / type / reason constants (fallbacks if mt5 object omits any)
_DEAL_ENTRY_IN = 0
_DEAL_ENTRY_OUT = 1
_DEAL_ENTRY_INOUT = 2
_DEAL_ENTRY_OUT_BY = 3

_DEAL_TYPE_BUY = 0
_DEAL_TYPE_SELL = 1

_DEAL_REASON_CLIENT = 0
_DEAL_REASON_MOBILE = 1
_DEAL_REASON_WEB = 2
_DEAL_REASON_EXPERT = 3
_DEAL_REASON_SL = 4
_DEAL_REASON_TP = 5
_DEAL_REASON_SO = 6


TICKET_CSV_FIELDS = [
    "position_id",
    "batch_id",
    "batch_index",
    "batch_size",
    "symbol",
    "symbol_key",
    "timeframe",
    "side",
    "volume",
    "entry_price",
    "exit_price",
    "open_time_utc",
    "close_time_utc",
    "duration_sec",
    "gross_profit",
    "commission",
    "swap",
    "fee",
    "net_pnl",
    "planned_sl",
    "planned_tp",
    "planned_risk_usd",
    "realized_r",
    "exit_reason",
    "session",
    "zone",
    "magic",
    "note",
]

SETUP_CSV_FIELDS = [
    "batch_id",
    "symbol",
    "symbol_key",
    "timeframe",
    "side",
    "batch_size",
    "closed_legs",
    "total_lots",
    "avg_entry",
    "avg_exit",
    "open_time_utc",
    "close_time_utc",
    "duration_sec",
    "gross_profit",
    "total_costs",
    "net_pnl",
    "realized_r",
    "win_legs",
    "loss_legs",
    "outcome",
    "session",
    "zone",
]


def _iso_utc(ts: int | float | None) -> str:
    if not ts or ts <= 0:
        return ""
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _atomic_write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def journal_writer_lock(lock_path: Path) -> Iterator[None]:
    """Single-writer OS file lock matching HullJournal's msvcrt/fcntl discipline."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if os.name == "nt":
            fh.seek(0)
            fh.write(b"0")
            fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def account_journal_dir(base_data_dir: Path, login: int, server: str) -> Path:
    digest = hashlib.sha256(f"{login}:{server}".encode("utf-8")).hexdigest()[:10]
    return base_data_dir / f"{login}_{digest}"


def _read_demo_receipts(log_path: Path | None) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
    """Read order_filled and position_closed records from lrbot's demo.jsonl."""
    fills: dict[int, dict[str, Any]] = {}
    closes: dict[int, dict[str, Any]] = {}
    if log_path is None or not log_path.exists():
        return fills, closes
    try:
        with log_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ev = rec.get("event")
                t = rec.get("ticket")
                if not isinstance(t, int) or t <= 0:
                    continue
                if ev == "order_filled":
                    fills[t] = rec
                elif ev == "position_closed":
                    closes[t] = rec
    except OSError:
        pass
    return fills, closes


def _classify_exit_reason(exit_deals: list[dict[str, Any]], close_receipt: dict[str, Any] | None) -> str:
    if close_receipt:
        r = str(close_receipt.get("reason") or "")
        if "kill_switch" in r:
            return "KILL_SWITCH"
        if r:
            return f"BOT:{r[:24]}"
    for d in reversed(exit_deals):
        c = str(d.get("comment") or "")
        if "LR4_EXIT_" in c or "LR6_EXIT_" in c:
            return f"BOT:{c.split('EXIT_', 1)[-1][:22]}"
        if "[tp" in c.lower():
            return "TP"
        if "[sl" in c.lower():
            return "SL"
        rsn = int(d.get("reason", -1))
        if rsn == _DEAL_REASON_TP:
            return "TP"
        if rsn == _DEAL_REASON_SL:
            return "SL"
        if rsn == _DEAL_REASON_SO:
            return "STOP_OUT"
        if rsn in (_DEAL_REASON_CLIENT, _DEAL_REASON_MOBILE, _DEAL_REASON_WEB):
            return "MANUAL"
        if rsn == _DEAL_REASON_EXPERT:
            return "EXPERT"
    return "CLOSED"


class JournalStore:
    """SQLite-backed real-time closed-trade journal with atomic CSV exports."""

    def __init__(self, journal_dir: Path) -> None:
        self.journal_dir = Path(journal_dir)
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.journal_dir / "journal.sqlite3"
        self.lock_path = self.journal_dir / "journal.lock"
        self.tickets_csv = self.journal_dir / "tickets.csv"
        self.setups_csv = self.journal_dir / "setups.csv"
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with journal_writer_lock(self.lock_path):
            with self._connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS deals (
                        deal_ticket INTEGER PRIMARY KEY,
                        order_ticket INTEGER NOT NULL,
                        position_id INTEGER NOT NULL,
                        symbol TEXT NOT NULL,
                        magic INTEGER NOT NULL,
                        entry_type INTEGER NOT NULL,
                        deal_type INTEGER NOT NULL,
                        volume REAL NOT NULL,
                        price REAL NOT NULL,
                        profit REAL NOT NULL,
                        commission REAL NOT NULL,
                        swap REAL NOT NULL,
                        fee REAL NOT NULL,
                        reason INTEGER NOT NULL,
                        time_sec INTEGER NOT NULL,
                        comment TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_deals_pos ON deals(position_id);
                    CREATE INDEX IF NOT EXISTS idx_deals_time ON deals(time_sec);

                    CREATE TABLE IF NOT EXISTS tickets (
                        position_id INTEGER PRIMARY KEY,
                        batch_id TEXT NOT NULL,
                        batch_index INTEGER NOT NULL DEFAULT 1,
                        batch_size INTEGER NOT NULL DEFAULT 1,
                        symbol TEXT NOT NULL,
                        symbol_key TEXT NOT NULL DEFAULT '',
                        timeframe TEXT NOT NULL DEFAULT 'M30',
                        side TEXT NOT NULL,
                        volume REAL NOT NULL,
                        entry_price REAL NOT NULL,
                        exit_price REAL NOT NULL,
                        open_time_sec INTEGER NOT NULL,
                        close_time_sec INTEGER NOT NULL,
                        open_time_utc TEXT NOT NULL,
                        close_time_utc TEXT NOT NULL,
                        duration_sec INTEGER NOT NULL,
                        gross_profit REAL NOT NULL,
                        commission REAL NOT NULL,
                        swap REAL NOT NULL,
                        fee REAL NOT NULL,
                        net_pnl REAL NOT NULL,
                        planned_sl REAL,
                        planned_tp REAL,
                        planned_risk_usd REAL,
                        realized_r REAL,
                        exit_reason TEXT NOT NULL DEFAULT '',
                        session TEXT NOT NULL DEFAULT '',
                        zone TEXT NOT NULL DEFAULT '',
                        magic INTEGER NOT NULL DEFAULT 0,
                        note TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_tickets_close ON tickets(close_time_sec DESC);
                    CREATE INDEX IF NOT EXISTS idx_tickets_batch ON tickets(batch_id);

                    CREATE TABLE IF NOT EXISTS setups (
                        batch_id TEXT PRIMARY KEY,
                        symbol TEXT NOT NULL,
                        symbol_key TEXT NOT NULL DEFAULT '',
                        timeframe TEXT NOT NULL DEFAULT 'M30',
                        side TEXT NOT NULL,
                        batch_size INTEGER NOT NULL DEFAULT 1,
                        closed_legs INTEGER NOT NULL DEFAULT 1,
                        total_lots REAL NOT NULL,
                        avg_entry REAL NOT NULL,
                        avg_exit REAL NOT NULL,
                        open_time_sec INTEGER NOT NULL,
                        close_time_sec INTEGER NOT NULL,
                        open_time_utc TEXT NOT NULL,
                        close_time_utc TEXT NOT NULL,
                        duration_sec INTEGER NOT NULL,
                        gross_profit REAL NOT NULL,
                        total_costs REAL NOT NULL,
                        net_pnl REAL NOT NULL,
                        realized_r REAL,
                        win_legs INTEGER NOT NULL DEFAULT 0,
                        loss_legs INTEGER NOT NULL DEFAULT 0,
                        outcome TEXT NOT NULL DEFAULT 'BE',
                        session TEXT NOT NULL DEFAULT '',
                        zone TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'CLOSED'
                    );
                    CREATE INDEX IF NOT EXISTS idx_setups_close ON setups(close_time_sec DESC);

                    CREATE TABLE IF NOT EXISTS ticket_notes (
                        position_id INTEGER PRIMARY KEY,
                        note TEXT NOT NULL DEFAULT '',
                        updated_utc TEXT NOT NULL DEFAULT ''
                    );
                    """
                )

    def _get_meta(self, conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_revision(self) -> int:
        with self._connect() as conn:
            val = self._get_meta(conn, "revision", "0")
            try:
                return int(val)
            except ValueError:
                return 0

    def set_ticket_note(self, position_id: int, note: str) -> dict[str, Any]:
        clean = str(note or "").strip()[:1000]
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with journal_writer_lock(self.lock_path):
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO ticket_notes(position_id, note, updated_utc) VALUES(?, ?, ?) "
                    "ON CONFLICT(position_id) DO UPDATE SET note = excluded.note, updated_utc = excluded.updated_utc",
                    (int(position_id), clean, now_iso),
                )
                conn.execute(
                    "UPDATE tickets SET note = ? WHERE position_id = ?",
                    (clean, int(position_id)),
                )
                rev = int(self._get_meta(conn, "revision", "0")) + 1
                self._set_meta(conn, "revision", str(rev))
                self._export_csvs_locked(conn)
        return {"position_id": int(position_id), "note": clean, "updated_utc": now_iso}

    def sync_from_mt5(
        self,
        mt5: Any,
        *,
        magic: int,
        account_login: int,
        account_server: str,
        broker_to_key: dict[str, str],
        demo_log_path: Path | None = None,
        backfill_days: int = 30,
        include_all_magic: bool = False,
        now_s: float | None = None,
    ) -> dict[str, Any]:
        """Pull new MT5 history deals, close completed positions & batches, export CSVs."""
        ts_now = float(now_s if now_s is not None else time.time())
        open_positions = mt5.positions_get() or ()
        open_pos_ids = {int(getattr(p, "ticket", 0)) for p in open_positions}

        # Map open positions' batch comments so setups stay PARTIAL_OPEN until all legs close
        open_batch_tags: set[tuple[str, str]] = set()
        for p in open_positions:
            p_magic = int(getattr(p, "magic", -1))
            if not include_all_magic and p_magic != magic:
                continue
            parsed = parse_batch_comment(str(getattr(p, "comment", "")))
            if parsed.get("bar_tag"):
                open_batch_tags.add((str(getattr(p, "symbol", "")), str(parsed["bar_tag"])))

        with journal_writer_lock(self.lock_path):
            with self._connect() as conn:
                self._set_meta(conn, "account_login", str(account_login))
                self._set_meta(conn, "account_server", str(account_server))
                self._set_meta(conn, "magic", str(magic))

                cursor_str = self._get_meta(conn, "last_deal_cursor", "")
                if cursor_str:
                    since_ts = max(0, int(cursor_str) - 300)
                else:
                    since_ts = max(0, int(ts_now) - int(backfill_days) * 86400)

                raw_deals = mt5.history_deals_get(
                    datetime.fromtimestamp(since_ts, timezone.utc),
                    datetime.fromtimestamp(ts_now + 60, timezone.utc),
                )
                if raw_deals is None:
                    raw_deals = ()

                inserted_deals = 0
                touched_positions: set[int] = set()
                for d in raw_deals:
                    d_magic = int(getattr(d, "magic", -1))
                    d_pos = int(getattr(d, "position_id", 0))
                    d_type = int(getattr(d, "type", -1))
                    # Ignore balance/credit/deposit deals (type not BUY/SELL)
                    if d_type not in (_DEAL_TYPE_BUY, _DEAL_TYPE_SELL):
                        continue
                    if d_pos <= 0:
                        continue
                    if not include_all_magic and d_magic != magic:
                        # Broker closing deals (TP/SL/manual) sometimes carry magic=0 on some servers;
                        # accept if position_id already exists in deals table with our magic!
                        exists_owned = conn.execute(
                            "SELECT 1 FROM deals WHERE position_id = ? AND magic = ? LIMIT 1",
                            (d_pos, magic),
                        ).fetchone()
                        if exists_owned is None and d_magic != 0:
                            continue
                        if exists_owned is None and d_magic == 0:
                            # Check if entry deal on this position had our magic
                            pass

                    row_tuple = (
                        int(getattr(d, "ticket", 0)),
                        int(getattr(d, "order", 0)),
                        d_pos,
                        str(getattr(d, "symbol", "")),
                        d_magic,
                        int(getattr(d, "entry", -1)),
                        d_type,
                        float(getattr(d, "volume", 0.0)),
                        float(getattr(d, "price", 0.0)),
                        float(getattr(d, "profit", 0.0)),
                        float(getattr(d, "commission", 0.0)),
                        float(getattr(d, "swap", 0.0)),
                        float(getattr(d, "fee", 0.0)),
                        int(getattr(d, "reason", -1)),
                        int(getattr(d, "time", 0)),
                        str(getattr(d, "comment", "") or ""),
                    )
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO deals(
                            deal_ticket, order_ticket, position_id, symbol, magic,
                            entry_type, deal_type, volume, price, profit,
                            commission, swap, fee, reason, time_sec, comment
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        row_tuple,
                    )
                    if cur.rowcount > 0:
                        inserted_deals += 1
                    touched_positions.add(d_pos)

                # If any touched position has an OUT deal without its IN deal (opened before backfill),
                # fetch full position history directly from MT5!
                for pos_id in list(touched_positions):
                    has_in = conn.execute(
                        "SELECT 1 FROM deals WHERE position_id = ? AND entry_type = ? LIMIT 1",
                        (pos_id, _DEAL_ENTRY_IN),
                    ).fetchone()
                    if has_in is None:
                        try:
                            pos_deals = mt5.history_deals_get(position=pos_id) or ()
                        except TypeError:
                            pos_deals = ()
                        for d in pos_deals:
                            d_type = int(getattr(d, "type", -1))
                            if d_type not in (_DEAL_TYPE_BUY, _DEAL_TYPE_SELL):
                                continue
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO deals(
                                    deal_ticket, order_ticket, position_id, symbol, magic,
                                    entry_type, deal_type, volume, price, profit,
                                    commission, swap, fee, reason, time_sec, comment
                                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    int(getattr(d, "ticket", 0)),
                                    int(getattr(d, "order", 0)),
                                    int(getattr(d, "position_id", pos_id)),
                                    str(getattr(d, "symbol", "")),
                                    int(getattr(d, "magic", -1)),
                                    int(getattr(d, "entry", -1)),
                                    d_type,
                                    float(getattr(d, "volume", 0.0)),
                                    float(getattr(d, "price", 0.0)),
                                    float(getattr(d, "profit", 0.0)),
                                    float(getattr(d, "commission", 0.0)),
                                    float(getattr(d, "swap", 0.0)),
                                    float(getattr(d, "fee", 0.0)),
                                    int(getattr(d, "reason", -1)),
                                    int(getattr(d, "time", 0)),
                                    str(getattr(d, "comment", "") or ""),
                                ),
                            )

                new_closed_tickets, rebuilt_setups = self._rebuild_closed_tables_locked(
                    conn,
                    magic=magic,
                    include_all_magic=include_all_magic,
                    open_pos_ids=open_pos_ids,
                    open_batch_tags=open_batch_tags,
                    broker_to_key=broker_to_key,
                    demo_log_path=demo_log_path,
                )

                self._set_meta(conn, "last_deal_cursor", str(int(ts_now)))
                self._set_meta(conn, "last_sync_utc", datetime.now(timezone.utc).isoformat(timespec="seconds"))
                if inserted_deals > 0 or new_closed_tickets > 0 or rebuilt_setups > 0:
                    rev = int(self._get_meta(conn, "revision", "0")) + 1
                    self._set_meta(conn, "revision", str(rev))
                    self._export_csvs_locked(conn)
                elif not self.tickets_csv.exists() or not self.setups_csv.exists():
                    self._export_csvs_locked(conn)

                return {
                    "inserted_deals": inserted_deals,
                    "new_closed_tickets": new_closed_tickets,
                    "completed_setups": rebuilt_setups,
                    "revision": int(self._get_meta(conn, "revision", "0")),
                }

    def _rebuild_closed_tables_locked(
        self,
        conn: sqlite3.Connection,
        *,
        magic: int,
        include_all_magic: bool,
        open_pos_ids: set[int],
        open_batch_tags: set[tuple[str, str]],
        broker_to_key: dict[str, str],
        demo_log_path: Path | None,
    ) -> tuple[int, int]:
        fills, closes = _read_demo_receipts(demo_log_path)
        notes_map = {
            int(r["position_id"]): str(r["note"])
            for r in conn.execute("SELECT position_id, note FROM ticket_notes").fetchall()
        }
        existing_ticket_ids = {
            int(r["position_id"])
            for r in conn.execute("SELECT position_id FROM tickets").fetchall()
        }

        all_deals = [dict(r) for r in conn.execute("SELECT * FROM deals ORDER BY time_sec ASC, deal_ticket ASC").fetchall()]
        by_pos: dict[int, list[dict[str, Any]]] = {}
        for d in all_deals:
            by_pos.setdefault(int(d["position_id"]), []).append(d)

        new_closed = 0
        closed_rows: list[dict[str, Any]] = []

        for pos_id, pdeals in by_pos.items():
            if pos_id in open_pos_ids:
                continue  # Still open in MT5!

            in_deals = [d for d in pdeals if int(d["entry_type"]) == _DEAL_ENTRY_IN]
            out_deals = [
                d
                for d in pdeals
                if int(d["entry_type"]) in (_DEAL_ENTRY_OUT, _DEAL_ENTRY_OUT_BY, _DEAL_ENTRY_INOUT)
            ]
            if not in_deals or not out_deals:
                continue

            # Magic ownership filter on entry deals
            entry_magics = {int(d["magic"]) for d in in_deals}
            if not include_all_magic and magic not in entry_magics:
                continue

            in_vol = sum(float(d["volume"]) for d in in_deals)
            out_vol = sum(float(d["volume"]) for d in out_deals)
            if in_vol <= 0.0 or out_vol + 1e-6 < in_vol:
                # Partial close only — wait until position is 100% flat!
                continue

            first_in = in_deals[0]
            last_out = out_deals[-1]
            symbol = str(first_in["symbol"])
            symbol_key = broker_to_key.get(symbol, symbol)
            side = "BUY" if int(first_in["deal_type"]) == _DEAL_TYPE_BUY else "SELL"

            avg_entry = sum(float(d["price"]) * float(d["volume"]) for d in in_deals) / in_vol
            avg_exit = sum(float(d["price"]) * float(d["volume"]) for d in out_deals) / out_vol
            gross_profit = sum(float(d["profit"]) for d in pdeals)
            commission = sum(float(d["commission"]) for d in pdeals)
            swap = sum(float(d["swap"]) for d in pdeals)
            fee = sum(float(d["fee"]) for d in pdeals)
            net_pnl = gross_profit + commission + swap + fee

            open_t = int(first_in["time_sec"])
            close_t = int(last_out["time_sec"])
            dur_s = max(0, close_t - open_t)

            # Enrich from demo.jsonl receipt or LR6 comment
            fill_rec = fills.get(pos_id) or fills.get(int(first_in["order_ticket"]))
            close_rec = closes.get(pos_id) or closes.get(int(first_in["order_ticket"]))
            parsed_c = parse_batch_comment(str(first_in.get("comment") or ""))

            tf = str((fill_rec or {}).get("tf") or parsed_c.get("tf") or "M30")
            zone = str((fill_rec or {}).get("zone") or parsed_c.get("zone") or "SWEEP_EMA")
            session = str((fill_rec or {}).get("session") or "")
            if fill_rec and fill_rec.get("symbol_key"):
                symbol_key = str(fill_rec["symbol_key"])

            batch_index = int((fill_rec or {}).get("batch_index") or parsed_c.get("batch_index") or 1)
            batch_size = int((fill_rec or {}).get("batch_size") or parsed_c.get("batch_size") or 1)
            if fill_rec and fill_rec.get("batch_id"):
                batch_id = str(fill_rec["batch_id"])
            elif parsed_c.get("bar_tag"):
                batch_id = f"LR6_{symbol}_{tf}_{parsed_c['bar_tag']}"
            else:
                batch_id = f"POS_{pos_id}"

            plan = (fill_rec or {}).get("plan") if isinstance((fill_rec or {}).get("plan"), dict) else {}
            planned_sl = plan.get("sl")
            planned_tp = plan.get("tp")
            planned_risk_usd = plan.get("risk_usd")
            realized_r: float | None = None
            if isinstance(planned_risk_usd, (int, float)) and planned_risk_usd > 0 and math.isfinite(planned_risk_usd):
                realized_r = round(net_pnl / float(planned_risk_usd), 3)

            exit_reason = _classify_exit_reason(out_deals, close_rec)
            note = notes_map.get(pos_id, "")

            row = {
                "position_id": pos_id,
                "batch_id": batch_id,
                "batch_index": batch_index,
                "batch_size": batch_size,
                "symbol": symbol,
                "symbol_key": symbol_key,
                "timeframe": tf,
                "side": side,
                "volume": round(in_vol, 8),
                "entry_price": round(avg_entry, 6),
                "exit_price": round(avg_exit, 6),
                "open_time_sec": open_t,
                "close_time_sec": close_t,
                "open_time_utc": _iso_utc(open_t),
                "close_time_utc": _iso_utc(close_t),
                "duration_sec": dur_s,
                "gross_profit": round(gross_profit, 2),
                "commission": round(commission, 2),
                "swap": round(swap, 2),
                "fee": round(fee, 2),
                "net_pnl": round(net_pnl, 2),
                "planned_sl": planned_sl,
                "planned_tp": planned_tp,
                "planned_risk_usd": round(float(planned_risk_usd), 2) if isinstance(planned_risk_usd, (int, float)) else None,
                "realized_r": realized_r,
                "exit_reason": exit_reason,
                "session": session,
                "zone": zone,
                "magic": int(first_in["magic"]),
                "note": note,
                "_bar_tag": str(parsed_c.get("bar_tag") or ""),
            }
            closed_rows.append(row)
            if pos_id not in existing_ticket_ids:
                new_closed += 1

            conn.execute(
                """
                INSERT INTO tickets(
                    position_id, batch_id, batch_index, batch_size, symbol, symbol_key,
                    timeframe, side, volume, entry_price, exit_price,
                    open_time_sec, close_time_sec, open_time_utc, close_time_utc, duration_sec,
                    gross_profit, commission, swap, fee, net_pnl,
                    planned_sl, planned_tp, planned_risk_usd, realized_r,
                    exit_reason, session, zone, magic, note
                ) VALUES(
                    :position_id, :batch_id, :batch_index, :batch_size, :symbol, :symbol_key,
                    :timeframe, :side, :volume, :entry_price, :exit_price,
                    :open_time_sec, :close_time_sec, :open_time_utc, :close_time_utc, :duration_sec,
                    :gross_profit, :commission, :swap, :fee, :net_pnl,
                    :planned_sl, :planned_tp, :planned_risk_usd, :realized_r,
                    :exit_reason, :session, :zone, :magic, :note
                )
                ON CONFLICT(position_id) DO UPDATE SET
                    batch_id = excluded.batch_id,
                    batch_index = excluded.batch_index,
                    batch_size = excluded.batch_size,
                    symbol_key = excluded.symbol_key,
                    timeframe = excluded.timeframe,
                    volume = excluded.volume,
                    entry_price = excluded.entry_price,
                    exit_price = excluded.exit_price,
                    close_time_sec = excluded.close_time_sec,
                    close_time_utc = excluded.close_time_utc,
                    duration_sec = excluded.duration_sec,
                    gross_profit = excluded.gross_profit,
                    commission = excluded.commission,
                    swap = excluded.swap,
                    fee = excluded.fee,
                    net_pnl = excluded.net_pnl,
                    planned_sl = COALESCE(excluded.planned_sl, tickets.planned_sl),
                    planned_tp = COALESCE(excluded.planned_tp, tickets.planned_tp),
                    planned_risk_usd = COALESCE(excluded.planned_risk_usd, tickets.planned_risk_usd),
                    realized_r = COALESCE(excluded.realized_r, tickets.realized_r),
                    exit_reason = excluded.exit_reason,
                    session = CASE WHEN excluded.session != '' THEN excluded.session ELSE tickets.session END,
                    zone = CASE WHEN excluded.zone != '' THEN excluded.zone ELSE tickets.zone END,
                    note = excluded.note
                """,
                row,
            )

        # Aggregate completed Batches / Setups
        by_batch: dict[str, list[dict[str, Any]]] = {}
        for r in closed_rows:
            by_batch.setdefault(r["batch_id"], []).append(r)

        completed_setups = 0
        for bid, legs in by_batch.items():
            legs.sort(key=lambda x: (x["batch_index"], x["open_time_sec"]))
            first = legs[0]
            expected_size = max(int(first["batch_size"]), len(legs))
            btag = first.get("_bar_tag", "")
            has_open_sibling = bool(btag and (first["symbol"], btag) in open_batch_tags)
            status = "PARTIAL_OPEN" if has_open_sibling else "CLOSED"
            if status == "CLOSED":
                completed_setups += 1

            total_lots = sum(float(x["volume"]) for x in legs)
            avg_entry = sum(float(x["entry_price"]) * float(x["volume"]) for x in legs) / total_lots if total_lots > 0 else 0.0
            avg_exit = sum(float(x["exit_price"]) * float(x["volume"]) for x in legs) / total_lots if total_lots > 0 else 0.0
            open_t = min(int(x["open_time_sec"]) for x in legs)
            close_t = max(int(x["close_time_sec"]) for x in legs)
            gross_p = sum(float(x["gross_profit"]) for x in legs)
            costs = sum(float(x["commission"]) + float(x["swap"]) + float(x["fee"]) for x in legs)
            net_p = sum(float(x["net_pnl"]) for x in legs)
            win_legs = sum(1 for x in legs if float(x["net_pnl"]) > 0.005)
            loss_legs = sum(1 for x in legs if float(x["net_pnl"]) < -0.005)
            outcome = "WIN" if net_p > 0.005 else ("LOSS" if net_p < -0.005 else "BE")

            risk_vals = [float(x["planned_risk_usd"]) for x in legs if x.get("planned_risk_usd") is not None and float(x["planned_risk_usd"]) > 0]
            setup_r = round(net_p / sum(risk_vals), 3) if risk_vals and len(risk_vals) == len(legs) else None

            conn.execute(
                """
                INSERT INTO setups(
                    batch_id, symbol, symbol_key, timeframe, side,
                    batch_size, closed_legs, total_lots, avg_entry, avg_exit,
                    open_time_sec, close_time_sec, open_time_utc, close_time_utc, duration_sec,
                    gross_profit, total_costs, net_pnl, realized_r,
                    win_legs, loss_legs, outcome, session, zone, status
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_id) DO UPDATE SET
                    batch_size = excluded.batch_size,
                    closed_legs = excluded.closed_legs,
                    total_lots = excluded.total_lots,
                    avg_entry = excluded.avg_entry,
                    avg_exit = excluded.avg_exit,
                    close_time_sec = excluded.close_time_sec,
                    close_time_utc = excluded.close_time_utc,
                    duration_sec = excluded.duration_sec,
                    gross_profit = excluded.gross_profit,
                    total_costs = excluded.total_costs,
                    net_pnl = excluded.net_pnl,
                    realized_r = excluded.realized_r,
                    win_legs = excluded.win_legs,
                    loss_legs = excluded.loss_legs,
                    outcome = excluded.outcome,
                    session = excluded.session,
                    zone = excluded.zone,
                    status = excluded.status
                """,
                (
                    bid,
                    first["symbol"],
                    first["symbol_key"],
                    first["timeframe"],
                    first["side"],
                    expected_size,
                    len(legs),
                    round(total_lots, 8),
                    round(avg_entry, 6),
                    round(avg_exit, 6),
                    open_t,
                    close_t,
                    _iso_utc(open_t),
                    _iso_utc(close_t),
                    max(0, close_t - open_t),
                    round(gross_p, 2),
                    round(costs, 2),
                    round(net_p, 2),
                    setup_r,
                    win_legs,
                    loss_legs,
                    outcome,
                    first["session"],
                    first["zone"],
                    status,
                ),
            )

        return new_closed, completed_setups

    def _export_csvs_locked(self, conn: sqlite3.Connection) -> None:
        t_rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM tickets ORDER BY close_time_sec DESC, position_id DESC").fetchall()
        ]
        s_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM setups WHERE status = 'CLOSED' ORDER BY close_time_sec DESC, batch_id DESC"
            ).fetchall()
        ]
        _atomic_write_csv(self.tickets_csv, TICKET_CSV_FIELDS, t_rows)
        _atomic_write_csv(self.setups_csv, SETUP_CSV_FIELDS, s_rows)

    def read_ledger(self, *, limit_tickets: int = 500, limit_setups: int = 300) -> dict[str, Any]:
        """Return closed tickets, completed batches, KPIs, symbol breakdown & equity curve."""
        with self._connect() as conn:
            tickets = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM tickets ORDER BY close_time_sec DESC, position_id DESC LIMIT ?",
                    (int(limit_tickets),),
                ).fetchall()
            ]
            setups = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM setups ORDER BY close_time_sec DESC, batch_id DESC LIMIT ?",
                    (int(limit_setups),),
                ).fetchall()
            ]
            # Full chronological order for exact KPIs & equity curve
            all_t_asc = [
                dict(r)
                for r in conn.execute(
                    "SELECT position_id, symbol, symbol_key, side, net_pnl, gross_profit, realized_r, close_time_sec, close_time_utc, batch_id "
                    "FROM tickets ORDER BY close_time_sec ASC, position_id ASC"
                ).fetchall()
            ]
            all_s_closed = [
                dict(r)
                for r in conn.execute(
                    "SELECT batch_id, symbol_key, net_pnl, realized_r, close_time_sec, close_time_utc, closed_legs "
                    "FROM setups WHERE status = 'CLOSED' ORDER BY close_time_sec ASC, batch_id ASC"
                ).fetchall()
            ]
            meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }

        kpis, by_symbol, eq_curve = _compute_analytics(all_t_asc, all_s_closed)
        return {
            "meta": meta,
            "kpis": kpis,
            "by_symbol": by_symbol,
            "equity_curve": eq_curve,
            "tickets": tickets,
            "setups": setups,
            "csv_paths": {
                "tickets": str(self.tickets_csv),
                "setups": str(self.setups_csv),
            },
        }


def _compute_analytics(
    tickets_asc: list[dict[str, Any]],
    setups_closed_asc: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    n = len(tickets_asc)
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    gross_win = sum(float(t["net_pnl"]) for t in tickets_asc if float(t["net_pnl"]) > 0)
    gross_loss = abs(sum(float(t["net_pnl"]) for t in tickets_asc if float(t["net_pnl"]) < 0))
    net_pnl = sum(float(t["net_pnl"]) for t in tickets_asc)
    wins = sum(1 for t in tickets_asc if float(t["net_pnl"]) > 0.005)
    losses = sum(1 for t in tickets_asc if float(t["net_pnl"]) < -0.005)
    today_pnl = sum(
        float(t["net_pnl"]) for t in tickets_asc if str(t.get("close_time_utc", "")).startswith(today_prefix)
    )
    today_trades = sum(
        1 for t in tickets_asc if str(t.get("close_time_utc", "")).startswith(today_prefix)
    )

    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate = round(100.0 * wins / n, 1) if n > 0 else 0.0
    avg_pnl = round(net_pnl / n, 2) if n > 0 else 0.0

    r_vals = [float(t["realized_r"]) for t in tickets_asc if t.get("realized_r") is not None]
    total_r = round(sum(r_vals), 2) if r_vals else None
    avg_r = round(sum(r_vals) / len(r_vals), 2) if r_vals else None

    # Equity curve & max drawdown (per closed ticket)
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    eq_curve: list[dict[str, Any]] = []
    for idx, t in enumerate(tickets_asc, start=1):
        cum += float(t["net_pnl"])
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
        eq_curve.append(
            {
                "idx": idx,
                "ts": int(t["close_time_sec"]),
                "utc": str(t["close_time_utc"]),
                "symbol": str(t["symbol_key"] or t["symbol"]),
                "pnl": round(float(t["net_pnl"]), 2),
                "cum_pnl": round(cum, 2),
            }
        )

    # Batch / Setup KPIs
    n_setups = len(setups_closed_asc)
    s_wins = sum(1 for s in setups_closed_asc if float(s["net_pnl"]) > 0.005)
    s_win_rate = round(100.0 * s_wins / n_setups, 1) if n_setups > 0 else 0.0

    # Symbol breakdown
    sym_agg: dict[str, dict[str, Any]] = {}
    for t in tickets_asc:
        sk = str(t.get("symbol_key") or t.get("symbol") or "UNKNOWN")
        slot = sym_agg.setdefault(
            sk,
            {"symbol_key": sk, "trades": 0, "wins": 0, "losses": 0, "gross_win": 0.0, "gross_loss": 0.0, "net_pnl": 0.0},
        )
        p = float(t["net_pnl"])
        slot["trades"] += 1
        slot["net_pnl"] += p
        if p > 0.005:
            slot["wins"] += 1
            slot["gross_win"] += p
        elif p < -0.005:
            slot["losses"] += 1
            slot["gross_loss"] += abs(p)

    by_symbol: list[dict[str, Any]] = []
    for sk, d in sorted(sym_agg.items(), key=lambda kv: kv[1]["net_pnl"], reverse=True):
        cnt = d["trades"]
        gl = d["gross_loss"]
        gw = d["gross_win"]
        by_symbol.append(
            {
                "symbol_key": sk,
                "trades": cnt,
                "wins": d["wins"],
                "losses": d["losses"],
                "win_rate": round(100.0 * d["wins"] / cnt, 1) if cnt > 0 else 0.0,
                "pf": round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0),
                "net_pnl": round(d["net_pnl"], 2),
            }
        )

    kpis = {
        "closed_tickets": n,
        "completed_setups": n_setups,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "setup_win_rate": s_win_rate,
        "profit_factor": pf,
        "net_pnl": round(net_pnl, 2),
        "today_pnl": round(today_pnl, 2),
        "today_trades": today_trades,
        "avg_pnl": avg_pnl,
        "max_drawdown": round(max_dd, 2),
        "best_trade": round(max((float(t["net_pnl"]) for t in tickets_asc), default=0.0), 2),
        "worst_trade": round(min((float(t["net_pnl"]) for t in tickets_asc), default=0.0), 2),
        "total_r": total_r,
        "avg_r": avg_r,
    }
    return kpis, by_symbol, eq_curve
