"""Command-line interface for FC M30 Sweep-Reaction Bot & Local Web Journal."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .backtest import run_backtest
from .broker import DemoSafetyError
from .config import ALLOWED_PARENT_TFS
from .dukascopy_data import DEFAULT_CACHE_DIR, fetch_xauusd_ticks
from .journal_server import serve_journal
from .overrides import load_effective_config
from .terminal import connect_mt5, run_preflight, run_scanner


def _import_mt5():
    try:
        import MetaTrader5 as mt5  # type: ignore

        return mt5
    except ImportError as exc:
        raise DemoSafetyError(
            "MetaTrader5 Python package is not installed. Run on Windows with: "
            "pip install MetaTrader5"
        ) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lrbot",
        description="FC M30 Pullback Liquidity-Sweep + EMA 9/21 MT5 Bot & Local Web Journal",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate-config", help="Validate YAML config + journal overrides without touching MT5")
    p_val.add_argument("--config", default="config.yaml")

    p_pre = sub.add_parser("preflight", help="Read-only MT5 inspection for DEMO or REAL accounts (no orders sent)")
    p_pre.add_argument("--config", default="config.yaml")
    p_pre.add_argument("--symbols", nargs="+", help="Optional subset of configured symbol keys")
    p_pre.add_argument("--timeframes", nargs="+", choices=ALLOWED_PARENT_TFS)
    p_pre.add_argument("--login", type=int, default=None, help="Optional saved MT5 account login to switch to")
    p_pre.add_argument("--server", default=None, help="Optional MT5 broker server matching --login")

    p_run = sub.add_parser("run", help="Start M30 Sweep scanner (paper observer unless --arm / --arm-live / --arm-demo)")
    p_run.add_argument("--config", default="config.yaml")
    p_run.add_argument("--symbols", nargs="+", help="Optional subset of configured symbol keys")
    p_run.add_argument("--timeframes", nargs="+", choices=ALLOWED_PARENT_TFS)
    p_run.add_argument("--login", type=int, default=None, help="Optional saved MT5 account login to run on")
    p_run.add_argument("--server", default=None, help="Optional MT5 broker server matching --login")
    p_run.add_argument(
        "--arm",
        "--arm-live",
        "--arm-demo",
        dest="armed",
        action="store_true",
        help="Enable live order execution on the connected MT5 account (DEMO or REAL — auto-detected; requires run.mode: live/demo/real)",
    )
    p_run.add_argument("--poll-seconds", type=float, default=1.5)
    p_run.add_argument("--fast-poll-seconds", type=float, default=0.5)
    p_run.add_argument("--max-iterations", type=int, default=None)

    p_jrn = sub.add_parser(
        "journal",
        help="Start local Web Journal & Batch Control Desk at http://127.0.0.1:8765/",
    )
    p_jrn.add_argument("--config", default="config.yaml")
    p_jrn.add_argument("--host", default=None, help="Bind host (loopback only, default 127.0.0.1)")
    p_jrn.add_argument("--port", type=int, default=None, help="Bind port (default 8765)")
    p_jrn.add_argument("--no-open", action="store_true", help="Do not auto-open the web browser")

    p_fetch = sub.add_parser(
        "fetch-xauusd",
        help="Download & verify real Dukascopy XAUUSD Bid/Ask tick data (2024/2025/2026)",
    )
    p_fetch.add_argument(
        "--years",
        nargs="+",
        type=int,
        default=[2025, 2026],
        choices=[2024, 2025, 2026],
        help="Calendar years to fetch (default: 2025 2026)",
    )
    p_fetch.add_argument(
        "--out",
        default=str(DEFAULT_CACHE_DIR),
        help="Directory to store weekly .csv.gz tick files",
    )
    p_fetch.add_argument("--workers", type=int, default=8)

    p_bt = sub.add_parser(
        "backtest",
        help="Run a strictly causal Bid/Ask M1 backtest on any .npz dataset",
    )
    p_bt.add_argument("--config", default="config.yaml")
    p_bt.add_argument("--data", required=True, help="Path to M1 Bid/Ask .npz archive")
    p_bt.add_argument("--symbol", required=True, help="Symbol key (e.g. XAUUSD, EURUSD, AUDUSD)")
    p_bt.add_argument("--tf", default=None, choices=ALLOWED_PARENT_TFS)
    p_bt.add_argument("--start-date", default=None, help="Inclusive UTC start date (YYYY-MM-DD)")
    p_bt.add_argument("--end-date", default=None, help="Exclusive UTC end date (YYYY-MM-DD)")
    p_bt.add_argument("--commission-r", type=float, default=0.02)
    p_bt.add_argument("--spread-mult", type=float, default=1.0)
    p_bt.add_argument("--max-bars", type=int, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "fetch-xauusd":
        summary = fetch_xauusd_ticks(
            years=list(args.years),
            out_dir=Path(args.out).expanduser().resolve(),
            workers=args.workers,
            progress=True,
        )
        print(json.dumps(summary, indent=2))
        return 0

    cfg_path = Path(args.config).resolve()
    base_cfg, cfg, ov_path, _ov = load_effective_config(cfg_path)

    if args.command == "validate-config":
        print(
            json.dumps(
                {
                    "status": "valid",
                    "config": str(cfg_path),
                    "overrides": str(ov_path),
                    "overrides_active": ov_path.exists(),
                    "mode": cfg.run.mode,
                    "enabled_symbols": cfg.strategy.enabled,
                    "symbol_batches": {
                        k: {
                            "lots": cfg.strategy.symbols[k].lots,
                            "batch_count": cfg.strategy.symbols[k].batch_count,
                        }
                        for k in cfg.strategy.enabled
                    },
                    "timeframes": cfg.strategy.timeframes,
                    "entry_mode": cfg.strategy.entry_mode,
                    "magic": cfg.strategy.magic,
                    "max_total_positions": cfg.strategy.limits.max_total_positions,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "journal":
        host = args.host or cfg.journal.host
        port = int(args.port or cfg.journal.port)
        serve_journal(cfg_path, host=host, port=port, open_browser=not args.no_open)
        return 0

    if args.command == "backtest":
        res = run_backtest(
            args.data,
            cfg,
            args.symbol,
            tf=args.tf,
            max_m1_bars=args.max_bars,
            start_date=args.start_date,
            end_date=args.end_date,
            commission_r=args.commission_r,
            spread_mult=args.spread_mult,
        )
        print(
            json.dumps(
                {
                    "symbol": res.symbol,
                    "tf": res.tf,
                    "period": f"{res.start_utc} .. {res.end_utc}",
                    "m1_bars": res.m1_bars,
                    "summary": res.summary,
                    "top_vetos": res.veto_counts,
                    "order_blocks": res.order_block_counts,
                },
                indent=2,
            )
        )
        return 0

    mt5 = _import_mt5()
    connect_mt5(
        mt5,
        cfg.mt5.terminal_path,
        login=getattr(args, "login", None),
        server=getattr(args, "server", None),
    )
    try:
        if args.command == "preflight":
            report = run_preflight(
                mt5,
                cfg,
                selected_symbols=args.symbols,
                selected_tfs=args.timeframes,
            )
            print(json.dumps(report, indent=2))
            return 0

        if args.command == "run":
            run_scanner(
                mt5,
                cfg,
                root_dir=cfg_path.parent,
                base_cfg=base_cfg,
                config_path=cfg_path,
                armed=bool(args.armed),
                selected_symbols=args.symbols,
                selected_tfs=args.timeframes,
                poll_seconds=args.poll_seconds,
                fast_poll_seconds=args.fast_poll_seconds,
                max_iterations=args.max_iterations,
            )
            return 0
    finally:
        mt5.shutdown()

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DemoSafetyError as err:
        print(f"[SAFETY STOP] {err}", file=sys.stderr)
        raise SystemExit(2)
