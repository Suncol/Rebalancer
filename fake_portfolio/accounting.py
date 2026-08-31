from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Dict, List, Mapping, MutableMapping, Optional, Tuple

import pandas as pd

from .configuration import CostConfig, FakePortfolioConfig, format_time_ms
from .cost_basis import (
    ACCOUNTING_SCHEMA_VERSION,
    CostBasisLedger,
    CostBasisState,
    PnlCarry,
    accounting_contract,
    load_previous_cost_basis,
)
from .level2 import Level2Day, ObservedPrice, TradeSeries
from .targets import TargetChain, TargetTransition, build_target_chain


FILL_COLUMNS = [
    "date",
    "mode",
    "stage",
    "window",
    "window_start",
    "target_time",
    "symbol",
    "side",
    "before_holding_number",
    "target_holding_number",
    "estimated_fill_number",
    "fill_price",
    "fill_notional",
    "fill_notional_p4",
    "price_source",
    "fallback_event_time",
    "window_market_quantity",
    "window_market_amount",
    "window_market_amount_p4",
    "window_trade_count",
    "estimated_participation",
    "commission",
    "stamp_duty",
    "transfer_fee",
    "total_cost",
    "total_cost_p4",
    "cost_basis_added",
    "cost_basis_added_p4",
    "cost_basis_released",
    "cost_basis_released_p4",
    "realized_pnl",
    "realized_pnl_p4",
    "remaining_cost_basis",
    "remaining_cost_basis_p4",
    "target_path",
]
FINAL_POSITION_COLUMNS = [
    "symbol",
    "holding_number",
    "sellable_number",
    "locked_number",
    "close_price",
    "close_price_p4",
    "closing_notional",
    "closing_notional_p4",
    "cost_basis",
    "cost_basis_p4",
    "average_cost",
    "unrealized_pnl",
    "unrealized_pnl_p4",
    "unrealized_return_on_cost",
    "close_price_source",
    "date",
    "stage",
    "nav_weight",
]
SYMBOL_PNL_COLUMNS = [
    "date",
    "symbol",
    "opening_holding_number",
    "opening_price",
    "opening_price_p4",
    "opening_notional",
    "buy_number",
    "buy_vwap",
    "buy_notional",
    "sell_number",
    "sell_vwap",
    "sell_notional",
    "closing_holding_number",
    "close_price",
    "close_price_p4",
    "close_price_source",
    "close_event_time",
    "closing_notional",
    "overnight_mark_pnl",
    "buy_timing_pnl",
    "sell_timing_pnl",
    "gross_pnl",
    "cost",
    "net_pnl",
    "pnl_contribution",
    "opening_cost_basis",
    "opening_cost_basis_p4",
    "opening_unrealized_pnl",
    "opening_unrealized_pnl_p4",
    "released_cost_basis",
    "released_cost_basis_p4",
    "realized_pnl",
    "realized_pnl_p4",
    "realized_return_on_released_cost",
    "closing_cost_basis",
    "closing_cost_basis_p4",
    "closing_unrealized_pnl",
    "closing_unrealized_pnl_p4",
    "unrealized_pnl_change",
    "unrealized_pnl_change_p4",
    "closing_unrealized_return_on_cost",
]


@dataclass(frozen=True)
class AccountingResult:
    trade_date: str
    mode: str
    fills: pd.DataFrame
    timeline: pd.DataFrame
    final_positions: pd.DataFrame
    symbol_pnl: pd.DataFrame
    stage_positions: Mapping[str, pd.DataFrame]
    summary: Mapping[str, object]
    audit: Mapping[str, object]
    cost_basis_state: Mapping[str, object]
    input_paths: Tuple[Path, ...]


def _round_ratio(numerator: int, denominator: int) -> int:
    if numerator < 0 or denominator <= 0:
        raise ValueError("round ratio expects a nonnegative numerator and positive denominator")
    quotient, remainder = divmod(numerator, denominator)
    return quotient + int(remainder * 2 >= denominator)


def _round_rate(value_p4: int, rate: Decimal) -> int:
    return int(
        (Decimal(value_p4) * rate).to_integral_value(rounding=ROUND_HALF_UP)
    )


def _money(value_p4: int, scale: int) -> float:
    return float(Decimal(value_p4) / Decimal(scale))


def _price(value_p4: int, scale: int) -> float:
    return _money(value_p4, scale)


def _ratio(numerator: int, denominator: int) -> Optional[float]:
    if denominator == 0:
        return None
    return float(Decimal(numerator) / Decimal(denominator))


def _trade_costs(
    notional_p4: int,
    side: str,
    costs: CostConfig,
) -> Tuple[int, int, int, int]:
    commission = _round_rate(notional_p4, costs.commission_rate)
    if notional_p4 and (costs.commission_rate > 0 or costs.minimum_commission_p4 > 0):
        commission = max(commission, costs.minimum_commission_p4)
    stamp = (
        _round_rate(notional_p4, costs.sell_stamp_duty_rate)
        if side == "SELL"
        else 0
    )
    transfer = _round_rate(notional_p4, costs.transfer_fee_rate)
    return commission, stamp, transfer, commission + stamp + transfer


def _read_previous_account(
    chain: TargetChain,
) -> Tuple[
    Dict[str, int],
    Dict[str, int],
    Dict[str, int],
    int,
    int,
    Mapping[str, CostBasisState],
    PnlCarry,
    Tuple[Path, ...],
    str,
]:
    if chain.previous_final_path is None or chain.previous_summary_path is None:
        raise ValueError("previous account paths are required for intraday mode")
    frame = pd.read_csv(chain.previous_final_path, dtype="string", keep_default_na=False)
    required = {"symbol", "holding_number", "close_price_p4", "date"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(
            f"previous final positions are missing columns {sorted(missing)}: "
            f"{chain.previous_final_path}"
        )
    quantities: Dict[str, int] = {}
    prices: Dict[str, int] = {}
    for index, row in frame.iterrows():
        symbol = str(row["symbol"]).strip().upper()
        if symbol in quantities:
            raise ValueError(f"duplicate symbol in previous final positions: {symbol}")
        if str(row["date"]).strip().removesuffix(".0") != chain.previous_trade_date:
            raise ValueError("previous final position date does not match previous XSHG session")
        quantity = int(str(row["holding_number"]).strip())
        price_p4 = int(str(row["close_price_p4"]).strip())
        if quantity <= 0 or price_p4 <= 0:
            raise ValueError(f"invalid previous holding or close price for {symbol}")
        quantities[symbol] = quantity
        prices[symbol] = price_p4

    summary = json.loads(chain.previous_summary_path.read_text(encoding="utf-8"))
    raw = summary.get("raw")
    if not isinstance(raw, dict):
        raise ValueError("previous daily summary has no raw fixed-point account values")
    cash_p4 = int(raw["cash_end_p4"])
    nav_p4 = int(raw["nav_end_p4"])
    opening_notional = sum(
        quantities[symbol] * prices[symbol] for symbol in quantities
    )
    if cash_p4 + opening_notional != nav_p4:
        raise ValueError(
            "previous cash, positions, and NAV do not reconcile at the prior close"
        )
    previous_cost = load_previous_cost_basis(
        chain.previous_final_path.parent.parent,
        str(chain.previous_trade_date),
        expected_quantities=quantities,
    )
    return (
        quantities,
        dict(quantities),
        prices,
        cash_p4,
        nav_p4,
        previous_cost.states,
        previous_cost.carry,
        previous_cost.input_paths,
        previous_cost.source,
    )


def _execution_price(
    *,
    series: TradeSeries,
    transition: TargetTransition,
    quantity: int,
    reference_price_p4: Optional[int],
    allow_reference_fallback: bool,
) -> Tuple[int, str, int, int, int, Optional[int]]:
    window = series.window(transition.start_ms, transition.target_ms)
    if window.market_quantity > 0:
        notional_p4 = _round_ratio(
            quantity * window.market_amount_p4, window.market_quantity
        )
        return (
            notional_p4,
            "window_vwap",
            window.market_quantity,
            window.market_amount_p4,
            window.trade_count,
            None,
        )
    last = series.last_before(transition.target_ms)
    if last is not None:
        return (
            quantity * last.price_p4,
            last.source,
            0,
            0,
            0,
            last.event_time_ms,
        )
    if not allow_reference_fallback or reference_price_p4 is None:
        raise ValueError(
            f"no Level 2 trade price is available for a required target transition: "
            f"stage={transition.stage}"
        )
    return (
        quantity * reference_price_p4,
        "target_reference_price",
        0,
        0,
        0,
        None,
    )


def _mark_price(
    series: TradeSeries,
    target_ms: int,
    fallback_price_p4: Optional[int],
) -> ObservedPrice:
    observed = series.last_before(target_ms)
    if observed is not None:
        return observed
    if fallback_price_p4 is None or fallback_price_p4 <= 0:
        raise ValueError("a held position has neither a Level 2 mark nor a reference price")
    return ObservedPrice(
        price_p4=fallback_price_p4,
        source="target_reference_price",
        event_time_ms=None,
    )


def _closing_price(
    series: TradeSeries,
    fallback_price_p4: Optional[int],
) -> ObservedPrice:
    observed = series.closing_price()
    if observed is not None:
        return observed
    if fallback_price_p4 is None or fallback_price_p4 <= 0:
        raise ValueError("a PnL symbol has neither a closing trade nor a reference price")
    return ObservedPrice(
        price_p4=fallback_price_p4,
        source="reference_price_no_daily_trade",
        event_time_ms=None,
    )


def _position_snapshot(
    *,
    trade_date: str,
    stage: str,
    target_time_ms: int,
    quantities: Mapping[str, int],
    sellable: Mapping[str, int],
    references: Mapping[str, int],
    level2: Level2Day,
    cash_p4: int,
    scale: int,
) -> Tuple[pd.DataFrame, int, int]:
    rows = []
    notional_p4 = 0
    for symbol in sorted(quantities):
        quantity = int(quantities[symbol])
        if level2.is_suspended(symbol):
            fallback = references.get(symbol)
            if fallback is None or fallback <= 0:
                raise ValueError(
                    f"suspended held position has no prior reference price: {symbol}"
                )
            mark = ObservedPrice(
                price_p4=fallback,
                source="suspended_zero_return",
                event_time_ms=None,
            )
        else:
            mark = _mark_price(
                level2.trades(symbol), target_time_ms, references.get(symbol)
            )
        market_value_p4 = quantity * mark.price_p4
        notional_p4 += market_value_p4
        available = int(sellable.get(symbol, 0))
        rows.append(
            {
                "symbol": symbol,
                "holding_number": quantity,
                "sellable_number": available,
                "locked_number": quantity - available,
                "mark_price": _price(mark.price_p4, scale),
                "mark_price_p4": mark.price_p4,
                "market_value": _money(market_value_p4, scale),
                "market_value_p4": market_value_p4,
                "price_source": mark.source,
                "price_event_time": (
                    format_time_ms(mark.event_time_ms)
                    if mark.event_time_ms is not None
                    else None
                ),
                "date": trade_date,
                "stage": stage,
                "target_time": format_time_ms(target_time_ms),
            }
        )
    nav_p4 = cash_p4 + notional_p4
    frame = pd.DataFrame(rows)
    if len(frame):
        frame["nav_weight"] = frame["market_value_p4"].map(
            lambda value: _ratio(int(value), nav_p4)
        )
    else:
        frame = pd.DataFrame(
            columns=[
                "symbol",
                "holding_number",
                "sellable_number",
                "locked_number",
                "mark_price",
                "mark_price_p4",
                "market_value",
                "market_value_p4",
                "price_source",
                "price_event_time",
                "date",
                "stage",
                "target_time",
                "nav_weight",
            ]
        )
    return frame, notional_p4, nav_p4


def run_accounting(
    config: FakePortfolioConfig,
    trade_date: str,
    *,
    mode: str = "auto",
) -> AccountingResult:
    trade_date = str(trade_date)
    chain = build_target_chain(config, trade_date, requested_mode=mode)
    level2 = Level2Day(config.level2, trade_date)
    scale = config.level2.price_scale

    if chain.mode == "bootstrap":
        quantities: Dict[str, int] = {}
        sellable: Dict[str, int] = {}
        opening_prices: Dict[str, int] = {}
        cash_p4 = config.capital_p4
        nav_start_p4 = config.capital_p4
        opening_cost_states: Mapping[str, CostBasisState] = {}
        pnl_carry = PnlCarry(
            initial_capital_p4=config.capital_p4,
            cumulative_realized_gross_pnl_p4=0,
            cumulative_realized_net_pnl_p4=0,
            cumulative_cost_p4=0,
        )
        cost_history_input_paths: Tuple[Path, ...] = ()
        cost_basis_source = "bootstrap_zero_holdings"
    else:
        (
            quantities,
            sellable,
            opening_prices,
            cash_p4,
            nav_start_p4,
            opening_cost_states,
            pnl_carry,
            cost_history_input_paths,
            cost_basis_source,
        ) = _read_previous_account(chain)

    opening_quantities = dict(quantities)
    cost_ledger = CostBasisLedger(opening_cost_states)
    opening_cash_p4 = cash_p4
    opening_notional_p4 = sum(
        opening_quantities[symbol] * opening_prices[symbol]
        for symbol in opening_quantities
    )
    if opening_cash_p4 + opening_notional_p4 != nav_start_p4:
        raise ValueError("opening cash, position notional, and NAV do not reconcile")
    if {
        symbol: state.quantity for symbol, state in cost_ledger.states.items()
    } != opening_quantities:
        raise ValueError("opening cost basis quantities do not reconcile with holdings")
    opening_gross_cost_basis_p4 = sum(
        state.gross_basis_p4 for state in cost_ledger.states.values()
    )
    opening_net_cost_basis_p4 = sum(
        state.net_basis_p4 for state in cost_ledger.states.values()
    )
    opening_unrealized_gross_pnl_p4 = (
        opening_notional_p4 - opening_gross_cost_basis_p4
    )
    opening_unrealized_net_pnl_p4 = (
        opening_notional_p4 - opening_net_cost_basis_p4
    )

    references: Dict[str, int] = dict(opening_prices)
    reference_history: Dict[str, int] = dict(opening_prices)
    fill_rows: List[Dict[str, object]] = []
    timeline_rows: List[Dict[str, object]] = [
        {
            "date": trade_date,
            "stage": "opening",
            "target_time": format_time_ms(chain.transitions[0].start_ms),
            "cash": _money(opening_cash_p4, scale),
            "cash_p4": opening_cash_p4,
            "position_notional": _money(opening_notional_p4, scale),
            "position_notional_p4": opening_notional_p4,
            "nav": _money(nav_start_p4, scale),
            "nav_p4": nav_start_p4,
            "pnl": 0.0,
            "pnl_p4": 0,
            "realized_pnl": 0.0,
            "realized_pnl_p4": 0,
            "cost_basis": _money(opening_net_cost_basis_p4, scale),
            "cost_basis_p4": opening_net_cost_basis_p4,
            "unrealized_pnl": _money(
                opening_unrealized_net_pnl_p4, scale
            ),
            "unrealized_pnl_p4": opening_unrealized_net_pnl_p4,
        }
    ]
    stage_positions: Dict[str, pd.DataFrame] = {}
    warnings: List[str] = []
    buy_notional_p4 = 0
    sell_notional_p4 = 0
    buy_cost_p4 = 0
    sell_cost_p4 = 0
    total_cost_p4 = 0
    buys_by_symbol: MutableMapping[str, int] = {}
    sells_by_symbol: MutableMapping[str, int] = {}
    buy_qty_by_symbol: MutableMapping[str, int] = {}
    sell_qty_by_symbol: MutableMapping[str, int] = {}
    costs_by_symbol: MutableMapping[str, int] = {}
    realized_gross_by_symbol: MutableMapping[str, int] = {}
    realized_net_by_symbol: MutableMapping[str, int] = {}
    released_gross_basis_by_symbol: MutableMapping[str, int] = {}
    released_net_basis_by_symbol: MutableMapping[str, int] = {}
    suspended_reference_prices: Dict[str, int] = {}
    suspended_transition_rows: List[Dict[str, object]] = []
    warned_suspended_symbols: set[str] = set()
    last_theoretical_target_quantities: Dict[str, int] = {}

    for transition in chain.transitions:
        theoretical_target_quantities = dict(transition.target.holdings)
        last_theoretical_target_quantities = theoretical_target_quantities
        reference_history.update(transition.target.reference_price_p4)
        candidate_symbols = sorted(
            set(quantities).union(theoretical_target_quantities)
        )
        suspended_this_stage = {
            symbol for symbol in candidate_symbols if level2.is_suspended(symbol)
        }
        target_quantities = dict(theoretical_target_quantities)
        for symbol in sorted(suspended_this_stage):
            before_quantity = int(quantities.get(symbol, 0))
            requested_quantity = int(theoretical_target_quantities.get(symbol, 0))
            if before_quantity > 0:
                target_quantities[symbol] = before_quantity
                fallback = (
                    opening_prices.get(symbol)
                    or suspended_reference_prices.get(symbol)
                    or references.get(symbol)
                    or reference_history.get(symbol)
                )
                if fallback is None or fallback <= 0:
                    raise ValueError(
                        f"suspended held position has no prior reference price: {symbol}"
                    )
                suspended_reference_prices[symbol] = fallback
            else:
                target_quantities.pop(symbol, None)
            if symbol not in warned_suspended_symbols:
                warnings.append(
                    f"symbol={symbol} is absent from the canonical Level 2 manifest; "
                    "treated as suspended, target changes are skipped, and any "
                    "existing position is marked at zero return"
                )
                warned_suspended_symbols.add(symbol)
            if requested_quantity != before_quantity:
                suspended_transition_rows.append(
                    {
                        "stage": transition.stage,
                        "window": transition.window,
                        "symbol": symbol,
                        "before_holding_number": before_quantity,
                        "requested_target_holding_number": requested_quantity,
                        "carried_holding_number": before_quantity,
                        "skipped_trade_number": abs(
                            requested_quantity - before_quantity
                        ),
                        "action": "suspended_target_change_skipped",
                    }
                )
        deltas = {
            symbol: target_quantities.get(symbol, 0) - quantities.get(symbol, 0)
            for symbol in sorted(set(quantities).union(target_quantities))
        }
        derived_sellable = dict(sellable)
        for symbol, delta in deltas.items():
            if delta == 0:
                continue
            side = "BUY" if delta > 0 else "SELL"
            fill_quantity = abs(delta)
            before_quantity = int(quantities.get(symbol, 0))
            if side == "SELL" and fill_quantity > int(derived_sellable.get(symbol, 0)):
                raise ValueError(
                    f"target transition sells T+1 locked shares: stage={transition.stage}, "
                    f"symbol={symbol}, requested={fill_quantity}, "
                    f"sellable={derived_sellable.get(symbol, 0)}"
                )
            fallback = (
                transition.target.reference_price_p4.get(symbol)
                or references.get(symbol)
                or reference_history.get(symbol)
            )
            series = level2.trades(symbol)
            (
                fill_notional_p4,
                price_source,
                market_quantity,
                market_amount_p4,
                market_trade_count,
                fallback_event_time,
            ) = _execution_price(
                series=series,
                transition=transition,
                quantity=fill_quantity,
                reference_price_p4=fallback,
                allow_reference_fallback=config.level2.allow_reference_price_fallback,
            )
            commission, stamp, transfer, cost = _trade_costs(
                fill_notional_p4, side, config.costs
            )
            if cost_ledger.state(symbol).quantity != before_quantity:
                raise AssertionError(
                    f"cost basis quantity differs before fill for {symbol}"
                )
            if side == "BUY":
                movement = cost_ledger.buy(
                    symbol, fill_quantity, fill_notional_p4, cost
                )
                cash_p4 -= fill_notional_p4 + cost
                buy_notional_p4 += fill_notional_p4
                buy_cost_p4 += cost
                buys_by_symbol[symbol] = buys_by_symbol.get(symbol, 0) + fill_notional_p4
                buy_qty_by_symbol[symbol] = buy_qty_by_symbol.get(symbol, 0) + fill_quantity
            else:
                movement = cost_ledger.sell(
                    symbol, fill_quantity, fill_notional_p4, cost
                )
                cash_p4 += fill_notional_p4 - cost
                sell_notional_p4 += fill_notional_p4
                sell_cost_p4 += cost
                sells_by_symbol[symbol] = sells_by_symbol.get(symbol, 0) + fill_notional_p4
                sell_qty_by_symbol[symbol] = sell_qty_by_symbol.get(symbol, 0) + fill_quantity
                derived_sellable[symbol] = int(derived_sellable.get(symbol, 0)) - fill_quantity
            total_cost_p4 += cost
            costs_by_symbol[symbol] = costs_by_symbol.get(symbol, 0) + cost
            realized_gross_by_symbol[symbol] = (
                realized_gross_by_symbol.get(symbol, 0)
                + movement.realized_gross_pnl_p4
            )
            realized_net_by_symbol[symbol] = (
                realized_net_by_symbol.get(symbol, 0)
                + movement.realized_net_pnl_p4
            )
            released_gross_basis_by_symbol[symbol] = (
                released_gross_basis_by_symbol.get(symbol, 0)
                + movement.gross_basis_released_p4
            )
            released_net_basis_by_symbol[symbol] = (
                released_net_basis_by_symbol.get(symbol, 0)
                + movement.net_basis_released_p4
            )
            participation = _ratio(fill_quantity, market_quantity)
            if participation is not None and participation > 1:
                warnings.append(
                    f"stage={transition.stage} symbol={symbol} theoretical quantity is "
                    f"{participation:.6f} times window market volume"
                )
            if price_source != "window_vwap":
                warnings.append(
                    f"stage={transition.stage} symbol={symbol} has no window trade; "
                    f"price_source={price_source}"
                )
            fill_rows.append(
                {
                    "date": trade_date,
                    "mode": chain.mode,
                    "stage": transition.stage,
                    "window": transition.window,
                    "window_start": format_time_ms(transition.start_ms),
                    "target_time": format_time_ms(transition.target_ms),
                    "symbol": symbol,
                    "side": side,
                    "before_holding_number": before_quantity,
                    "target_holding_number": target_quantities.get(symbol, 0),
                    "estimated_fill_number": fill_quantity,
                    "fill_price": float(
                        Decimal(fill_notional_p4)
                        / Decimal(fill_quantity)
                        / Decimal(scale)
                    ),
                    "fill_notional": _money(fill_notional_p4, scale),
                    "fill_notional_p4": fill_notional_p4,
                    "price_source": price_source,
                    "fallback_event_time": (
                        format_time_ms(fallback_event_time)
                        if fallback_event_time is not None
                        else None
                    ),
                    "window_market_quantity": market_quantity,
                    "window_market_amount": _money(market_amount_p4, scale),
                    "window_market_amount_p4": market_amount_p4,
                    "window_trade_count": market_trade_count,
                    "estimated_participation": participation,
                    "commission": _money(commission, scale),
                    "stamp_duty": _money(stamp, scale),
                    "transfer_fee": _money(transfer, scale),
                    "total_cost": _money(cost, scale),
                    "total_cost_p4": cost,
                    "cost_basis_added": _money(
                        movement.net_basis_added_p4, scale
                    ),
                    "cost_basis_added_p4": movement.net_basis_added_p4,
                    "cost_basis_released": _money(
                        movement.net_basis_released_p4, scale
                    ),
                    "cost_basis_released_p4": movement.net_basis_released_p4,
                    "realized_pnl": _money(
                        movement.realized_net_pnl_p4, scale
                    ),
                    "realized_pnl_p4": movement.realized_net_pnl_p4,
                    "remaining_cost_basis": _money(
                        movement.remaining.net_basis_p4, scale
                    ),
                    "remaining_cost_basis_p4": movement.remaining.net_basis_p4,
                    "target_path": str(transition.target.path),
                }
            )

        computed_quantities = {
            symbol: quantity
            for symbol, quantity in (
                (
                    symbol,
                    quantities.get(symbol, 0) + deltas.get(symbol, 0),
                )
                for symbol in set(quantities).union(target_quantities)
            )
            if quantity > 0
        }
        if computed_quantities != target_quantities:
            raise AssertionError("target transition did not reach the effective holdings")
        if {
            symbol: state.quantity for symbol, state in cost_ledger.states.items()
        } != target_quantities:
            raise AssertionError("cost basis transition did not reach target holdings")
        derived_sellable = {
            symbol: min(int(derived_sellable.get(symbol, 0)), target_quantities[symbol])
            for symbol in target_quantities
        }
        expected_sellable = dict(transition.sellable)
        for symbol in suspended_this_stage:
            if symbol in target_quantities:
                expected_sellable[symbol] = derived_sellable[symbol]
            else:
                expected_sellable.pop(symbol, None)
        if derived_sellable != expected_sellable:
            differences = {
                symbol: {
                    "calculated": derived_sellable.get(symbol, 0),
                    "target_sellable": expected_sellable.get(symbol, 0),
                }
                for symbol in sorted(set(derived_sellable).union(expected_sellable))
                if derived_sellable.get(symbol, 0) != expected_sellable.get(symbol, 0)
            }
            raise ValueError(
                f"calculated T+1 sellable state differs from target sellable: "
                f"stage={transition.stage}, differences={dict(list(differences.items())[:10])}"
            )
        quantities = target_quantities
        sellable = derived_sellable
        references = dict(transition.target.reference_price_p4)
        for symbol in quantities:
            if symbol in suspended_this_stage:
                references[symbol] = suspended_reference_prices[symbol]
                continue
            if symbol not in references:
                fallback = (
                    suspended_reference_prices.get(symbol)
                    or reference_history.get(symbol)
                    or opening_prices.get(symbol)
                )
                if fallback is None or fallback <= 0:
                    raise ValueError(
                        f"held position has no reference price after stage "
                        f"{transition.stage}: {symbol}"
                    )
                references[symbol] = fallback
        snapshot, notional_p4, nav_p4 = _position_snapshot(
            trade_date=trade_date,
            stage=transition.stage,
            target_time_ms=transition.target_ms,
            quantities=quantities,
            sellable=sellable,
            references=references,
            level2=level2,
            cash_p4=cash_p4,
            scale=scale,
        )
        stage_positions[transition.target.path.stem + "_estimated.csv"] = snapshot
        stage_gross_cost_basis_p4 = sum(
            state.gross_basis_p4 for state in cost_ledger.states.values()
        )
        stage_net_cost_basis_p4 = sum(
            state.net_basis_p4 for state in cost_ledger.states.values()
        )
        stage_unrealized_gross_pnl_p4 = notional_p4 - stage_gross_cost_basis_p4
        stage_unrealized_net_pnl_p4 = notional_p4 - stage_net_cost_basis_p4
        stage_realized_gross_pnl_p4 = sum(realized_gross_by_symbol.values())
        stage_realized_net_pnl_p4 = sum(realized_net_by_symbol.values())
        stage_gross_pnl_p4 = (
            stage_realized_gross_pnl_p4
            + stage_unrealized_gross_pnl_p4
            - opening_unrealized_gross_pnl_p4
        )
        stage_net_pnl_p4 = (
            stage_realized_net_pnl_p4
            + stage_unrealized_net_pnl_p4
            - opening_unrealized_net_pnl_p4
        )
        if stage_gross_pnl_p4 != nav_p4 - nav_start_p4 + total_cost_p4:
            raise AssertionError(
                f"stage gross realized/unrealized PnL does not reconcile: "
                f"{transition.stage}"
            )
        if stage_net_pnl_p4 != nav_p4 - nav_start_p4:
            raise AssertionError(
                f"stage realized/unrealized PnL does not reconcile: {transition.stage}"
            )
        timeline_rows.append(
            {
                "date": trade_date,
                "stage": transition.stage,
                "target_time": format_time_ms(transition.target_ms),
                "cash": _money(cash_p4, scale),
                "cash_p4": cash_p4,
                "position_notional": _money(notional_p4, scale),
                "position_notional_p4": notional_p4,
                "nav": _money(nav_p4, scale),
                "nav_p4": nav_p4,
                "pnl": _money(nav_p4 - nav_start_p4, scale),
                "pnl_p4": nav_p4 - nav_start_p4,
                "realized_pnl": _money(stage_realized_net_pnl_p4, scale),
                "realized_pnl_p4": stage_realized_net_pnl_p4,
                "cost_basis": _money(stage_net_cost_basis_p4, scale),
                "cost_basis_p4": stage_net_cost_basis_p4,
                "unrealized_pnl": _money(
                    stage_unrealized_net_pnl_p4, scale
                ),
                "unrealized_pnl_p4": stage_unrealized_net_pnl_p4,
            }
        )

    pnl_symbols = sorted(
        set(opening_quantities)
        .union(quantities)
        .union(buys_by_symbol)
        .union(sells_by_symbol)
    )
    close_prices: Dict[str, int] = {}
    close_sources: Dict[str, str] = {}
    close_times: Dict[str, Optional[int]] = {}
    for symbol in pnl_symbols:
        fallback = (
            references.get(symbol)
            or reference_history.get(symbol)
            or opening_prices.get(symbol)
        )
        if level2.is_suspended(symbol):
            if fallback is None or fallback <= 0:
                raise ValueError(
                    f"suspended PnL symbol has no prior reference price: {symbol}"
                )
            close = ObservedPrice(
                price_p4=fallback,
                source="suspended_zero_return",
                event_time_ms=None,
            )
        else:
            close = _closing_price(level2.trades(symbol), fallback)
        close_prices[symbol] = close.price_p4
        close_sources[symbol] = close.source
        close_times[symbol] = close.event_time_ms

    closing_notional_p4 = sum(
        quantities[symbol] * close_prices[symbol] for symbol in quantities
    )
    nav_end_p4 = cash_p4 + closing_notional_p4
    pnl_rows: List[Dict[str, object]] = []
    symbol_net_total_p4 = 0
    symbol_gross_total_p4 = 0
    for symbol in pnl_symbols:
        opening_quantity = opening_quantities.get(symbol, 0)
        closing_quantity = quantities.get(symbol, 0)
        opening_price_p4 = opening_prices.get(symbol, close_prices[symbol])
        close_price_p4 = close_prices[symbol]
        opening_value_p4 = opening_quantity * opening_price_p4
        closing_value_p4 = closing_quantity * close_price_p4
        bought_p4 = buys_by_symbol.get(symbol, 0)
        sold_p4 = sells_by_symbol.get(symbol, 0)
        buy_quantity = buy_qty_by_symbol.get(symbol, 0)
        sell_quantity = sell_qty_by_symbol.get(symbol, 0)
        cost_p4 = costs_by_symbol.get(symbol, 0)
        opening_cost_state = opening_cost_states.get(
            symbol, CostBasisState(0, 0, 0)
        )
        closing_cost_state = cost_ledger.state(symbol)
        opening_symbol_unrealized_gross_p4 = (
            opening_value_p4 - opening_cost_state.gross_basis_p4
        )
        opening_symbol_unrealized_net_p4 = (
            opening_value_p4 - opening_cost_state.net_basis_p4
        )
        closing_symbol_unrealized_gross_p4 = (
            closing_value_p4 - closing_cost_state.gross_basis_p4
        )
        closing_symbol_unrealized_net_p4 = (
            closing_value_p4 - closing_cost_state.net_basis_p4
        )
        realized_gross_p4 = realized_gross_by_symbol.get(symbol, 0)
        realized_net_p4 = realized_net_by_symbol.get(symbol, 0)
        released_gross_basis_p4 = released_gross_basis_by_symbol.get(symbol, 0)
        released_net_basis_p4 = released_net_basis_by_symbol.get(symbol, 0)
        overnight_pnl_p4 = opening_quantity * (close_price_p4 - opening_price_p4)
        buy_timing_pnl_p4 = buy_quantity * close_price_p4 - bought_p4
        sell_timing_pnl_p4 = sold_p4 - sell_quantity * close_price_p4
        gross_pnl_p4 = closing_value_p4 - opening_value_p4 + sold_p4 - bought_p4
        if gross_pnl_p4 != (
            overnight_pnl_p4 + buy_timing_pnl_p4 + sell_timing_pnl_p4
        ):
            raise AssertionError(f"symbol PnL decomposition failed for {symbol}")
        net_pnl_p4 = gross_pnl_p4 - cost_p4
        if (
            realized_gross_p4
            + closing_symbol_unrealized_gross_p4
            - opening_symbol_unrealized_gross_p4
            != gross_pnl_p4
        ):
            raise AssertionError(
                f"gross realized/unrealized decomposition failed for {symbol}"
            )
        if (
            realized_net_p4
            + closing_symbol_unrealized_net_p4
            - opening_symbol_unrealized_net_p4
            != net_pnl_p4
        ):
            raise AssertionError(
                f"net realized/unrealized decomposition failed for {symbol}"
            )
        symbol_gross_total_p4 += gross_pnl_p4
        symbol_net_total_p4 += net_pnl_p4
        pnl_rows.append(
            {
                "date": trade_date,
                "symbol": symbol,
                "opening_holding_number": opening_quantity,
                "opening_price": _price(opening_price_p4, scale),
                "opening_price_p4": opening_price_p4,
                "opening_notional": _money(opening_value_p4, scale),
                "buy_number": buy_quantity,
                "buy_vwap": (
                    _money(bought_p4, scale) / buy_quantity if buy_quantity else None
                ),
                "buy_notional": _money(bought_p4, scale),
                "sell_number": sell_quantity,
                "sell_vwap": (
                    _money(sold_p4, scale) / sell_quantity if sell_quantity else None
                ),
                "sell_notional": _money(sold_p4, scale),
                "closing_holding_number": closing_quantity,
                "close_price": _price(close_price_p4, scale),
                "close_price_p4": close_price_p4,
                "close_price_source": close_sources[symbol],
                "close_event_time": (
                    format_time_ms(close_times[symbol])
                    if close_times[symbol] is not None
                    else None
                ),
                "closing_notional": _money(closing_value_p4, scale),
                "overnight_mark_pnl": _money(overnight_pnl_p4, scale),
                "buy_timing_pnl": _money(buy_timing_pnl_p4, scale),
                "sell_timing_pnl": _money(sell_timing_pnl_p4, scale),
                "gross_pnl": _money(gross_pnl_p4, scale),
                "cost": _money(cost_p4, scale),
                "net_pnl": _money(net_pnl_p4, scale),
                "pnl_contribution": _ratio(net_pnl_p4, nav_start_p4),
                "opening_cost_basis": _money(
                    opening_cost_state.net_basis_p4, scale
                ),
                "opening_cost_basis_p4": opening_cost_state.net_basis_p4,
                "opening_unrealized_pnl": _money(
                    opening_symbol_unrealized_net_p4, scale
                ),
                "opening_unrealized_pnl_p4": opening_symbol_unrealized_net_p4,
                "released_cost_basis": _money(
                    released_net_basis_p4, scale
                ),
                "released_cost_basis_p4": released_net_basis_p4,
                "realized_pnl": _money(realized_net_p4, scale),
                "realized_pnl_p4": realized_net_p4,
                "realized_return_on_released_cost": _ratio(
                    realized_net_p4, released_net_basis_p4
                ),
                "closing_cost_basis": _money(
                    closing_cost_state.net_basis_p4, scale
                ),
                "closing_cost_basis_p4": closing_cost_state.net_basis_p4,
                "closing_unrealized_pnl": _money(
                    closing_symbol_unrealized_net_p4, scale
                ),
                "closing_unrealized_pnl_p4": closing_symbol_unrealized_net_p4,
                "unrealized_pnl_change": _money(
                    closing_symbol_unrealized_net_p4
                    - opening_symbol_unrealized_net_p4,
                    scale,
                ),
                "unrealized_pnl_change_p4": (
                    closing_symbol_unrealized_net_p4
                    - opening_symbol_unrealized_net_p4
                ),
                "closing_unrealized_return_on_cost": _ratio(
                    closing_symbol_unrealized_net_p4,
                    closing_cost_state.net_basis_p4,
                ),
            }
        )

    realized_gross_pnl_p4 = sum(realized_gross_by_symbol.values())
    realized_net_pnl_p4 = sum(realized_net_by_symbol.values())
    released_gross_cost_basis_p4 = sum(
        released_gross_basis_by_symbol.values()
    )
    released_net_cost_basis_p4 = sum(released_net_basis_by_symbol.values())
    closing_gross_cost_basis_p4 = sum(
        state.gross_basis_p4 for state in cost_ledger.states.values()
    )
    closing_net_cost_basis_p4 = sum(
        state.net_basis_p4 for state in cost_ledger.states.values()
    )
    closing_unrealized_gross_pnl_p4 = (
        closing_notional_p4 - closing_gross_cost_basis_p4
    )
    closing_unrealized_net_pnl_p4 = (
        closing_notional_p4 - closing_net_cost_basis_p4
    )
    account_pnl_p4 = nav_end_p4 - nav_start_p4
    if buy_cost_p4 + sell_cost_p4 != total_cost_p4:
        raise AssertionError("buy and sell costs do not equal total costs")
    if (
        realized_gross_pnl_p4
        + closing_unrealized_gross_pnl_p4
        - opening_unrealized_gross_pnl_p4
        != symbol_gross_total_p4
    ):
        raise AssertionError("account gross realized/unrealized PnL does not reconcile")
    if (
        realized_net_pnl_p4
        + closing_unrealized_net_pnl_p4
        - opening_unrealized_net_pnl_p4
        != account_pnl_p4
    ):
        raise AssertionError("account net realized/unrealized PnL does not reconcile")
    if symbol_gross_total_p4 - total_cost_p4 != account_pnl_p4:
        raise AssertionError("account NAV change does not equal symbol PnL less costs")
    if symbol_net_total_p4 != account_pnl_p4:
        raise AssertionError("account NAV change does not equal total symbol net PnL")
    position_change_p4 = closing_notional_p4 - opening_notional_p4
    if position_change_p4 != buy_notional_p4 - sell_notional_p4 + symbol_gross_total_p4:
        raise AssertionError("position notional change does not reconcile with trades and PnL")
    cumulative_realized_gross_pnl_p4 = (
        pnl_carry.cumulative_realized_gross_pnl_p4 + realized_gross_pnl_p4
    )
    cumulative_realized_net_pnl_p4 = (
        pnl_carry.cumulative_realized_net_pnl_p4 + realized_net_pnl_p4
    )
    cumulative_cost_p4 = pnl_carry.cumulative_cost_p4 + total_cost_p4
    cumulative_net_pnl_p4 = nav_end_p4 - pnl_carry.initial_capital_p4
    cumulative_gross_pnl_p4 = cumulative_net_pnl_p4 + cumulative_cost_p4
    if (
        cumulative_realized_net_pnl_p4 + closing_unrealized_net_pnl_p4
        != cumulative_net_pnl_p4
    ):
        raise AssertionError("cumulative net realized/unrealized PnL does not reconcile")
    if (
        cumulative_realized_gross_pnl_p4 + closing_unrealized_gross_pnl_p4
        != cumulative_gross_pnl_p4
    ):
        raise AssertionError("cumulative gross realized/unrealized PnL does not reconcile")
    if cash_p4 < 0:
        warnings.append(
            f"the target-reaching assumption requires {-cash_p4 / scale:.4f} of financing"
        )

    final_rows = []
    for symbol in sorted(quantities):
        quantity = quantities[symbol]
        available = sellable.get(symbol, 0)
        value_p4 = quantity * close_prices[symbol]
        cost_state = cost_ledger.state(symbol)
        unrealized_net_p4 = value_p4 - cost_state.net_basis_p4
        final_rows.append(
            {
                "symbol": symbol,
                "holding_number": quantity,
                "sellable_number": available,
                "locked_number": quantity - available,
                "close_price": _price(close_prices[symbol], scale),
                "close_price_p4": close_prices[symbol],
                "closing_notional": _money(value_p4, scale),
                "closing_notional_p4": value_p4,
                "cost_basis": _money(cost_state.net_basis_p4, scale),
                "cost_basis_p4": cost_state.net_basis_p4,
                "average_cost": (
                    _money(cost_state.net_basis_p4, scale) / quantity
                ),
                "unrealized_pnl": _money(unrealized_net_p4, scale),
                "unrealized_pnl_p4": unrealized_net_p4,
                "unrealized_return_on_cost": _ratio(
                    unrealized_net_p4, cost_state.net_basis_p4
                ),
                "close_price_source": close_sources[symbol],
                "date": trade_date,
                "stage": chain.transitions[-1].stage,
                "nav_weight": _ratio(value_p4, nav_end_p4),
            }
        )

    timeline_rows.append(
        {
            "date": trade_date,
            "stage": "close",
            "target_time": "close",
            "cash": _money(cash_p4, scale),
            "cash_p4": cash_p4,
            "position_notional": _money(closing_notional_p4, scale),
            "position_notional_p4": closing_notional_p4,
            "nav": _money(nav_end_p4, scale),
            "nav_p4": nav_end_p4,
            "pnl": _money(account_pnl_p4, scale),
            "pnl_p4": account_pnl_p4,
            "realized_pnl": _money(realized_net_pnl_p4, scale),
            "realized_pnl_p4": realized_net_pnl_p4,
            "cost_basis": _money(closing_net_cost_basis_p4, scale),
            "cost_basis_p4": closing_net_cost_basis_p4,
            "unrealized_pnl": _money(
                closing_unrealized_net_pnl_p4, scale
            ),
            "unrealized_pnl_p4": closing_unrealized_net_pnl_p4,
        }
    )

    summary: Dict[str, object] = {
        "schema_version": ACCOUNTING_SCHEMA_VERSION,
        "trade_date": trade_date,
        "mode": chain.mode,
        "accounting_contract": dict(accounting_contract()),
        "previous_trade_date": chain.previous_trade_date,
        "opening": {
            "cash": _money(opening_cash_p4, scale),
            "position_notional": _money(opening_notional_p4, scale),
            "nav": _money(nav_start_p4, scale),
            "cost_basis": _money(opening_net_cost_basis_p4, scale),
            "unrealized_pnl": _money(
                opening_unrealized_net_pnl_p4, scale
            ),
        },
        "trading": {
            "buy_notional": _money(buy_notional_p4, scale),
            "sell_notional": _money(sell_notional_p4, scale),
            "net_trade_notional": _money(
                buy_notional_p4 - sell_notional_p4, scale
            ),
            "gross_trade_notional": _money(
                buy_notional_p4 + sell_notional_p4, scale
            ),
            "buy_cost": _money(buy_cost_p4, scale),
            "sell_cost": _money(sell_cost_p4, scale),
            "total_cost": _money(total_cost_p4, scale),
            "released_cost_basis": _money(
                released_net_cost_basis_p4, scale
            ),
            "turnover": _ratio(
                buy_notional_p4 + sell_notional_p4, nav_start_p4
            ),
        },
        "closing": {
            "cash": _money(cash_p4, scale),
            "position_notional": _money(closing_notional_p4, scale),
            "nav": _money(nav_end_p4, scale),
            "position_count": len(quantities),
            "cost_basis": _money(closing_net_cost_basis_p4, scale),
            "unrealized_pnl": _money(
                closing_unrealized_net_pnl_p4, scale
            ),
        },
        "performance": {
            "gross_pnl": _money(symbol_gross_total_p4, scale),
            "net_pnl": _money(account_pnl_p4, scale),
            "daily_return": _ratio(account_pnl_p4, nav_start_p4),
            "position_notional_change": _money(position_change_p4, scale),
            "realized_pnl": _money(realized_net_pnl_p4, scale),
            "realized_return_on_released_cost": _ratio(
                realized_net_pnl_p4, released_net_cost_basis_p4
            ),
            "unrealized_pnl_change": _money(
                closing_unrealized_net_pnl_p4
                - opening_unrealized_net_pnl_p4,
                scale,
            ),
            "closing_unrealized_return_on_cost": _ratio(
                closing_unrealized_net_pnl_p4,
                closing_net_cost_basis_p4,
            ),
            "cumulative_realized_pnl": _money(
                cumulative_realized_net_pnl_p4, scale
            ),
            "cumulative_pnl": _money(cumulative_net_pnl_p4, scale),
        },
        "raw": {
            "money_scale": scale,
            "cash_start_p4": opening_cash_p4,
            "opening_notional_p4": opening_notional_p4,
            "nav_start_p4": nav_start_p4,
            "buy_notional_p4": buy_notional_p4,
            "sell_notional_p4": sell_notional_p4,
            "buy_cost_p4": buy_cost_p4,
            "sell_cost_p4": sell_cost_p4,
            "total_cost_p4": total_cost_p4,
            "cash_end_p4": cash_p4,
            "closing_notional_p4": closing_notional_p4,
            "nav_end_p4": nav_end_p4,
            "gross_pnl_p4": symbol_gross_total_p4,
            "net_pnl_p4": account_pnl_p4,
            "initial_capital_p4": pnl_carry.initial_capital_p4,
            "opening_cost_basis_p4": opening_net_cost_basis_p4,
            "released_cost_basis_p4": released_net_cost_basis_p4,
            "realized_pnl_p4": realized_net_pnl_p4,
            "opening_unrealized_pnl_p4": opening_unrealized_net_pnl_p4,
            "closing_cost_basis_p4": closing_net_cost_basis_p4,
            "closing_unrealized_pnl_p4": closing_unrealized_net_pnl_p4,
            "cumulative_realized_pnl_p4": cumulative_realized_net_pnl_p4,
            "cumulative_cost_p4": cumulative_cost_p4,
            "cumulative_pnl_p4": cumulative_net_pnl_p4,
        },
        "assumptions": {
            "target_positions_are_fully_reached_at_target_time": not bool(
                suspended_transition_rows
            ),
            "target_differences_define_estimated_trade_quantity": True,
            "level2_window_trades_define_vwap_price_only": True,
            "manifest_absent_symbols_are_treated_as_suspended": True,
            "suspended_target_changes_are_not_executed": True,
            "suspended_existing_positions_use_zero_return": True,
            "orders_files_are_not_account_position_inputs": True,
            "accounting_contract": dict(accounting_contract()),
            "cost_basis_source": cost_basis_source,
            "corporate_actions_and_cash_dividends_are_not_modeled": True,
            "unrealized_pnl_excludes_future_exit_costs": True,
            "bootstrap_starts_from_cash_and_zero_holdings": chain.mode == "bootstrap",
            "bootstrap_window": {
                "start": format_time_ms(config.bootstrap_start_ms),
                "target": format_time_ms(config.bootstrap_target_ms),
            },
            "cost_rates": {
                "commission_rate": str(config.costs.commission_rate),
                "minimum_commission": _money(
                    config.costs.minimum_commission_p4, scale
                ),
                "sell_stamp_duty_rate": str(
                    config.costs.sell_stamp_duty_rate
                ),
                "transfer_fee_rate": str(config.costs.transfer_fee_rate),
            },
        },
        "warnings": warnings,
    }
    cost_basis_state: Dict[str, object] = {
        "schema_version": ACCOUNTING_SCHEMA_VERSION,
        "trade_date": trade_date,
        "accounting_contract": dict(accounting_contract()),
        "positions": [
            {
                "symbol": symbol,
                "quantity": state.quantity,
                "gross_basis_p4": state.gross_basis_p4,
                "net_basis_p4": state.net_basis_p4,
            }
            for symbol, state in sorted(cost_ledger.states.items())
        ],
        "carry": {
            "initial_capital_p4": pnl_carry.initial_capital_p4,
            "cumulative_realized_gross_pnl_p4": (
                cumulative_realized_gross_pnl_p4
            ),
            "cumulative_realized_net_pnl_p4": cumulative_realized_net_pnl_p4,
            "cumulative_cost_p4": cumulative_cost_p4,
        },
    }
    audit: Dict[str, object] = {
        "schema_version": ACCOUNTING_SCHEMA_VERSION,
        "trade_date": trade_date,
        "mode": chain.mode,
        "run_status": "ok_with_warnings" if warnings else "ok",
        "accounting_contract": dict(accounting_contract()),
        "cost_basis": {
            "source": cost_basis_source,
            "history_inputs": [str(path) for path in cost_history_input_paths],
        },
        "level2": {
            "root": str(level2.date_root),
            "layout": "SYMBOL/events.parquet",
            "schema_version": config.level2.schema_version,
            "event_files": [str(path) for path in level2.event_paths],
            "events_manifest": (
                str(level2.manifest_path)
                if level2.manifest_path is not None
                else None
            ),
            "suspended_symbols": list(level2.suspended_symbols),
            "suspended_policy": {
                "target_changes": "skipped",
                "position_quantity": "carried",
                "mark_return": 0,
            },
        },
        "suspended_transitions": suspended_transition_rows,
        "transitions": [
            {
                "stage": item.stage,
                "window": item.window,
                "window_start": format_time_ms(item.start_ms),
                "target_time": format_time_ms(item.target_ms),
                "target": str(item.target.path),
                "sellable": str(item.sellable_path) if item.sellable_path else None,
            }
            for item in chain.transitions
        ],
        "reconciliation": {
            "final_holdings_equal_last_theoretical_target": (
                quantities == last_theoretical_target_quantities
            ),
            "final_holdings_equal_effective_target": True,
            "every_stage_sellable_matches_target_sellable": not bool(
                suspended_transition_rows
            ),
            "every_stage_effective_sellable_reconciles": True,
            "suspended_target_changes_are_carried_without_trades": True,
            "t_plus_one_enforced_on_every_sale": True,
            "cash_plus_positions_equals_nav": True,
            "symbol_pnl_equals_account_pnl": True,
            "notional_change_equals_net_trades_plus_gross_pnl": True,
            "cost_basis_quantity_equals_holdings": True,
            "daily_pnl_equals_realized_plus_unrealized_change": True,
            "cumulative_pnl_equals_realized_plus_unrealized": True,
            "fully_closed_positions_have_zero_cost_basis": True,
        },
        "warnings": warnings,
    }
    return AccountingResult(
        trade_date=trade_date,
        mode=chain.mode,
        fills=pd.DataFrame(fill_rows, columns=FILL_COLUMNS),
        timeline=pd.DataFrame(timeline_rows),
        final_positions=pd.DataFrame(final_rows, columns=FINAL_POSITION_COLUMNS),
        symbol_pnl=pd.DataFrame(pnl_rows, columns=SYMBOL_PNL_COLUMNS),
        stage_positions=stage_positions,
        summary=summary,
        audit=audit,
        cost_basis_state=cost_basis_state,
        input_paths=tuple(chain.input_paths) + cost_history_input_paths + (
            config.source_path,
            config.position_config_path,
        )
        + level2.input_paths,
    )
