#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import List
from zoneinfo import ZoneInfo

import pandas as pd

from feature_to_signal.config import load_live_settings, normalize_ymd
from feature_to_signal.live_runner import run_with_lock


def main(argv: List[str] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Train a rolling live model and publish a same-trade-day signal"
    )
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--slot", required=True, choices=["0400", "0910"])
    parser.add_argument(
        "--trade-date", default=None, help="YYYYMMDD override; defaults to local today"
    )
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument(
        "--no-wait",
        action="store_true",
        help="probe sources once instead of waiting; intended for manual checks",
    )
    args = parser.parse_args(argv)

    settings = load_live_settings(args.config)
    if args.trade_date is None:
        trade_date = pd.Timestamp(datetime.now(ZoneInfo(settings.timezone)).date())
    else:
        trade_date = pd.Timestamp(normalize_ymd(args.trade_date))
    return run_with_lock(
        settings,
        slot=args.slot,
        trade_date=trade_date,
        check_only=args.check_only,
        no_wait=args.no_wait,
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        raise
