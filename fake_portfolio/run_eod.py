from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path
from typing import Optional, Sequence

from .accounting import run_accounting
from .configuration import (
    DEFAULT_CONFIG_PATH,
    load_fake_portfolio_config,
    parse_time_ms,
)
from .output import publish_accounting_result
from .plot_account_nav import refresh_account_nav_chart
from .recording import publish_record_copy


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Estimate the post-close fake account by reaching each theoretical "
            "target at its target time and pricing the transition at Level 2 VWAP"
        )
    )
    parser.add_argument("--trade-date", required=True, help="XSHG session as YYYYMMDD")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument(
        "--mode",
        choices=("auto", "bootstrap", "intraday"),
        default="auto",
        help="auto uses bootstrap only when no time-window target exists",
    )
    parser.add_argument(
        "--bootstrap-window-start",
        default=None,
        help="override the configured initial-session execution start, HH:MM:SS.mmm",
    )
    parser.add_argument(
        "--bootstrap-target-time",
        default=None,
        help="override the configured initial-session target time, HH:MM:SS.mmm",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    config = load_fake_portfolio_config(args.config)
    start_ms = (
        parse_time_ms(args.bootstrap_window_start, "--bootstrap-window-start")
        if args.bootstrap_window_start is not None
        else config.bootstrap_start_ms
    )
    target_ms = (
        parse_time_ms(args.bootstrap_target_time, "--bootstrap-target-time")
        if args.bootstrap_target_time is not None
        else config.bootstrap_target_ms
    )
    if start_ms >= target_ms:
        raise ValueError("bootstrap window start must be before its target time")
    config = replace(
        config,
        bootstrap_start_ms=start_ms,
        bootstrap_target_ms=target_ms,
    )
    try:
        result = run_accounting(config, args.trade_date, mode=args.mode)
        status, output = publish_accounting_result(result, config)
        refresh_account_nav_chart(config.data_root)
        record_status, record_output = publish_record_copy(config, result.trade_date)
    except (OSError, ValueError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    print(
        f"[done] trade_date={result.trade_date} mode={result.mode} "
        f"status={status} output={output} record_status={record_status} "
        f"record_output={record_output}"
    )
    for warning in result.summary.get("warnings", []):
        print(f"[warning] {warning}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
