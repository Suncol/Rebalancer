from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from .configuration import DEFAULT_CONFIG_PATH, load_fake_portfolio_config
from .plot_account_nav import refresh_account_nav_chart
from .recording import publish_record_copy


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Copy published fake portfolio accounting outputs to record_root"
    )
    parser.add_argument("--trade-date", required=True, help="XSHG session as YYYYMMDD")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = load_fake_portfolio_config(args.config)
        refresh_account_nav_chart(config.data_root)
        status, output = publish_record_copy(config, args.trade_date)
    except (FileExistsError, FileNotFoundError, PermissionError, OSError, ValueError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    print(
        f"[done] trade_date={args.trade_date} record_status={status} "
        f"record_output={output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
