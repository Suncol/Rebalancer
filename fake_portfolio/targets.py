from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

import exchange_calendars as xcals
import pandas as pd

from get_position.generate_initial_position import SYMBOL_PATTERN
from get_position.run_intraday_rebalance import STAGE_EXECUTION_WINDOWS, STAGES

from .configuration import FakePortfolioConfig, format_time_ms, parse_time_ms


TARGET_REQUIRED = {"symbol", "weight", "holding_number", "date"}
TARGET_COLUMNS = ["symbol", "weight", "holding_number", "date"]
SELLABLE_REQUIRED = {
    "symbol",
    "holding_number",
    "sellable_number",
    "locked_number",
    "date",
    "stage",
}


def _integer(value: object, label: str, *, minimum: int = 0) -> int:
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be an integer") from exc
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        raise ValueError(f"{label} must be an integer")
    result = int(parsed)
    if result < minimum:
        raise ValueError(f"{label} must be at least {minimum}")
    return result


def _date_text(value: object) -> str:
    text = str(value).strip()
    if text.endswith(".0"):
        text = text[:-2]
    return text


def _stage_text(value: object) -> str:
    text = str(value).strip()
    if text.endswith(".0"):
        text = text[:-2]
    return text.zfill(4)


@dataclass(frozen=True)
class TargetPosition:
    path: Path
    holdings: Mapping[str, int]
    reference_price_p4: Mapping[str, int]
    frame: pd.DataFrame


@dataclass(frozen=True)
class TargetTransition:
    stage: str
    window: str
    start_ms: int
    target_ms: int
    target: TargetPosition
    sellable_path: Optional[Path]
    sellable: Mapping[str, int]
    locked: Mapping[str, int]


@dataclass(frozen=True)
class TargetChain:
    trade_date: str
    mode: str
    previous_trade_date: Optional[str]
    transitions: Tuple[TargetTransition, ...]
    previous_final_path: Optional[Path]
    previous_summary_path: Optional[Path]
    state_path: Optional[Path]
    input_paths: Tuple[Path, ...]


def previous_xshg_session(trade_date: str) -> str:
    text = str(trade_date)
    if len(text) != 8 or not text.isdigit():
        raise ValueError("trade date must use YYYYMMDD")
    date = pd.to_datetime(text, format="%Y%m%d", errors="raise")
    calendar = xcals.get_calendar("XSHG")
    if not calendar.is_session(date):
        raise ValueError(f"trade date is not an XSHG session: {trade_date}")
    previous = calendar.previous_session(date)
    if previous.tzinfo is not None:
        previous = previous.tz_localize(None)
    return pd.Timestamp(previous).strftime("%Y%m%d")


def load_target_position(
    path: Path, trade_date: str, capital_p4: int
) -> TargetPosition:
    if not path.is_file():
        raise FileNotFoundError(f"target position does not exist: {path}")
    frame = pd.read_csv(path, dtype="string", keep_default_na=False)
    missing = TARGET_REQUIRED.difference(frame.columns)
    if missing:
        raise ValueError(f"target position is missing columns {sorted(missing)}: {path}")
    if len(frame) == 0:
        empty = frame[TARGET_COLUMNS].copy()
        return TargetPosition(path=path, holdings={}, reference_price_p4={}, frame=empty)

    holdings: Dict[str, int] = {}
    reference: Dict[str, int] = {}
    normalized_rows = []
    for index, row in frame.iterrows():
        symbol = str(row["symbol"]).strip().upper()
        if SYMBOL_PATTERN.fullmatch(symbol) is None:
            raise ValueError(f"invalid symbol in target position: {symbol!r}")
        if symbol in holdings:
            raise ValueError(f"duplicate symbol in target position: {symbol}")
        quantity = _integer(
            row["holding_number"], f"target holding_number row {index}", minimum=1
        )
        if _date_text(row["date"]) != trade_date:
            raise ValueError(f"target position date does not match {trade_date}: {path}")
        try:
            weight = Decimal(str(row["weight"]).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"target weight row {index} must be numeric") from exc
        if not weight.is_finite() or weight < 0:
            raise ValueError(f"target weight row {index} must be finite and nonnegative")
        price_p4 = int(
            (weight * Decimal(capital_p4) / Decimal(quantity)).to_integral_value(
                rounding=ROUND_HALF_UP
            )
        )
        if price_p4 <= 0:
            raise ValueError(f"target implies a non-positive reference price: {symbol}")
        holdings[symbol] = quantity
        reference[symbol] = price_p4
        normalized_rows.append(
            {
                "symbol": symbol,
                "weight": str(weight),
                "holding_number": quantity,
                "date": trade_date,
                "reference_price_p4": price_p4,
            }
        )
    normalized = pd.DataFrame(normalized_rows).sort_values("symbol").reset_index(drop=True)
    return TargetPosition(
        path=path,
        holdings=holdings,
        reference_price_p4=reference,
        frame=normalized,
    )


def load_sellable_position(
    path: Path,
    trade_date: str,
    stage: str,
    target: TargetPosition,
) -> Tuple[Mapping[str, int], Mapping[str, int]]:
    if not path.is_file():
        raise FileNotFoundError(f"sellable position does not exist: {path}")
    frame = pd.read_csv(path, dtype="string", keep_default_na=False)
    missing = SELLABLE_REQUIRED.difference(frame.columns)
    if missing:
        raise ValueError(f"sellable position is missing columns {sorted(missing)}: {path}")
    holdings: Dict[str, int] = {}
    sellable: Dict[str, int] = {}
    locked: Dict[str, int] = {}
    for index, row in frame.iterrows():
        symbol = str(row["symbol"]).strip().upper()
        if SYMBOL_PATTERN.fullmatch(symbol) is None or symbol in holdings:
            raise ValueError(f"invalid or duplicate symbol in sellable position: {symbol!r}")
        quantity = _integer(
            row["holding_number"], f"sellable holding_number row {index}", minimum=1
        )
        available = _integer(
            row["sellable_number"], f"sellable_number row {index}", minimum=0
        )
        locked_quantity = _integer(
            row["locked_number"], f"locked_number row {index}", minimum=0
        )
        if available > quantity or locked_quantity != quantity - available:
            raise ValueError(f"sellable quantities do not reconcile for {symbol}: {path}")
        if _date_text(row["date"]) != trade_date:
            raise ValueError(f"sellable position date does not match {trade_date}: {path}")
        if _stage_text(row["stage"]) != stage:
            raise ValueError(f"sellable position stage does not match {stage}: {path}")
        holdings[symbol] = quantity
        sellable[symbol] = available
        locked[symbol] = locked_quantity
    if holdings != dict(target.holdings):
        raise ValueError(f"target and sellable holding_number do not reconcile: {path}")
    return sellable, locked


def _stage_path(config: FakePortfolioConfig, trade_date: str, stage: str) -> Path:
    start, target = STAGE_EXECUTION_WINDOWS[stage]
    window = f"{start}_{target}"
    relative = Path(
        config.stage_filename_template.format(
            trade_date=trade_date,
            window=window,
            stage=stage,
        )
    )
    if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() != ".csv":
        raise ValueError("stage filename template resolves outside target_root or is not CSV")
    return config.target_root / relative


def build_target_chain(
    config: FakePortfolioConfig,
    trade_date: str,
    requested_mode: str = "auto",
) -> TargetChain:
    trade_date = str(trade_date)
    previous_date = previous_xshg_session(trade_date)
    initial_relative = Path(
        config.initial_filename_template.format(signal_date=trade_date)
    )
    if initial_relative.is_absolute() or ".." in initial_relative.parts:
        raise ValueError("initial filename template resolves outside target_root")
    initial_path = config.target_root / initial_relative

    stage_paths = {stage: _stage_path(config, trade_date, stage) for stage in STAGES}
    stage_presence = {stage: path.is_file() for stage, path in stage_paths.items()}
    sellable_paths = {
        stage: path.with_name(path.stem + "_sellable.csv")
        for stage, path in stage_paths.items()
    }
    orphan_sellable = sorted(
        stage
        for stage, path in sellable_paths.items()
        if path.exists() and not stage_presence[stage]
    )
    if orphan_sellable:
        raise ValueError(
            f"sellable files exist without their target files: {orphan_sellable}"
        )
    present_count = sum(stage_presence.values())
    if requested_mode not in {"auto", "bootstrap", "intraday"}:
        raise ValueError("mode must be auto, bootstrap, or intraday")
    if requested_mode == "auto":
        mode = "intraday" if present_count else "bootstrap"
    else:
        mode = requested_mode

    if mode == "bootstrap":
        if present_count:
            raise ValueError(
                "bootstrap mode cannot be combined with time-window target files; "
                f"present stages={sorted(stage for stage, exists in stage_presence.items() if exists)}"
            )
        target = load_target_position(initial_path, trade_date, config.capital_p4)
        start_text = format_time_ms(config.bootstrap_start_ms).replace(":", "")[:4]
        target_text = format_time_ms(config.bootstrap_target_ms).replace(":", "")[:4]
        window = f"{start_text}_{target_text}"
        transition = TargetTransition(
            stage="bootstrap",
            window=window,
            start_ms=config.bootstrap_start_ms,
            target_ms=config.bootstrap_target_ms,
            target=target,
            sellable_path=None,
            sellable={symbol: 0 for symbol in target.holdings},
            locked=dict(target.holdings),
        )
        return TargetChain(
            trade_date=trade_date,
            mode=mode,
            previous_trade_date=None,
            transitions=(transition,),
            previous_final_path=None,
            previous_summary_path=None,
            state_path=None,
            input_paths=(initial_path,),
        )

    if present_count != len(STAGES):
        missing = sorted(stage for stage, exists in stage_presence.items() if not exists)
        present = sorted(stage for stage, exists in stage_presence.items() if exists)
        raise ValueError(
            f"intraday target chain is partial; present={present}, missing={missing}"
        )
    state_path = config.state_root / trade_date / "state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"intraday state does not exist: {state_path}")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError(f"intraday state must be an object: {state_path}")
    if _date_text(state.get("trade_date")) != trade_date:
        raise ValueError(f"intraday state trade_date does not match: {state_path}")
    completed = [_stage_text(item) for item in state.get("completed_stages", [])]
    if completed != list(STAGES):
        raise ValueError(
            f"intraday state has not committed all five stages: {state_path}"
        )

    transitions: List[TargetTransition] = []
    inputs: List[Path] = [state_path]
    for stage in STAGES:
        path = stage_paths[stage]
        target = load_target_position(path, trade_date, config.capital_p4)
        sellable_path = sellable_paths[stage]
        sellable, locked = load_sellable_position(
            sellable_path, trade_date, stage, target
        )
        start, target_time = STAGE_EXECUTION_WINDOWS[stage]
        transitions.append(
            TargetTransition(
                stage=stage,
                window=f"{start}_{target_time}",
                start_ms=parse_time_ms(
                    f"{start[:2]}:{start[2:]}:00.000", f"stage {stage} start"
                ),
                target_ms=parse_time_ms(
                    f"{target_time[:2]}:{target_time[2:]}:00.000",
                    f"stage {stage} target",
                ),
                target=target,
                sellable_path=sellable_path,
                sellable=sellable,
                locked=locked,
            )
        )
        inputs.extend((path, sellable_path))

    previous_root = config.data_root / previous_date
    previous_final = previous_root / "final_positions.csv"
    previous_summary = previous_root / "daily_summary.json"
    if not previous_final.is_file() or not previous_summary.is_file():
        raise FileNotFoundError(
            "intraday accounting requires the previous XSHG session's fake account "
            f"state: {previous_final}, {previous_summary}"
        )
    inputs.extend((previous_final, previous_summary))
    return TargetChain(
        trade_date=trade_date,
        mode=mode,
        previous_trade_date=previous_date,
        transitions=tuple(transitions),
        previous_final_path=previous_final,
        previous_summary_path=previous_summary,
        state_path=state_path,
        input_paths=tuple(inputs),
    )
