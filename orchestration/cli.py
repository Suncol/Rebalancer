from __future__ import annotations

import argparse
import json
import sys
from typing import Optional, Sequence

from .automatic import (
    automatic_data_sync_flow,
    automatic_eod_flow,
    automatic_intraday_event_flow,
    automatic_live_signal_flow,
)
from .contracts import AUTOMATIC_INTRADAY_EVENTS, PORTFOLIO_STAGES, TIMING_STAGES
from .manual import manual_eod_flow, manual_portfolio_stage_flow, manual_timing_flow


def _emit(result: object) -> None:
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


def _add_repo_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo-root",
        default=None,
        help="testing/deployment override; defaults to the repository containing orchestration",
    )


def _automatic_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Invoke a deployment-owned Prefect flow"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    intraday = commands.add_parser("intraday", help="run one automatic intraday event")
    intraday.add_argument("--event", required=True, choices=tuple(AUTOMATIC_INTRADAY_EVENTS))
    intraday.add_argument("--trade-date", default=None, help="normally omitted")
    _add_repo_root(intraday)

    data = commands.add_parser("data-sync", help="run one scheduled input sync")
    data.add_argument("--job", required=True, choices=("training", "market_timing", "noon"))
    _add_repo_root(data)

    signal = commands.add_parser("live-signal", help="build one scheduled stock signal")
    signal.add_argument("--slot", required=True, choices=("0400", "0910"))
    signal.add_argument("--trade-date", default=None)
    _add_repo_root(signal)

    eod = commands.add_parser("eod", help="run the scheduled Level-2 accounting wrapper")
    eod.add_argument("--trade-date", default=None, help="normally omitted")
    _add_repo_root(eod)
    return parser


def auto_main(argv: Optional[Sequence[str]] = None) -> int:
    args = _automatic_parser().parse_args(argv)
    if args.command == "intraday":
        result = automatic_intraday_event_flow(
            event=args.event,
            trade_date=args.trade_date,
            repo_root=args.repo_root,
        )
    elif args.command == "data-sync":
        result = automatic_data_sync_flow(job=args.job, repo_root=args.repo_root)
    elif args.command == "live-signal":
        result = automatic_live_signal_flow(
            slot=args.slot,
            trade_date=args.trade_date,
            repo_root=args.repo_root,
        )
    else:
        result = automatic_eod_flow(
            trade_date=args.trade_date, repo_root=args.repo_root
        )
    _emit(result)
    return 0


def _manual_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Operator-owned Prefect entry points. These are not registered as "
            "automatic deployments."
        )
    )
    commands = parser.add_subparsers(dest="command", required=True)

    timing = commands.add_parser(
        "timing", help="calculate a fixed historical timing slice"
    )
    timing.add_argument("--trade-date", required=True)
    timing.add_argument("--stage", required=True, choices=TIMING_STAGES)
    timing.add_argument(
        "--wait-for-window",
        action="store_true",
        help="wait only when invoked shortly before the fixed slice is complete",
    )
    timing.add_argument(
        "--previous-afternoon-code",
        choices=("NONE", "10", "11"),
        default=None,
        help="verified first-day 0936 bootstrap only",
    )
    timing.add_argument(
        "--initialize-afternoon",
        action="store_true",
        help="one-time 1310 carry bootstrap when no current timing state exists",
    )
    timing.add_argument("--initial-morning-signal", default=None)
    _add_repo_root(timing)

    portfolio = commands.add_parser("portfolio", help="run one portfolio stage")
    portfolio.add_argument("--trade-date", required=True)
    portfolio.add_argument("--stage", required=True, choices=PORTFOLIO_STAGES)
    portfolio.add_argument(
        "--with-timing",
        action="store_true",
        help="calculate a missing 0936/1310 timing slice before its portfolio stage",
    )
    portfolio.add_argument("--wait-for-window", action="store_true")
    portfolio.add_argument(
        "--sync",
        action="store_true",
        help="explicitly publish the public target after a valid commit",
    )
    portfolio.add_argument("--previous-position", default=None)
    portfolio.add_argument("--previous-raw-exposure", default=None)
    portfolio.add_argument(
        "--previous-afternoon-code",
        choices=("NONE", "10", "11"),
        default=None,
        help="verified first-day bootstrap used only with 0936 --with-timing",
    )
    _add_repo_root(portfolio)

    eod = commands.add_parser("eod", help="backfill Level-2 accounting without a clock gate")
    eod.add_argument("--trade-date", required=True)
    _add_repo_root(eod)
    return parser


def manual_main(argv: Optional[Sequence[str]] = None) -> int:
    args = _manual_parser().parse_args(argv)
    if args.command == "timing":
        result = manual_timing_flow(
            trade_date=args.trade_date,
            stage=args.stage,
            wait_for_window=args.wait_for_window,
            previous_afternoon_code=args.previous_afternoon_code,
            initialize_afternoon=args.initialize_afternoon,
            initial_morning_signal=args.initial_morning_signal,
            repo_root=args.repo_root,
        )
    elif args.command == "portfolio":
        result = manual_portfolio_stage_flow(
            trade_date=args.trade_date,
            stage=args.stage,
            run_timing_if_missing=args.with_timing,
            wait_for_window=args.wait_for_window,
            sync=args.sync,
            previous_position=args.previous_position,
            previous_raw_exposure=args.previous_raw_exposure,
            previous_afternoon_code=args.previous_afternoon_code,
            repo_root=args.repo_root,
        )
    else:
        result = manual_eod_flow(
            trade_date=args.trade_date, repo_root=args.repo_root
        )
    _emit(result)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(manual_main())
    except Exception as exc:
        print("[error] %s" % exc, file=sys.stderr)
        raise
