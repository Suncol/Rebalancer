#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Dict, Optional, Sequence

from .run_timing_position import (
    DEFAULT_AUDIT_ROOT,
    DEFAULT_POSITION_OUTPUT_ROOT,
    DEFAULT_STATE_ROOT,
    DEFAULT_TIMING_CONFIG,
    _parse_trade_date,
    _previous_session,
)
from .manual_override import run_manual_morning
from .timing_position import NO_SIGNAL, load_timing_config


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Operator-only 0936 timing override. This command is deliberately "
            "separate from automatic MDL timing."
        )
    )
    parser.add_argument("--trade-date", required=True, help="XSHG session as YYYYMMDD")
    parser.add_argument("--signal-code", required=True, choices=("00", "01"))
    parser.add_argument("--reason", required=True, help="non-empty operator audit reason")
    parser.add_argument("--timing-config", type=Path, default=DEFAULT_TIMING_CONFIG)
    parser.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    parser.add_argument("--audit-root", type=Path, default=DEFAULT_AUDIT_ROOT)
    parser.add_argument(
        "--position-output-root", type=Path, default=DEFAULT_POSITION_OUTPUT_ROOT
    )
    parser.add_argument(
        "--previous-afternoon-code",
        choices=(NO_SIGNAL, "10", "11"),
        default=None,
        help="one-time verified bootstrap only when prior-session state is absent",
    )
    return parser


def run(args: argparse.Namespace) -> Dict[str, object]:
    reason = str(args.reason).strip()
    if not reason:
        raise ValueError("--reason must not be empty")
    started = time.perf_counter()
    trade_date = _parse_trade_date(args.trade_date)
    previous_session = _previous_session(trade_date)
    timing_config_path = Path(args.timing_config)
    timing_config = load_timing_config(timing_config_path)
    return run_manual_morning(
        args=args,
        started=started,
        trade_date=trade_date,
        previous_session=previous_session,
        timing_config_path=timing_config_path,
        timing_config=timing_config,
        signal_code=str(args.signal_code),
        reason=reason,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        result = run(_parser().parse_args(argv))
    except (OSError, ValueError) as exc:
        print("[error] %s" % exc, file=sys.stderr)
        return 2
    print(
        "[done] trade_date=%s stage=0936 input_mode=manual_signal_code "
        "signal_code=%s combined_state=%s target_exposure=%s"
        % (
            result["trade_date"],
            result["signal_code"],
            result["combined_state"],
            result["target_exposure"],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
