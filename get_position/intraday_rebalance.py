from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from pathlib import Path
from time import perf_counter
from typing import Dict, List, Mapping, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

from .generate_initial_position import SYMBOL_PATTERN
from .trading_units import TradingUnitPolicy


TARGET_COLUMNS = ["symbol", "weight", "holding_number", "date"]
SELLABLE_COLUMNS = [
    "symbol",
    "holding_number",
    "sellable_number",
    "locked_number",
    "date",
    "stage",
]
ORDER_COLUMNS = [
    "symbol",
    "side",
    "order_number",
    "reference_price",
    "notional",
    "rank",
    "industry",
    "reason",
    "date",
    "stage",
]


@dataclass(frozen=True)
class IntradayRules:
    capital_cents: int
    security_cap_cents: int
    industry_cap_cents: int
    lot_size: int
    max_stage_turnover_cents: int
    target_value_tolerance_peak_rate: Decimal
    excluded_bottom_count: int
    trading_units: TradingUnitPolicy


@dataclass
class IntradayPlan:
    opening: pd.DataFrame
    phase1: pd.DataFrame
    final: pd.DataFrame
    phase1_sellable: pd.DataFrame
    final_sellable: pd.DataFrame
    phase1_orders: pd.DataFrame
    phase2_orders: pd.DataFrame
    market: pd.DataFrame
    metrics: Dict[str, object]
    warnings: List[str]


@dataclass
class OpeningRestorePlan:
    opening: pd.DataFrame
    final: pd.DataFrame
    final_sellable: pd.DataFrame
    orders: pd.DataFrame
    market: pd.DataFrame
    metrics: Dict[str, object]
    warnings: List[str]


class _DirectionInfeasible(ValueError):
    """The requested aggregate net direction has no stage-feasible portfolio."""


def _decimal(value: object, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("%s must be numeric" % label) from exc
    if not result.is_finite():
        raise ValueError("%s must be finite" % label)
    return result


def _ratio_cents(total_cents: int, ratio: Decimal) -> int:
    return int(
        (Decimal(total_cents) * ratio).to_integral_value(rounding=ROUND_FLOOR)
    )


def _money_cents(value: object, label: str) -> int:
    amount = _decimal(value, label)
    scaled = amount * Decimal(100)
    if amount <= 0 or scaled != scaled.to_integral_value():
        raise ValueError("%s must be positive with at most two decimal places" % label)
    return int(scaled)


def build_intraday_rules(
    *,
    capital: object,
    max_security_weight: object,
    max_industry_weight: object,
    lot_size: int,
    max_stage_turnover_rate: object,
    target_value_tolerance_peak_rate: object,
    excluded_bottom_count: int,
    trading_units: Optional[TradingUnitPolicy] = None,
) -> IntradayRules:
    capital_value = _decimal(capital, "capital")
    security_weight = _decimal(max_security_weight, "max_security_weight")
    industry_weight = _decimal(max_industry_weight, "max_industry_weight")
    turnover_rate = _decimal(
        max_stage_turnover_rate, "max_stage_turnover_rate"
    )
    target_tolerance_rate = _decimal(
        target_value_tolerance_peak_rate,
        "target_value_tolerance_peak_rate",
    )
    if capital_value <= 0:
        raise ValueError("capital must be positive")
    capital_scaled = capital_value * Decimal(100)
    if capital_scaled != capital_scaled.to_integral_value():
        raise ValueError("capital supports at most two decimal places")
    if not Decimal(0) < security_weight <= Decimal(1):
        raise ValueError("max_security_weight must be in (0, 1]")
    if not Decimal(0) < industry_weight <= Decimal(1):
        raise ValueError("max_industry_weight must be in (0, 1]")
    if not Decimal(0) <= turnover_rate <= Decimal(1):
        raise ValueError("max_stage_turnover_rate must be in [0, 1]")
    if not Decimal(0) <= target_tolerance_rate <= Decimal(1):
        raise ValueError(
            "target_value_tolerance_peak_rate must be in [0, 1]"
        )
    if int(lot_size) <= 0:
        raise ValueError("lot_size must be positive")
    if int(excluded_bottom_count) <= 0:
        raise ValueError("excluded_bottom_count must be positive")

    capital_cents = int(capital_scaled)
    return IntradayRules(
        capital_cents=capital_cents,
        security_cap_cents=_ratio_cents(capital_cents, security_weight),
        industry_cap_cents=_ratio_cents(capital_cents, industry_weight),
        lot_size=int(lot_size),
        max_stage_turnover_cents=_ratio_cents(capital_cents, turnover_rate),
        target_value_tolerance_peak_rate=target_tolerance_rate,
        excluded_bottom_count=int(excluded_bottom_count),
        trading_units=trading_units or TradingUnitPolicy(
            quantity_step_shares=int(lot_size),
            default_minimum_shares=int(lot_size),
            star_market_minimum_shares=max(200, int(lot_size)),
        ),
    )


def _parse_dates(values: pd.Series, label: str) -> pd.Series:
    dates = pd.to_datetime(values.astype(str).str.strip(), errors="coerce")
    if dates.isna().any():
        raise ValueError("%s contains invalid dates" % label)
    return dates.dt.normalize()


def load_target_position(
    path: Path,
    lot_size: int = 100,
    trading_units: Optional[TradingUnitPolicy] = None,
    expected_date: Optional[object] = None,
) -> pd.DataFrame:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("target position does not exist: %s" % path)
    frame = pd.read_csv(path, dtype={"symbol": "string", "date": "string"})
    missing = set(TARGET_COLUMNS).difference(frame.columns)
    if missing:
        raise ValueError("target position is missing columns: %s" % sorted(missing))
    frame = frame[TARGET_COLUMNS].copy()
    if len(frame) == 0:
        if expected_date is None:
            raise ValueError(
                "empty target position requires an explicit expected_date: %s" % path
            )
        return frame.astype(
            {
                "symbol": "string",
                "weight": "float64",
                "holding_number": "int64",
                "date": "string",
            }
        )
    frame["symbol"] = frame["symbol"].astype(str).str.strip().str.upper()
    invalid = [
        value for value in frame["symbol"] if not SYMBOL_PATTERN.fullmatch(value)
    ]
    if invalid:
        raise ValueError("target position contains invalid symbols: %s" % invalid[:10])
    if frame["symbol"].duplicated().any():
        duplicates = (
            frame.loc[frame["symbol"].duplicated(keep=False), "symbol"]
            .unique()
            .tolist()
        )
        raise ValueError("target position contains duplicate symbols: %s" % duplicates[:10])
    weights = pd.to_numeric(frame["weight"], errors="coerce")
    if weights.isna().any() or (~np.isfinite(weights)).any() or weights.lt(0).any():
        raise ValueError("target position contains invalid weights")
    holdings = pd.to_numeric(frame["holding_number"], errors="coerce")
    if holdings.isna().any() or (~np.isfinite(holdings)).any():
        raise ValueError("target position contains invalid holding_number")
    if not holdings.eq(holdings.round()).all():
        raise ValueError("target position holding_number must be integral")
    holdings = holdings.astype("int64")
    if holdings.le(0).any():
        raise ValueError("target position holding_number must be positive")
    policy = trading_units or TradingUnitPolicy(
        quantity_step_shares=int(lot_size),
        default_minimum_shares=int(lot_size),
        star_market_minimum_shares=max(200, int(lot_size)),
    )
    invalid_quantity = [
        symbol
        for symbol, quantity in zip(frame["symbol"], holdings)
        if not policy.is_valid_position(symbol, int(quantity))
    ]
    if invalid_quantity:
        raise ValueError(
            "target position violates board trading units: %s"
            % invalid_quantity[:10]
        )
    dates = _parse_dates(frame["date"], "target position")
    if dates.nunique() != 1:
        raise ValueError("target position must contain exactly one date")
    if expected_date is not None:
        wanted = pd.Timestamp(expected_date).normalize()
        if pd.Timestamp(dates.iloc[0]) != wanted:
            raise ValueError(
                "target position date must be %s" % wanted.strftime("%Y%m%d")
            )
    frame["weight"] = weights.astype(float)
    frame["holding_number"] = holdings
    frame["date"] = dates.dt.strftime("%Y%m%d")
    return frame


def opening_state_from_target(target: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": target["symbol"].astype(str),
            "holding_number": target["holding_number"].astype("int64"),
            "sellable_number": target["holding_number"].astype("int64"),
        }
    )


def load_timing_signal(
    path: Path,
    trade_date: object,
    exposure_column: str = "target_exposure",
) -> Decimal:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("timing signal does not exist: %s" % path)
    if path.suffix.lower() == ".csv":
        frame = pd.read_csv(path)
    elif path.suffix.lower() in {".parquet", ".pq"}:
        frame = pd.read_parquet(path)
    else:
        rows = [
            fields
            for fields in (
                line.strip().split()
                for line in path.read_text(encoding="utf-8").splitlines()
            )
            if fields
        ]
        if len(rows) != 1 or len(rows[0]) != 1:
            raise ValueError(
                "plain-text timing signal must contain only one singleton row: %s"
                % path
            )
        exposure = _decimal(rows[0][0], exposure_column)
        if not Decimal(0) <= exposure <= Decimal(1):
            raise ValueError("%s must be in [0, 1]" % exposure_column)
        return exposure
    required = {"date", exposure_column}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError("timing signal is missing columns: %s" % sorted(missing))
    wanted = pd.Timestamp(trade_date).normalize()
    dates = _parse_dates(frame["date"], "timing signal")
    selected = frame.loc[dates.eq(wanted)]
    if len(selected) != 1:
        raise ValueError(
            "expected exactly one timing signal for %s, found %d"
            % (wanted.strftime("%Y%m%d"), len(selected))
        )
    exposure = _decimal(selected.iloc[0][exposure_column], exposure_column)
    if not Decimal(0) <= exposure <= Decimal(1):
        raise ValueError("%s must be in [0, 1]" % exposure_column)
    return exposure


def rank_signal(signal: pd.DataFrame, excluded_bottom_count: int) -> pd.DataFrame:
    required = {"symbol", "signal"}
    missing = required.difference(signal.columns)
    if missing:
        raise ValueError("signal is missing columns: %s" % sorted(missing))
    ranked = signal[["symbol", "signal"]].copy()
    ranked["symbol"] = ranked["symbol"].astype(str).str.strip().str.upper()
    ranked["signal"] = pd.to_numeric(ranked["signal"], errors="coerce")
    valid = ranked["signal"].notna() & np.isfinite(ranked["signal"])
    ranked = ranked.loc[valid].copy()
    if ranked["symbol"].duplicated().any():
        raise ValueError("signal symbols must be unique")
    if len(ranked) <= int(excluded_bottom_count):
        raise ValueError(
            "signal universe (%d) must exceed excluded_bottom_count (%d)"
            % (len(ranked), int(excluded_bottom_count))
        )
    ranked = ranked.sort_values(
        ["signal", "symbol"], ascending=[False, True], kind="mergesort"
    ).reset_index(drop=True)
    ranked["rank"] = np.arange(1, len(ranked) + 1, dtype=np.int64)
    cutoff = len(ranked) - int(excluded_bottom_count)
    ranked["is_excluded"] = ranked["rank"].gt(cutoff)
    return ranked


def prepare_market_table(
    ranked_signal: pd.DataFrame,
    industry: pd.DataFrame,
    prices: pd.DataFrame,
    held_symbols: pd.Series,
    tradability: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    required_industry = {"symbol", "industry", "industry_match_count"}
    required_prices = {"symbol", "price_cents"}
    if not required_industry.issubset(industry.columns):
        raise ValueError("industry table columns are incomplete")
    if not required_prices.issubset(prices.columns):
        raise ValueError("price table columns are incomplete")
    symbols = pd.Index(ranked_signal["symbol"]).union(
        pd.Index(held_symbols.astype(str).str.strip().str.upper())
    )
    base = pd.DataFrame({"symbol": symbols})
    market = base.merge(
        ranked_signal, on="symbol", how="left", validate="one_to_one"
    )
    market = market.merge(
        industry[["symbol", "industry", "industry_match_count"]],
        on="symbol",
        how="left",
        validate="one_to_one",
    )
    price_columns = ["symbol", "price_cents"]
    for optional in ("price", "price_source", "price_timestamp"):
        if optional in prices.columns:
            price_columns.append(optional)
    market = market.merge(
        prices[price_columns], on="symbol", how="left", validate="one_to_one"
    )
    if tradability is not None:
        required_tradability = {
            "symbol",
            "buy_allowed",
            "sell_allowed",
            "tradability_state",
            "tradability_reason",
        }
        missing_tradability = required_tradability.difference(
            tradability.columns
        )
        if missing_tradability:
            raise ValueError(
                "tradability table columns are incomplete: %s"
                % sorted(missing_tradability)
            )
        tradability_columns = ["symbol"] + [
            column
            for column in tradability.columns
            if column != "symbol"
        ]
        market = market.merge(
            tradability[tradability_columns],
            on="symbol",
            how="left",
            validate="one_to_one",
        )
    price_numeric = pd.to_numeric(market["price_cents"], errors="coerce")
    market["price_cents"] = pd.Series(pd.NA, index=market.index, dtype="Int64")
    valid_price = price_numeric.notna() & np.isfinite(price_numeric) & price_numeric.gt(0)
    market.loc[valid_price, "price_cents"] = price_numeric.loc[valid_price].astype(
        "int64"
    )
    market["buy_eligible"] = (
        market["rank"].notna()
        & ~market["is_excluded"].fillna(True).astype(bool)
        & market["price_cents"].notna()
        & market["industry"].notna()
        & market["industry_match_count"].eq(1)
    )
    return _normalize_market_tradability(market)


def _normalize_market_tradability(market: pd.DataFrame) -> pd.DataFrame:
    normalized = market.copy()

    def permission(column: str) -> pd.Series:
        if column not in normalized.columns:
            return pd.Series(True, index=normalized.index, dtype=bool)
        values = normalized[column]
        result = pd.Series(True, index=normalized.index, dtype=bool)
        boolean = values.map(
            lambda value: (
                value
                if isinstance(value, (bool, np.bool_))
                else (
                    str(value).strip().lower() == "true"
                    if str(value).strip().lower() in {"true", "false"}
                    else True
                )
            )
        )
        result.loc[:] = boolean.astype(bool)
        return result

    normalized["buy_allowed"] = permission("buy_allowed")
    normalized["sell_allowed"] = permission("sell_allowed")
    if "tradability_state" not in normalized.columns:
        normalized["tradability_state"] = "UNKNOWN"
    else:
        normalized["tradability_state"] = (
            normalized["tradability_state"]
            .astype("string")
            .fillna("UNKNOWN")
            .str.strip()
            .str.upper()
            .replace("", "UNKNOWN")
        )
    if "tradability_reason" not in normalized.columns:
        normalized["tradability_reason"] = ""
    else:
        normalized["tradability_reason"] = (
            normalized["tradability_reason"]
            .astype("string")
            .fillna("")
            .str.strip()
        )
    return normalized


def _validate_opening(
    opening: pd.DataFrame, market: pd.DataFrame, rules: IntradayRules
) -> pd.DataFrame:
    required = {"symbol", "holding_number", "sellable_number"}
    missing = required.difference(opening.columns)
    if missing:
        raise ValueError("opening position is missing columns: %s" % sorted(missing))
    state = opening[list(required)].copy()
    state["symbol"] = state["symbol"].astype(str).str.strip().str.upper()
    if state["symbol"].duplicated().any():
        raise ValueError("opening position symbols must be unique")
    for column in ("holding_number", "sellable_number"):
        values = pd.to_numeric(state[column], errors="coerce")
        if values.isna().any() or not values.eq(values.round()).all():
            raise ValueError("opening %s must be integral" % column)
        state[column] = values.astype("int64")
    if state["holding_number"].le(0).any():
        raise ValueError("opening holding_number must be positive")
    invalid_quantity = [
        symbol
        for symbol, quantity in zip(state["symbol"], state["holding_number"])
        if not rules.trading_units.is_valid_position(symbol, int(quantity))
    ]
    if invalid_quantity:
        raise ValueError(
            "opening positions violate board trading units: %s"
            % invalid_quantity[:10]
        )
    if state["sellable_number"].lt(0).any():
        raise ValueError("opening sellable_number cannot be negative")
    if state["sellable_number"].gt(state["holding_number"]).any():
        raise ValueError("opening sellable_number exceeds holdings")

    joined = state.merge(market, on="symbol", how="left", validate="one_to_one")
    missing_price = joined.loc[joined["price_cents"].isna(), "symbol"].tolist()
    if missing_price:
        raise ValueError("held symbols have no valid price: %s" % missing_price[:10])
    bad_industry = joined.loc[
        joined["industry"].isna() | ~joined["industry_match_count"].eq(1),
        "symbol",
    ].tolist()
    if bad_industry:
        raise ValueError(
            "held symbols have no unique Shenwan level-1 industry: %s"
            % bad_industry[:10]
        )
    joined["price_cents"] = joined["price_cents"].astype("int64")
    joined["market_value_cents"] = (
        joined["holding_number"] * joined["price_cents"]
    )
    return joined


def _sell_sort(frame: pd.DataFrame) -> pd.DataFrame:
    ordered = frame.copy()
    ordered["_missing_rank"] = ordered["rank"].isna()
    ordered["_rank_sort"] = ordered["rank"].fillna(float("inf"))
    return ordered.sort_values(
        ["_missing_rank", "_rank_sort", "symbol"],
        ascending=[False, False, True],
        kind="mergesort",
    )


def _required_industry_cap_sales(
    held: pd.DataFrame, rules: IntradayRules
) -> Tuple[Dict[str, int], Dict[str, List[str]]]:
    shares = held.set_index("symbol")["holding_number"].astype(int).to_dict()
    forced: Dict[str, int] = {}
    reasons: Dict[str, List[str]] = {}

    remaining = {
        symbol: shares[symbol] - forced.get(symbol, 0) for symbol in shares
    }
    held_by_symbol = held.set_index("symbol", drop=False)
    for industry, members in held.groupby("industry", sort=True):
        used = sum(
            remaining[str(row.symbol)] * int(row.price_cents)
            for row in members.itertuples(index=False)
        )
        excess = used - rules.industry_cap_cents
        if excess <= 0:
            continue
        for row in _sell_sort(members).itertuples(index=False):
            symbol = str(row.symbol)
            available_lots = remaining[symbol] // rules.lot_size
            if available_lots <= 0:
                continue
            lot_value = int(row.price_cents) * rules.lot_size
            raw_quantity = min(
                available_lots * rules.lot_size,
                ((int(excess) + lot_value - 1) // lot_value) * rules.lot_size,
            )
            quantity = rules.trading_units.smallest_legal_sale(
                symbol, remaining[symbol], raw_quantity
            )
            if quantity <= 0:
                continue
            forced[symbol] = forced.get(symbol, 0) + quantity
            remaining[symbol] -= quantity
            reasons.setdefault(symbol, []).append("industry_cap")
            excess -= quantity * int(row.price_cents)
            if excess <= 0:
                break
        if excess > 0:
            raise ValueError("cannot repair industry cap for %s" % industry)

    for symbol, quantity in forced.items():
        if quantity > shares[symbol]:
            raise AssertionError("forced sale exceeds holdings: %s" % symbol)
        row = held_by_symbol.loc[symbol]
        if quantity > int(row.sellable_number):
            raise ValueError("risk-cap repair exceeds sellable shares: %s" % symbol)
    return forced, reasons


def _build_full_sell_plan(
    held: pd.DataFrame,
    sell_budget_cents: int,
    rules: IntradayRules,
    *,
    minimum_sell_value_cents: int = 0,
) -> Tuple[pd.DataFrame, int]:
    minimum_sell_value_cents = int(minimum_sell_value_cents)
    if not 0 <= minimum_sell_value_cents <= int(sell_budget_cents):
        raise ValueError(
            "minimum_sell_value_cents must be between zero and the sell budget"
        )
    forced, reasons = _required_industry_cap_sales(held, rules)
    by_symbol = held.set_index("symbol", drop=False)
    forced_value = sum(
        quantity * int(by_symbol.loc[symbol, "price_cents"])
        for symbol, quantity in forced.items()
    )
    if forced_value > int(sell_budget_cents):
        raise ValueError(
            "industry cap repair requires %.2f but sell budget is %.2f"
            % (forced_value / 100.0, int(sell_budget_cents) / 100.0)
        )

    quantities = dict(forced)
    remaining_budget = int(sell_budget_cents) - forced_value
    for row in _sell_sort(held).itertuples(index=False):
        symbol = str(row.symbol)
        already = quantities.get(symbol, 0)
        available = min(
            int(row.holding_number) - already,
            int(row.sellable_number) - already,
        )
        maximum_quantity = min(
            available,
            remaining_budget // int(row.price_cents),
        )
        quantity = rules.trading_units.largest_legal_sale(
            symbol,
            int(row.holding_number) - already,
            maximum_quantity,
        )
        if quantity <= 0:
            continue
        quantities[symbol] = already + quantity
        remaining_budget -= quantity * int(row.price_cents)

    sold_value = int(sell_budget_cents) - remaining_budget
    if sold_value < minimum_sell_value_cents:
        shortfall = minimum_sell_value_cents - sold_value
        for row in _sell_sort(held).itertuples(index=False):
            symbol = str(row.symbol)
            already = quantities.get(symbol, 0)
            available = min(
                int(row.holding_number) - already,
                int(row.sellable_number) - already,
            )
            if available <= 0:
                continue
            required_quantity = (
                shortfall + int(row.price_cents) - 1
            ) // int(row.price_cents)
            total_quantity = rules.trading_units.smallest_legal_sale(
                symbol,
                int(row.holding_number),
                already + required_quantity,
            )
            if total_quantity <= already or total_quantity - already > available:
                total_quantity = rules.trading_units.largest_legal_sale(
                    symbol,
                    int(row.holding_number),
                    already + available,
                )
            quantity = total_quantity - already
            if quantity <= 0:
                continue
            quantities[symbol] = already + quantity
            value = quantity * int(row.price_cents)
            sold_value += value
            remaining_budget -= value
            shortfall = max(0, minimum_sell_value_cents - sold_value)
            if shortfall == 0:
                break

    rows: List[Dict[str, object]] = []
    for symbol, quantity in quantities.items():
        row = by_symbol.loc[symbol]
        reason = reasons.get(symbol, [])
        if bool(pd.isna(row["rank"])):
            reason.append("missing_signal")
        elif bool(row["is_excluded"]):
            reason.append("excluded_rank")
        elif not reason:
            reason.append("exposure_reduction")
        rows.append(
            {
                "symbol": symbol,
                "side": "SELL",
                "order_number": int(quantity),
                "price_cents": int(row["price_cents"]),
                "rank": row["rank"],
                "industry": str(row["industry"]),
                "reason": "+".join(dict.fromkeys(reason)),
            }
        )
    result = pd.DataFrame(rows)
    if len(result):
        result["_forced"] = result["reason"].str.contains("_cap")
        result["_missing_rank"] = result["rank"].isna()
        result["_rank_sort"] = result["rank"].fillna(float("inf"))
        result = result.sort_values(
            ["_forced", "_missing_rank", "_rank_sort", "symbol"],
            ascending=[False, False, False, True],
            kind="mergesort",
        ).drop(columns=["_forced", "_missing_rank", "_rank_sort"])
        result = result.reset_index(drop=True)
    return result, int(remaining_budget)


def _shares_after_orders(
    opening: pd.DataFrame,
    sell_orders: pd.DataFrame,
    buy_orders: pd.DataFrame,
) -> Dict[str, int]:
    shares = opening.set_index("symbol")["holding_number"].astype(int).to_dict()
    for row in sell_orders.itertuples(index=False):
        shares[str(row.symbol)] -= int(row.order_number)
    for row in buy_orders.itertuples(index=False):
        shares[str(row.symbol)] = shares.get(str(row.symbol), 0) + int(
            row.order_number
        )
    return {symbol: quantity for symbol, quantity in shares.items() if quantity > 0}


def _industry_used(
    shares: Mapping[str, int], market_by_symbol: pd.DataFrame
) -> Dict[str, int]:
    used: Dict[str, int] = {}
    for symbol, quantity in shares.items():
        row = market_by_symbol.loc[symbol]
        industry = str(row["industry"])
        used[industry] = used.get(industry, 0) + quantity * int(row["price_cents"])
    return used


def _build_full_buy_plan(
    opening: pd.DataFrame,
    market: pd.DataFrame,
    sell_orders: pd.DataFrame,
    buy_budget_cents: int,
    rules: IntradayRules,
) -> Tuple[pd.DataFrame, int]:
    empty_buys = pd.DataFrame(
        columns=[
            "symbol",
            "side",
            "order_number",
            "price_cents",
            "rank",
            "industry",
            "reason",
        ]
    )
    shares = _shares_after_orders(opening, sell_orders, empty_buys)
    market_by_symbol = market.set_index("symbol", drop=False)
    industry_used = _industry_used(shares, market_by_symbol)
    sold_symbols = set(sell_orders["symbol"]) if len(sell_orders) else set()
    remaining_budget = int(buy_budget_cents)
    rows: List[Dict[str, object]] = []
    candidates = market.loc[market["buy_eligible"].eq(True)].sort_values(
        ["rank", "symbol"], ascending=[True, True], kind="mergesort"
    )
    for row in candidates.itertuples(index=False):
        symbol = str(row.symbol)
        if symbol in sold_symbols:
            continue
        price_cents = int(row.price_cents)
        current_shares = shares.get(symbol, 0)
        current_value = current_shares * price_cents
        industry = str(row.industry)
        room = min(
            remaining_budget,
            rules.security_cap_cents - current_value,
            rules.industry_cap_cents - industry_used.get(industry, 0),
        )
        quantity = rules.trading_units.floor_buy_quantity(
            symbol, max(0, int(room) // price_cents)
        )
        if quantity <= 0:
            continue
        value = quantity * price_cents
        shares[symbol] = current_shares + quantity
        industry_used[industry] = industry_used.get(industry, 0) + value
        remaining_budget -= value
        rows.append(
            {
                "symbol": symbol,
                "side": "BUY",
                "order_number": quantity,
                "price_cents": price_cents,
                "rank": int(row.rank),
                "industry": industry,
                "reason": "ranked_allocation",
            }
        )
        if remaining_budget <= 0:
            break
    return pd.DataFrame(rows, columns=empty_buys.columns), int(remaining_budget)


def _take_sell_prefix(
    full_orders: pd.DataFrame,
    budget_cents: int,
    rules: IntradayRules,
    *,
    minimum_sell_value_cents: int = 0,
) -> pd.DataFrame:
    rows: List[Dict[str, object]] = []
    remaining = int(budget_cents)
    for row in full_orders.itertuples(index=False):
        maximum_quantity = min(
            int(row.order_number),
            remaining // int(row.price_cents),
        )
        quantity = rules.trading_units.largest_legal_sale(
            str(row.symbol), int(row.order_number), maximum_quantity
        )
        if quantity <= 0:
            continue
        record = row._asdict()
        record["order_number"] = quantity
        rows.append(record)
        remaining -= record["order_number"] * int(row.price_cents)
    result = pd.DataFrame(rows, columns=full_orders.columns)
    sold_value = _order_value(result)
    minimum_sell_value_cents = int(minimum_sell_value_cents)
    if sold_value >= minimum_sell_value_cents:
        return result

    selected = (
        result.set_index("symbol")["order_number"].astype(int).to_dict()
        if len(result)
        else {}
    )
    shortfall = minimum_sell_value_cents - sold_value
    for row in full_orders.itertuples(index=False):
        symbol = str(row.symbol)
        already = selected.get(symbol, 0)
        available = int(row.order_number) - already
        if available <= 0:
            continue
        required_quantity = (
            shortfall + int(row.price_cents) - 1
        ) // int(row.price_cents)
        total_quantity = rules.trading_units.smallest_legal_sale(
            symbol, int(row.order_number), already + required_quantity
        )
        if total_quantity <= already:
            continue
        selected[symbol] = total_quantity
        extra = total_quantity - already
        sold_value += extra * int(row.price_cents)
        shortfall = max(0, minimum_sell_value_cents - sold_value)
        if shortfall == 0:
            break

    selected_rows: List[Dict[str, object]] = []
    for row in full_orders.itertuples(index=False):
        quantity = selected.get(str(row.symbol), 0)
        if quantity <= 0:
            continue
        record = row._asdict()
        record["order_number"] = quantity
        selected_rows.append(record)
    return pd.DataFrame(selected_rows, columns=full_orders.columns)


def _take_buy_prefix(
    opening: pd.DataFrame,
    phase1_sells: pd.DataFrame,
    full_buys: pd.DataFrame,
    budget_cents: int,
    market: pd.DataFrame,
    rules: IntradayRules,
) -> pd.DataFrame:
    empty = full_buys.iloc[0:0].copy()
    shares = _shares_after_orders(opening, phase1_sells, empty)
    by_symbol = market.set_index("symbol", drop=False)
    industry_used = _industry_used(shares, by_symbol)
    remaining = int(budget_cents)
    rows: List[Dict[str, object]] = []
    for row in full_buys.itertuples(index=False):
        symbol = str(row.symbol)
        price_cents = int(row.price_cents)
        current_shares = shares.get(symbol, 0)
        industry = str(row.industry)
        room = min(
            remaining,
            rules.security_cap_cents - current_shares * price_cents,
            rules.industry_cap_cents - industry_used.get(industry, 0),
        )
        maximum_quantity = min(
            int(row.order_number), max(0, int(room) // price_cents)
        )
        quantity = rules.trading_units.floor_buy_quantity(
            symbol, maximum_quantity
        )
        remainder = int(row.order_number) - quantity
        if 0 < remainder < rules.trading_units.minimum_order(symbol):
            if int(row.order_number) * price_cents <= int(room):
                quantity = int(row.order_number)
            else:
                quantity = 0
        if quantity <= 0:
            continue
        record = row._asdict()
        record["order_number"] = quantity
        rows.append(record)
        value = record["order_number"] * price_cents
        shares[symbol] = current_shares + record["order_number"]
        industry_used[industry] = industry_used.get(industry, 0) + value
        remaining -= value
    return pd.DataFrame(rows, columns=full_buys.columns)


def _orders_between(
    before: pd.DataFrame,
    after: pd.DataFrame,
    market: pd.DataFrame,
    date: str,
    stage: str,
    reasons: Optional[Mapping[Tuple[str, str], str]] = None,
) -> pd.DataFrame:
    before_map = before.set_index("symbol")["holding_number"].astype(int).to_dict()
    after_map = after.set_index("symbol")["holding_number"].astype(int).to_dict()
    by_symbol = market.set_index("symbol", drop=False)
    rows: List[Dict[str, object]] = []
    for symbol in sorted(set(before_map).union(after_map)):
        change = after_map.get(symbol, 0) - before_map.get(symbol, 0)
        if change == 0:
            continue
        side = "BUY" if change > 0 else "SELL"
        quantity = abs(int(change))
        row = by_symbol.loc[symbol]
        price_cents = int(row["price_cents"])
        rank = None if pd.isna(row["rank"]) else int(row["rank"])
        rows.append(
            {
                "symbol": symbol,
                "side": side,
                "order_number": quantity,
                "reference_price": price_cents / 100.0,
                "notional": quantity * price_cents / 100.0,
                "rank": rank,
                "industry": str(row["industry"]),
                "reason": (reasons or {}).get((symbol, side), "planned_rebalance"),
                "date": date,
                "stage": stage,
            }
        )
    result = pd.DataFrame(rows, columns=ORDER_COLUMNS)
    if len(result):
        sells = result.loc[result["side"].eq("SELL")].sort_values(
            ["rank", "symbol"],
            ascending=[False, True],
            na_position="first",
            kind="mergesort",
        )
        buys = result.loc[result["side"].eq("BUY")].sort_values(
            ["rank", "symbol"],
            ascending=[True, True],
            na_position="last",
            kind="mergesort",
        )
        result = pd.concat([sells, buys], ignore_index=True)
    return result.reset_index(drop=True)


def _state_from_shares(shares: Mapping[str, int]) -> pd.DataFrame:
    rows = [
        {"symbol": symbol, "holding_number": int(quantity)}
        for symbol, quantity in shares.items()
        if int(quantity) > 0
    ]
    return pd.DataFrame(rows, columns=["symbol", "holding_number"])


def apply_t_plus_one(
    before: pd.DataFrame, after: pd.DataFrame
) -> pd.DataFrame:
    required_before = {"symbol", "holding_number", "sellable_number"}
    required_after = {"symbol", "holding_number"}
    if not required_before.issubset(before.columns):
        raise ValueError("before state does not contain sellable quantities")
    if not required_after.issubset(after.columns):
        raise ValueError("after state is incomplete")
    before_holding = before.set_index("symbol")["holding_number"].astype(int).to_dict()
    before_sellable = before.set_index("symbol")["sellable_number"].astype(int).to_dict()
    after_holding = after.set_index("symbol")["holding_number"].astype(int).to_dict()
    rows = []
    for symbol in sorted(after_holding):
        sold = max(0, before_holding.get(symbol, 0) - after_holding[symbol])
        available = before_sellable.get(symbol, 0) - sold
        if available < 0:
            raise ValueError("planned sale exceeds sellable shares: %s" % symbol)
        available = min(available, after_holding[symbol])
        rows.append(
            {
                "symbol": symbol,
                "holding_number": after_holding[symbol],
                "sellable_number": available,
            }
        )
    return pd.DataFrame(
        rows, columns=["symbol", "holding_number", "sellable_number"]
    )


def _validate_target(
    state: pd.DataFrame,
    market: pd.DataFrame,
    rules: IntradayRules,
    label: str,
    *,
    security_cap_baseline: Optional[pd.DataFrame] = None,
    industry_cap_baseline: Optional[pd.DataFrame] = None,
    industry_cap_floor_cents: Optional[Mapping[str, int]] = None,
) -> None:
    if len(state) == 0:
        return
    invalid_quantity = [
        symbol
        for symbol, quantity in zip(state["symbol"], state["holding_number"])
        if not rules.trading_units.is_valid_position(symbol, int(quantity))
    ]
    if invalid_quantity:
        raise AssertionError(
            "%s violates board trading units: %s" % (label, invalid_quantity[:10])
        )
    joined = state.merge(
        market[["symbol", "price_cents", "industry"]],
        on="symbol",
        how="left",
        validate="one_to_one",
    )
    joined["value"] = joined["holding_number"] * joined["price_cents"].astype(int)
    over_security_cap = joined["value"].gt(rules.security_cap_cents)
    if security_cap_baseline is not None:
        baseline = security_cap_baseline.set_index("symbol")["holding_number"]
        baseline_shares = joined["symbol"].map(baseline).fillna(0).astype("int64")
        over_security_cap &= joined["holding_number"].gt(baseline_shares)
    if over_security_cap.any():
        symbols = joined.loc[over_security_cap, "symbol"]
        raise ValueError("%s exceeds the security cap: %s" % (label, symbols.tolist()[:10]))
    industry = joined.groupby("industry", dropna=False)["value"].sum()
    industry_limit = pd.Series(
        rules.industry_cap_cents,
        index=industry.index,
        dtype="int64",
    )
    if industry_cap_baseline is not None and len(industry_cap_baseline):
        baseline = industry_cap_baseline.merge(
            market[["symbol", "price_cents", "industry"]],
            on="symbol",
            how="left",
            validate="one_to_one",
        )
        baseline["value"] = (
            baseline["holding_number"] * baseline["price_cents"].astype(int)
        )
        baseline_value = baseline.groupby("industry", dropna=False)["value"].sum()
        industry_limit = industry_limit.combine(
            baseline_value.reindex(industry.index, fill_value=0), max
        )
    if industry_cap_floor_cents:
        configured_floor = pd.Series(
            {
                str(name): int(value)
                for name, value in industry_cap_floor_cents.items()
            },
            dtype="int64",
        )
        industry_limit = industry_limit.combine(
            configured_floor.reindex(industry.index, fill_value=0), max
        )
    over_industry_cap = industry.gt(industry_limit)
    if over_industry_cap.any():
        names = industry.loc[over_industry_cap].index.tolist()
        raise ValueError("%s exceeds the industry cap: %s" % (label, names[:10]))


def _inherited_security_cap_excess(
    held: pd.DataFrame, rules: IntradayRules
) -> List[str]:
    return sorted(
        held.loc[
            held["market_value_cents"].gt(rules.security_cap_cents), "symbol"
        ]
        .astype(str)
        .tolist()
    )


def _order_value(orders: pd.DataFrame) -> int:
    if len(orders) == 0:
        return 0
    return int((orders["order_number"] * orders["price_cents"]).sum())


def plan_opening_restore(
    opening: pd.DataFrame,
    market: pd.DataFrame,
    target_exposure: object,
    rules: IntradayRules,
    *,
    account_nominal_value_peak: Optional[object] = None,
    exposure_scale: object = Decimal(1),
    max_buy_peak_rate: Optional[object] = None,
    stage: str = "0930",
    sell_reason_override: Optional[str] = "opening_timing_exposure_reduction",
) -> OpeningRestorePlan:
    requested_exposure = _decimal(target_exposure, "target_exposure")
    scale = _decimal(exposure_scale, "exposure_scale")
    if not Decimal(0) <= requested_exposure <= Decimal(1):
        raise ValueError("target_exposure must be in [0, 1]")
    if not Decimal(0) < scale <= Decimal(1):
        raise ValueError("exposure_scale must be in (0, 1]")
    buy_cap_rate = (
        None
        if max_buy_peak_rate is None
        else _decimal(max_buy_peak_rate, "max_buy_peak_rate")
    )
    if buy_cap_rate is not None and not Decimal(0) < buy_cap_rate <= Decimal(1):
        raise ValueError("max_buy_peak_rate must be in (0, 1]")
    peak_value = (
        rules.capital_cents
        if account_nominal_value_peak is None
        else _money_cents(
            account_nominal_value_peak, "account_nominal_value_peak"
        )
    )
    scaled_timing_exposure = requested_exposure * scale
    stage = str(stage).strip()
    if not stage:
        raise ValueError("opening restore stage cannot be empty")

    held = _validate_opening(opening, market, rules)
    normalized_opening = held[
        ["symbol", "holding_number", "sellable_number"]
    ].copy()
    current_value = int(held["market_value_cents"].sum())
    target_value = _ratio_cents(peak_value, scaled_timing_exposure)
    requested_buy = max(0, target_value - current_value)
    opening_buy_cap = (
        requested_buy
        if buy_cap_rate is None
        else _ratio_cents(peak_value, buy_cap_rate)
    )
    capped_buy_budget = min(requested_buy, opening_buy_cap)
    maximum_value = _ratio_cents(peak_value, scale)
    requested_sell = max(0, current_value - target_value)
    empty_orders = pd.DataFrame(
        columns=[
            "symbol",
            "side",
            "order_number",
            "price_cents",
            "rank",
            "industry",
            "reason",
        ]
    )
    if requested_sell:
        sells, sell_residual = _build_full_sell_plan(
            held,
            requested_sell,
            rules,
            minimum_sell_value_cents=requested_sell,
        )
    else:
        sells = empty_orders.copy()
        sell_residual = 0
    buys, buy_residual = _build_full_buy_plan(
        normalized_opening,
        market,
        sells,
        capped_buy_budget,
        rules,
    )
    if len(buys):
        buys = buys.copy()
        buys["reason"] = "opening_multiplier_restore"
    if len(sells) and sell_reason_override is not None:
        sells = sells.copy()
        sells["reason"] = str(sell_reason_override)
    buy_value = _order_value(buys)
    sell_value = _order_value(sells)
    final_shares = _shares_after_orders(normalized_opening, sells, buys)
    final = _state_from_shares(final_shares)
    _validate_target(
        final,
        market,
        rules,
        "%s target" % stage,
        security_cap_baseline=normalized_opening,
    )
    final_sellable = apply_t_plus_one(normalized_opening, final)
    reason_map = {
        (str(row.symbol), str(row.side)): str(row.reason)
        for frame in (sells, buys)
        for row in frame.itertuples(index=False)
    }
    orders = _orders_between(
        normalized_opening,
        final,
        market,
        "",
        stage,
        reason_map,
    )
    invalid_orders = [
        str(row.symbol)
        for row in orders.itertuples(index=False)
        if not rules.trading_units.is_valid_order(
            str(row.symbol), int(row.order_number)
        )
    ]
    if invalid_orders:
        raise AssertionError(
            "%s orders violate board trading units: %s"
            % (stage, invalid_orders[:10])
        )

    warnings: List[str] = []
    target_exposure_shortfall = max(0, current_value - sell_value - target_value)
    if target_exposure_shortfall:
        warnings.append(
            "target_exposure_unreachable: sellability/whole-lot constraints leave "
            "the portfolio %.2f above its scaled timing target"
            % (target_exposure_shortfall / 100.0)
        )
    elif sell_residual < 0:
        # A whole-lot sale may deliberately cross below the cap.
        sell_residual = 0
    if buy_residual:
        warnings.append(
            "opening_restore_buy_shortfall: whole-lot/security/industry constraints "
            "leave %.2f of the capped opening buy budget unused"
            % (buy_residual / 100.0)
        )
    final_value = current_value + buy_value - sell_value
    unfilled_buy = max(0, requested_buy - buy_value)
    unfilled_due_to_cap = max(0, requested_buy - capped_buy_budget)
    unfilled_due_to_constraints = max(0, capped_buy_budget - buy_value)
    if not target_exposure_shortfall and final_value > target_value:
        raise AssertionError("opening plan exceeds its scaled timing target")
    inherited_security_cap_excess = _inherited_security_cap_excess(held, rules)
    metrics: Dict[str, object] = {
        "capital": rules.capital_cents / 100.0,
        "opening_value": current_value / 100.0,
        "opening_exposure": current_value / rules.capital_cents,
        "account_nominal_value_peak": peak_value / 100.0,
        "requested_timing_exposure": float(requested_exposure),
        "timing_exposure_scale": float(scale),
        "scaled_timing_exposure": float(scaled_timing_exposure),
        "maximum_portfolio_exposure": maximum_value / rules.capital_cents,
        "maximum_portfolio_value": maximum_value / 100.0,
        "restore_target_exposure": target_value / rules.capital_cents,
        "restore_target_value": target_value / 100.0,
        "requested_opening_sell": requested_sell / 100.0,
        "actual_opening_sell": sell_value / 100.0,
        "target_exposure_shortfall": target_exposure_shortfall / 100.0,
        "requested_opening_buy": requested_buy / 100.0,
        "requested_opening_buy_cents": requested_buy,
        "opening_buy_cap_basis": (
            None if buy_cap_rate is None else "account_nominal_value_peak"
        ),
        "opening_buy_cap_peak_rate": (
            None if buy_cap_rate is None else float(buy_cap_rate)
        ),
        "opening_buy_cap_value": opening_buy_cap / 100.0,
        "opening_buy_cap_cents": opening_buy_cap,
        "capped_opening_buy_budget": capped_buy_budget / 100.0,
        "capped_opening_buy_budget_cents": capped_buy_budget,
        "actual_opening_buy": buy_value / 100.0,
        "actual_opening_buy_cents": buy_value,
        "opening_buy_shortfall": buy_residual / 100.0,
        "unfilled_opening_buy": unfilled_buy / 100.0,
        "unfilled_opening_buy_cents": unfilled_buy,
        "unfilled_opening_buy_due_to_cap": unfilled_due_to_cap / 100.0,
        "unfilled_opening_buy_due_to_constraints": (
            unfilled_due_to_constraints / 100.0
        ),
        "final_value": final_value / 100.0,
        "final_exposure": final_value / rules.capital_cents,
        "target_already_met_or_exceeded": bool(current_value >= target_value),
        "inherited_security_cap_excess_count": len(inherited_security_cap_excess),
        "inherited_security_cap_excess_symbols": inherited_security_cap_excess,
    }
    return OpeningRestorePlan(
        opening=normalized_opening,
        final=final,
        final_sellable=final_sellable,
        orders=orders,
        market=market.copy(),
        metrics=metrics,
        warnings=warnings,
    )


def _plan_intraday_rebalance_for_direction(
    opening: pd.DataFrame,
    market: pd.DataFrame,
    target_exposure: object,
    rules: IntradayRules,
    *,
    net_direction: int,
    account_nominal_value_peak: Optional[object] = None,
    exposure_scale: object = Decimal(1),
    phase1_exposure_change_fraction: object = Decimal("0.60"),
    phase1_stage: str = "0936",
    phase2_stage: str = "1035",
) -> IntradayPlan:
    if net_direction not in (-1, 1):
        raise ValueError("net_direction must be -1 or 1")
    requested_exposure = _decimal(target_exposure, "target_exposure")
    scale = _decimal(exposure_scale, "exposure_scale")
    phase_fraction = _decimal(
        phase1_exposure_change_fraction,
        "phase1_exposure_change_fraction",
    )
    if not Decimal(0) <= requested_exposure <= Decimal(1):
        raise ValueError("target_exposure must be in [0, 1]")
    if not Decimal(0) < scale <= Decimal(1):
        raise ValueError("exposure_scale must be in (0, 1]")
    if not Decimal(0) <= phase_fraction <= Decimal(1):
        raise ValueError("phase1_exposure_change_fraction must be in [0, 1]")
    phase1_stage = str(phase1_stage).strip()
    phase2_stage = str(phase2_stage).strip()
    if not phase1_stage or not phase2_stage or phase1_stage == phase2_stage:
        raise ValueError("intraday phase stage names must be non-empty and distinct")
    market = _normalize_market_tradability(market)

    peak_value = (
        rules.capital_cents
        if account_nominal_value_peak is None
        else _money_cents(
            account_nominal_value_peak, "account_nominal_value_peak"
        )
    )
    held = _validate_opening(opening, market, rules)
    normalized_opening = held[
        ["symbol", "holding_number", "sellable_number"]
    ].copy()
    current_value = int(held["market_value_cents"].sum())
    sellable_value = int(
        (held["sellable_number"] * held["price_cents"]).sum()
    )
    locked_value = current_value - sellable_value
    scaled_timing_exposure = requested_exposure * scale
    target_value = _ratio_cents(peak_value, scaled_timing_exposure)
    maximum_value = _ratio_cents(peak_value, scale)
    tolerance_value = _ratio_cents(
        peak_value, rules.target_value_tolerance_peak_rate
    )
    target_lower_value = max(0, target_value - tolerance_value)
    target_upper_value = min(maximum_value, target_value + tolerance_value)

    step = rules.trading_units.quantity_step_shares
    opening_by_symbol = normalized_opening.set_index("symbol")
    held_symbols = set(normalized_opening["symbol"].astype(str))
    candidates = market.loc[
        market["price_cents"].notna()
        & market["industry"].notna()
        & market["industry_match_count"].eq(1)
    ].copy()
    candidates = candidates.loc[
        candidates["symbol"].astype(str).isin(held_symbols)
        | candidates["buy_eligible"].eq(True)
    ].copy()
    candidates["symbol"] = candidates["symbol"].astype(str)
    candidates = candidates.sort_values("symbol", kind="mergesort").reset_index(
        drop=True
    )

    rows: List[Dict[str, object]] = []
    for row in candidates.itertuples(index=False):
        symbol = str(row.symbol)
        price_cents = int(row.price_cents)
        opening_shares = (
            int(opening_by_symbol.loc[symbol, "holding_number"])
            if symbol in opening_by_symbol.index
            else 0
        )
        sellable_shares = (
            int(opening_by_symbol.loc[symbol, "sellable_number"])
            if symbol in opening_by_symbol.index
            else 0
        )
        if opening_shares % step or sellable_shares % step:
            raise ValueError(
                "opening holdings and sellable shares must align to quantity step: %s"
                % symbol
            )
        opening_lots = opening_shares // step
        sellable_lots = sellable_shares // step
        locked_lots = opening_lots - sellable_lots
        minimum_lots = rules.trading_units.minimum_position(symbol) // step
        cap_lots = rules.security_cap_cents // (price_cents * step)
        maximum_lots = max(opening_lots, cap_lots)
        buy_allowed = bool(row.buy_allowed)
        sell_allowed = bool(row.sell_allowed)
        if not bool(row.buy_eligible) or not buy_allowed:
            maximum_lots = opening_lots
        if opening_lots == 0 and maximum_lots < minimum_lots:
            continue
        rows.append(
            {
                "symbol": symbol,
                "lot_value_cents": price_cents * step,
                "minimum_lots": minimum_lots,
                "maximum_lots": maximum_lots,
                "opening_lots": opening_lots,
                "sellable_lots": sellable_lots,
                "locked_lots": locked_lots,
                "industry": str(row.industry),
                "rank": None if pd.isna(row.rank) else int(row.rank),
                "signal": None if pd.isna(row.signal) else float(row.signal),
                "is_excluded": bool(
                    pd.isna(row.rank) or bool(row.is_excluded)
                ),
                "buy_allowed": buy_allowed,
                "sell_allowed": sell_allowed,
                "tradability_state": str(row.tradability_state),
                "tradability_reason": str(row.tradability_reason),
            }
        )
    columns = [
        "symbol",
        "lot_value_cents",
        "minimum_lots",
        "maximum_lots",
        "opening_lots",
        "sellable_lots",
        "locked_lots",
        "industry",
        "rank",
        "signal",
        "is_excluded",
        "buy_allowed",
        "sell_allowed",
        "tradability_state",
        "tradability_reason",
    ]
    optimization = pd.DataFrame(rows, columns=columns)
    if len(optimization) == 0 and current_value:
        raise ValueError("no held security is available to the optimizer")

    symbols = optimization["symbol"].tolist()
    n = len(symbols)
    lot_values = optimization["lot_value_cents"].to_numpy(dtype="int64")
    normalized_lot_values = lot_values.astype(float) / peak_value
    opening_lots = optimization["opening_lots"].to_numpy(dtype="int64")
    locked_lots = optimization["locked_lots"].to_numpy(dtype="int64")

    finite_signals = [
        float(value)
        for value in optimization["signal"].tolist()
        if value is not None and np.isfinite(float(value))
    ]
    signal_scale = max([abs(value) for value in finite_signals] + [1.0])
    normalized_finite = [value / signal_scale for value in finite_signals]
    missing_utility = min(normalized_finite, default=0.0) - 1.0
    utility = np.array(
        [
            (
                missing_utility
                if value is None or not np.isfinite(float(value))
                else float(value) / signal_scale
            )
            for value in optimization["signal"].tolist()
        ],
        dtype=float,
    )

    def solve(
        *,
        variable_count: int,
        objective: np.ndarray,
        integrality: np.ndarray,
        lower_bounds: np.ndarray,
        upper_bounds: np.ndarray,
        base_constraints: List[
            Tuple[Mapping[int, float], float, float]
        ],
        extra_constraints: Optional[
            List[Tuple[Mapping[int, float], float, float]]
        ] = None,
    ):
        constraints = list(base_constraints)
        constraints.extend(extra_constraints or [])
        matrix_rows: List[int] = []
        matrix_columns: List[int] = []
        matrix_values: List[float] = []
        lowers: List[float] = []
        uppers: List[float] = []
        for row_number, (coefficients, lower, upper) in enumerate(constraints):
            for column, coefficient in coefficients.items():
                if coefficient:
                    matrix_rows.append(row_number)
                    matrix_columns.append(int(column))
                    matrix_values.append(float(coefficient))
            lowers.append(float(lower))
            uppers.append(float(upper))
        matrix = coo_matrix(
            (matrix_values, (matrix_rows, matrix_columns)),
            shape=(len(constraints), variable_count),
        ).tocsc()
        result = milp(
            objective,
            integrality=integrality,
            bounds=Bounds(lower_bounds, upper_bounds),
            constraints=LinearConstraint(matrix, lowers, uppers),
            options={"presolve": True, "mip_rel_gap": 0.0},
        )
        if result.status == 2:
            return None
        if not result.success or result.x is None:
            raise RuntimeError(
                "intraday portfolio optimization failed: %s" % result.message
            )
        return result

    # Final target model: holdings, replacement-side auxiliaries, target gap,
    # and two binaries only for STAR Market minimum-order disjunctions.
    star_indices = [
        index
        for index, symbol in enumerate(symbols)
        if rules.trading_units.minimum_order(symbol) > step
    ]
    replacement_start = n
    gap_index = 2 * n
    star_binary_start = gap_index + 1
    final_variable_count = star_binary_start + 2 * len(star_indices)
    final_lower = np.zeros(final_variable_count, dtype=float)
    final_upper = np.full(final_variable_count, np.inf, dtype=float)
    final_integrality = np.zeros(final_variable_count, dtype=np.uint8)
    final_constraints: List[Tuple[Mapping[int, float], float, float]] = []
    unavoidable_final_lots = np.zeros(n, dtype="int64")

    for index, row in enumerate(optimization.itertuples(index=False)):
        minimum_lots = int(row.minimum_lots)
        maximum_lots = int(row.maximum_lots)
        if int(row.opening_lots) > 0 and not bool(row.sell_allowed):
            final_lower[index] = int(row.opening_lots)
            final_upper[index] = int(row.opening_lots)
            final_integrality[index] = 1
            unavoidable_final_lots[index] = int(row.opening_lots)
        elif int(row.locked_lots) > 0:
            final_lower[index] = max(int(row.locked_lots), minimum_lots)
            final_upper[index] = maximum_lots
            final_integrality[index] = 1
            unavoidable_final_lots[index] = int(final_lower[index])
        else:
            final_lower[index] = minimum_lots
            final_upper[index] = maximum_lots
            final_integrality[index] = 3
        final_upper[replacement_start + index] = max(
            int(row.sellable_lots) if bool(row.sell_allowed) else 0,
            max(0, maximum_lots - int(row.opening_lots)),
        )

    for offset, index in enumerate(star_indices):
        row = optimization.iloc[index]
        minimum_change = (
            rules.trading_units.minimum_order(str(row["symbol"])) // step
        )
        maximum_buy = max(
            0, int(row["maximum_lots"]) - int(row["opening_lots"])
        )
        maximum_sell = (
            int(row["sellable_lots"])
            if bool(row["sell_allowed"])
            else 0
        )
        buy_binary = star_binary_start + 2 * offset
        sell_binary = buy_binary + 1
        final_upper[buy_binary] = 1
        final_upper[sell_binary] = 1
        final_integrality[buy_binary] = 1
        final_integrality[sell_binary] = 1
        final_constraints.extend(
            [
                (
                    {
                        index: 1,
                        buy_binary: -minimum_change,
                        sell_binary: maximum_sell,
                    },
                    int(row["opening_lots"]),
                    np.inf,
                ),
                (
                    {
                        index: 1,
                        buy_binary: -maximum_buy,
                        sell_binary: minimum_change,
                    },
                    -np.inf,
                    int(row["opening_lots"]),
                ),
                ({buy_binary: 1, sell_binary: 1}, -np.inf, 1),
            ]
        )

    industry_final_cap_cents: Dict[str, int] = {}
    for industry in sorted(set(optimization["industry"])):
        industry_coefficients = {
            index: normalized_lot_values[index]
            for index, value in enumerate(optimization["industry"])
            if str(value) == industry
        }
        industry_floor_cents = sum(
            int(unavoidable_final_lots[index]) * int(lot_values[index])
            for index, value in enumerate(optimization["industry"])
            if str(value) == industry
        )
        industry_final_cap_cents[str(industry)] = max(
            rules.industry_cap_cents,
            industry_floor_cents,
        )
        final_constraints.append(
            (
                industry_coefficients,
                -np.inf,
                industry_final_cap_cents[str(industry)] / peak_value,
            )
        )

    final_value_coefficients = {
        index: normalized_lot_values[index] for index in range(n)
    }
    opening_ratio = current_value / peak_value
    theoretical_delta = target_value - current_value
    replacement_limit = (
        2 * rules.max_stage_turnover_cents / peak_value
    )
    replacement_coefficients = {
        replacement_start + index: normalized_lot_values[index]
        for index in range(n)
    }
    if net_direction > 0:
        for index in range(n):
            final_constraints.append(
                (
                    {replacement_start + index: 1, index: 1},
                    opening_lots[index],
                    np.inf,
                )
            )
        final_constraints.append(
            (final_value_coefficients, opening_ratio, np.inf)
        )
    else:
        for index in range(n):
            final_constraints.append(
                (
                    {replacement_start + index: 1, index: -1},
                    -opening_lots[index],
                    np.inf,
                )
            )
        final_constraints.append(
            (final_value_coefficients, -np.inf, opening_ratio)
        )
    final_constraints.append(
        (replacement_coefficients, -np.inf, replacement_limit)
    )

    target_ratio = target_value / peak_value
    final_constraints.extend(
        [
            (
                {**final_value_coefficients, gap_index: -1},
                -np.inf,
                target_ratio,
            ),
            (
                {
                    **{
                        column: -coefficient
                        for column, coefficient in final_value_coefficients.items()
                    },
                    gap_index: -1,
                },
                -np.inf,
                -target_ratio,
            ),
        ]
    )
    signal_objective = np.zeros(final_variable_count, dtype=float)
    signal_objective[:n] = -utility * normalized_lot_values
    gap_objective = np.zeros(final_variable_count, dtype=float)
    gap_objective[gap_index] = 1
    target_band_constraint = (
        {index: float(lot_values[index]) for index in range(n)},
        target_lower_value,
        target_upper_value,
    )
    final_result = solve(
        variable_count=final_variable_count,
        objective=signal_objective,
        integrality=final_integrality,
        lower_bounds=final_lower,
        upper_bounds=final_upper,
        base_constraints=final_constraints,
        extra_constraints=[target_band_constraint],
    )
    target_band_feasible = final_result is not None
    final_extra_constraints: List[
        Tuple[Mapping[int, float], float, float]
    ] = [target_band_constraint]
    if not target_band_feasible:
        gap_result = solve(
            variable_count=final_variable_count,
            objective=gap_objective,
            integrality=final_integrality,
            lower_bounds=final_lower,
            upper_bounds=final_upper,
            base_constraints=final_constraints,
        )
        if gap_result is None:
            raise _DirectionInfeasible(
                "no feasible final portfolio satisfies security, industry, "
                "whole-lot, replacement-turnover, and T+1 constraints"
            )
        gap_lots = np.rint(gap_result.x[:n]).astype("int64")
        gap_value = abs(int(np.dot(gap_lots, lot_values)) - target_value)
        final_extra_constraints = [
            (
                final_value_coefficients,
                max(0, target_value - gap_value) / peak_value,
                (target_value + gap_value) / peak_value,
            )
        ]
        final_result = solve(
            variable_count=final_variable_count,
            objective=signal_objective,
            integrality=final_integrality,
            lower_bounds=final_lower,
            upper_bounds=final_upper,
            base_constraints=final_constraints,
            extra_constraints=final_extra_constraints,
        )
        if final_result is None:
            raise AssertionError("minimum target-gap portfolio was lost")

    final_lots = np.rint(final_result.x[:n]).astype("int64")
    if np.max(np.abs(final_result.x[:n] - final_lots), initial=0) > 1e-5:
        raise AssertionError("MILP returned non-integral final holdings")
    final_value = int(np.dot(final_lots, lot_values))
    full_buy_lots = np.maximum(final_lots - opening_lots, 0)
    full_sell_lots = np.maximum(opening_lots - final_lots, 0)
    full_buy_value = int(np.dot(full_buy_lots, lot_values))
    full_sell_value = int(np.dot(full_sell_lots, lot_values))
    actual_delta = final_value - current_value
    if full_buy_value - full_sell_value != actual_delta:
        raise AssertionError("final target trades do not reconcile")

    # Phase model: the final target is fixed. Intermediate holdings may only
    # move from opening toward final, so no phase can reverse a prior trade.
    changed_indices = [
        index for index in range(n) if final_lots[index] != opening_lots[index]
    ]
    phase_count = len(changed_indices)
    phase_star_indices = [
        local_index
        for local_index, index in enumerate(changed_indices)
        if rules.trading_units.minimum_order(symbols[index]) > step
    ]
    phase_binary_start = phase_count
    phase_variable_count = phase_binary_start + 2 * len(phase_star_indices)
    phase_lower = np.zeros(phase_variable_count, dtype=float)
    phase_upper = np.zeros(phase_variable_count, dtype=float)
    phase_integrality = np.zeros(phase_variable_count, dtype=np.uint8)
    phase_constraints: List[Tuple[Mapping[int, float], float, float]] = []
    local_lot_values = np.array(
        [lot_values[index] for index in changed_indices], dtype="int64"
    )

    for local_index, index in enumerate(changed_indices):
        low = min(opening_lots[index], final_lots[index])
        high = max(opening_lots[index], final_lots[index])
        minimum_position = (
            rules.trading_units.minimum_position(symbols[index]) // step
        )
        if low == 0:
            phase_lower[local_index] = minimum_position
            phase_integrality[local_index] = 3
        else:
            phase_lower[local_index] = low
            phase_integrality[local_index] = 1
        phase_upper[local_index] = high

    for offset, local_index in enumerate(phase_star_indices):
        index = changed_indices[local_index]
        opening_quantity = int(opening_lots[index])
        final_quantity = int(final_lots[index])
        total_change = abs(final_quantity - opening_quantity)
        minimum_change = (
            rules.trading_units.minimum_order(symbols[index]) // step
        )
        first_active = phase_binary_start + 2 * offset
        second_active = first_active + 1
        phase_upper[first_active] = 1
        phase_upper[second_active] = 1
        phase_integrality[first_active] = 1
        phase_integrality[second_active] = 1
        if final_quantity > opening_quantity:
            phase_constraints.extend(
                [
                    (
                        {local_index: 1, first_active: -minimum_change},
                        opening_quantity,
                        np.inf,
                    ),
                    (
                        {local_index: 1, first_active: -total_change},
                        -np.inf,
                        opening_quantity,
                    ),
                    (
                        {local_index: -1, second_active: -minimum_change},
                        -final_quantity,
                        np.inf,
                    ),
                    (
                        {local_index: -1, second_active: -total_change},
                        -np.inf,
                        -final_quantity,
                    ),
                ]
            )
        else:
            phase_constraints.extend(
                [
                    (
                        {local_index: -1, first_active: -minimum_change},
                        -opening_quantity,
                        np.inf,
                    ),
                    (
                        {local_index: -1, first_active: -total_change},
                        -np.inf,
                        -opening_quantity,
                    ),
                    (
                        {local_index: 1, second_active: -minimum_change},
                        final_quantity,
                        np.inf,
                    ),
                    (
                        {local_index: 1, second_active: -total_change},
                        -np.inf,
                        final_quantity,
                    ),
                ]
            )

    stage_cap = rules.max_stage_turnover_cents
    phase1_buy_coefficients: Dict[int, float] = {}
    phase1_sell_coefficients: Dict[int, float] = {}
    for local_index, index in enumerate(changed_indices):
        if final_lots[index] > opening_lots[index]:
            phase1_buy_coefficients[local_index] = local_lot_values[local_index]
        else:
            phase1_sell_coefficients[local_index] = -local_lot_values[local_index]
    phase1_buy_constant = -sum(
        opening_lots[index] * lot_values[index]
        for index in changed_indices
        if final_lots[index] > opening_lots[index]
    )
    phase1_sell_constant = sum(
        opening_lots[index] * lot_values[index]
        for index in changed_indices
        if final_lots[index] < opening_lots[index]
    )
    total_replacement_value = (
        full_sell_value if actual_delta >= 0 else full_buy_value
    )
    lower_replacement = max(0, total_replacement_value - stage_cap)
    upper_replacement = min(stage_cap, total_replacement_value)
    if actual_delta >= 0:
        phase_constraints.append(
            (
                phase1_sell_coefficients,
                lower_replacement - phase1_sell_constant,
                upper_replacement - phase1_sell_constant,
            )
        )
    if actual_delta <= 0:
        phase_constraints.append(
            (
                phase1_buy_coefficients,
                lower_replacement - phase1_buy_constant,
                upper_replacement - phase1_buy_constant,
            )
        )

    phase1_value_coefficients = {
        local_index: float(local_lot_values[local_index])
        for local_index in range(phase_count)
    }
    unchanged_value = sum(
        opening_lots[index] * lot_values[index]
        for index in range(n)
        if index not in set(changed_indices)
    )
    changed_index_lookup = {
        global_index: local_index
        for local_index, global_index in enumerate(changed_indices)
    }
    for industry in sorted(set(optimization["industry"])):
        members = [
            index
            for index, value in enumerate(optimization["industry"])
            if str(value) == industry
        ]
        opening_industry_value = sum(
            opening_lots[index] * lot_values[index] for index in members
        )
        unchanged_industry_value = sum(
            opening_lots[index] * lot_values[index]
            for index in members
            if index not in changed_index_lookup
        )
        phase_industry_coefficients = {
            changed_index_lookup[index]: float(lot_values[index])
            for index in members
            if index in changed_index_lookup
        }
        if phase_industry_coefficients:
            phase_constraints.append(
                (
                    phase_industry_coefficients,
                    -np.inf,
                    max(opening_industry_value, rules.industry_cap_cents)
                    - unchanged_industry_value,
                )
            )
    ideal_phase1_delta = _ratio_cents(abs(actual_delta), phase_fraction)
    phase_objective = np.zeros(phase_variable_count, dtype=float)
    if actual_delta > 0:
        phase_constraints.append(
            (
                phase1_value_coefficients,
                current_value - unchanged_value,
                current_value + ideal_phase1_delta - unchanged_value,
            )
        )
        phase_objective[:phase_count] = (
            -local_lot_values.astype(float) / peak_value
        )
    elif actual_delta < 0:
        phase_constraints.append(
            (
                phase1_value_coefficients,
                current_value - ideal_phase1_delta - unchanged_value,
                current_value - unchanged_value,
            )
        )
        phase_objective[:phase_count] = (
            local_lot_values.astype(float) / peak_value
        )
    else:
        phase_constraints.append(
            (
                phase1_value_coefficients,
                current_value - unchanged_value,
                current_value - unchanged_value,
            )
        )

    def solve_joint_stage_feasible() -> Tuple[np.ndarray, np.ndarray, bool, int, int]:
        final_start = 0
        intermediate_start = n
        direction_start = 2 * n
        replacement1_start = 3 * n
        replacement2_start = 4 * n
        joint_gap_index = 5 * n
        joint_star_start = joint_gap_index + 1
        joint_variable_count = joint_star_start + 4 * len(star_indices)
        joint_lower = np.zeros(joint_variable_count, dtype=float)
        joint_upper = np.full(joint_variable_count, np.inf, dtype=float)
        joint_integrality = np.zeros(joint_variable_count, dtype=np.uint8)
        joint_constraints: List[
            Tuple[Mapping[int, float], float, float]
        ] = []

        for index, row in enumerate(optimization.itertuples(index=False)):
            minimum_lots = int(row.minimum_lots)
            maximum_lots = int(row.maximum_lots)
            frozen = int(row.opening_lots) > 0 and not bool(row.sell_allowed)
            minimum_final_lots = (
                int(row.opening_lots)
                if frozen
                else (
                    max(int(row.locked_lots), minimum_lots)
                    if int(row.locked_lots) > 0
                    else minimum_lots
                )
            )
            for start in (final_start, intermediate_start):
                joint_lower[start + index] = minimum_final_lots
                joint_upper[start + index] = (
                    int(row.opening_lots) if frozen else maximum_lots
                )
                joint_integrality[start + index] = (
                    1 if frozen or int(row.locked_lots) > 0 else 3
                )
            joint_upper[direction_start + index] = 1
            joint_integrality[direction_start + index] = 1
            maximum_change = max(
                int(row.sellable_lots) if bool(row.sell_allowed) else 0,
                max(0, maximum_lots - int(row.opening_lots)),
            )
            joint_upper[replacement1_start + index] = maximum_change
            joint_upper[replacement2_start + index] = maximum_change

            opening_quantity = int(row.opening_lots)
            maximum_buy = max(0, maximum_lots - opening_quantity)
            maximum_sell = (
                int(row.sellable_lots) if bool(row.sell_allowed) else 0
            )
            joint_constraints.extend(
                [
                    (
                        {
                            intermediate_start + index: 1,
                            direction_start + index: -maximum_buy,
                        },
                        -np.inf,
                        opening_quantity,
                    ),
                    (
                        {
                            intermediate_start + index: -1,
                            direction_start + index: maximum_sell,
                        },
                        -np.inf,
                        maximum_sell - opening_quantity,
                    ),
                    (
                        {
                            final_start + index: 1,
                            intermediate_start + index: -1,
                            direction_start + index: -maximum_buy,
                        },
                        -np.inf,
                        0,
                    ),
                    (
                        {
                            final_start + index: -1,
                            intermediate_start + index: 1,
                            direction_start + index: maximum_sell,
                        },
                        -np.inf,
                        maximum_sell,
                    ),
                ]
            )

        for offset, index in enumerate(star_indices):
            row = optimization.iloc[index]
            minimum_change = (
                rules.trading_units.minimum_order(str(row["symbol"])) // step
            )
            maximum_buy = max(
                0,
                int(row["maximum_lots"])
                - int(row["opening_lots"]),
            )
            maximum_sell = (
                int(row["sellable_lots"])
                if bool(row["sell_allowed"])
                else 0
            )
            buy1 = joint_star_start + 4 * offset
            sell1 = buy1 + 1
            buy2 = buy1 + 2
            sell2 = buy1 + 3
            for binary in (buy1, sell1, buy2, sell2):
                joint_upper[binary] = 1
                joint_integrality[binary] = 1
            opening_quantity = int(row["opening_lots"])
            for buy, sell, left, right, constant in (
                (
                    buy1,
                    sell1,
                    None,
                    intermediate_start + index,
                    opening_quantity,
                ),
                (
                    buy2,
                    sell2,
                    intermediate_start + index,
                    final_start + index,
                    0,
                ),
            ):
                difference: Dict[int, float] = {right: 1}
                if left is not None:
                    difference[left] = -1
                joint_constraints.extend(
                    [
                        (
                            {
                                **difference,
                                buy: -minimum_change,
                                sell: maximum_sell,
                            },
                            constant,
                            np.inf,
                        ),
                        (
                            {
                                **difference,
                                buy: -maximum_buy,
                                sell: minimum_change,
                            },
                            -np.inf,
                            constant,
                        ),
                        ({buy: 1, sell: 1}, -np.inf, 1),
                    ]
                )

        for industry in sorted(set(optimization["industry"])):
            members = [
                index
                for index, value in enumerate(optimization["industry"])
                if str(value) == industry
            ]
            joint_constraints.extend(
                [
                    (
                        {
                            final_start + index: normalized_lot_values[index]
                            for index in members
                        },
                        -np.inf,
                        industry_final_cap_cents[str(industry)] / peak_value,
                    ),
                    (
                        {
                            intermediate_start + index: normalized_lot_values[index]
                            for index in members
                        },
                        -np.inf,
                        max(
                            int(
                                held.loc[
                                    held["industry"].eq(industry),
                                    "market_value_cents",
                                ].sum()
                            ),
                            rules.industry_cap_cents,
                        )
                        / peak_value,
                    ),
                ]
            )

        final_value_expression = {
            final_start + index: normalized_lot_values[index]
            for index in range(n)
        }
        intermediate_value_expression = {
            intermediate_start + index: normalized_lot_values[index]
            for index in range(n)
        }
        phase2_delta_expression: Dict[int, float] = {}
        for index in range(n):
            phase2_delta_expression[final_start + index] = (
                normalized_lot_values[index]
            )
            phase2_delta_expression[intermediate_start + index] = (
                -normalized_lot_values[index]
            )

        if net_direction > 0:
            for index in range(n):
                joint_constraints.extend(
                    [
                        (
                            {
                                replacement1_start + index: 1,
                                intermediate_start + index: 1,
                            },
                            opening_lots[index],
                            np.inf,
                        ),
                        (
                            {
                                replacement2_start + index: 1,
                                intermediate_start + index: -1,
                                final_start + index: 1,
                            },
                            0,
                            np.inf,
                        ),
                    ]
                )
            joint_constraints.extend(
                [
                    (final_value_expression, opening_ratio, np.inf),
                    (intermediate_value_expression, opening_ratio, np.inf),
                    (phase2_delta_expression, 0, np.inf),
                ]
            )
            split_expression = {}
            for index in range(n):
                split_expression[intermediate_start + index] = (
                    normalized_lot_values[index]
                )
                split_expression[final_start + index] = (
                    -float(phase_fraction) * normalized_lot_values[index]
                )
            joint_constraints.append(
                (
                    split_expression,
                    -np.inf,
                    (1.0 - float(phase_fraction)) * opening_ratio,
                )
            )
        else:
            for index in range(n):
                joint_constraints.extend(
                    [
                        (
                            {
                                replacement1_start + index: 1,
                                intermediate_start + index: -1,
                            },
                            -opening_lots[index],
                            np.inf,
                        ),
                        (
                            {
                                replacement2_start + index: 1,
                                intermediate_start + index: 1,
                                final_start + index: -1,
                            },
                            0,
                            np.inf,
                        ),
                    ]
                )
            joint_constraints.extend(
                [
                    (final_value_expression, -np.inf, opening_ratio),
                    (intermediate_value_expression, -np.inf, opening_ratio),
                    (phase2_delta_expression, -np.inf, 0),
                ]
            )
            split_expression = {}
            for index in range(n):
                split_expression[intermediate_start + index] = (
                    -normalized_lot_values[index]
                )
                split_expression[final_start + index] = (
                    float(phase_fraction) * normalized_lot_values[index]
                )
            joint_constraints.append(
                (
                    split_expression,
                    -np.inf,
                    -(1.0 - float(phase_fraction)) * opening_ratio,
                )
            )
        for replacement_start in (
            replacement1_start,
            replacement2_start,
        ):
            joint_constraints.append(
                (
                    {
                        replacement_start + index: normalized_lot_values[index]
                        for index in range(n)
                    },
                    -np.inf,
                    rules.max_stage_turnover_cents / peak_value,
                )
            )

        joint_constraints.extend(
            [
                (
                    {**final_value_expression, joint_gap_index: -1},
                    -np.inf,
                    target_ratio,
                ),
                (
                    {
                        **{
                            column: -coefficient
                            for column, coefficient in final_value_expression.items()
                        },
                        joint_gap_index: -1,
                    },
                    -np.inf,
                    -target_ratio,
                ),
            ]
        )
        joint_signal_objective = np.zeros(joint_variable_count, dtype=float)
        joint_signal_objective[:n] = -utility * normalized_lot_values
        joint_gap_objective = np.zeros(joint_variable_count, dtype=float)
        joint_gap_objective[joint_gap_index] = 1
        joint_band = (
            {
                final_start + index: float(lot_values[index])
                for index in range(n)
            },
            target_lower_value,
            target_upper_value,
        )
        joint_result = solve(
            variable_count=joint_variable_count,
            objective=joint_signal_objective,
            integrality=joint_integrality,
            lower_bounds=joint_lower,
            upper_bounds=joint_upper,
            base_constraints=joint_constraints,
            extra_constraints=[joint_band],
        )
        joint_band_feasible = joint_result is not None
        joint_extra = [joint_band]
        if not joint_band_feasible:
            joint_gap_result = solve(
                variable_count=joint_variable_count,
                objective=joint_gap_objective,
                integrality=joint_integrality,
                lower_bounds=joint_lower,
                upper_bounds=joint_upper,
                base_constraints=joint_constraints,
            )
            if joint_gap_result is None:
                raise _DirectionInfeasible(
                    "no stage-feasible portfolio satisfies security, industry, "
                    "whole-lot, per-stage turnover, and T+1 constraints"
                )
            gap_lots = np.rint(joint_gap_result.x[:n]).astype("int64")
            gap_value = abs(int(np.dot(gap_lots, lot_values)) - target_value)
            joint_extra = [
                (
                    final_value_expression,
                    max(0, target_value - gap_value) / peak_value,
                    (target_value + gap_value) / peak_value,
                )
            ]
            joint_result = solve(
                variable_count=joint_variable_count,
                objective=joint_signal_objective,
                integrality=joint_integrality,
                lower_bounds=joint_lower,
                upper_bounds=joint_upper,
                base_constraints=joint_constraints,
                extra_constraints=joint_extra,
            )
            if joint_result is None:
                raise AssertionError("minimum-gap stage-feasible portfolio was lost")

        joint_signal_value = float(
            np.dot(joint_signal_objective, joint_result.x)
        )
        joint_extra.append(
            (
                {
                    index: float(coefficient)
                    for index, coefficient in enumerate(joint_signal_objective)
                    if coefficient
                },
                -np.inf,
                joint_signal_value
                + max(1e-8, abs(joint_signal_value) * 1e-8),
            )
        )
        joint_phase_objective = np.zeros(joint_variable_count, dtype=float)
        if net_direction > 0:
            joint_phase_objective[
                intermediate_start : intermediate_start + n
            ] = -normalized_lot_values
        else:
            joint_phase_objective[
                intermediate_start : intermediate_start + n
            ] = normalized_lot_values
        joint_result = solve(
            variable_count=joint_variable_count,
            objective=joint_phase_objective,
            integrality=joint_integrality,
            lower_bounds=joint_lower,
            upper_bounds=joint_upper,
            base_constraints=joint_constraints,
            extra_constraints=joint_extra,
        )
        if joint_result is None:
            raise AssertionError("stage-feasible signal-optimal portfolio was lost")
        joint_final = np.rint(joint_result.x[:n]).astype("int64")
        joint_intermediate = np.rint(
            joint_result.x[intermediate_start : intermediate_start + n]
        ).astype("int64")
        return (
            joint_final,
            joint_intermediate,
            joint_band_feasible,
            joint_variable_count,
            len(joint_constraints),
        )

    joint_fallback_used = False
    joint_variable_count = 0
    joint_constraint_count = 0
    if phase_count:
        phase_result = solve(
            variable_count=phase_variable_count,
            objective=phase_objective,
            integrality=phase_integrality,
            lower_bounds=phase_lower,
            upper_bounds=phase_upper,
            base_constraints=phase_constraints,
        )
        if phase_result is None:
            (
                final_lots,
                phase1_lots,
                target_band_feasible,
                joint_variable_count,
                joint_constraint_count,
            ) = solve_joint_stage_feasible()
            joint_fallback_used = True
        else:
            local_phase1_lots = np.rint(
                phase_result.x[:phase_count]
            ).astype("int64")
            if np.max(
                np.abs(phase_result.x[:phase_count] - local_phase1_lots),
                initial=0,
            ) > 1e-5:
                raise AssertionError("MILP returned non-integral phase holdings")
            phase1_lots = opening_lots.copy()
            for local_index, index in enumerate(changed_indices):
                phase1_lots[index] = local_phase1_lots[local_index]
    else:
        phase1_lots = opening_lots.copy()

    final_value = int(np.dot(final_lots, lot_values))
    full_buy_lots = np.maximum(final_lots - opening_lots, 0)
    full_sell_lots = np.maximum(opening_lots - final_lots, 0)
    full_buy_value = int(np.dot(full_buy_lots, lot_values))
    full_sell_value = int(np.dot(full_sell_lots, lot_values))
    actual_delta = final_value - current_value
    ideal_phase1_delta = _ratio_cents(abs(actual_delta), phase_fraction)

    phase1 = _state_from_shares(
        {
            symbol: int(quantity * step)
            for symbol, quantity in zip(symbols, phase1_lots)
        }
    )
    final = _state_from_shares(
        {
            symbol: int(quantity * step)
            for symbol, quantity in zip(symbols, final_lots)
        }
    )
    _validate_target(
        phase1,
        market,
        rules,
        "%s target" % phase1_stage,
        security_cap_baseline=normalized_opening,
        industry_cap_baseline=normalized_opening,
    )
    _validate_target(
        final,
        market,
        rules,
        "%s target" % phase2_stage,
        security_cap_baseline=normalized_opening,
        industry_cap_floor_cents=industry_final_cap_cents,
    )
    phase1_sellable = apply_t_plus_one(normalized_opening, phase1)
    final_sellable = apply_t_plus_one(phase1_sellable, final)

    market_by_symbol = market.set_index("symbol", drop=False)

    def build_reason_map(
        before: pd.DataFrame,
        after: pd.DataFrame,
    ) -> Dict[Tuple[str, str], str]:
        before_map = (
            before.set_index("symbol")["holding_number"].astype(int).to_dict()
            if len(before)
            else {}
        )
        after_map = (
            after.set_index("symbol")["holding_number"].astype(int).to_dict()
            if len(after)
            else {}
        )
        reasons: Dict[Tuple[str, str], str] = {}
        for symbol in set(before_map).union(after_map):
            change = after_map.get(symbol, 0) - before_map.get(symbol, 0)
            if change == 0:
                continue
            side = "BUY" if change > 0 else "SELL"
            row = market_by_symbol.loc[symbol]
            if side == "SELL" and str(row["tradability_state"]) == "LIMIT_DOWN":
                reason = "limit_down_normal_sell"
            elif side == "SELL" and (
                pd.isna(row["rank"]) or bool(row["is_excluded"])
            ):
                reason = "signal_exit"
            elif side == "SELL" and actual_delta < 0:
                reason = "timing_reduction_and_signal"
            elif side == "BUY" and actual_delta > 0:
                reason = "timing_increase_and_signal"
            else:
                reason = "signal_optimized_rebalance"
            reasons[(symbol, side)] = reason
        return reasons

    phase1_orders = _orders_between(
        normalized_opening,
        phase1,
        market,
        "",
        phase1_stage,
        build_reason_map(normalized_opening, phase1),
    )
    phase2_orders = _orders_between(
        phase1,
        final,
        market,
        "",
        phase2_stage,
        build_reason_map(phase1, final),
    )
    permissions = optimization.set_index("symbol")
    for label, orders in (
        (phase1_stage, phase1_orders),
        (phase2_stage, phase2_orders),
    ):
        invalid_orders = [
            str(row.symbol)
            for row in orders.itertuples(index=False)
            if not rules.trading_units.is_valid_order(
                str(row.symbol), int(row.order_number)
            )
        ]
        if invalid_orders:
            raise AssertionError(
                "%s orders violate board trading units: %s"
                % (label, invalid_orders[:10])
            )
        prohibited_orders = []
        for row in orders.itertuples(index=False):
            symbol = str(row.symbol)
            if symbol not in permissions.index:
                continue
            allowed = (
                bool(permissions.loc[symbol, "buy_allowed"])
                if str(row.side) == "BUY"
                else bool(permissions.loc[symbol, "sell_allowed"])
            )
            if not allowed:
                prohibited_orders.append("%s:%s" % (symbol, row.side))
        if prohibited_orders:
            raise AssertionError(
                "%s orders violate market-state permissions: %s"
                % (label, prohibited_orders[:10])
            )

    def side_value(orders: pd.DataFrame, side: str) -> int:
        selected = orders.loc[orders["side"].eq(side)]
        if len(selected) == 0:
            return 0
        price_by_symbol = market_by_symbol["price_cents"].astype(int).to_dict()
        return sum(
            int(row.order_number) * price_by_symbol[str(row.symbol)]
            for row in selected.itertuples(index=False)
        )

    phase1_sell_value = side_value(phase1_orders, "SELL")
    phase1_buy_value = side_value(phase1_orders, "BUY")
    phase2_sell_value = side_value(phase2_orders, "SELL")
    phase2_buy_value = side_value(phase2_orders, "BUY")
    phase1_value = current_value + phase1_buy_value - phase1_sell_value
    reconciled_final_value = (
        phase1_value + phase2_buy_value - phase2_sell_value
    )
    if reconciled_final_value != final_value:
        raise AssertionError("two-stage orders do not reconcile to final target")
    actual_phase1_delta = phase1_value - current_value
    if actual_delta > 0:
        if not 0 <= actual_phase1_delta <= ideal_phase1_delta:
            raise AssertionError("phase-1 increase exceeds its configured share")
        if (
            phase1_sell_value > stage_cap
            or phase2_sell_value > stage_cap
        ):
            raise AssertionError("net-buy replacement sell exceeds a stage cap")
    elif actual_delta < 0:
        if not -ideal_phase1_delta <= actual_phase1_delta <= 0:
            raise AssertionError("phase-1 reduction exceeds its configured share")
        if phase1_buy_value > stage_cap or phase2_buy_value > stage_cap:
            raise AssertionError("net-sell replacement buy exceeds a stage cap")
    elif actual_phase1_delta != 0:
        raise AssertionError("flat exposure path does not reconcile")

    final_target_gap = abs(final_value - target_value)
    final_within_tolerance = (
        target_lower_value <= final_value <= target_upper_value
    )
    if target_band_feasible and not final_within_tolerance:
        raise AssertionError(
            "optimized target escaped its feasible tolerance band: final=%d, "
            "lower=%d, upper=%d" % (
                final_value,
                target_lower_value,
                target_upper_value,
            )
        )

    final_by_symbol = final.merge(
        market[
            [
                "symbol",
                "price_cents",
                "signal",
                "rank",
                "is_excluded",
                "tradability_state",
                "tradability_reason",
            ]
        ],
        on="symbol",
        how="left",
        validate="one_to_one",
    )
    final_by_symbol["value"] = (
        final_by_symbol["holding_number"]
        * final_by_symbol["price_cents"].astype(int)
    )
    residual_excluded = final_by_symbol.loc[
        final_by_symbol["rank"].isna()
        | final_by_symbol["is_excluded"].fillna(True).astype(bool)
    ].copy()
    residual_excluded["_missing_rank"] = residual_excluded["rank"].isna()
    residual_excluded = residual_excluded.sort_values(
        ["_missing_rank", "rank", "symbol"],
        ascending=[False, False, True],
        na_position="first",
        kind="mergesort",
    ).drop(columns="_missing_rank")
    residual_excluded_value = int(residual_excluded["value"].sum())
    final_sellable_map = (
        final_sellable.set_index("symbol")["sellable_number"].astype(int).to_dict()
        if len(final_sellable)
        else {}
    )
    pending_exit_details: List[Dict[str, object]] = []
    for row in residual_excluded.itertuples(index=False):
        available = int(final_sellable_map.get(str(row.symbol), 0))
        pending_exit_details.append(
            {
                "symbol": str(row.symbol),
                "signal": None if pd.isna(row.signal) else float(row.signal),
                "rank": None if pd.isna(row.rank) else int(row.rank),
                "holding_number": int(row.holding_number),
                "sellable_number": available,
                "locked_number": int(row.holding_number) - available,
                "reference_price": int(row.price_cents) / 100.0,
                "market_value": int(row.value) / 100.0,
                "weight": int(row.value) / rules.capital_cents,
                "reason": (
                    "market_status_frozen"
                    if str(row.tradability_state) in {
                        "HALTED",
                        "LIMIT_UP",
                        "CONTRADICTORY",
                    }
                    else (
                        "missing_signal"
                        if pd.isna(row.rank)
                        else "excluded_rank"
                    )
                ),
            }
        )

    frozen_holdings_details = [
        {
            "symbol": str(row.symbol),
            "tradability_state": str(row.tradability_state),
            "tradability_reason": str(row.tradability_reason),
            "holding_number": int(row.opening_lots) * step,
            "sellable_number": int(row.sellable_lots) * step,
            "market_value": int(row.opening_lots)
            * int(row.lot_value_cents)
            / 100.0,
        }
        for row in optimization.itertuples(index=False)
        if int(row.opening_lots) > 0 and not bool(row.sell_allowed)
    ]
    order_frames = [
        frame for frame in (phase1_orders, phase2_orders) if len(frame)
    ]
    limit_down_orders = (
        pd.concat(order_frames, ignore_index=True)
        if order_frames
        else pd.DataFrame(columns=ORDER_COLUMNS)
    )
    limit_down_symbols = set(
        optimization.loc[
            optimization["tradability_state"].eq("LIMIT_DOWN"), "symbol"
        ].astype(str)
    )
    limit_down_orders = limit_down_orders.loc[
        limit_down_orders["side"].eq("SELL")
        & limit_down_orders["symbol"].isin(limit_down_symbols)
    ].copy()
    limit_down_sell_details = [
        {
            "symbol": str(row.symbol),
            "stage": str(row.stage),
            "order_number": int(row.order_number),
            "reference_price": float(row.reference_price),
            "notional": float(row.notional),
            "reason": str(row.reason),
        }
        for row in limit_down_orders.itertuples(index=False)
    ]

    warnings: List[str] = []
    if not final_within_tolerance:
        warnings.append(
            "target_value_tolerance_unreachable: constraints leave final value "
            "%.2f away from the theoretical target, outside the allowed %.2f band"
            % (final_target_gap / 100.0, tolerance_value / 100.0)
        )
    if (
        theoretical_delta < 0
        and final_value > target_upper_value
        and locked_value > 0
    ):
        warnings.append(
            "T+1 locked shares contribute to the unreachable exposure reduction"
        )
    if residual_excluded_value:
        warnings.append(
            "pending_exit: stage-turnover/T+1 constraints leave %d excluded "
            "holdings worth %.2f (weight %.8f)"
            % (
                len(residual_excluded),
                residual_excluded_value / 100.0,
                residual_excluded_value / rules.capital_cents,
            )
        )
    if frozen_holdings_details:
        warnings.append(
            "tradability_frozen_holdings: kept %d halted/limit-up/contradictory "
            "holdings unchanged through both locked phases; symbols=%s"
            % (
                len(frozen_holdings_details),
                [item["symbol"] for item in frozen_holdings_details[:20]],
            )
        )
    if limit_down_sell_details:
        warnings.append(
            "limit_down_sell_planned: planned normal optimizer-driven SELL orders "
            "for %d limit-down symbols; orders are not forced liquidation and may "
            "not fill; symbols=%s"
            % (
                len({item["symbol"] for item in limit_down_sell_details}),
                sorted({item["symbol"] for item in limit_down_sell_details})[:20],
            )
        )

    raw_signal_weighted_value = 0.0
    normalized_signal_score = 0.0
    if len(final_by_symbol):
        optimization_by_symbol = optimization.set_index("symbol")
        for row in final_by_symbol.itertuples(index=False):
            value_cents = int(row.value)
            signal = optimization_by_symbol.loc[str(row.symbol), "signal"]
            normalized_signal_score += (
                (
                    missing_utility
                    if signal is None or not np.isfinite(float(signal))
                    else float(signal) / signal_scale
                )
                * value_cents
                / peak_value
            )
            if not pd.isna(row.signal) and np.isfinite(float(row.signal)):
                raw_signal_weighted_value += (
                    float(row.signal) * value_cents / 100.0
                )

    metrics: Dict[str, object] = {
        "capital": rules.capital_cents / 100.0,
        "account_nominal_value_peak": peak_value / 100.0,
        "opening_value": current_value / 100.0,
        "opening_exposure": current_value / rules.capital_cents,
        "opening_sellable_value": sellable_value / 100.0,
        "opening_locked_value": locked_value / 100.0,
        "requested_timing_exposure": float(requested_exposure),
        "timing_exposure_scale": float(scale),
        "scaled_timing_exposure": float(scaled_timing_exposure),
        "maximum_portfolio_value": maximum_value / 100.0,
        "maximum_portfolio_exposure": maximum_value / rules.capital_cents,
        "theoretical_target_value": target_value / 100.0,
        "theoretical_target_exposure": target_value / rules.capital_cents,
        "target_value_tolerance_peak_rate": float(
            rules.target_value_tolerance_peak_rate
        ),
        "target_value_tolerance": tolerance_value / 100.0,
        "target_value_lower_bound": target_lower_value / 100.0,
        "target_value_upper_bound": target_upper_value / 100.0,
        "target_band_feasible": target_band_feasible,
        "final_within_target_tolerance": final_within_tolerance,
        "final_target_gap": final_target_gap / 100.0,
        "final_target_gap_peak_rate": final_target_gap / peak_value,
        "optimization_objective": (
            "maximize_signal_within_target_tolerance"
            if target_band_feasible
            else "minimize_target_gap_then_maximize_signal"
        ),
        "signal_objective_definition": (
            "sum(normalized_signal * final_market_value / nominal_peak)"
        ),
        "optimization_direction_constraint": (
            "net_increase_or_flat" if net_direction > 0 else "net_reduction_or_flat"
        ),
        "normalized_final_signal_score": normalized_signal_score,
        "raw_signal_weighted_market_value": raw_signal_weighted_value,
        "phase1_exposure_change_fraction": float(phase_fraction),
        "phase_split_rule": "conservative_defer_whole_lots",
        "theoretical_exposure_delta_value": theoretical_delta / 100.0,
        "actual_exposure_delta_value": actual_delta / 100.0,
        "actual_net_exposure_increase": max(actual_delta, 0) / 100.0,
        "actual_net_exposure_reduction": max(-actual_delta, 0) / 100.0,
        "ideal_phase1_exposure_change_value": ideal_phase1_delta / 100.0,
        "actual_phase1_exposure_change_value": (
            abs(actual_phase1_delta) / 100.0
        ),
        "actual_phase2_exposure_change_value": (
            abs(actual_delta - actual_phase1_delta) / 100.0
        ),
        "max_stage_turnover_rate": (
            rules.max_stage_turnover_cents / rules.capital_cents
        ),
        "max_stage_turnover_value": stage_cap / 100.0,
        "actual_phase1_replacement_turnover": (
            min(phase1_sell_value, phase1_buy_value) / rules.capital_cents
        ),
        "actual_phase1_replacement_turnover_value": (
            min(phase1_sell_value, phase1_buy_value) / 100.0
        ),
        "actual_phase2_replacement_turnover": (
            min(phase2_sell_value, phase2_buy_value) / rules.capital_cents
        ),
        "actual_phase2_replacement_turnover_value": (
            min(phase2_sell_value, phase2_buy_value) / 100.0
        ),
        "actual_full_sell": full_sell_value / 100.0,
        "actual_full_buy": full_buy_value / 100.0,
        "actual_phase1_sell": phase1_sell_value / 100.0,
        "actual_phase1_buy": phase1_buy_value / 100.0,
        "actual_phase2_sell": phase2_sell_value / 100.0,
        "actual_phase2_buy": phase2_buy_value / 100.0,
        "phase1_value": phase1_value / 100.0,
        "phase1_exposure": phase1_value / rules.capital_cents,
        "final_value": final_value / 100.0,
        "final_exposure": final_value / rules.capital_cents,
        "inherited_security_cap_excess_count": len(
            _inherited_security_cap_excess(held, rules)
        ),
        "inherited_security_cap_excess_symbols": (
            _inherited_security_cap_excess(held, rules)
        ),
        "pending_exit_count": len(pending_exit_details),
        "pending_exit_value": residual_excluded_value / 100.0,
        "pending_exit_weight": residual_excluded_value / rules.capital_cents,
        "pending_exit_symbols": [
            item["symbol"] for item in pending_exit_details
        ],
        "pending_exit_details": pending_exit_details,
        "tradability_frozen_holding_count": len(frozen_holdings_details),
        "tradability_frozen_holding_symbols": [
            item["symbol"] for item in frozen_holdings_details
        ],
        "tradability_frozen_holding_details": frozen_holdings_details,
        "limit_down_sell_order_count": len(limit_down_sell_details),
        "limit_down_sell_symbols": sorted(
            {item["symbol"] for item in limit_down_sell_details}
        ),
        "limit_down_sell_details": limit_down_sell_details,
        "optimizer_final_variable_count": final_variable_count,
        "optimizer_phase_variable_count": phase_variable_count,
        "optimizer_final_constraint_count": len(final_constraints),
        "optimizer_phase_constraint_count": len(phase_constraints),
        "optimizer_joint_fallback_used": joint_fallback_used,
        "optimizer_joint_variable_count": joint_variable_count,
        "optimizer_joint_constraint_count": joint_constraint_count,
    }
    return IntradayPlan(
        opening=normalized_opening,
        phase1=phase1,
        final=final,
        phase1_sellable=phase1_sellable,
        final_sellable=final_sellable,
        phase1_orders=phase1_orders,
        phase2_orders=phase2_orders,
        market=market.copy(),
        metrics=metrics,
        warnings=warnings,
    )


def plan_intraday_rebalance(
    opening: pd.DataFrame,
    market: pd.DataFrame,
    target_exposure: object,
    rules: IntradayRules,
    *,
    account_nominal_value_peak: Optional[object] = None,
    exposure_scale: object = Decimal(1),
    phase1_exposure_change_fraction: object = Decimal("0.60"),
    phase1_stage: str = "0936",
    phase2_stage: str = "1035",
) -> IntradayPlan:
    started_at = perf_counter()
    market = _normalize_market_tradability(market)
    requested_exposure = _decimal(target_exposure, "target_exposure")
    scale = _decimal(exposure_scale, "exposure_scale")
    if not Decimal(0) <= requested_exposure <= Decimal(1):
        raise ValueError("target_exposure must be in [0, 1]")
    if not Decimal(0) < scale <= Decimal(1):
        raise ValueError("exposure_scale must be in (0, 1]")
    peak_value = (
        rules.capital_cents
        if account_nominal_value_peak is None
        else _money_cents(
            account_nominal_value_peak, "account_nominal_value_peak"
        )
    )
    held = _validate_opening(opening, market, rules)
    current_value = int(held["market_value_cents"].sum())
    target_value = _ratio_cents(peak_value, requested_exposure * scale)
    maximum_value = _ratio_cents(peak_value, scale)
    tolerance_value = _ratio_cents(
        peak_value, rules.target_value_tolerance_peak_rate
    )
    target_lower_value = max(0, target_value - tolerance_value)
    target_upper_value = min(maximum_value, target_value + tolerance_value)

    if current_value < target_lower_value:
        preferred_directions = (1,)
    elif current_value > target_upper_value:
        preferred_directions = (-1,)
    else:
        preferred_directions = (1, -1)

    plans: List[IntradayPlan] = []
    direction_failures: List[str] = []
    attempted_directions: List[int] = []

    def attempt(net_direction: int) -> None:
        attempted_directions.append(net_direction)
        try:
            plans.append(
                _plan_intraday_rebalance_for_direction(
                    opening,
                    market,
                    target_exposure,
                    rules,
                    net_direction=net_direction,
                    account_nominal_value_peak=account_nominal_value_peak,
                    exposure_scale=exposure_scale,
                    phase1_exposure_change_fraction=(
                        phase1_exposure_change_fraction
                    ),
                    phase1_stage=phase1_stage,
                    phase2_stage=phase2_stage,
                )
            )
        except _DirectionInfeasible as exc:
            direction_failures.append(str(exc))

    for net_direction in preferred_directions:
        attempt(net_direction)

    # An inherited cap or T+1 lock can make the target-facing direction
    # infeasible. Try the opposite direction only as a fail-closed recovery.
    if not plans and len(preferred_directions) == 1:
        attempt(-preferred_directions[0])

    if not plans:
        detail = "; ".join(dict.fromkeys(direction_failures))
        raise ValueError(
            "no feasible intraday portfolio exists in either aggregate net "
            "direction%s" % ((": " + detail) if detail else "")
        )

    within_tolerance = [
        plan
        for plan in plans
        if bool(plan.metrics["final_within_target_tolerance"])
    ]
    if within_tolerance:
        selected = max(
            within_tolerance,
            key=lambda plan: (
                float(plan.metrics["normalized_final_signal_score"]),
                -float(plan.metrics["final_target_gap"]),
                -float(plan.metrics["actual_full_buy"])
                - float(plan.metrics["actual_full_sell"]),
            ),
        )
    else:
        selected = min(
            plans,
            key=lambda plan: (
                float(plan.metrics["final_target_gap"]),
                -float(plan.metrics["normalized_final_signal_score"]),
                float(plan.metrics["actual_full_buy"])
                + float(plan.metrics["actual_full_sell"]),
            ),
        )

    selected.metrics["optimization_direction_candidates"] = [
        str(plan.metrics["optimization_direction_constraint"])
        for plan in plans
    ]
    selected.metrics["optimization_direction_attempts"] = [
        "net_increase_or_flat" if direction > 0 else "net_reduction_or_flat"
        for direction in attempted_directions
    ]
    selected.metrics["optimization_direction_search"] = (
        "both_directions_current_value_inside_target_band"
        if len(preferred_directions) == 2
        else "single_target_facing_direction"
    )
    selected.metrics["optimization_direction_selection_rule"] = (
        "maximize_signal_across_directions_within_target_tolerance"
        if within_tolerance
        else "minimize_target_gap_across_directions_then_maximize_signal"
    )
    selected.metrics["optimization_elapsed_seconds"] = perf_counter() - started_at
    return selected


def target_output(
    state: pd.DataFrame,
    market: pd.DataFrame,
    trade_date: object,
    capital_cents: int,
) -> pd.DataFrame:
    joined = state.merge(
        market[["symbol", "price_cents", "rank"]],
        on="symbol",
        how="left",
        validate="one_to_one",
    )
    joined["weight"] = (
        joined["holding_number"] * joined["price_cents"].astype(int)
    ) / float(capital_cents)
    joined["date"] = pd.Timestamp(trade_date).strftime("%Y%m%d")
    joined = joined.sort_values(
        ["rank", "symbol"], ascending=[True, True], na_position="last", kind="mergesort"
    )
    return joined[TARGET_COLUMNS].reset_index(drop=True)


def sellable_output(
    state: pd.DataFrame, trade_date: object, stage: str
) -> pd.DataFrame:
    output = state.copy()
    output["locked_number"] = (
        output["holding_number"] - output["sellable_number"]
    )
    output["date"] = pd.Timestamp(trade_date).strftime("%Y%m%d")
    output["stage"] = str(stage)
    return output[SELLABLE_COLUMNS].sort_values("symbol").reset_index(drop=True)


def order_output(
    orders: pd.DataFrame, trade_date: object, stage: str
) -> pd.DataFrame:
    output = orders.copy()
    output["date"] = pd.Timestamp(trade_date).strftime("%Y%m%d")
    output["stage"] = str(stage)
    return output[ORDER_COLUMNS]
