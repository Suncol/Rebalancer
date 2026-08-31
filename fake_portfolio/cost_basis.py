from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

import exchange_calendars as xcals
import pandas as pd


ACCOUNTING_SCHEMA_VERSION = 2
ACCOUNTING_CONTRACT_VERSION = "fake_portfolio_accounting_v2"
COST_BASIS_METHOD = "moving_weighted_average"
COST_BASIS_STATE_FILENAME = "cost_basis_state.json"


def accounting_contract() -> Mapping[str, object]:
    return {
        "version": ACCOUNTING_CONTRACT_VERSION,
        "cost_basis_method": COST_BASIS_METHOD,
        "buy_cost_treatment": "capitalized_in_net_cost_basis",
        "sell_cost_treatment": "deducted_from_realized_net_pnl",
        "unrealized_exit_cost": "excluded_until_sale",
        "rounding": "integer_p4_half_up_with_exact_full_liquidation",
    }


def _round_ratio(numerator: int, denominator: int) -> int:
    if numerator < 0 or denominator <= 0:
        raise ValueError("cost basis ratio expects nonnegative values")
    quotient, remainder = divmod(numerator, denominator)
    return quotient + int(remainder * 2 >= denominator)


def _integer(value: object, label: str, *, minimum: Optional[int] = None) -> int:
    text = str(value).strip()
    if text.endswith(".0"):
        text = text[:-2]
    try:
        parsed = int(text)
    except ValueError as exc:
        raise ValueError(f"{label} must be an integer") from exc
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{label} must be at least {minimum}")
    return parsed


def _date_text(value: object) -> str:
    text = str(value).strip()
    return text[:-2] if text.endswith(".0") else text


@dataclass(frozen=True)
class CostBasisState:
    quantity: int
    gross_basis_p4: int
    net_basis_p4: int

    def __post_init__(self) -> None:
        if self.quantity < 0 or self.gross_basis_p4 < 0 or self.net_basis_p4 < 0:
            raise ValueError("cost basis state cannot contain negative values")
        if self.net_basis_p4 < self.gross_basis_p4:
            raise ValueError("net cost basis cannot be lower than gross cost basis")
        if self.quantity == 0 and (self.gross_basis_p4 or self.net_basis_p4):
            raise ValueError("zero quantity must have zero cost basis")
        if self.quantity > 0 and self.gross_basis_p4 == 0:
            raise ValueError("positive quantity must have positive gross cost basis")


@dataclass(frozen=True)
class CostBasisMovement:
    side: str
    quantity: int
    gross_basis_added_p4: int
    net_basis_added_p4: int
    gross_basis_released_p4: int
    net_basis_released_p4: int
    realized_gross_pnl_p4: int
    realized_net_pnl_p4: int
    remaining: CostBasisState


class CostBasisLedger:
    def __init__(self, states: Optional[Mapping[str, CostBasisState]] = None):
        self._states: Dict[str, CostBasisState] = dict(states or {})

    @property
    def states(self) -> Mapping[str, CostBasisState]:
        return dict(self._states)

    def state(self, symbol: str) -> CostBasisState:
        return self._states.get(symbol, CostBasisState(0, 0, 0))

    def buy(
        self,
        symbol: str,
        quantity: int,
        notional_p4: int,
        buy_cost_p4: int,
    ) -> CostBasisMovement:
        if quantity <= 0 or notional_p4 <= 0 or buy_cost_p4 < 0:
            raise ValueError("buy cost basis inputs are invalid")
        before = self.state(symbol)
        gross_added = notional_p4
        net_added = notional_p4 + buy_cost_p4
        after = CostBasisState(
            quantity=before.quantity + quantity,
            gross_basis_p4=before.gross_basis_p4 + gross_added,
            net_basis_p4=before.net_basis_p4 + net_added,
        )
        self._states[symbol] = after
        return CostBasisMovement(
            side="BUY",
            quantity=quantity,
            gross_basis_added_p4=gross_added,
            net_basis_added_p4=net_added,
            gross_basis_released_p4=0,
            net_basis_released_p4=0,
            realized_gross_pnl_p4=0,
            realized_net_pnl_p4=0,
            remaining=after,
        )

    def sell(
        self,
        symbol: str,
        quantity: int,
        proceeds_p4: int,
        sell_cost_p4: int,
    ) -> CostBasisMovement:
        if quantity <= 0 or proceeds_p4 <= 0 or sell_cost_p4 < 0:
            raise ValueError("sell cost basis inputs are invalid")
        before = self.state(symbol)
        if quantity > before.quantity:
            raise ValueError(
                f"cost basis sale exceeds holdings for {symbol}: "
                f"requested={quantity}, holding={before.quantity}"
            )
        if quantity == before.quantity:
            gross_released = before.gross_basis_p4
            net_released = before.net_basis_p4
        else:
            gross_released = _round_ratio(
                before.gross_basis_p4 * quantity, before.quantity
            )
            net_released = _round_ratio(
                before.net_basis_p4 * quantity, before.quantity
            )
        remaining_quantity = before.quantity - quantity
        remaining = CostBasisState(
            quantity=remaining_quantity,
            gross_basis_p4=before.gross_basis_p4 - gross_released,
            net_basis_p4=before.net_basis_p4 - net_released,
        )
        if remaining_quantity:
            self._states[symbol] = remaining
        else:
            self._states.pop(symbol, None)
        return CostBasisMovement(
            side="SELL",
            quantity=quantity,
            gross_basis_added_p4=0,
            net_basis_added_p4=0,
            gross_basis_released_p4=gross_released,
            net_basis_released_p4=net_released,
            realized_gross_pnl_p4=proceeds_p4 - gross_released,
            realized_net_pnl_p4=proceeds_p4 - sell_cost_p4 - net_released,
            remaining=remaining,
        )


@dataclass(frozen=True)
class PnlCarry:
    initial_capital_p4: int
    cumulative_realized_gross_pnl_p4: int
    cumulative_realized_net_pnl_p4: int
    cumulative_cost_p4: int


@dataclass(frozen=True)
class DailyCostBasisMetrics:
    trade_date: str
    realized_gross_pnl_p4: int
    realized_net_pnl_p4: int
    released_gross_cost_basis_p4: int
    released_net_cost_basis_p4: int
    opening_unrealized_gross_pnl_p4: int
    opening_unrealized_net_pnl_p4: int
    closing_unrealized_gross_pnl_p4: int
    closing_unrealized_net_pnl_p4: int
    cumulative_realized_gross_pnl_p4: int
    cumulative_realized_net_pnl_p4: int
    cumulative_cost_p4: int


@dataclass(frozen=True)
class CostBasisHistory:
    states: Mapping[str, CostBasisState]
    carry: PnlCarry
    daily_metrics: Mapping[str, DailyCostBasisMetrics]
    input_paths: Tuple[Path, ...]


@dataclass(frozen=True)
class PreviousCostBasis:
    states: Mapping[str, CostBasisState]
    carry: PnlCarry
    input_paths: Tuple[Path, ...]
    source: str


def _load_internal_cost_basis_state(
    path: Path, trade_date: str
) -> Tuple[Mapping[str, CostBasisState], PnlCarry]:
    payload = _read_json_object(path)
    if payload.get("schema_version") != ACCOUNTING_SCHEMA_VERSION:
        raise ValueError(f"cost basis state schema is invalid: {path}")
    if str(payload.get("trade_date")) != trade_date:
        raise ValueError(f"cost basis state date does not match {trade_date}: {path}")
    if payload.get("accounting_contract") != dict(accounting_contract()):
        raise ValueError(f"cost basis state contract does not match: {path}")
    raw_positions = payload.get("positions")
    if not isinstance(raw_positions, list):
        raise ValueError(f"cost basis state positions must be a list: {path}")
    states: Dict[str, CostBasisState] = {}
    for index, raw_position in enumerate(raw_positions):
        if not isinstance(raw_position, dict):
            raise ValueError(f"cost basis state position {index} is invalid: {path}")
        symbol = str(raw_position.get("symbol", "")).strip().upper()
        if not symbol or symbol in states:
            raise ValueError(f"duplicate or invalid cost basis symbol: {symbol!r}")
        states[symbol] = CostBasisState(
            quantity=_integer(
                raw_position.get("quantity"), f"state quantity {index}", minimum=1
            ),
            gross_basis_p4=_integer(
                raw_position.get("gross_basis_p4"),
                f"state gross basis {index}",
                minimum=1,
            ),
            net_basis_p4=_integer(
                raw_position.get("net_basis_p4"),
                f"state net basis {index}",
                minimum=1,
            ),
        )
    raw_carry = payload.get("carry")
    if not isinstance(raw_carry, dict):
        raise ValueError(f"cost basis state carry must be an object: {path}")
    carry = PnlCarry(
        initial_capital_p4=_integer(
            raw_carry.get("initial_capital_p4"),
            "state initial_capital_p4",
            minimum=1,
        ),
        cumulative_realized_gross_pnl_p4=_integer(
            raw_carry.get("cumulative_realized_gross_pnl_p4"),
            "state cumulative_realized_gross_pnl_p4",
        ),
        cumulative_realized_net_pnl_p4=_integer(
            raw_carry.get("cumulative_realized_net_pnl_p4"),
            "state cumulative_realized_net_pnl_p4",
        ),
        cumulative_cost_p4=_integer(
            raw_carry.get("cumulative_cost_p4"),
            "state cumulative_cost_p4",
            minimum=0,
        ),
    )
    return states, carry


def _read_json_object(path: Path) -> Mapping[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"JSON root must be an object: {path}")
    return payload


def _summary_raw(summary: Mapping[str, object], path: Path) -> Mapping[str, object]:
    raw = summary.get("raw")
    if not isinstance(raw, dict):
        raise ValueError(f"daily summary has no raw fixed-point values: {path}")
    return raw


def _dated_roots(data_root: Path, through_date: str) -> Tuple[Path, ...]:
    roots = tuple(
        path
        for path in sorted(data_root.iterdir())
        if path.is_dir()
        and len(path.name) == 8
        and path.name.isdigit()
        and path.name <= through_date
    )
    if not roots or roots[-1].name != through_date:
        raise FileNotFoundError(
            f"fake portfolio history does not reach {through_date}: {data_root}"
        )
    return roots


def _load_final_positions(
    path: Path,
    trade_date: str,
    *,
    require_cost_basis: bool,
) -> Tuple[Dict[str, int], Dict[str, int], int]:
    frame = pd.read_csv(path, dtype="string", keep_default_na=False)
    required = {
        "symbol",
        "holding_number",
        "close_price_p4",
        "closing_notional_p4",
        "date",
    }
    if require_cost_basis:
        required.add("cost_basis_p4")
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"final positions are missing columns {sorted(missing)}: {path}")
    quantities: Dict[str, int] = {}
    cost_basis: Dict[str, int] = {}
    closing_market_p4 = 0
    for index, row in frame.iterrows():
        symbol = str(row["symbol"]).strip().upper()
        if not symbol or symbol in quantities:
            raise ValueError(f"invalid or duplicate final position symbol: {symbol!r}")
        if _date_text(row["date"]) != trade_date:
            raise ValueError(f"final position date does not match {trade_date}: {path}")
        quantity = _integer(row["holding_number"], f"holding row {index}", minimum=1)
        close_price_p4 = _integer(
            row["close_price_p4"], f"close price row {index}", minimum=1
        )
        notional_p4 = _integer(
            row["closing_notional_p4"], f"closing notional row {index}", minimum=1
        )
        if quantity * close_price_p4 != notional_p4:
            raise ValueError(f"final position value does not reconcile for {symbol}: {path}")
        quantities[symbol] = quantity
        closing_market_p4 += notional_p4
        if require_cost_basis:
            cost_basis[symbol] = _integer(
                row["cost_basis_p4"],
                f"cost basis row {index}",
                minimum=1,
            )
    return quantities, cost_basis, closing_market_p4


def _validate_session_chain(
    roots: Tuple[Path, ...], summaries: Mapping[str, Mapping[str, object]]
) -> None:
    calendar = xcals.get_calendar("XSHG")
    for index, root in enumerate(roots):
        date = pd.Timestamp(root.name)
        if not calendar.is_session(date):
            raise ValueError(f"fake portfolio history date is not an XSHG session: {root}")
        summary = summaries[root.name]
        if str(summary.get("trade_date")) != root.name:
            raise ValueError(f"daily summary date does not match directory: {root}")
        mode = str(summary.get("mode"))
        previous = summary.get("previous_trade_date")
        if index == 0:
            if mode != "bootstrap" or previous is not None:
                raise ValueError(
                    "fake portfolio history must start with a bootstrap summary"
                )
            continue
        expected_previous = roots[index - 1].name
        calendar_previous = calendar.previous_session(date)
        if calendar_previous.tzinfo is not None:
            calendar_previous = calendar_previous.tz_localize(None)
        if pd.Timestamp(calendar_previous).strftime("%Y%m%d") != expected_previous:
            raise ValueError(
                f"fake portfolio history has a missing XSHG session before {root.name}"
            )
        if mode != "intraday" or str(previous) != expected_previous:
            raise ValueError(
                f"fake portfolio history link is invalid for {root.name}: "
                f"previous={previous!r}"
            )


def _apply_fill_history(
    ledger: CostBasisLedger,
    path: Path,
    trade_date: str,
    expected_mode: str,
) -> Tuple[int, int, int, int, int]:
    frame = pd.read_csv(path, dtype="string", keep_default_na=False)
    required = {
        "date",
        "mode",
        "stage",
        "symbol",
        "side",
        "before_holding_number",
        "target_holding_number",
        "estimated_fill_number",
        "fill_notional_p4",
        "total_cost_p4",
    }
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"estimated fills are missing columns {sorted(missing)}: {path}")
    realized_gross_p4 = 0
    realized_net_p4 = 0
    released_gross_p4 = 0
    released_net_p4 = 0
    total_cost_p4 = 0
    stage_order = {
        "bootstrap": 0,
        "0930": 1,
        "0936": 2,
        "1035": 3,
        "1310": 4,
        "1405": 5,
    }
    previous_stage_order = -1
    for index, row in frame.iterrows():
        if _date_text(row["date"]) != trade_date:
            raise ValueError(f"estimated fill date does not match {trade_date}: {path}")
        if str(row["mode"]).strip() != expected_mode:
            raise ValueError(f"estimated fill mode does not match {expected_mode}: {path}")
        stage = str(row["stage"]).strip().removesuffix(".0").zfill(4)
        if stage not in stage_order:
            raise ValueError(f"unknown estimated fill stage {stage!r}: {path}")
        if expected_mode == "bootstrap" and stage != "bootstrap":
            raise ValueError(f"bootstrap history contains intraday stage {stage}: {path}")
        if expected_mode == "intraday" and stage == "bootstrap":
            raise ValueError(f"intraday history contains bootstrap fill: {path}")
        current_stage_order = stage_order[stage]
        if current_stage_order < previous_stage_order:
            raise ValueError(f"estimated fills are not in stage order: {path}")
        previous_stage_order = current_stage_order
        symbol = str(row["symbol"]).strip().upper()
        side = str(row["side"]).strip().upper()
        before_quantity = _integer(
            row["before_holding_number"], f"before holding row {index}", minimum=0
        )
        target_quantity = _integer(
            row["target_holding_number"], f"target holding row {index}", minimum=0
        )
        quantity = _integer(
            row["estimated_fill_number"], f"fill quantity row {index}", minimum=1
        )
        notional_p4 = _integer(
            row["fill_notional_p4"], f"fill notional row {index}", minimum=1
        )
        cost_p4 = _integer(
            row["total_cost_p4"], f"fill cost row {index}", minimum=0
        )
        if ledger.state(symbol).quantity != before_quantity:
            raise ValueError(
                f"estimated fill opening quantity does not match cost history: "
                f"date={trade_date}, symbol={symbol}, row={index}"
            )
        if side == "BUY":
            if target_quantity != before_quantity + quantity:
                raise ValueError(f"buy fill quantities do not reconcile at row {index}: {path}")
            movement = ledger.buy(symbol, quantity, notional_p4, cost_p4)
        elif side == "SELL":
            if target_quantity != before_quantity - quantity:
                raise ValueError(f"sell fill quantities do not reconcile at row {index}: {path}")
            movement = ledger.sell(symbol, quantity, notional_p4, cost_p4)
        else:
            raise ValueError(f"estimated fill side must be BUY or SELL: {path}")
        if movement.remaining.quantity != target_quantity:
            raise AssertionError("cost basis movement did not reach fill target quantity")
        realized_gross_p4 += movement.realized_gross_pnl_p4
        realized_net_p4 += movement.realized_net_pnl_p4
        released_gross_p4 += movement.gross_basis_released_p4
        released_net_p4 += movement.net_basis_released_p4
        total_cost_p4 += cost_p4
    return (
        realized_gross_p4,
        realized_net_p4,
        released_gross_p4,
        released_net_p4,
        total_cost_p4,
    )


def replay_cost_basis_history(data_root: Path, through_date: str) -> CostBasisHistory:
    roots = _dated_roots(data_root, str(through_date))
    summaries: Dict[str, Mapping[str, object]] = {}
    input_paths = []
    for root in roots:
        summary_path = root / "daily_summary.json"
        if not summary_path.is_file():
            raise FileNotFoundError(f"daily summary is missing from history: {summary_path}")
        summaries[root.name] = _read_json_object(summary_path)
    _validate_session_chain(roots, summaries)

    ledger = CostBasisLedger()
    daily_metrics: Dict[str, DailyCostBasisMetrics] = {}
    carry: Optional[PnlCarry] = None
    previous_closing_market_p4 = 0
    seen_schema_2 = False
    for root in roots:
        trade_date = root.name
        summary_path = root / "daily_summary.json"
        fills_path = root / "estimated_fills.csv"
        final_path = root / "final_positions.csv"
        for path in (summary_path, fills_path, final_path):
            if not path.is_file():
                raise FileNotFoundError(f"cost basis history input is missing: {path}")
        input_paths.extend((summary_path, fills_path, final_path))
        summary = summaries[trade_date]
        raw = _summary_raw(summary, summary_path)
        schema_version = _integer(
            summary.get("schema_version", 1), "summary schema_version", minimum=1
        )
        if schema_version not in (1, ACCOUNTING_SCHEMA_VERSION):
            raise ValueError(
                f"unsupported fake portfolio accounting schema version: {schema_version}"
            )
        if schema_version == ACCOUNTING_SCHEMA_VERSION:
            seen_schema_2 = True
        elif seen_schema_2:
            raise ValueError(
                f"legacy accounting schema cannot follow schema 2: {trade_date}"
            )
        if (
            schema_version == ACCOUNTING_SCHEMA_VERSION
            and summary.get("accounting_contract") != dict(accounting_contract())
        ):
            raise ValueError(
                f"version 2 accounting contract does not match for {trade_date}"
            )
        state_path: Optional[Path] = None
        persisted_internal_states: Optional[Mapping[str, CostBasisState]] = None
        persisted_carry: Optional[PnlCarry] = None
        if schema_version == ACCOUNTING_SCHEMA_VERSION:
            state_path = root / COST_BASIS_STATE_FILENAME
            if not state_path.is_file():
                raise FileNotFoundError(
                    f"version 2 cost basis state is missing: {state_path}"
                )
            input_paths.append(state_path)
            persisted_internal_states, persisted_carry = (
                _load_internal_cost_basis_state(state_path, trade_date)
            )
        opening_notional_p4 = _integer(
            raw["opening_notional_p4"], "opening_notional_p4", minimum=0
        )
        if opening_notional_p4 != previous_closing_market_p4:
            raise ValueError(
                f"opening position notional does not continue prior close for {trade_date}"
            )
        opening_gross_basis_p4 = sum(
            state.gross_basis_p4 for state in ledger.states.values()
        )
        opening_net_basis_p4 = sum(
            state.net_basis_p4 for state in ledger.states.values()
        )
        opening_unrealized_gross_p4 = (
            opening_notional_p4 - opening_gross_basis_p4
        )
        opening_unrealized_net_p4 = opening_notional_p4 - opening_net_basis_p4

        (
            realized_gross_p4,
            realized_net_p4,
            released_gross_p4,
            released_net_p4,
            fill_cost_p4,
        ) = _apply_fill_history(
            ledger, fills_path, trade_date, expected_mode=str(summary["mode"])
        )
        quantities, persisted_net_basis, closing_market_p4 = _load_final_positions(
            final_path,
            trade_date,
            require_cost_basis=schema_version == ACCOUNTING_SCHEMA_VERSION,
        )
        replay_quantities = {
            symbol: state.quantity for symbol, state in ledger.states.items()
        }
        if quantities != replay_quantities:
            raise ValueError(
                f"replayed cost basis holdings differ from final positions: {final_path}"
            )
        if schema_version == ACCOUNTING_SCHEMA_VERSION:
            if persisted_internal_states != ledger.states:
                raise ValueError(
                    f"internal cost basis state differs from replayed history: {state_path}"
                )
            expected_net_basis = {
                symbol: state.net_basis_p4
                for symbol, state in ledger.states.items()
            }
            if persisted_net_basis != expected_net_basis:
                raise ValueError(
                    f"reported cost basis differs from internal net basis: {final_path}"
                )
        closing_gross_basis_p4 = sum(
            state.gross_basis_p4 for state in ledger.states.values()
        )
        closing_net_basis_p4 = sum(
            state.net_basis_p4 for state in ledger.states.values()
        )
        closing_unrealized_gross_p4 = closing_market_p4 - closing_gross_basis_p4
        closing_unrealized_net_p4 = closing_market_p4 - closing_net_basis_p4
        gross_pnl_p4 = _integer(raw["gross_pnl_p4"], "gross_pnl_p4")
        net_pnl_p4 = _integer(raw["net_pnl_p4"], "net_pnl_p4")
        total_cost_p4 = _integer(raw["total_cost_p4"], "total_cost_p4", minimum=0)
        if fill_cost_p4 != total_cost_p4:
            raise ValueError(f"fill costs do not match daily summary for {trade_date}")
        if (
            realized_gross_p4
            + closing_unrealized_gross_p4
            - opening_unrealized_gross_p4
            != gross_pnl_p4
        ):
            raise ValueError(
                f"gross realized/unrealized history does not reconcile for {trade_date}"
            )
        if (
            realized_net_p4
            + closing_unrealized_net_p4
            - opening_unrealized_net_p4
            != net_pnl_p4
        ):
            raise ValueError(
                f"net realized/unrealized history does not reconcile for {trade_date}"
            )

        if carry is None:
            initial_capital_p4 = _integer(
                raw["nav_start_p4"], "bootstrap nav_start_p4", minimum=1
            )
            carry = PnlCarry(initial_capital_p4, 0, 0, 0)
        carry = PnlCarry(
            initial_capital_p4=carry.initial_capital_p4,
            cumulative_realized_gross_pnl_p4=(
                carry.cumulative_realized_gross_pnl_p4 + realized_gross_p4
            ),
            cumulative_realized_net_pnl_p4=(
                carry.cumulative_realized_net_pnl_p4 + realized_net_p4
            ),
            cumulative_cost_p4=carry.cumulative_cost_p4 + total_cost_p4,
        )
        nav_end_p4 = _integer(raw["nav_end_p4"], "nav_end_p4")
        cumulative_net_pnl_p4 = nav_end_p4 - carry.initial_capital_p4
        if (
            carry.cumulative_realized_net_pnl_p4 + closing_unrealized_net_p4
            != cumulative_net_pnl_p4
        ):
            raise ValueError(f"cumulative net PnL does not reconcile for {trade_date}")
        if (
            carry.cumulative_realized_gross_pnl_p4
            + closing_unrealized_gross_p4
            != cumulative_net_pnl_p4 + carry.cumulative_cost_p4
        ):
            raise ValueError(f"cumulative gross PnL does not reconcile for {trade_date}")

        cumulative_pnl_p4 = cumulative_net_pnl_p4
        expected_v2 = {
            "initial_capital_p4": carry.initial_capital_p4,
            "opening_cost_basis_p4": opening_net_basis_p4,
            "released_cost_basis_p4": released_net_p4,
            "realized_pnl_p4": realized_net_p4,
            "opening_unrealized_pnl_p4": opening_unrealized_net_p4,
            "closing_cost_basis_p4": closing_net_basis_p4,
            "closing_unrealized_pnl_p4": closing_unrealized_net_p4,
            "cumulative_realized_pnl_p4": carry.cumulative_realized_net_pnl_p4,
            "cumulative_cost_p4": carry.cumulative_cost_p4,
            "cumulative_pnl_p4": cumulative_pnl_p4,
        }
        if schema_version == ACCOUNTING_SCHEMA_VERSION:
            mismatched = {
                key: {"expected": expected, "actual": raw.get(key)}
                for key, expected in expected_v2.items()
                if _integer(raw.get(key), key) != expected
            }
            if mismatched:
                raise ValueError(
                    "version 2 cost basis summary does not reconcile for "
                    f"{trade_date}: {mismatched}"
                )
            if persisted_carry != carry:
                raise ValueError(
                    f"internal cost basis carry differs from replayed history: {state_path}"
                )
        daily_metrics[trade_date] = DailyCostBasisMetrics(
            trade_date=trade_date,
            realized_gross_pnl_p4=realized_gross_p4,
            realized_net_pnl_p4=realized_net_p4,
            released_gross_cost_basis_p4=released_gross_p4,
            released_net_cost_basis_p4=released_net_p4,
            opening_unrealized_gross_pnl_p4=opening_unrealized_gross_p4,
            opening_unrealized_net_pnl_p4=opening_unrealized_net_p4,
            closing_unrealized_gross_pnl_p4=closing_unrealized_gross_p4,
            closing_unrealized_net_pnl_p4=closing_unrealized_net_p4,
            cumulative_realized_gross_pnl_p4=carry.cumulative_realized_gross_pnl_p4,
            cumulative_realized_net_pnl_p4=carry.cumulative_realized_net_pnl_p4,
            cumulative_cost_p4=carry.cumulative_cost_p4,
        )
        previous_closing_market_p4 = closing_market_p4

    if carry is None:
        raise AssertionError("cost basis history has no carry state")
    return CostBasisHistory(
        states=ledger.states,
        carry=carry,
        daily_metrics=daily_metrics,
        input_paths=tuple(input_paths),
    )


def load_previous_cost_basis(
    data_root: Path,
    previous_trade_date: str,
    expected_quantities: Optional[Mapping[str, int]] = None,
) -> PreviousCostBasis:
    day_root = data_root / previous_trade_date
    summary_path = day_root / "daily_summary.json"
    final_path = day_root / "final_positions.csv"
    state_path = day_root / COST_BASIS_STATE_FILENAME
    summary = _read_json_object(summary_path)
    schema_version = _integer(
        summary.get("schema_version", 1), "summary schema_version", minimum=1
    )
    if schema_version < ACCOUNTING_SCHEMA_VERSION:
        history = replay_cost_basis_history(data_root, previous_trade_date)
        result = PreviousCostBasis(
            states=history.states,
            carry=history.carry,
            input_paths=history.input_paths,
            source="legacy_history_replay",
        )
    elif schema_version == ACCOUNTING_SCHEMA_VERSION:
        if summary.get("accounting_contract") != dict(accounting_contract()):
            raise ValueError("previous version 2 accounting contract does not match")
        quantities, persisted_net_basis, closing_market_p4 = _load_final_positions(
            final_path, previous_trade_date, require_cost_basis=True
        )
        states, carry = _load_internal_cost_basis_state(
            state_path, previous_trade_date
        )
        state_quantities = {
            symbol: state.quantity for symbol, state in states.items()
        }
        if quantities != state_quantities:
            raise ValueError(
                "previous internal cost basis quantities do not match final positions"
            )
        state_net_basis = {
            symbol: state.net_basis_p4 for symbol, state in states.items()
        }
        if persisted_net_basis != state_net_basis:
            raise ValueError(
                "previous reported cost basis does not match internal net basis"
            )
        raw = _summary_raw(summary, summary_path)
        gross_basis_p4 = sum(item.gross_basis_p4 for item in states.values())
        net_basis_p4 = sum(item.net_basis_p4 for item in states.values())
        unrealized_gross_p4 = closing_market_p4 - gross_basis_p4
        unrealized_net_p4 = closing_market_p4 - net_basis_p4
        nav_end_p4 = _integer(raw["nav_end_p4"], "nav_end_p4")
        cumulative_net_p4 = nav_end_p4 - carry.initial_capital_p4
        if carry.cumulative_realized_net_pnl_p4 + unrealized_net_p4 != cumulative_net_p4:
            raise ValueError("previous version 2 net cost basis does not reconcile with NAV")
        if (
            carry.cumulative_realized_gross_pnl_p4 + unrealized_gross_p4
            != cumulative_net_p4 + carry.cumulative_cost_p4
        ):
            raise ValueError("previous version 2 gross cost basis does not reconcile with NAV")
        expected_summary = {
            "initial_capital_p4": carry.initial_capital_p4,
            "closing_cost_basis_p4": net_basis_p4,
            "closing_unrealized_pnl_p4": unrealized_net_p4,
            "cumulative_realized_pnl_p4": (
                carry.cumulative_realized_net_pnl_p4
            ),
            "cumulative_cost_p4": carry.cumulative_cost_p4,
            "cumulative_pnl_p4": cumulative_net_p4,
        }
        mismatched = {
            key: {"expected": expected, "actual": raw.get(key)}
            for key, expected in expected_summary.items()
            if _integer(raw.get(key), key) != expected
        }
        if mismatched:
            raise ValueError(
                "previous version 2 summary does not match internal cost basis "
                f"state: {mismatched}"
            )
        result = PreviousCostBasis(
            states=states,
            carry=carry,
            input_paths=(summary_path, final_path, state_path),
            source="previous_version_2_state",
        )
        if expected_quantities is None:
            expected_quantities = quantities
    else:
        raise ValueError(
            f"unsupported fake portfolio accounting schema version: {schema_version}"
        )
    if expected_quantities is not None:
        actual = {symbol: state.quantity for symbol, state in result.states.items()}
        if actual != dict(expected_quantities):
            raise ValueError("previous cost basis quantities do not match previous holdings")
    return result
