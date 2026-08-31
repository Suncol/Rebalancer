#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional, Sequence

from .position_codes import calculate_position_codes
from .timing_position import load_timing_config


DEFAULT_TIMING_CONFIG = Path(__file__).resolve().with_name("ti_cofig")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only direct position calculation for codes such as 00+10; "
            "no timing state, portfolio target, or broker order is written"
        )
    )
    parser.add_argument("expression", help="CODE or CODE+CODE, for example 00+10")
    parser.add_argument(
        "--phase",
        choices=("auto", "morning", "afternoon"),
        default="auto",
        help="auto infers 00+10 as afternoon and 10+00 as morning",
    )
    parser.add_argument(
        "--timing-config", type=Path, default=DEFAULT_TIMING_CONFIG
    )
    parser.add_argument("--json", action="store_true", help="emit one JSON object")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    config = load_timing_config(args.timing_config)
    calculation = calculate_position_codes(
        config, args.expression, phase=args.phase
    )
    payload = calculation.to_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for key in (
            "expression",
            "phase",
            "stage",
            "combined_state",
            "raw_position",
            "multiplier",
            "target_position",
            "carry_forward_code",
        ):
            print("%s=%s" % (key, payload[key]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

