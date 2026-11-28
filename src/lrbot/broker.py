"""Shared MT5 terminal safety guards, OS order lock, and atomic persistence."""

from __future__ import annotations

import json
import math
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class DemoSafetyError(RuntimeError):
    """Raised when a fail-closed terminal, account, or execution safety guard triggers."""


@contextmanager
def account_order_lock(path: Path, timeout_seconds: float = 15.0):
    """Serialize broker orders across processes with an OS file lock (Windows & POSIX)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    acquired = False
    handle = path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    try:
        if os.name == "nt":
            import msvcrt

            while time.monotonic() < deadline:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    time.sleep(0.05)
        else:
            import fcntl

            while time.monotonic() < deadline:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    time.sleep(0.05)
        if not acquired:
            raise DemoSafetyError(f"Timed out waiting for account order lock: {path}")
        yield
    finally:
        if acquired:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def side_is_allowed(mt5: Any, symbol_info: Any, side: str) -> bool:
    mode = int(symbol_info.trade_mode)
    if mode in (
        int(mt5.SYMBOL_TRADE_MODE_DISABLED),
        int(mt5.SYMBOL_TRADE_MODE_CLOSEONLY),
    ):
        return False
    if side == "BUY" and mode == int(mt5.SYMBOL_TRADE_MODE_SHORTONLY):
        return False
    if side == "SELL" and mode == int(mt5.SYMBOL_TRADE_MODE_LONGONLY):
        return False
    return True


def filling_mode(mt5: Any, symbol_info: Any) -> int:
    mode = int(getattr(symbol_info, "filling_mode", 0))
    if mode & int(getattr(mt5, "SYMBOL_FILLING_FOK", 1)):
        return int(mt5.ORDER_FILLING_FOK)
    if mode & int(getattr(mt5, "SYMBOL_FILLING_IOC", 2)):
        return int(mt5.ORDER_FILLING_IOC)
    return int(mt5.ORDER_FILLING_RETURN)


def describe_account(mt5: Any, account: Any, terminal: Any | None = None) -> dict[str, Any]:
    """Return a clean, standardized description of the connected MT5 account (DEMO or REAL)."""
    trade_mode_val = int(getattr(account, "trade_mode", -1))
    demo_const = int(getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", 0))
    contest_const = int(getattr(mt5, "ACCOUNT_TRADE_MODE_CONTEST", 1))
    real_const = int(getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2))
    trade_mode_map = {
        demo_const: "DEMO",
        contest_const: "CONTEST",
        real_const: "REAL",
    }
    account_type = trade_mode_map.get(trade_mode_val, "UNKNOWN")

    margin_val = int(getattr(account, "margin_mode", -1))
    margin_map = {
        int(getattr(mt5, "ACCOUNT_MARGIN_MODE_RETAIL_NETTING", 0)): "NETTING",
        int(getattr(mt5, "ACCOUNT_MARGIN_MODE_EXCHANGE", 1)): "EXCHANGE",
        int(getattr(mt5, "ACCOUNT_MARGIN_MODE_RETAIL_HEDGING", 2)): "HEDGING",
    }
    margin_mode = margin_map.get(margin_val, "UNKNOWN")

    term_connected = bool(getattr(terminal, "connected", True)) if terminal is not None else True
    term_trade_allowed = bool(getattr(terminal, "trade_allowed", True)) if terminal is not None else True
    acct_trade_allowed = bool(getattr(account, "trade_allowed", False))
    acct_trade_expert = bool(getattr(account, "trade_expert", False))
    ready_to_trade = bool(
        term_connected and term_trade_allowed and acct_trade_allowed and acct_trade_expert
    )

    return {
        "login": int(getattr(account, "login", 0)),
        "server": str(getattr(account, "server", "")),
        "name": str(getattr(account, "name", "")),
        "company": str(getattr(account, "company", "")),
        "account_type": account_type,
        "is_demo": account_type == "DEMO",
        "is_real": account_type == "REAL",
        "margin_mode": margin_mode,
        "currency": str(getattr(account, "currency", "USD")),
        "leverage": int(getattr(account, "leverage", 0)),
        "balance": round(float(getattr(account, "balance", 0.0)), 2),
        "equity": round(float(getattr(account, "equity", 0.0)), 2),
        "floating_pnl": round(float(getattr(account, "profit", 0.0)), 2),
        "margin": round(float(getattr(account, "margin", 0.0)), 2),
        "margin_free": round(float(getattr(account, "margin_free", 0.0)), 2),
        "trade_allowed": acct_trade_allowed,
        "trade_expert": acct_trade_expert,
        "terminal_connected": term_connected,
        "terminal_trade_allowed": term_trade_allowed,
        "ready_to_trade": ready_to_trade,
    }


def account_check(
    mt5: Any,
    run_mode: str,
    armed: bool,
    identity: tuple[int, str] | None = None,
    *,
    require_usd_hedging_demo: bool = False,
    allow_real_accounts: bool = True,
) -> Any:
    account = mt5.account_info()
    terminal = mt5.terminal_info()
    if account is None or terminal is None or not terminal.connected:
        raise DemoSafetyError("MT5 account or terminal is disconnected; fail closed.")

    current_id = (int(account.login), str(account.server))
    if identity is not None and identity != current_id:
        raise DemoSafetyError(
            f"MT5 account changed from {identity} to {current_id}; restart and reconcile."
        )

    equity = getattr(account, "equity", None)
    if (
        isinstance(equity, bool)
        or not isinstance(equity, (int, float))
        or not math.isfinite(equity)
        or equity <= 0
    ):
        raise DemoSafetyError("Invalid account equity.")

    info = describe_account(mt5, account, terminal)

    if require_usd_hedging_demo:
        if (
            account.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO
            or str(account.currency) != "USD"
            or account.margin_mode != mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
        ):
            raise DemoSafetyError(
                "Safety guard requires a USD hedging DEMO account "
                "(set safety.require_usd_hedging_demo: false to allow REAL / any account)."
            )

    if not allow_real_accounts and info["is_real"]:
        raise DemoSafetyError(
            "REAL MT5 account detected while safety.allow_real_accounts is false. "
            "Set safety.allow_real_accounts: true to trade REAL accounts."
        )

    if armed:
        if run_mode not in ("live", "demo", "real"):
            raise DemoSafetyError(
                "Arming orders requires run.mode: live (or run.mode: demo / real) in config "
                "AND --arm (or --arm-demo) on CLI."
            )
        if (
            not account.trade_allowed
            or not account.trade_expert
            or not terminal.trade_allowed
        ):
            raise DemoSafetyError(
                f"MT5 algorithmic trading is disabled on {info['account_type']} account #{info['login']} "
                "(enable Algo Trading in MT5 toolbar & account)."
            )

    return account


def quote_is_fresh(
    tick: Any,
    now_s: float,
    max_age_s: float,
    *,
    clock_skew_s: float = 3.0,
) -> bool:
    if tick is None:
        return False
    ts_s = float(getattr(tick, "time_msc", 0)) / 1000.0
    if ts_s <= 0:
        ts_s = float(getattr(tick, "time", 0))
    bid = getattr(tick, "bid", math.nan)
    ask = getattr(tick, "ask", math.nan)
    return (
        all(math.isfinite(v) for v in (ts_s, bid, ask))
        and 0.0 < bid <= ask
        and -clock_skew_s <= (now_s - ts_s) <= max_age_s
    )


def broker_snapshot(mt5: Any) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    positions = mt5.positions_get()
    orders = mt5.orders_get()
    if positions is None or orders is None:
        raise DemoSafetyError("Broker positions/orders snapshot unavailable; fail closed.")
    return tuple(positions), tuple(orders)


def atomic_save_json(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)
