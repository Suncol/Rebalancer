#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

if __package__:
    from .configuration import (
        DEFAULT_CONFIG_PATH,
        PRICE_MODES,
        load_config,
        resolve_path,
    )
    from .price_providers import (
        MdlBackupPriceProvider,
        PriceLoadResult,
        RealtimePriceProviderPlaceholder,
        ReferenceClosePriceProvider,
        apply_reference_fallback,
    )
    from .trading_units import TradingUnitPolicy, policy_from_config
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from get_position.configuration import (
        DEFAULT_CONFIG_PATH,
        PRICE_MODES,
        load_config,
        resolve_path,
    )
    from get_position.price_providers import (
        MdlBackupPriceProvider,
        PriceLoadResult,
        RealtimePriceProviderPlaceholder,
        ReferenceClosePriceProvider,
        apply_reference_fallback,
    )
    from get_position.trading_units import TradingUnitPolicy, policy_from_config


INDUSTRY_PREFIX = "dy1d_exposure_sw21."
NON_INDUSTRY_EXPOSURES = frozenset(
    {
        "BETA",
        "MOMENTUM",
        "SIZE",
        "EARNYILD",
        "RESVOL",
        "GROWTH",
        "BTOP",
        "LEVERAGE",
        "LIQUIDTY",
        "SIZENL",
        "COUNTRY",
    }
)
SYMBOL_PATTERN = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")


@dataclass(frozen=True)
class AllocationLimits:
    capital_cents: int
    target_cents: int
    security_cap_cents: int
    industry_cap_cents: int
    lot_size: int
    trading_units: TradingUnitPolicy


def _decimal(value: object, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("%s must be numeric" % label) from exc
    if not result.is_finite():
        raise ValueError("%s must be finite" % label)
    return result


def _money_to_cents(value: Decimal, label: str) -> int:
    if value <= 0:
        raise ValueError("%s must be positive" % label)
    scaled = value * Decimal(100)
    integral = scaled.to_integral_value()
    if scaled != integral:
        raise ValueError("%s supports at most two decimal places" % label)
    return int(integral)


def _inclusive_ratio_cap(total_cents: int, ratio: Decimal) -> int:
    return int(
        (Decimal(total_cents) * ratio).to_integral_value(rounding=ROUND_FLOOR)
    )


def build_limits(
    capital: object = "10000000",
    invest_ratio: object = "0.70",
    max_security_weight: object = "0.005",
    max_industry_weight: object = "0.10",
    lot_size: int = 100,
    trading_units: Optional[TradingUnitPolicy] = None,
) -> AllocationLimits:
    capital_value = _decimal(capital, "capital")
    invest_value = _decimal(invest_ratio, "invest_ratio")
    security_value = _decimal(max_security_weight, "max_security_weight")
    industry_value = _decimal(max_industry_weight, "max_industry_weight")

    if not Decimal(0) < invest_value <= Decimal(1):
        raise ValueError("invest_ratio must be in (0, 1]")
    if not Decimal(0) < security_value <= Decimal(1):
        raise ValueError("max_security_weight must be in (0, 1]")
    if not Decimal(0) < industry_value <= Decimal(1):
        raise ValueError("max_industry_weight must be in (0, 1]")
    if security_value > invest_value:
        raise ValueError("max_security_weight cannot exceed invest_ratio")
    if int(lot_size) <= 0:
        raise ValueError("lot_size must be positive")

    capital_cents = _money_to_cents(capital_value, "capital")
    limits = AllocationLimits(
        capital_cents=capital_cents,
        target_cents=_inclusive_ratio_cap(capital_cents, invest_value),
        security_cap_cents=_inclusive_ratio_cap(capital_cents, security_value),
        industry_cap_cents=_inclusive_ratio_cap(capital_cents, industry_value),
        lot_size=int(lot_size),
        trading_units=trading_units
        or TradingUnitPolicy(
            quantity_step_shares=int(lot_size),
            default_minimum_shares=int(lot_size),
            star_market_minimum_shares=max(200, int(lot_size)),
        ),
    )
    if min(
        limits.target_cents,
        limits.security_cap_cents,
        limits.industry_cap_cents,
    ) <= 0:
        raise ValueError("allocation limits are too small after cent rounding")
    return limits


def _parse_date(value: object, label: str) -> pd.Timestamp:
    try:
        result = pd.Timestamp(value).normalize()
    except Exception as exc:
        raise ValueError("invalid %s: %s" % (label, value)) from exc
    if pd.isna(result):
        raise ValueError("invalid %s: %s" % (label, value))
    return result


def feature_last_date(path: Path) -> pd.Timestamp:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("feature parquet does not exist: %s" % path)
    parquet = pq.ParquetFile(path)
    if "date" not in parquet.schema_arrow.names:
        raise ValueError("feature parquet is missing the date column: %s" % path)

    date_index = parquet.schema_arrow.names.index("date")
    maxima: List[pd.Timestamp] = []
    for row_group in range(parquet.metadata.num_row_groups):
        statistics = parquet.metadata.row_group(row_group).column(date_index).statistics
        if statistics is not None and statistics.has_min_max:
            maxima.append(_parse_date(statistics.max, "feature date"))
    if maxima:
        return max(maxima)

    dates = pd.read_parquet(path, columns=["date"])["date"]
    if len(dates) == 0:
        raise ValueError("feature parquet is empty: %s" % path)
    return _parse_date(pd.to_datetime(dates).max(), "feature date")


def discover_latest_signal(signal_root: Path) -> Path:
    signal_root = Path(signal_root)
    candidates: List[Tuple[pd.Timestamp, Path]] = []
    for path in signal_root.glob("*_signal.csv"):
        match = re.match(r"^(\d{8})_signal$", path.stem)
        if match:
            candidates.append((_parse_date(match.group(1), "signal filename date"), path))
    if not candidates:
        raise FileNotFoundError("no YYYYMMDD_signal.csv found in %s" % signal_root)
    return max(candidates, key=lambda item: (item[0], str(item[1])))[1]


def _read_signal_table(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path)
    if suffix in {".parquet", ".pq"}:
        return pd.read_parquet(path)
    raise ValueError("signal input must be CSV or parquet: %s" % path)


def load_signal(
    path: Path, requested_date: Optional[object] = None
) -> Tuple[pd.Timestamp, pd.DataFrame, Dict[str, int]]:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("signal file does not exist: %s" % path)
    table = _read_signal_table(path)
    if "date" not in table.columns:
        raise ValueError("signal file is missing the date column: %s" % path)
    if len(table) == 0:
        raise ValueError("signal file is empty: %s" % path)

    dates = pd.to_datetime(
        table["date"].astype(str), errors="coerce"
    ).dt.normalize()
    if dates.isna().any():
        raise ValueError("signal file contains invalid dates: %s" % path)
    if requested_date is None:
        unique_dates = pd.DatetimeIndex(dates.unique()).sort_values()
        if len(unique_dates) != 1:
            raise ValueError(
                "signal file contains multiple dates; pass --signal-date: %s"
                % [x.strftime("%Y%m%d") for x in unique_dates]
            )
        signal_date = pd.Timestamp(unique_dates[0])
    else:
        signal_date = _parse_date(requested_date, "signal date")

    selected = table.loc[dates == signal_date]
    if len(selected) != 1:
        raise ValueError(
            "expected exactly one signal row for %s, found %d"
            % (signal_date.strftime("%Y%m%d"), len(selected))
        )

    raw = selected.drop(columns=["date"]).iloc[0]
    numeric = pd.to_numeric(raw, errors="coerce")
    finite = numeric.notna() & np.isfinite(numeric.to_numpy(dtype=float, na_value=np.nan))
    symbols = pd.Index([str(value).strip().upper() for value in numeric.index])
    invalid_symbols = [value for value in symbols if not SYMBOL_PATTERN.fullmatch(value)]
    if invalid_symbols:
        raise ValueError("invalid signal symbols: %s" % invalid_symbols[:10])
    if symbols.duplicated().any():
        duplicates = symbols[symbols.duplicated(keep=False)].unique().tolist()
        raise ValueError("duplicate signal symbols: %s" % duplicates[:10])

    signal = pd.DataFrame(
        {
            "symbol": symbols[finite],
            "signal": numeric.to_numpy(dtype=float, na_value=np.nan)[finite],
        }
    )
    if len(signal) == 0:
        raise ValueError("signal row has no finite predictions")
    stats = {
        "columns": int(len(raw)),
        "finite_signals": int(len(signal)),
        "non_finite_signals": int((~finite).sum()),
    }
    return signal_date, signal, stats


def _industry_columns(
    path: Path, industry_prefix: str = INDUSTRY_PREFIX
) -> List[str]:
    names = pq.ParquetFile(path).schema_arrow.names
    columns = [
        name
        for name in names
        if name.startswith(industry_prefix)
        and name[len(industry_prefix) :] not in NON_INDUSTRY_EXPOSURES
    ]
    if not columns:
        raise ValueError("no Shenwan level-1 exposure columns found in %s" % path)
    return columns


def load_industry_snapshot(
    path: Path,
    signal_symbols: Iterable[str],
    industry_prefix: str = INDUSTRY_PREFIX,
) -> pd.DataFrame:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("industry snapshot does not exist: %s" % path)
    names = pq.ParquetFile(path).schema_arrow.names
    required = {"wind_code"}
    missing = required.difference(names)
    if missing:
        raise ValueError("industry snapshot is missing columns: %s" % sorted(missing))

    industry_columns = _industry_columns(path, industry_prefix)
    market = pd.read_parquet(path, columns=["wind_code"] + industry_columns)
    market["symbol"] = market["wind_code"].astype(str).str.strip().str.upper()
    market = market.loc[market["symbol"].isin(set(signal_symbols))].copy()
    if market["symbol"].duplicated().any():
        duplicates = (
            market.loc[market["symbol"].duplicated(keep=False), "symbol"]
            .unique()
            .tolist()
        )
        raise ValueError("duplicate market symbols: %s" % duplicates[:10])

    active = market[industry_columns].eq(1)
    market["industry_match_count"] = active.sum(axis=1).astype(int)
    market["industry"] = active.idxmax(axis=1).str[len(industry_prefix) :]
    market.loc[market["industry_match_count"] != 1, "industry"] = pd.NA
    market["market_present"] = True
    return market[
        [
            "symbol",
            "market_present",
            "industry",
            "industry_match_count",
        ]
    ]


def normalize_prices(result: PriceLoadResult) -> pd.DataFrame:
    required = {"symbol", "price", "price_timestamp", "price_source"}
    missing = required.difference(result.prices.columns)
    if missing:
        raise ValueError("price provider is missing columns: %s" % sorted(missing))
    prices = result.prices[
        ["symbol", "price", "price_timestamp", "price_source"]
    ].copy()
    prices["symbol"] = prices["symbol"].astype(str).str.strip().str.upper()
    if prices["symbol"].duplicated().any():
        duplicates = (
            prices.loc[prices["symbol"].duplicated(keep=False), "symbol"]
            .unique()
            .tolist()
        )
        raise ValueError("duplicate price symbols: %s" % duplicates[:10])
    price = pd.to_numeric(prices["price"], errors="coerce")
    scaled = price * 100.0
    rounded = scaled.round()
    cent_exact = (
        price.gt(0)
        & np.isfinite(price)
        & (scaled - rounded).abs().le(1e-6)
    )
    prices["price"] = price
    prices["price_cents"] = pd.Series(
        pd.NA, index=prices.index, dtype="Int64"
    )
    prices.loc[cent_exact, "price_cents"] = rounded.loc[cent_exact].astype(
        "int64"
    )
    return prices


def prepare_candidates(
    signal: pd.DataFrame,
    market: pd.DataFrame,
    limits: AllocationLimits,
    minimum_signal: Optional[float] = None,
) -> Tuple[pd.DataFrame, Dict[str, int]]:
    joined = signal.merge(market, on="symbol", how="left", validate="one_to_one")
    if "price_source" not in joined:
        joined["price_source"] = "unspecified"
    if "price_timestamp" not in joined:
        joined["price_timestamp"] = pd.NA
    present = joined["market_present"].eq(True)
    valid_price = joined["price_cents"].notna() & joined["price_cents"].gt(0)
    one_industry = joined["industry_match_count"].eq(1) & joined["industry"].notna()
    if minimum_signal is None:
        signal_allowed = pd.Series(True, index=joined.index)
    else:
        signal_allowed = joined["signal"].ge(float(minimum_signal))

    minimum_shares = joined["symbol"].map(limits.trading_units.minimum_position)
    minimum_position_value = joined["price_cents"] * minimum_shares
    affordable_minimum = minimum_position_value.le(
        limits.security_cap_cents
    ).fillna(False)
    eligible = (
        present
        & valid_price
        & one_industry
        & signal_allowed
        & affordable_minimum
    )

    stats = {
        "signal_rows": int(len(joined)),
        "missing_market": int((~present).sum()),
        "invalid_price": int((present & ~valid_price).sum()),
        "missing_industry": int(
            (present & joined["industry_match_count"].fillna(0).eq(0)).sum()
        ),
        "ambiguous_industry": int(
            (present & joined["industry_match_count"].fillna(0).gt(1)).sum()
        ),
        "below_minimum_signal": int((~signal_allowed).sum()),
        "one_lot_over_security_cap": int(
            (present & valid_price & one_industry & ~affordable_minimum).sum()
        ),
        "eligible": int(eligible.sum()),
    }
    candidates = joined.loc[
        eligible,
        [
            "symbol",
            "signal",
            "price_cents",
            "industry",
            "price_source",
            "price_timestamp",
        ],
    ].copy()
    candidates["price_cents"] = candidates["price_cents"].astype("int64")
    candidates["industry"] = candidates["industry"].astype(str)
    candidates = candidates.sort_values(
        ["signal", "symbol"], ascending=[False, True], kind="mergesort"
    ).reset_index(drop=True)
    if len(candidates) == 0:
        raise ValueError("no signal has a usable price and Shenwan level-1 industry")
    return candidates, stats


def allocate_initial_positions(
    candidates: pd.DataFrame, limits: AllocationLimits
) -> Tuple[pd.DataFrame, Dict[str, int], int]:
    required = {"symbol", "signal", "price_cents", "industry"}
    if not required.issubset(candidates.columns):
        raise ValueError("candidate columns are incomplete: %s" % sorted(required))
    if candidates["symbol"].duplicated().any():
        raise ValueError("candidate symbols must be unique")

    remaining = limits.target_cents
    industry_used: Dict[str, int] = {}
    positions: List[Dict[str, object]] = []

    ordered = candidates.copy()
    if "price_source" not in ordered:
        ordered["price_source"] = "unspecified"
    if "price_timestamp" not in ordered:
        ordered["price_timestamp"] = pd.NA
    ordered = ordered.sort_values(
        ["signal", "symbol"], ascending=[False, True], kind="mergesort"
    )
    for row in ordered.itertuples(index=False):
        price_cents = int(row.price_cents)
        lot_value_cents = price_cents * limits.lot_size
        industry = str(row.industry)
        industry_room = limits.industry_cap_cents - industry_used.get(industry, 0)
        budget_cents = min(
            remaining,
            limits.security_cap_cents,
            industry_room,
        )
        lot_count = budget_cents // lot_value_cents
        holding_number = int(lot_count * limits.lot_size)
        if holding_number < limits.trading_units.minimum_position(str(row.symbol)):
            continue
        market_value_cents = int(lot_count * lot_value_cents)
        positions.append(
            {
                "symbol": str(row.symbol),
                "signal": float(row.signal),
                "industry": industry,
                "price_cents": price_cents,
                "price_source": str(row.price_source),
                "price_timestamp": row.price_timestamp,
                "holding_number": holding_number,
                "market_value_cents": market_value_cents,
            }
        )
        remaining -= market_value_cents
        industry_used[industry] = industry_used.get(industry, 0) + market_value_cents
        if remaining == 0:
            break

    result = pd.DataFrame(positions)
    if len(result) == 0:
        raise ValueError("allocation produced no position")
    validate_allocation(result, industry_used, remaining, limits)
    return result, dict(industry_used), int(remaining)


def validate_allocation(
    positions: pd.DataFrame,
    industry_used: Dict[str, int],
    remaining_cents: int,
    limits: AllocationLimits,
) -> None:
    if positions["symbol"].duplicated().any():
        raise AssertionError("allocation contains duplicate symbols")
    invalid_units = [
        symbol
        for symbol, quantity in zip(
            positions["symbol"], positions["holding_number"]
        )
        if not limits.trading_units.is_valid_position(symbol, int(quantity))
    ]
    if invalid_units:
        raise AssertionError(
            "positions violate board trading units: %s" % invalid_units[:10]
        )
    if positions["market_value_cents"].gt(limits.security_cap_cents).any():
        raise AssertionError("a position exceeds the security cap")
    expected_values = (
        positions.groupby("industry", sort=False)["market_value_cents"].sum().to_dict()
    )
    if expected_values != industry_used:
        raise AssertionError("industry allocation does not reconcile to positions")
    expected_position_values = positions["price_cents"] * positions["holding_number"]
    if not expected_position_values.equals(positions["market_value_cents"]):
        raise AssertionError("position market value does not reconcile to price and shares")
    if any(value > limits.industry_cap_cents for value in industry_used.values()):
        raise AssertionError("an industry exceeds the industry cap")
    invested = int(positions["market_value_cents"].sum())
    if invested + int(remaining_cents) != limits.target_cents:
        raise AssertionError("allocation does not reconcile to the investment target")
    if invested > limits.target_cents or remaining_cents < 0:
        raise AssertionError("allocation exceeds the investment target")


def position_output(
    positions: pd.DataFrame,
    signal_date: pd.Timestamp,
    capital_cents: int,
) -> pd.DataFrame:
    output = pd.DataFrame(
        {
            "symbol": positions["symbol"],
            "weight": positions["market_value_cents"] / float(capital_cents),
            "holding_number": positions["holding_number"].astype("int64"),
            "date": signal_date.strftime("%Y%m%d"),
        }
    )
    return output[["symbol", "weight", "holding_number", "date"]]


def _path_identity(path: Path) -> Dict[str, object]:
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def build_audit(
    *,
    output_path: Path,
    config_path: Path,
    signal_path: Path,
    feature_path: Path,
    market_path: Path,
    signal_date: pd.Timestamp,
    feature_date: pd.Timestamp,
    market_date: pd.Timestamp,
    positions: pd.DataFrame,
    industry_used: Dict[str, int],
    remaining_cents: int,
    limits: AllocationLimits,
    signal_stats: Dict[str, int],
    candidate_stats: Dict[str, int],
    price_metadata: Dict[str, object],
    parameters: Dict[str, object],
) -> Dict[str, object]:
    invested_cents = int(positions["market_value_cents"].sum())
    industry_rows = [
        {
            "industry": industry,
            "market_value": value / 100.0,
            "weight": value / float(limits.capital_cents),
        }
        for industry, value in sorted(
            industry_used.items(), key=lambda item: (-item[1], item[0])
        )
    ]
    return {
        "run_status": "ok",
        "allocation_method": "signal-descending greedy allocation in board lots",
        "dates": {
            "target_position_date": signal_date.strftime("%Y%m%d"),
            "feature_last_date": feature_date.strftime("%Y%m%d"),
            "market_snapshot_date": market_date.strftime("%Y%m%d"),
        },
        "sources": {
            "config": _path_identity(config_path),
            "signal": _path_identity(signal_path),
            "feature": _path_identity(feature_path),
            "industry_snapshot": _path_identity(market_path),
            "price": price_metadata,
        },
        "parameters": parameters,
        "filters": {**signal_stats, **candidate_stats},
        "allocation": {
            "output": str(output_path.resolve()),
            "position_count": int(len(positions)),
            "capital": limits.capital_cents / 100.0,
            "investment_target": limits.target_cents / 100.0,
            "invested": invested_cents / 100.0,
            "uninvested_to_target": remaining_cents / 100.0,
            "cash_after_allocation": (limits.capital_cents - invested_cents) / 100.0,
            "actual_invested_weight": invested_cents / float(limits.capital_cents),
            "max_position_weight": float(
                positions["market_value_cents"].max() / limits.capital_cents
            ),
            "max_industry_weight": max(industry_used.values())
            / float(limits.capital_cents),
            "highest_selected_signal": float(positions["signal"].max()),
            "lowest_selected_signal": float(positions["signal"].min()),
            "selected_price_sources": {
                str(source): int(count)
                for source, count in positions["price_source"].value_counts().items()
            },
        },
        "industry_allocations": industry_rows,
    }


def _atomic_csv(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            prefix=path.name + ".",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            frame.to_csv(handle, index=False, float_format="%.8f")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _atomic_json(payload: Dict[str, object], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=path.name + ".",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=True, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate an initial A-share target position from a live signal"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument(
        "--signal",
        type=Path,
        default=None,
        help="wide signal CSV/parquet; defaults to the latest signals/YYYYMMDD_signal.csv",
    )
    parser.add_argument(
        "--signal-date",
        default=None,
        help="YYYYMMDD row to use when the signal input contains multiple dates",
    )
    parser.add_argument("--feature-path", type=Path, default=None)
    parser.add_argument("--daily-his-root", type=Path, default=None)
    parser.add_argument(
        "--market-date",
        default=None,
        help="YYYYMMDD market snapshot override; defaults to the last feature date",
    )
    parser.add_argument(
        "--market-data",
        type=Path,
        default=None,
        help="tonglian.parquet override",
    )
    parser.add_argument("--price-mode", choices=sorted(PRICE_MODES), default=None)
    parser.add_argument("--price-column", default=None)
    parser.add_argument("--mdl-backup-root", type=Path, default=None)
    parser.add_argument(
        "--current-price-date",
        default=None,
        help="YYYYMMDD override for the MDL backup day",
    )
    parser.add_argument("--capital", default=None)
    parser.add_argument("--invest-ratio", default=None)
    parser.add_argument("--max-security-weight", default=None)
    parser.add_argument("--max-industry-weight", default=None)
    parser.add_argument("--lot-size", type=int, default=None)
    parser.add_argument(
        "--minimum-signal",
        type=float,
        default=None,
        help="optional lower signal cutoff; by default only rank order is used",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="target CSV; defaults to target_position/zzq_portfolio_YYYYMMDD.csv",
    )
    parser.add_argument(
        "--audit-output",
        type=Path,
        default=None,
        help="audit JSON; defaults to the output name with .audit.json",
    )
    parser.add_argument(
        "--write-audit",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="write the adjacent allocation audit JSON",
    )
    parser.add_argument("--overwrite", action="store_true")
    return parser


def _cli_or_config(cli_value: object, config_value: object) -> object:
    return config_value if cli_value is None else cli_value


def run(
    args: argparse.Namespace,
) -> Tuple[Path, Optional[Path], Dict[str, object]]:
    config_path = Path(args.config)
    config = load_config(config_path)
    portfolio_config = config["portfolio"]
    paths_config = config["paths"]
    industry_config = config["industry"]
    price_config = config["price"]
    output_config = config["output"]

    capital = _cli_or_config(args.capital, portfolio_config["capital"])
    invest_ratio = _cli_or_config(
        args.invest_ratio, portfolio_config["invest_ratio"]
    )
    max_security_weight = _cli_or_config(
        args.max_security_weight, portfolio_config["max_security_weight"]
    )
    max_industry_weight = _cli_or_config(
        args.max_industry_weight, portfolio_config["max_industry_weight"]
    )
    lot_size = int(_cli_or_config(args.lot_size, portfolio_config["lot_size"]))
    trading_units = policy_from_config(config)
    if lot_size != trading_units.quantity_step_shares:
        trading_units = TradingUnitPolicy(
            quantity_step_shares=lot_size,
            default_minimum_shares=lot_size,
            star_market_minimum_shares=max(200, lot_size),
        )
    minimum_signal = _cli_or_config(
        args.minimum_signal, portfolio_config["minimum_signal"]
    )
    limits = build_limits(
        capital=capital,
        invest_ratio=invest_ratio,
        max_security_weight=max_security_weight,
        max_industry_weight=max_industry_weight,
        lot_size=lot_size,
        trading_units=trading_units,
    )
    signal_root = resolve_path(paths_config["signal_root"])
    signal_path = (
        Path(args.signal)
        if args.signal is not None
        else discover_latest_signal(signal_root)
    )
    signal_date, signal, signal_stats = load_signal(signal_path, args.signal_date)

    feature_path = (
        Path(args.feature_path)
        if args.feature_path is not None
        else resolve_path(paths_config["feature_path"])
    )
    last_feature_date = feature_last_date(feature_path)
    market_date = (
        _parse_date(args.market_date, "market date")
        if args.market_date is not None
        else last_feature_date
    )
    if market_date > signal_date:
        raise ValueError(
            "market snapshot date %s is after signal date %s"
            % (market_date.date(), signal_date.date())
        )
    daily_his_root = (
        Path(args.daily_his_root)
        if args.daily_his_root is not None
        else resolve_path(paths_config["daily_his_root"])
    )
    market_path = (
        Path(args.market_data)
        if args.market_data is not None
        else daily_his_root
        / market_date.strftime("%Y%m%d")
        / str(industry_config["snapshot_filename"])
    )
    industry = load_industry_snapshot(
        market_path,
        signal["symbol"],
        str(industry_config["exposure_prefix"]),
    )

    reference_config = price_config["reference_close"]
    reference_column = str(
        _cli_or_config(args.price_column, reference_config["column"])
    )
    reference_result = ReferenceClosePriceProvider(
        market_path, reference_column
    ).load_prices(signal["symbol"], market_date)
    price_mode = str(_cli_or_config(args.price_mode, price_config["mode"]))
    current_price_date: Optional[pd.Timestamp] = None
    if price_mode == "reference_close":
        selected_prices = reference_result
    elif price_mode == "current":
        current_config = price_config["current"]
        if args.current_price_date is not None:
            current_price_date = _parse_date(
                args.current_price_date, "current price date"
            )
        elif current_config["date"] == "signal_date":
            current_price_date = signal_date
        else:
            current_price_date = market_date
        backup_root = (
            Path(args.mdl_backup_root)
            if args.mdl_backup_root is not None
            else resolve_path(current_config["backup_root"])
        )
        current_provider = MdlBackupPriceProvider(
            backup_root=backup_root,
            shanghai=current_config["shanghai"],
            shenzhen=current_config["shenzhen"],
            chunk_rows=int(current_config["chunk_rows"]),
            encoding=str(current_config["encoding"]),
        )
        current_result = current_provider.load_prices(
            signal["symbol"], current_price_date
        )
        selected_prices = apply_reference_fallback(
            current_result,
            reference_result,
            bool(current_config["fallback_to_reference_close"]),
        )
    elif price_mode == "realtime_placeholder":
        current_price_date = signal_date
        selected_prices = RealtimePriceProviderPlaceholder().load_prices(
            signal["symbol"], current_price_date
        )
    else:
        raise ValueError("unsupported price mode: %s" % price_mode)

    prices = normalize_prices(selected_prices)
    market = industry.merge(prices, on="symbol", how="left", validate="one_to_one")
    candidates, candidate_stats = prepare_candidates(
        signal, market, limits, minimum_signal
    )
    positions, industry_used, remaining_cents = allocate_initial_positions(
        candidates, limits
    )
    output_frame = position_output(positions, signal_date, limits.capital_cents)

    output_root = resolve_path(paths_config["output_root"])
    output_filename = str(output_config["filename_template"]).format(
        signal_date=signal_date.strftime("%Y%m%d")
    )
    output_path = (
        Path(args.output)
        if args.output is not None
        else output_root / output_filename
    )
    write_audit = bool(
        _cli_or_config(args.write_audit, output_config["write_audit"])
    )
    if args.audit_output is not None:
        write_audit = True
    audit_path: Optional[Path] = (
        Path(args.audit_output)
        if args.audit_output is not None
        else output_path.with_suffix(".audit.json")
        if write_audit
        else None
    )
    destinations = [output_path] + ([audit_path] if audit_path is not None else [])
    existing = [path for path in destinations if path.exists()]
    if existing and not args.overwrite:
        raise FileExistsError(
            "output exists; use --overwrite: %s"
            % ", ".join(str(path) for path in existing)
        )

    parameters = {
        "capital": str(capital),
        "invest_ratio": str(invest_ratio),
        "max_security_weight_inclusive": str(max_security_weight),
        "max_industry_weight_inclusive": str(max_industry_weight),
        "lot_size": lot_size,
        "default_minimum_shares": trading_units.default_minimum_shares,
        "star_market_minimum_shares": trading_units.star_market_minimum_shares,
        "minimum_signal": minimum_signal,
        "price_mode": price_mode,
        "reference_price_column": reference_column,
        "current_price_date": (
            current_price_date.strftime("%Y%m%d")
            if current_price_date is not None
            else None
        ),
    }
    audit = build_audit(
        output_path=output_path,
        config_path=config_path,
        signal_path=signal_path,
        feature_path=feature_path,
        market_path=market_path,
        signal_date=signal_date,
        feature_date=last_feature_date,
        market_date=market_date,
        positions=positions,
        industry_used=industry_used,
        remaining_cents=remaining_cents,
        limits=limits,
        signal_stats=signal_stats,
        candidate_stats=candidate_stats,
        price_metadata=selected_prices.metadata,
        parameters=parameters,
    )
    _atomic_csv(output_frame, output_path)
    if audit_path is not None:
        _atomic_json(audit, audit_path)
    return output_path, audit_path, audit


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    output_path, audit_path, audit = run(args)
    allocation = audit["allocation"]
    print("[done] target_position=%s" % output_path)
    if audit_path is not None:
        print("[done] audit=%s" % audit_path)
    print(
        "[allocation] positions=%d invested=%.2f target=%.2f remainder=%.2f"
        % (
            allocation["position_count"],
            allocation["invested"],
            allocation["investment_target"],
            allocation["uninvested_to_target"],
        )
    )
    print(
        "[constraints] max_security_weight=%.8f max_industry_weight=%.8f"
        % (
            allocation["max_position_weight"],
            allocation["max_industry_weight"],
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        raise
