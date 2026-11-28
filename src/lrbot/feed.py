"""MT5 market data feed adapter (parent TF + lower inspection TF + live tick)."""

from __future__ import annotations

from typing import Any

from .broker import DemoSafetyError
from .config import TF_MINUTES
from .indicators import Bar


def mt5_timeframe(mt5: Any, tf_name: str) -> int:
    attr = f"TIMEFRAME_{tf_name.upper()}"
    val = getattr(mt5, attr, None)
    if val is None:
        raise DemoSafetyError(f"MT5 module does not expose {attr}.")
    return int(val)


def _row_to_bar(row: Any) -> Bar:
    # Works for numpy structured arrays, dicts, and namedtuple-like objects
    if isinstance(row, dict) or hasattr(row, "dtype"):
        t = int(row["time"])
        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])
        v = float(row["tick_volume"]) if "tick_volume" in (row.keys() if isinstance(row, dict) else row.dtype.names) else 0.0
        return Bar(t=t, o=o, h=h, l=l, c=c, v=v)
    return Bar(
        t=int(row.time),
        o=float(row.open),
        h=float(row.high),
        l=float(row.low),
        c=float(row.close),
        v=float(getattr(row, "tick_volume", 0.0)),
    )


def fetch_bars(
    mt5: Any,
    broker_symbol: str,
    tf_name: str,
    count: int,
    now_s: float,
) -> tuple[list[Bar], Bar | None]:
    """Fetch strictly ordered (closed_bars, forming_bar) from MT5.

    A bar is considered closed only when `bar.t + step_s <= now_s` (or it is strictly
    preceded by a newer bar in the returned series). Never returns unordered bars.
    """
    period = mt5_timeframe(mt5, tf_name)
    step_s = TF_MINUTES[tf_name.upper()] * 60
    rows = mt5.copy_rates_from_pos(broker_symbol, period, 0, count)
    if rows is None or len(rows) == 0:
        return [], None

    bars = [_row_to_bar(r) for r in rows]
    for i in range(1, len(bars)):
        if bars[i].t <= bars[i - 1].t:
            raise DemoSafetyError(
                f"{broker_symbol} {tf_name}: unordered MT5 bar history at idx {i}"
            )

    last = bars[-1]
    if last.t + step_s > now_s:
        return bars[:-1], last
    # Exact boundary: all fetched bars are closed; synthesize nothing until broker emits next bar
    return bars, None


def fetch_tick(mt5: Any, broker_symbol: str) -> Any:
    return mt5.symbol_info_tick(broker_symbol)
