#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import warnings
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

if __package__:
    from .configuration import DEFAULT_CONFIG_PATH, load_config, resolve_path
    from .generate_initial_position import (
        SYMBOL_PATTERN,
        _atomic_csv,
        _atomic_json,
        _parse_date,
        _path_identity,
        load_industry_snapshot,
        load_signal,
        normalize_prices,
    )
    from .intraday_rebalance import (
        IntradayRules,
        ORDER_COLUMNS,
        apply_t_plus_one,
        build_intraday_rules,
        load_target_position,
        opening_state_from_target,
        order_output,
        plan_intraday_rebalance,
        plan_opening_restore,
        prepare_market_table,
        rank_signal,
        sellable_output,
        target_output,
    )
    from .price_providers import (
        MdlBackupPriceProvider,
        ReferenceClosePriceProvider,
        apply_reference_fallback,
    )
    from .timing_provider import (
        CommittedTimingSignal,
        load_committed_timing_signal,
    )
    from .trading_units import policy_from_config
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from get_position.configuration import DEFAULT_CONFIG_PATH, load_config, resolve_path
    from get_position.generate_initial_position import (
        SYMBOL_PATTERN,
        _atomic_csv,
        _atomic_json,
        _parse_date,
        _path_identity,
        load_industry_snapshot,
        load_signal,
        normalize_prices,
    )
    from get_position.intraday_rebalance import (
        IntradayRules,
        ORDER_COLUMNS,
        apply_t_plus_one,
        build_intraday_rules,
        load_target_position,
        opening_state_from_target,
        order_output,
        plan_intraday_rebalance,
        plan_opening_restore,
        prepare_market_table,
        rank_signal,
        sellable_output,
        target_output,
    )
    from get_position.price_providers import (
        MdlBackupPriceProvider,
        ReferenceClosePriceProvider,
        apply_reference_fallback,
    )
    from get_position.timing_provider import (
        CommittedTimingSignal,
        load_committed_timing_signal,
    )
    from get_position.trading_units import policy_from_config


@dataclass(frozen=True)
class RebalanceRound:
    name: str
    opening_stage: str
    planning_stage: str
    release_stage: str
    timing_stage: str
    exposure_change_fraction_config_key: str


MORNING_ROUND = RebalanceRound(
    name="morning",
    opening_stage="0930",
    planning_stage="0936",
    release_stage="1035",
    timing_stage="0936",
    exposure_change_fraction_config_key=(
        "morning_phase1_exposure_change_fraction"
    ),
)
AFTERNOON_ROUND = RebalanceRound(
    name="afternoon",
    opening_stage="1035",
    planning_stage="1310",
    release_stage="1405",
    timing_stage="1310",
    exposure_change_fraction_config_key=(
        "afternoon_phase1_exposure_change_fraction"
    ),
)
ROUNDS = (MORNING_ROUND, AFTERNOON_ROUND)
PLANNING_ROUNDS = {item.planning_stage: item for item in ROUNDS}
RELEASE_ROUNDS = {item.release_stage: item for item in ROUNDS}
STAGE_EXECUTION_WINDOWS = {
    "0930": ("0930", "0936"),
    "0936": ("0936", "1035"),
    "1035": ("1035", "1130"),
    "1310": ("1310", "1405"),
    "1405": ("1405", "1455"),
}
STAGES = tuple(STAGE_EXECUTION_WINDOWS)
NOON_STOCK_SIGNAL_SUFFIX = "_signal_noon_type0_basic_risk_control.csv"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Advance one stage of the intraday A-share rebalance"
    )
    parser.add_argument("--stage", required=True, choices=STAGES)
    parser.add_argument("--trade-date", required=True, help="YYYYMMDD")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--previous-position", type=Path, default=None)
    parser.add_argument("--signal", type=Path, default=None)
    parser.add_argument("--timing-signal", type=Path, default=None)
    parser.add_argument("--timing-state", type=Path, default=None)
    parser.add_argument("--timing-audit", type=Path, default=None)
    parser.add_argument("--previous-timing-signal", type=Path, default=None)
    parser.add_argument("--previous-timing-state", type=Path, default=None)
    parser.add_argument("--previous-timing-audit", type=Path, default=None)
    parser.add_argument(
        "--previous-raw-exposure",
        default=None,
        help="one-time 0930 bootstrap when prior committed afternoon timing is absent",
    )
    parser.add_argument("--market-date", default=None)
    parser.add_argument("--market-data", type=Path, default=None)
    parser.add_argument(
        "--price-mode", choices=("reference_close", "current"), default=None
    )
    parser.add_argument("--output-root", type=Path, default=None)
    parser.add_argument("--state-root", type=Path, default=None)
    parser.add_argument("--order-root", type=Path, default=None)
    return parser


def _intraday_config(config: Dict[str, object]) -> Dict[str, object]:
    section = config.get("intraday")
    if not isinstance(section, dict):
        raise ValueError("config.intraday must be an object")
    required = {
        "opening_restore_max_buy_peak_rate",
        "max_stage_turnover_rate",
        "target_value_tolerance_peak_rate",
        "excluded_bottom_count",
        "morning_phase1_exposure_change_fraction",
        "afternoon_phase1_exposure_change_fraction",
        "price_mode",
        "price_cutoffs",
        "price_time_slices",
        "tradability",
        "timing_signal_root",
        "timing_state_root",
        "timing_audit_root",
        "state_root",
        "order_root",
        "stage_filename_template",
    }
    missing = required.difference(section)
    if missing:
        raise ValueError("config.intraday is missing keys: %s" % sorted(missing))
    for key in (
        "opening_restore_max_buy_peak_rate",
        "max_stage_turnover_rate",
        "target_value_tolerance_peak_rate",
        "morning_phase1_exposure_change_fraction",
        "afternoon_phase1_exposure_change_fraction",
    ):
        try:
            fraction = Decimal(str(section[key]))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("config.intraday.%s must be numeric" % key) from exc
        lower_bound = Decimal(0)
        invalid = (
            not fraction.is_finite()
            or fraction > Decimal(1)
            or (
                fraction <= lower_bound
                if key == "opening_restore_max_buy_peak_rate"
                else fraction < lower_bound
            )
        )
        if invalid:
            interval = (
                "(0, 1]"
                if key == "opening_restore_max_buy_peak_rate"
                else "[0, 1]"
            )
            raise ValueError("config.intraday.%s must be in %s" % (key, interval))
    if str(section["price_mode"]) not in {"reference_close", "current"}:
        raise ValueError("config.intraday.price_mode must be reference_close or current")
    cutoffs = section["price_cutoffs"]
    if not isinstance(cutoffs, dict):
        raise ValueError("config.intraday.price_cutoffs must be an object")
    missing_cutoffs = {"0930", "0936", "1310"}.difference(cutoffs)
    if missing_cutoffs:
        raise ValueError(
            "config.intraday.price_cutoffs is missing stages: %s"
            % sorted(missing_cutoffs)
        )
    cutoff_milliseconds_by_stage: Dict[str, int] = {}
    for stage, value in cutoffs.items():
        parsed = pd.to_timedelta(pd.Series([str(value)]), errors="coerce").iloc[0]
        if pd.isna(parsed) or not pd.Timedelta(0) <= parsed < pd.Timedelta(days=1):
            raise ValueError("invalid price cutoff for stage %s" % stage)
        cutoff_milliseconds_by_stage[stage] = int(
            pd.Timedelta(parsed).value // 1_000_000
        )
    time_slices = section["price_time_slices"]
    if not isinstance(time_slices, dict):
        raise ValueError("config.intraday.price_time_slices must be an object")
    unknown_slice_stages = set(time_slices).difference(cutoffs)
    if unknown_slice_stages:
        raise ValueError(
            "config.intraday.price_time_slices has stages without price cutoffs: %s"
            % sorted(unknown_slice_stages)
        )
    slice_keys = {
        "lookback_seconds",
        "expanded_lookback_seconds",
        "ordering_grace_milliseconds",
    }
    for stage, settings in time_slices.items():
        if not isinstance(settings, dict):
            raise ValueError(
                "config.intraday.price_time_slices.%s must be an object" % stage
            )
        missing_slice_keys = slice_keys.difference(settings)
        if missing_slice_keys:
            raise ValueError(
                "config.intraday.price_time_slices.%s is missing keys: %s"
                % (stage, sorted(missing_slice_keys))
            )
        parsed_settings: Dict[str, int] = {}
        for key in slice_keys:
            value = settings[key]
            try:
                number = Decimal(str(value))
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(
                    "config.intraday.price_time_slices.%s.%s must be an integer"
                    % (stage, key)
                ) from exc
            if not number.is_finite() or number != number.to_integral_value():
                raise ValueError(
                    "config.intraday.price_time_slices.%s.%s must be an integer"
                    % (stage, key)
                )
            parsed_settings[key] = int(number)
        lookback = parsed_settings["lookback_seconds"]
        expanded = parsed_settings["expanded_lookback_seconds"]
        grace = parsed_settings["ordering_grace_milliseconds"]
        if lookback <= 0:
            raise ValueError(
                "config.intraday.price_time_slices.%s.lookback_seconds must be positive"
                % stage
            )
        if expanded < lookback:
            raise ValueError(
                "config.intraday.price_time_slices.%s.expanded_lookback_seconds "
                "must be at least lookback_seconds" % stage
            )
        if not 0 <= grace <= 60_000:
            raise ValueError(
                "config.intraday.price_time_slices.%s.ordering_grace_milliseconds "
                "must be in [0, 60000]" % stage
            )
        cutoff_milliseconds = cutoff_milliseconds_by_stage[stage]
        if expanded * 1000 > cutoff_milliseconds:
            raise ValueError(
                "config.intraday.price_time_slices.%s.expanded_lookback_seconds "
                "extends before the start of day" % stage
            )
        if cutoff_milliseconds + grace >= 24 * 60 * 60 * 1000:
            raise ValueError(
                "config.intraday.price_time_slices.%s ordering grace extends "
                "past the end of day" % stage
            )
    tradability = section["tradability"]
    if not isinstance(tradability, dict):
        raise ValueError("config.intraday.tradability must be an object")
    expected_tradability = {
        "missing_data_policy": "skip_constraint",
        "halt_policy": "freeze_both_sides",
        "limit_up_policy": "freeze_both_sides",
        "limit_down_policy": "block_buy_allow_normal_sell",
    }
    required_tradability = {
        "enabled",
        "max_observation_age_seconds",
        *expected_tradability.keys(),
    }
    missing_tradability = required_tradability.difference(tradability)
    if missing_tradability:
        raise ValueError(
            "config.intraday.tradability is missing keys: %s"
            % sorted(missing_tradability)
        )
    if not isinstance(tradability["enabled"], bool):
        raise ValueError("config.intraday.tradability.enabled must be boolean")
    age = tradability["max_observation_age_seconds"]
    if isinstance(age, bool):
        raise ValueError(
            "config.intraday.tradability.max_observation_age_seconds must be "
            "a positive integer"
        )
    try:
        parsed_age = Decimal(str(age))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(
            "config.intraday.tradability.max_observation_age_seconds must be "
            "a positive integer"
        ) from exc
    if (
        not parsed_age.is_finite()
        or parsed_age <= 0
        or parsed_age != parsed_age.to_integral_value()
    ):
        raise ValueError(
            "config.intraday.tradability.max_observation_age_seconds must be "
            "a positive integer"
        )
    for key, expected in expected_tradability.items():
        if tradability[key] != expected:
            raise ValueError(
                "config.intraday.tradability.%s must be %s" % (key, expected)
            )
    stage_template = str(section["stage_filename_template"])
    for field in ("{trade_date}", "{window}"):
        if field not in stage_template:
            raise ValueError(
                "config.intraday.stage_filename_template must contain %s" % field
            )
    return section


def _previous_session(trade_date: pd.Timestamp) -> pd.Timestamp:
    try:
        import exchange_calendars as xcals
    except ImportError as exc:
        raise RuntimeError(
            "exchange_calendars is required to discover the previous target; "
            "pass --previous-position explicitly"
        ) from exc
    calendar = xcals.get_calendar("XSHG")
    if not calendar.is_session(trade_date):
        raise ValueError("trade date is not an XSHG session: %s" % trade_date.date())
    previous = calendar.previous_session(trade_date)
    if previous.tzinfo is not None:
        previous = previous.tz_localize(None)
    return pd.Timestamp(previous).normalize()


def _stage_relative_target(
    stage_template: str, trade_date: pd.Timestamp, stage: str
) -> Path:
    try:
        window_start, target_time = STAGE_EXECUTION_WINDOWS[stage]
    except KeyError as exc:
        raise ValueError("unsupported intraday stage: %s" % stage) from exc
    window = "%s_%s" % (window_start, target_time)
    relative = Path(
        stage_template.format(
            trade_date=trade_date.strftime("%Y%m%d"),
            stage=stage,
            window=window,
        )
    )
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(
            "config.intraday.stage_filename_template must resolve below output_root"
        )
    if relative.suffix.lower() != ".csv":
        raise ValueError(
            "config.intraday.stage_filename_template must resolve to a CSV file"
        )
    return relative


def _stage_artifacts(
    *,
    stage_template: str,
    trade_date: pd.Timestamp,
    stage: str,
    output_root: Path,
    order_root: Path,
) -> Dict[str, Path]:
    relative = _stage_relative_target(stage_template, trade_date, stage)
    stem = relative.stem
    return {
        "target_%s" % stage: output_root / relative,
        "sellable_%s" % stage: output_root
        / relative.with_name(stem + "_sellable.csv"),
        "orders_%s" % stage: order_root
        / relative.with_name(stem + "_orders.csv"),
        "audit_%s" % stage: output_root
        / relative.with_name(stem + "_audit.json"),
    }


def _stage_paths(
    *,
    trade_date: pd.Timestamp,
    output_root: Path,
    state_root: Path,
    order_root: Path,
    stage_template: str,
) -> Dict[str, Path]:
    date_text = trade_date.strftime("%Y%m%d")
    day_root = state_root / date_text
    paths = {
        "day_root": day_root,
        "state": day_root / "state.json",
    }
    for item in ROUNDS:
        release = item.release_stage
        paths.update(
            {
                "planned_target_%s" % release: day_root
                / ("planned_target_%s.csv" % release),
                "planned_sellable_%s" % release: day_root
                / ("planned_sellable_%s.csv" % release),
                "planned_orders_%s" % release: day_root
                / ("planned_orders_%s.csv" % release),
            }
        )
    for stage in STAGES:
        paths.update(
            _stage_artifacts(
                stage_template=stage_template,
                trade_date=trade_date,
                stage=stage,
                output_root=output_root,
                order_root=order_root,
            )
        )
    return paths


def _read_json(path: Path) -> Dict[str, object]:
    if not path.is_file():
        raise FileNotFoundError("intraday state does not exist: %s" % path)
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("intraday state root must be an object")
    return payload


def _arg(args: argparse.Namespace, name: str) -> object:
    return getattr(args, name, None)


def _required_completed_before(stage: str) -> List[str]:
    try:
        index = STAGES.index(stage)
    except ValueError as exc:
        raise ValueError("unsupported intraday stage: %s" % stage) from exc
    return list(STAGES[:index])


def _validate_round_state_contract(
    round_state: object, round_spec: RebalanceRound
) -> Dict[str, object]:
    if not isinstance(round_state, dict):
        raise ValueError("intraday state has no locked %s plan" % round_spec.name)
    actual = (
        str(round_state.get("planning_stage", "")),
        str(round_state.get("release_stage", "")),
    )
    expected = (round_spec.planning_stage, round_spec.release_stage)
    if actual != expected:
        raise ValueError(
            "intraday state uses an incompatible %s schedule: expected %s->%s, "
            "found %s->%s; do not continue a chain across a schedule change"
            % (round_spec.name, *expected, *actual)
        )
    return round_state


def _contract_decimal_text(value: object, label: str) -> str:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("%s must be numeric" % label) from exc
    if not parsed.is_finite():
        raise ValueError("%s must be finite" % label)
    normalized = format(parsed.normalize(), "f")
    return "0" if normalized in {"-0", "-0.0"} else normalized


def _morning_plan_contract(
    *,
    config: Dict[str, object],
    intraday: Dict[str, object],
    rules: IntradayRules,
) -> Dict[str, object]:
    policy = rules.trading_units
    return {
        "capital_cents": rules.capital_cents,
        "account_nominal_value_peak": _contract_decimal_text(
            config["portfolio"]["account_nominal_value_peak"],
            "account_nominal_value_peak",
        ),
        "timing_exposure_scale": _contract_decimal_text(
            config["portfolio"]["timing_exposure_scale"],
            "timing_exposure_scale",
        ),
        "opening_restore_max_buy_peak_rate": _contract_decimal_text(
            intraday["opening_restore_max_buy_peak_rate"],
            "opening_restore_max_buy_peak_rate",
        ),
        "security_cap_cents": rules.security_cap_cents,
        "industry_cap_cents": rules.industry_cap_cents,
        "max_stage_turnover_cents": rules.max_stage_turnover_cents,
        "target_value_tolerance_peak_rate": _contract_decimal_text(
            intraday["target_value_tolerance_peak_rate"],
            "target_value_tolerance_peak_rate",
        ),
        "excluded_bottom_count": rules.excluded_bottom_count,
        "morning_phase1_fraction": _contract_decimal_text(
            intraday["morning_phase1_exposure_change_fraction"],
            "morning_phase1_exposure_change_fraction",
        ),
        "trading_units": {
            "quantity_step_shares": policy.quantity_step_shares,
            "default_minimum_shares": policy.default_minimum_shares,
            "star_market_minimum_shares": policy.star_market_minimum_shares,
            "star_market_prefixes": list(policy.star_market_prefixes),
        },
    }


def _tradability_contract(
    *, config: Dict[str, object], intraday: Dict[str, object]
) -> Dict[str, object]:
    current = config["price"]["current"]
    shanghai = current["shanghai"]
    shenzhen = current["shenzhen"]
    shanghai_state = shanghai["tradability"]
    shenzhen_state = shenzhen["tradability"]
    static_limits = shanghai_state["static_limits"]
    policy = intraday["tradability"]
    return {
        "policy": {
            "enabled": bool(policy["enabled"]),
            "max_observation_age_seconds": int(
                policy["max_observation_age_seconds"]
            ),
            "missing_data_policy": str(policy["missing_data_policy"]),
            "halt_policy": str(policy["halt_policy"]),
            "limit_up_policy": str(policy["limit_up_policy"]),
            "limit_down_policy": str(policy["limit_down_policy"]),
        },
        "backup_root": str(resolve_path(current["backup_root"]).resolve()),
        "dynamic": {
            "shanghai": {
                "message": "4.4",
                "filename": str(shanghai["filename"]),
                "security_column": str(shanghai["security_column"]),
                "price_column": str(shanghai["price_column"]),
                "time_column": str(shanghai["time_column"]),
                "sequence_column": str(shanghai["sequence_column"]),
                "filters": dict(shanghai["filters"]),
                "status_column": str(shanghai_state["status_column"]),
                "local_time_column": str(
                    shanghai_state["local_time_column"]
                ),
            },
            "shenzhen": {
                "message": "6.28",
                "filename": str(shenzhen["filename"]),
                "security_column": str(shenzhen["security_column"]),
                "price_column": str(shenzhen["price_column"]),
                "time_column": str(shenzhen["time_column"]),
                "sequence_column": str(shenzhen["sequence_column"]),
                "filters": dict(shenzhen["filters"]),
                "status_column": str(shenzhen_state["status_column"]),
                "local_time_column": str(
                    shenzhen_state["local_time_column"]
                ),
                "high_limit_column": str(
                    shenzhen_state["high_limit_column"]
                ),
                "low_limit_column": str(
                    shenzhen_state["low_limit_column"]
                ),
            },
        },
        "shanghai_static_limits": {
            "message": "4.23",
            "filename": str(static_limits["filename"]),
            "encoding": str(static_limits["encoding"]),
            "security_column": str(static_limits["security_column"]),
            "time_column": str(static_limits["time_column"]),
            "sequence_column": str(static_limits["sequence_column"]),
            "high_limit_column": str(static_limits["high_limit_column"]),
            "low_limit_column": str(static_limits["low_limit_column"]),
            "filters": {
                str(column): [str(item) for item in allowed]
                for column, allowed in static_limits["filters"].items()
            },
        },
    }


def _timing_artifact_paths(
    *,
    intraday: Dict[str, object],
    trade_date: pd.Timestamp,
    stage: str,
    position_override: Optional[Path] = None,
    state_override: Optional[Path] = None,
    audit_override: Optional[Path] = None,
) -> Tuple[Path, Path, Path]:
    date_text = trade_date.strftime("%Y%m%d")
    position = (
        Path(position_override)
        if position_override is not None
        else resolve_path(intraday["timing_signal_root"])
        / (date_text + "_" + stage + "_timing.csv")
    )
    state = (
        Path(state_override)
        if state_override is not None
        else resolve_path(intraday["timing_state_root"]) / (date_text + ".json")
    )
    audit = (
        Path(audit_override)
        if audit_override is not None
        else resolve_path(intraday["timing_audit_root"])
        / (date_text + "_" + stage + "_timing.json")
    )
    return position, state, audit


def _load_timing(
    *,
    intraday: Dict[str, object],
    trade_date: pd.Timestamp,
    stage: str,
    position_override: Optional[Path] = None,
    state_override: Optional[Path] = None,
    audit_override: Optional[Path] = None,
) -> CommittedTimingSignal:
    position, state, audit = _timing_artifact_paths(
        intraday=intraday,
        trade_date=trade_date,
        stage=stage,
        position_override=position_override,
        state_override=state_override,
        audit_override=audit_override,
    )
    return load_committed_timing_signal(
        position_path=position,
        state_path=state,
        audit_path=audit,
        trade_date=trade_date,
        stage=stage,
    )


def _timing_audit_payload(timing: CommittedTimingSignal) -> Dict[str, object]:
    return {
        "trade_date": timing.trade_date.strftime("%Y%m%d"),
        "stage": timing.stage,
        "target_exposure": float(timing.target_exposure),
        "raw_position": float(timing.raw_position),
        "multiplier": float(timing.multiplier),
        "signal_code": timing.signal_code,
        "combined_state": timing.combined_state,
        "mean_return": (
            None if timing.mean_return is None else float(timing.mean_return)
        ),
        "input_mode": timing.input_mode,
        "artifacts": timing.sources,
    }


def _load_noon_stock_signal(
    path: Path, requested_date: pd.Timestamp
) -> Tuple[pd.Timestamp, pd.DataFrame, Dict[str, int]]:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("noon stock signal does not exist: %s" % path)
    expected_name = (
        requested_date.strftime("%Y-%m-%d") + NOON_STOCK_SIGNAL_SUFFIX
    )
    if path.name != expected_name:
        raise ValueError(
            "noon stock signal filename must be %s, got %s"
            % (expected_name, path.name)
        )

    table = pd.read_csv(path, dtype="string")
    if len(table) == 0:
        raise ValueError("noon stock signal is empty: %s" % path)
    if len(table.columns) < 2:
        raise ValueError("noon stock signal has no score column: %s" % path)
    symbol_column = str(table.columns[0])
    if symbol_column == "total rank" or "total rank" not in table.columns:
        raise ValueError(
            "noon stock signal is missing its symbol or total rank column: %s"
            % path
        )

    codes = table[symbol_column].astype("string").str.strip()
    valid_codes = codes.str.fullmatch(r"\d{6}", na=False)
    if not valid_codes.all():
        invalid = codes.loc[~valid_codes].astype(str).tolist()
        raise ValueError("invalid noon stock signal codes: %s" % invalid[:10])
    if codes.duplicated().any():
        duplicates = codes.loc[codes.duplicated(keep=False)].unique().tolist()
        raise ValueError(
            "duplicate noon stock signal codes: %s" % duplicates[:10]
        )

    exchange_suffix = codes.str[0].map(
        {
            "0": ".SZ",
            "1": ".SZ",
            "2": ".SZ",
            "3": ".SZ",
            "4": ".BJ",
            "5": ".SH",
            "6": ".SH",
            "8": ".BJ",
            "9": ".SH",
        }
    )
    if exchange_suffix.isna().any():
        unsupported = codes.loc[exchange_suffix.isna()].tolist()
        raise ValueError(
            "unsupported noon stock signal exchange codes: %s" % unsupported[:10]
        )

    numeric = pd.to_numeric(table["total rank"], errors="coerce")
    finite = numeric.notna() & numeric.abs().ne(float("inf"))
    signal = pd.DataFrame(
        {
            "symbol": (codes + exchange_suffix).loc[finite].to_numpy(),
            "signal": numeric.loc[finite].astype(float).to_numpy(),
        }
    )
    if len(signal) == 0:
        raise ValueError("noon stock signal has no finite total rank values")
    stats = {
        "rows": int(len(table)),
        "finite_signals": int(finite.sum()),
        "non_finite_signals": int((~finite).sum()),
    }
    return requested_date, signal, stats


def _load_ranked_signal(
    *,
    args: argparse.Namespace,
    config: Dict[str, object],
    trade_date: pd.Timestamp,
    rules: IntradayRules,
    stage: str,
) -> Tuple[Path, pd.DataFrame, Dict[str, int], Dict[str, object]]:
    date_text = trade_date.strftime("%Y%m%d")
    signal_override = _arg(args, "signal")
    if signal_override is not None:
        signal_path = Path(signal_override)
    elif stage == AFTERNOON_ROUND.planning_stage:
        signal_path = resolve_path(config["paths"]["signal_root"]) / (
            trade_date.strftime("%Y-%m-%d") + NOON_STOCK_SIGNAL_SUFFIX
        )
    else:
        signal_path = resolve_path(config["paths"]["signal_root"]) / (
            date_text + "_signal.csv"
        )
    signal_identity_before = _path_identity(signal_path)
    if stage == AFTERNOON_ROUND.planning_stage:
        signal_date, signal, signal_stats = _load_noon_stock_signal(
            signal_path, trade_date
        )
    else:
        signal_date, signal, signal_stats = load_signal(signal_path, trade_date)
    if signal_date != trade_date:
        raise AssertionError("loaded signal date does not match trade date")
    ranked = rank_signal(signal, rules.excluded_bottom_count)
    signal_identity_after = _path_identity(signal_path)
    if signal_identity_before != signal_identity_after:
        raise RuntimeError("stock signal changed while it was read")
    return signal_path, ranked, signal_stats, signal_identity_after


def _load_stage_sellable(
    *,
    target: pd.DataFrame,
    sellable_path: Path,
    expected_date: pd.Timestamp,
    expected_stage: str,
) -> pd.DataFrame:
    if not sellable_path.is_file():
        raise FileNotFoundError("sellable position does not exist: %s" % sellable_path)
    frame = pd.read_csv(
        sellable_path,
        dtype={"symbol": "string", "date": "string", "stage": "string"},
    )
    required = {
        "symbol",
        "holding_number",
        "sellable_number",
        "locked_number",
        "date",
        "stage",
    }
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError("sellable position is missing columns: %s" % sorted(missing))
    frame = frame.copy()
    frame["symbol"] = frame["symbol"].astype("string").str.strip().str.upper()
    if frame["symbol"].duplicated().any():
        raise ValueError("sellable position contains duplicate symbols")
    for column in ("holding_number", "sellable_number", "locked_number"):
        values = pd.to_numeric(frame[column], errors="coerce")
        if values.isna().any() or not values.eq(values.round()).all():
            raise ValueError("sellable position %s must be integral" % column)
        frame[column] = values.astype("int64")
    if frame["holding_number"].le(0).any():
        raise ValueError("sellable position holding_number must be positive")
    if frame["sellable_number"].lt(0).any():
        raise ValueError("sellable_number cannot be negative")
    if frame["sellable_number"].gt(frame["holding_number"]).any():
        raise ValueError("sellable_number exceeds holding_number")
    if not frame["locked_number"].eq(
        frame["holding_number"] - frame["sellable_number"]
    ).all():
        raise ValueError("locked_number does not reconcile with holdings and sellable")
    if len(frame):
        dates = pd.to_datetime(frame["date"].astype(str), errors="coerce")
        if dates.isna().any() or not dates.dt.normalize().eq(expected_date).all():
            raise ValueError("sellable position date does not match the trade date")
        if not frame["stage"].astype(str).str.strip().eq(expected_stage).all():
            raise ValueError("sellable position stage must be %s" % expected_stage)
    target_holdings = target.set_index("symbol")["holding_number"].astype(int).to_dict()
    sellable_holdings = (
        frame.set_index("symbol")["holding_number"].astype(int).to_dict()
    )
    if target_holdings != sellable_holdings:
        raise ValueError("target and sellable holding_number do not reconcile")
    return frame


def _load_stage_opening(
    *,
    target_path: Path,
    sellable_path: Path,
    expected_date: pd.Timestamp,
    expected_stage: str,
    rules: IntradayRules,
) -> pd.DataFrame:
    target = load_target_position(
        target_path,
        lot_size=rules.lot_size,
        trading_units=rules.trading_units,
        expected_date=expected_date,
    )
    sellable = _load_stage_sellable(
        target=target,
        sellable_path=sellable_path,
        expected_date=expected_date,
        expected_stage=expected_stage,
    )
    return sellable[["symbol", "holding_number", "sellable_number"]].copy()


def _load_locked_orders(
    *,
    path: Path,
    expected_date: pd.Timestamp,
    expected_stage: str,
    rules: IntradayRules,
) -> pd.DataFrame:
    orders = pd.read_csv(
        path,
        dtype={
            "symbol": "string",
            "side": "string",
            "date": "string",
            "stage": "string",
        },
    )
    missing = set(ORDER_COLUMNS).difference(orders.columns)
    if missing:
        raise ValueError(
            "locked %s orders are missing columns: %s"
            % (expected_stage, sorted(missing))
        )
    orders = orders.copy()
    symbols = orders["symbol"].astype("string").str.strip().str.upper()
    invalid_symbols = [
        str(value)
        for value in symbols
        if pd.isna(value) or not SYMBOL_PATTERN.fullmatch(str(value))
    ]
    if invalid_symbols:
        raise ValueError(
            "locked orders contain invalid symbols: %s"
            % invalid_symbols[:10]
        )
    orders["symbol"] = symbols
    if orders["symbol"].duplicated().any():
        duplicates = (
            orders.loc[
                orders["symbol"].duplicated(keep=False), "symbol"
            ]
            .unique()
            .tolist()
        )
        raise ValueError(
            "locked orders contain duplicate symbols: %s" % duplicates[:10]
        )

    sides = orders["side"].astype("string").str.strip().str.upper()
    if sides.isna().any() or not sides.isin({"BUY", "SELL"}).all():
        raise ValueError("locked orders side must be BUY or SELL")
    orders["side"] = sides

    quantities = pd.to_numeric(orders["order_number"], errors="coerce")
    if quantities.isna().any() or quantities.abs().eq(float("inf")).any():
        raise ValueError("locked orders order_number must be finite")
    if not quantities.eq(quantities.round()).all():
        raise ValueError("locked orders order_number must be integral")
    try:
        quantities = quantities.astype("int64")
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(
            "locked orders order_number is outside the supported integer range"
        ) from exc
    if quantities.le(0).any():
        raise ValueError("locked orders order_number must be positive")
    orders["order_number"] = quantities

    invalid_units = [
        str(row.symbol)
        for row in orders.itertuples(index=False)
        if not rules.trading_units.is_valid_order(
            str(row.symbol), int(row.order_number)
        )
    ]
    if invalid_units:
        raise ValueError(
            "locked %s orders violate board trading units: %s"
            % (expected_stage, invalid_units[:10])
        )

    if len(orders):
        if not orders["stage"].astype(str).str.strip().eq(expected_stage).all():
            raise ValueError("locked orders have the wrong release stage")
        dates = pd.to_datetime(orders["date"].astype(str), errors="coerce")
        if dates.isna().any() or not dates.dt.normalize().eq(expected_date).all():
            raise ValueError("locked orders have the wrong trade date")
    return orders


def _validate_locked_plan_transition(
    *,
    before: pd.DataFrame,
    target: pd.DataFrame,
    locked_sellable: pd.DataFrame,
    orders: pd.DataFrame,
) -> None:
    before_holdings = (
        before.set_index("symbol")["holding_number"].astype(int).to_dict()
    )
    before_sellable = (
        before.set_index("symbol")["sellable_number"].astype(int).to_dict()
    )
    derived_holdings = dict(before_holdings)
    for row in orders.itertuples(index=False):
        symbol = str(row.symbol)
        quantity = int(row.order_number)
        current = int(derived_holdings.get(symbol, 0))
        if str(row.side) == "SELL":
            if quantity > int(before_sellable.get(symbol, 0)):
                raise ValueError(
                    "planned sale exceeds sellable shares: %s" % symbol
                )
            remaining = current - quantity
            if remaining < 0:
                raise ValueError(
                    "planned sale exceeds held shares: %s" % symbol
                )
            if remaining:
                derived_holdings[symbol] = remaining
            else:
                derived_holdings.pop(symbol, None)
        else:
            derived_holdings[symbol] = current + quantity

    target_holdings = (
        target.set_index("symbol")["holding_number"].astype(int).to_dict()
    )
    if derived_holdings != target_holdings:
        differing_symbols = sorted(
            symbol
            for symbol in set(derived_holdings).union(target_holdings)
            if derived_holdings.get(symbol, 0) != target_holdings.get(symbol, 0)
        )
        raise ValueError(
            "locked orders do not reconcile with locked target; differing "
            "symbols: %s" % differing_symbols[:10]
        )

    derived_sellable = apply_t_plus_one(
        before,
        target[["symbol", "holding_number"]],
    )
    derived_sellable_map = {
        str(row.symbol): (int(row.holding_number), int(row.sellable_number))
        for row in derived_sellable.itertuples(index=False)
    }
    locked_sellable_map = {
        str(row.symbol): (int(row.holding_number), int(row.sellable_number))
        for row in locked_sellable.itertuples(index=False)
    }
    if derived_sellable_map != locked_sellable_map:
        differing_symbols = sorted(
            symbol
            for symbol in set(derived_sellable_map).union(locked_sellable_map)
            if derived_sellable_map.get(symbol) != locked_sellable_map.get(symbol)
        )
        raise ValueError(
            "locked sellable does not reconcile with T+1; differing symbols: %s"
            % differing_symbols[:10]
        )


def _ensure_new_stage(path: Path, stage: str) -> None:
    if path.exists():
        raise FileExistsError(
            "stage %s was already published; stage archives are immutable: %s"
            % (stage, path)
        )


def _publish(
    *,
    target: pd.DataFrame,
    sellable: pd.DataFrame,
    orders: pd.DataFrame,
    audit: Dict[str, object],
    stage: str,
    paths: Dict[str, Path],
) -> None:
    window_start, target_time = STAGE_EXECUTION_WINDOWS[stage]
    audit["execution_window"] = {
        "filename_suffix": "%s_%s" % (window_start, target_time),
        "start_time": "%s:%s" % (window_start[:2], window_start[2:]),
        "target_time": "%s:%s" % (target_time[:2], target_time[2:]),
        "timezone": "Asia/Shanghai",
    }
    archive_target = paths["target_%s" % stage]
    archive_sellable = paths["sellable_%s" % stage]
    archive_orders = paths["orders_%s" % stage]
    archive_audit = paths["audit_%s" % stage]
    for path in (
        archive_target,
        archive_sellable,
        archive_orders,
        archive_audit,
    ):
        _ensure_new_stage(path, stage)
    _atomic_csv(target, archive_target)
    _atomic_csv(sellable, archive_sellable)
    _atomic_csv(orders, archive_orders)
    _atomic_json(audit, archive_audit)


def _run_0930(
    *,
    args: argparse.Namespace,
    config: Dict[str, object],
    intraday: Dict[str, object],
    trade_date: pd.Timestamp,
    rules: IntradayRules,
    paths: Dict[str, Path],
    output_root: Path,
) -> Dict[str, object]:
    expected_previous = _previous_session(trade_date)
    target_template = str(config["output"]["filename_template"])
    previous_stage_path = output_root / _stage_relative_target(
        str(intraday["stage_filename_template"]), expected_previous, "1405"
    )
    legacy_previous_stage_path = output_root / (
        "zzq_portfolio_%s_1405.csv" % expected_previous.strftime("%Y%m%d")
    )
    initial_target_path = output_root / target_template.format(
        signal_date=expected_previous.strftime("%Y%m%d")
    )
    previous_position_override = _arg(args, "previous_position")
    previous_state_path = (
        paths["day_root"].parent
        / expected_previous.strftime("%Y%m%d")
        / "state.json"
    )
    if previous_position_override is not None:
        previous_path = Path(previous_position_override)
        previous_source = "explicit_override"
    elif previous_state_path.is_file():
        previous_state = _read_json(previous_state_path)
        if previous_state.get("completed_stages") != list(STAGES):
            raise ValueError(
                "previous intraday state is incomplete; 0930 requires the committed "
                "previous-session 1405 target: %s" % previous_state_path
            )
        if not previous_stage_path.is_file():
            if legacy_previous_stage_path.is_file():
                previous_stage_path = legacy_previous_stage_path
            else:
                raise FileNotFoundError(
                    "previous intraday state committed 1405 but its target is "
                    "missing: %s" % previous_stage_path
                )
        previous_path = previous_stage_path
        previous_source = "previous_session_1405"
    elif previous_stage_path.exists() or legacy_previous_stage_path.exists():
        uncommitted_path = (
            previous_stage_path
            if previous_stage_path.exists()
            else legacy_previous_stage_path
        )
        raise RuntimeError(
            "previous 1405 target exists without committed intraday state: %s"
            % uncommitted_path
        )
    else:
        previous_path = initial_target_path
        previous_source = "initial_target_fallback"
    previous = load_target_position(
        previous_path,
        lot_size=rules.lot_size,
        trading_units=rules.trading_units,
        expected_date=expected_previous,
    )
    opening = opening_state_from_target(previous)

    previous_raw_override = _arg(args, "previous_raw_exposure")
    if previous_raw_override is not None:
        if any(
            _arg(args, name) is not None
            for name in (
                "previous_timing_signal",
                "previous_timing_state",
                "previous_timing_audit",
            )
        ):
            raise ValueError(
                "--previous-raw-exposure cannot be combined with prior timing artifacts"
            )
        try:
            restore_exposure = Decimal(str(previous_raw_override))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("--previous-raw-exposure must be numeric") from exc
        if not restore_exposure.is_finite() or not Decimal(0) <= restore_exposure <= Decimal(1):
            raise ValueError("--previous-raw-exposure must be in [0, 1]")
        previous_timing_payload: Dict[str, object] = {
            "type": "manual_bootstrap",
            "trade_date": expected_previous.strftime("%Y%m%d"),
            "raw_position": float(restore_exposure),
        }
    else:
        previous_timing = _load_timing(
            intraday=intraday,
            trade_date=expected_previous,
            stage="1310",
            position_override=_arg(args, "previous_timing_signal"),
            state_override=_arg(args, "previous_timing_state"),
            audit_override=_arg(args, "previous_timing_audit"),
        )
        restore_exposure = previous_timing.raw_position
        previous_timing_payload = {
            "type": "committed_previous_afternoon_timing",
            **_timing_audit_payload(previous_timing),
        }

    _signal_path, ranked, signal_stats, signal_identity = _load_ranked_signal(
        args=args,
        config=config,
        trade_date=trade_date,
        rules=rules,
        stage="0930",
    )
    requested_symbols = pd.Series(
        pd.Index(ranked["symbol"]).union(pd.Index(opening["symbol"])),
        dtype="string",
    )
    industry, market_date, market_path, loaded = _load_market(
        args=args,
        config=config,
        intraday=intraday,
        trade_date=trade_date,
        symbols=requested_symbols,
        business_time_cutoff=str(intraday["price_cutoffs"]["0930"]),
    )
    prices = loaded.pop("prices")
    loaded.pop("tradability_table")
    market = prepare_market_table(ranked, industry, prices, opening["symbol"])
    account_nominal_value_peak = config["portfolio"][
        "account_nominal_value_peak"
    ]
    exposure_scale = config["portfolio"]["timing_exposure_scale"]
    opening_buy_cap_rate = intraday["opening_restore_max_buy_peak_rate"]
    plan = plan_opening_restore(
        opening,
        market,
        restore_exposure,
        rules,
        account_nominal_value_peak=account_nominal_value_peak,
        exposure_scale=exposure_scale,
        max_buy_peak_rate=opening_buy_cap_rate,
        stage="0930",
    )
    target = target_output(plan.final, market, trade_date, rules.capital_cents)
    sellable = sellable_output(plan.final_sellable, trade_date, "0930")
    orders = order_output(plan.orders, trade_date, "0930")
    opening_restore_state = {
        "account_nominal_value_peak": float(
            Decimal(str(account_nominal_value_peak))
        ),
        "timing_exposure_scale": float(Decimal(str(exposure_scale))),
        "target_value": plan.metrics["restore_target_value"],
        "requested_buy_value": plan.metrics["requested_opening_buy"],
        "requested_buy_cents": plan.metrics["requested_opening_buy_cents"],
        "buy_cap_basis": plan.metrics["opening_buy_cap_basis"],
        "buy_cap_peak_rate": plan.metrics["opening_buy_cap_peak_rate"],
        "buy_cap_value": plan.metrics["opening_buy_cap_value"],
        "buy_cap_cents": plan.metrics["opening_buy_cap_cents"],
        "planned_buy_value": plan.metrics["actual_opening_buy"],
        "planned_buy_cents": plan.metrics["actual_opening_buy_cents"],
        "unfilled_buy_value": plan.metrics["unfilled_opening_buy"],
        "unfilled_buy_cents": plan.metrics["unfilled_opening_buy_cents"],
        "unfilled_due_to_cap_value": plan.metrics[
            "unfilled_opening_buy_due_to_cap"
        ],
        "unfilled_due_to_constraints_value": plan.metrics[
            "unfilled_opening_buy_due_to_constraints"
        ],
        "morning_plan_contract": _morning_plan_contract(
            config=config,
            intraday=intraday,
            rules=rules,
        ),
    }
    audit: Dict[str, object] = {
        "run_status": "ok_with_warnings" if plan.warnings else "ok",
        "stage": "0930",
        "trade_date": trade_date.strftime("%Y%m%d"),
        "assumptions": {
            "opening_position_source": previous_source,
            "opening_position_assumed_fully_filled": True,
            "all_overnight_opening_holdings_sellable": True,
            "0930_orders_assumed_fully_filled": True,
            "execution_feedback_connected": False,
            "opening_restore_may_sell_to_maximum_exposure": True,
            "opening_restore_has_no_replacement_turnover": True,
            "inherited_security_cap_excess_may_remain_without_additional_buy": True,
            "same_day_opening_buys_are_t_plus_one_locked": True,
        },
        "parameters": {
            "capital": rules.capital_cents / 100.0,
            "account_nominal_value_peak": float(
                Decimal(str(account_nominal_value_peak))
            ),
            "timing_exposure_scale": float(Decimal(str(exposure_scale))),
            "opening_restore_max_buy_peak_rate": float(
                Decimal(str(opening_buy_cap_rate))
            ),
            "maximum_portfolio_exposure": plan.metrics[
                "maximum_portfolio_exposure"
            ],
            "max_security_weight": rules.security_cap_cents / rules.capital_cents,
            "max_industry_weight_inclusive": rules.industry_cap_cents
            / rules.capital_cents,
            "excluded_bottom_count": rules.excluded_bottom_count,
            "price_cutoff": str(intraday["price_cutoffs"]["0930"]),
        },
        "metrics": plan.metrics,
        "filters": signal_stats,
        "previous_timing": previous_timing_payload,
        "opening_restore": opening_restore_state,
        "sources": {
            "config": _path_identity(Path(args.config)),
            "previous_target": _path_identity(previous_path),
            "signal": signal_identity,
            "market_snapshot": _path_identity(market_path),
            "market_date": market_date.strftime("%Y%m%d"),
            **loaded,
        },
        "outputs": {
            "target": str(paths["target_0930"].resolve()),
            "sellable": str(paths["sellable_0930"].resolve()),
            "orders": str(paths["orders_0930"].resolve()),
        },
        "warnings": plan.warnings,
    }
    for warning in plan.warnings:
        warnings.warn(warning, RuntimeWarning)
    _publish(
        target=target,
        sellable=sellable,
        orders=orders,
        audit=audit,
        stage="0930",
        paths=paths,
    )
    state = {
        "version": 4,
        "trade_date": trade_date.strftime("%Y%m%d"),
        "completed_stages": ["0930"],
        "latest_stage": "0930",
        "previous_target": str(previous_path.resolve()),
        "stock_signal": signal_identity,
        "previous_timing": previous_timing_payload,
        "opening_restore": opening_restore_state,
        "tradability_contract": _tradability_contract(
            config=config,
            intraday=intraday,
        ),
        "maximum_portfolio_exposure": plan.metrics[
            "maximum_portfolio_exposure"
        ],
        "warnings": plan.warnings,
    }
    _atomic_json(state, paths["state"])
    return audit


def _discover_market_snapshot(
    daily_his_root: Path,
    snapshot_filename: str,
    trade_date: pd.Timestamp,
) -> Tuple[pd.Timestamp, Path]:
    market_date = _previous_session(trade_date)
    path = daily_his_root / market_date.strftime("%Y%m%d") / snapshot_filename
    if not path.is_file():
        raise FileNotFoundError(
            "previous-session market snapshot does not exist: %s; "
            "use --market-date or --market-data for an explicit override" % path
        )
    return market_date, path


def _load_market(
    *,
    args: argparse.Namespace,
    config: Dict[str, object],
    intraday: Dict[str, object],
    trade_date: pd.Timestamp,
    symbols: pd.Series,
    business_time_cutoff: str,
    price_time_slice: Optional[Dict[str, object]] = None,
    apply_tradability: bool = False,
) -> Tuple[pd.DataFrame, pd.Timestamp, Path, Dict[str, object]]:
    paths_config = config["paths"]
    industry_config = config["industry"]
    price_config = config["price"]
    daily_his_root = resolve_path(paths_config["daily_his_root"])
    market_data_override = _arg(args, "market_data")
    market_date_override = _arg(args, "market_date")
    if market_data_override is not None:
        market_path = Path(market_data_override)
        if market_date_override is None:
            raise ValueError("--market-date is required with --market-data")
        market_date = _parse_date(market_date_override, "market date")
    elif market_date_override is not None:
        market_date = _parse_date(market_date_override, "market date")
        market_path = (
            daily_his_root
            / market_date.strftime("%Y%m%d")
            / str(industry_config["snapshot_filename"])
        )
    else:
        market_date, market_path = _discover_market_snapshot(
            daily_his_root,
            str(industry_config["snapshot_filename"]),
            trade_date,
        )
    if market_date >= trade_date:
        raise ValueError("market snapshot must precede the trade date")

    industry = load_industry_snapshot(
        market_path,
        symbols,
        str(industry_config["exposure_prefix"]),
    )
    reference_column = str(price_config["reference_close"]["column"])
    reference = ReferenceClosePriceProvider(
        market_path, reference_column
    ).load_prices(symbols, market_date)
    price_mode = str(_arg(args, "price_mode") or intraday["price_mode"])
    tradability_policy = intraday["tradability"]
    tradability_enabled = bool(
        apply_tradability and tradability_policy["enabled"]
    )
    current_config = price_config["current"]

    def mdl_provider(*, strict_dynamic_files: bool) -> MdlBackupPriceProvider:
        return MdlBackupPriceProvider(
            backup_root=resolve_path(current_config["backup_root"]),
            shanghai=current_config["shanghai"],
            shenzhen=current_config["shenzhen"],
            chunk_rows=int(current_config["chunk_rows"]),
            encoding=str(current_config["encoding"]),
            business_time_cutoff=business_time_cutoff,
            time_slice=price_time_slice,
            tradability=(tradability_policy if tradability_enabled else None),
            strict_dynamic_files=strict_dynamic_files,
        )

    tradability = None
    tradability_metadata: Dict[str, object] = {
        "enabled": False,
        "warnings": [],
    }
    if price_mode == "reference_close":
        selected = reference
        if tradability_enabled:
            state_result = mdl_provider(strict_dynamic_files=False).load_prices(
                symbols, trade_date
            )
            tradability = state_result.tradability
            tradability_metadata = dict(
                state_result.metadata.get("tradability", {})
            )
            tradability_metadata["market_data"] = {
                "provider": state_result.metadata.get("provider"),
                "backup_day_root": state_result.metadata.get("backup_day_root"),
                "business_time_cutoff": state_result.metadata.get(
                    "business_time_cutoff"
                ),
                "read_strategy": state_result.metadata.get("read_strategy"),
                "time_slice": state_result.metadata.get("time_slice"),
                "sources": state_result.metadata.get("sources", {}),
            }
            tradability_metadata["price_selection"] = "reference_close"
    elif price_mode == "current":
        provider = mdl_provider(strict_dynamic_files=True)
        current = provider.load_prices(symbols, trade_date)
        selected = apply_reference_fallback(
            current,
            reference,
            bool(current_config["fallback_to_reference_close"]),
        )
        tradability = selected.tradability
        tradability_metadata = dict(
            selected.metadata.get("tradability", tradability_metadata)
        )
    else:
        raise ValueError("intraday rebalance does not support price mode: %s" % price_mode)
    prices = normalize_prices(selected)
    return industry, market_date, market_path, {
        "price_mode": price_mode,
        "price_cutoff": business_time_cutoff,
        "price_time_slice": (
            dict(price_time_slice)
            if price_mode == "current" and price_time_slice is not None
            else None
        ),
        "price": selected.metadata,
        "tradability": tradability_metadata,
        "tradability_table": tradability,
        "prices": prices,
    }


def _run_planning_stage(
    *,
    round_spec: RebalanceRound,
    args: argparse.Namespace,
    config: Dict[str, object],
    intraday: Dict[str, object],
    trade_date: pd.Timestamp,
    rules: IntradayRules,
    paths: Dict[str, Path],
) -> Dict[str, object]:
    planning_stage = round_spec.planning_stage
    opening_stage = round_spec.opening_stage
    release_stage = round_spec.release_stage
    state = _read_json(paths["state"])
    expected_completed = _required_completed_before(planning_stage)
    if state.get("completed_stages") != expected_completed:
        raise ValueError(
            "%s requires exactly the completed stages %s"
            % (planning_stage, expected_completed)
        )
    if state.get("version") != 4:
        raise ValueError(
            "%s requires a fresh version 4 intraday state committed at 0930; "
            "do not migrate an in-progress earlier-version trading day"
            % planning_stage
        )
    committed_tradability_contract = state.get("tradability_contract")
    current_tradability_contract = _tradability_contract(
        config=config,
        intraday=intraday,
    )
    if committed_tradability_contract != current_tradability_contract:
        raise ValueError(
            "tradability policy or MDL source contract changed after 0930; do "
            "not continue the intraday chain with different market-state rules"
        )
    rounds = state.setdefault("rounds", {})
    if not isinstance(rounds, dict):
        raise ValueError("intraday state rounds must be an object")
    opening = _load_stage_opening(
        target_path=paths["target_%s" % opening_stage],
        sellable_path=paths["sellable_%s" % opening_stage],
        expected_date=trade_date,
        expected_stage=opening_stage,
        rules=rules,
    )
    date_text = trade_date.strftime("%Y%m%d")
    _signal_path, ranked, signal_stats, signal_identity = _load_ranked_signal(
        args=args,
        config=config,
        trade_date=trade_date,
        rules=rules,
        stage=planning_stage,
    )
    if (
        round_spec == MORNING_ROUND
        and state.get("stock_signal") != signal_identity
    ):
        raise ValueError(
            "morning stock signal changed after 0930; stages 0930 and 0936 must "
            "use the same immutable YYYYMMDD_signal.csv"
        )
    if round_spec == AFTERNOON_ROUND:
        existing_afternoon_signal = state.get("afternoon_stock_signal")
        if (
            existing_afternoon_signal is not None
            and existing_afternoon_signal != signal_identity
        ):
            raise ValueError("afternoon stock signal changed after it was selected")
    timing = _load_timing(
        intraday=intraday,
        trade_date=trade_date,
        stage=round_spec.timing_stage,
        position_override=_arg(args, "timing_signal"),
        state_override=_arg(args, "timing_state"),
        audit_override=_arg(args, "timing_audit"),
    )
    requested_symbols = pd.Series(
        pd.Index(ranked["symbol"]).union(pd.Index(opening["symbol"])),
        dtype="string",
    )
    industry, market_date, market_path, loaded = _load_market(
        args=args,
        config=config,
        intraday=intraday,
        trade_date=trade_date,
        symbols=requested_symbols,
        business_time_cutoff=str(intraday["price_cutoffs"][planning_stage]),
        price_time_slice=intraday["price_time_slices"].get(planning_stage),
        apply_tradability=True,
    )
    prices = loaded.pop("prices")
    tradability = loaded.pop("tradability_table")
    market = prepare_market_table(
        ranked,
        industry,
        prices,
        opening["symbol"],
        tradability=tradability,
    )
    exposure_change_fraction = intraday[
        round_spec.exposure_change_fraction_config_key
    ]
    account_nominal_value_peak = config["portfolio"][
        "account_nominal_value_peak"
    ]
    exposure_scale = config["portfolio"]["timing_exposure_scale"]
    if round_spec == MORNING_ROUND:
        opening_restore = state.get("opening_restore")
        if not isinstance(opening_restore, dict):
            raise ValueError("intraday state has no committed 0930 opening restore")
        committed_contract = opening_restore.get("morning_plan_contract")
        current_contract = _morning_plan_contract(
            config=config,
            intraday=intraday,
            rules=rules,
        )
        if committed_contract != current_contract:
            raise ValueError(
                "morning planning parameters changed after 0930; do not continue "
                "the chain with a different opening restore or rebalance contract"
            )
    plan = plan_intraday_rebalance(
        opening,
        market,
        timing.target_exposure,
        rules,
        account_nominal_value_peak=account_nominal_value_peak,
        exposure_scale=exposure_scale,
        phase1_exposure_change_fraction=exposure_change_fraction,
        phase1_stage=planning_stage,
        phase2_stage=release_stage,
    )
    tradability_warnings = [
        str(item)
        for item in loaded.get("tradability", {}).get("warnings", [])
    ]
    all_warnings = list(
        dict.fromkeys([*tradability_warnings, *plan.warnings])
    )

    phase1_target = target_output(
        plan.phase1, market, trade_date, rules.capital_cents
    )
    final_target = target_output(
        plan.final, market, trade_date, rules.capital_cents
    )
    phase1_sellable = sellable_output(
        plan.phase1_sellable, trade_date, planning_stage
    )
    final_sellable = sellable_output(
        plan.final_sellable, trade_date, release_stage
    )
    phase1_orders = order_output(plan.phase1_orders, trade_date, planning_stage)
    phase2_orders = order_output(plan.phase2_orders, trade_date, release_stage)

    audit: Dict[str, object] = {
        "run_status": "ok_with_warnings" if all_warnings else "ok",
        "stage": planning_stage,
        "trade_date": date_text,
        "round": round_spec.name,
        "assumptions": {
            "position_source": "planned_%s_target" % opening_stage,
            "%s_target_assumed_fully_filled" % opening_stage: True,
            "execution_feedback_connected": False,
            "timing_signal_provider": "committed_market_timing_artifacts",
            "exposure_change_is_split_across_two_phases": True,
            "opening_restore_shortfall_is_not_carried": True,
            "timing_target_value_defines_final_tolerance_band": True,
            "replacement_buys_cannot_offset_required_net_reduction": True,
            "phase1_exposure_change_fraction": float(
                Decimal(str(exposure_change_fraction))
            ),
            "turnover_limit_is_independent_per_stage": True,
            "replacement_turnover_cap_applies_to_all_net_directions": True,
            "target_value_tolerance_then_signal_objective": True,
            "excluded_holdings_may_remain_after_turnover_cap": True,
            "inherited_security_cap_excess_may_remain_without_additional_buy": True,
            "tradability_selected_at_planning_and_locked_for_release": True,
            "halted_and_limit_up_holdings_are_frozen_both_phases": True,
            "limit_down_blocks_buy_but_allows_normal_optimizer_sell": True,
            "limit_down_does_not_force_liquidation": True,
            "sellable_number_remains_statutory_t_plus_one_only": True,
            "market_state_missing_or_stale_skips_only_that_constraint": True,
            "broker_execution_or_fill_confirmation_connected": False,
        },
        "parameters": {
            "capital": rules.capital_cents / 100.0,
            "account_nominal_value_peak": float(
                Decimal(str(account_nominal_value_peak))
            ),
            "timing_exposure_scale": float(Decimal(str(exposure_scale))),
            "maximum_portfolio_exposure": plan.metrics[
                "maximum_portfolio_exposure"
            ],
            "max_stage_turnover_rate": (
                rules.max_stage_turnover_cents / rules.capital_cents
            ),
            "target_value_tolerance_peak_rate": float(
                rules.target_value_tolerance_peak_rate
            ),
            "phase1_exposure_change_fraction": float(
                Decimal(str(exposure_change_fraction))
            ),
            "excluded_bottom_count": rules.excluded_bottom_count,
            "max_security_weight": rules.security_cap_cents / rules.capital_cents,
            "max_industry_weight_inclusive": rules.industry_cap_cents
            / rules.capital_cents,
            "quantity_step_shares": rules.trading_units.quantity_step_shares,
            "default_minimum_shares": rules.trading_units.default_minimum_shares,
            "star_market_minimum_shares": rules.trading_units.star_market_minimum_shares,
            "price_cutoff": str(intraday["price_cutoffs"][planning_stage]),
        },
        "metrics": plan.metrics,
        "filters": signal_stats,
        "timing": _timing_audit_payload(timing),
        "tradability": loaded.get("tradability", {}),
        "theoretical_target_exposure": plan.metrics[
            "theoretical_target_exposure"
        ],
        "maximum_portfolio_exposure": plan.metrics[
            "maximum_portfolio_exposure"
        ],
        "exposure_increase": {
            "applied": bool(plan.metrics["actual_net_exposure_increase"]),
            "theoretical_delta_value": max(
                plan.metrics["theoretical_exposure_delta_value"], 0
            ),
            "actual_final_net_value": plan.metrics[
                "actual_net_exposure_increase"
            ],
            "phase1_actual_value": (
                plan.metrics["actual_phase1_exposure_change_value"]
                if plan.metrics["actual_exposure_delta_value"] > 0
                else 0
            ),
            "phase2_actual_value": (
                plan.metrics["actual_phase2_exposure_change_value"]
                if plan.metrics["actual_exposure_delta_value"] > 0
                else 0
            ),
            "phase1_fraction": float(
                Decimal(str(exposure_change_fraction))
            ),
        },
        "exposure_reduction": {
            "applied": bool(plan.metrics["actual_net_exposure_reduction"]),
            "theoretical_delta_value": max(
                -plan.metrics["theoretical_exposure_delta_value"], 0
            ),
            "actual_final_net_value": plan.metrics[
                "actual_net_exposure_reduction"
            ],
            "phase1_fraction": float(
                Decimal(str(exposure_change_fraction))
            ),
            "phase1_actual_value": (
                plan.metrics["actual_phase1_exposure_change_value"]
                if plan.metrics["actual_exposure_delta_value"] < 0
                else 0
            ),
            "phase2_actual_value": (
                plan.metrics["actual_phase2_exposure_change_value"]
                if plan.metrics["actual_exposure_delta_value"] < 0
                else 0
            ),
        },
        "sources": {
            "config": _path_identity(Path(args.config)),
            "opening_target": _path_identity(paths["target_%s" % opening_stage]),
            "opening_sellable": _path_identity(
                paths["sellable_%s" % opening_stage]
            ),
            "signal": signal_identity,
            "timing": timing.sources,
            "market_snapshot": _path_identity(market_path),
            "market_date": market_date.strftime("%Y%m%d"),
            **loaded,
        },
        "outputs": {
            "target": str(paths["target_%s" % planning_stage].resolve()),
            "sellable": str(paths["sellable_%s" % planning_stage].resolve()),
            "orders": str(paths["orders_%s" % planning_stage].resolve()),
            "planned_target_%s" % release_stage: str(
                paths["planned_target_%s" % release_stage].resolve()
            ),
            "planned_sellable_%s" % release_stage: str(
                paths["planned_sellable_%s" % release_stage].resolve()
            ),
            "planned_orders_%s" % release_stage: str(
                paths["planned_orders_%s" % release_stage].resolve()
            ),
        },
        "warnings": all_warnings,
    }
    for warning in all_warnings:
        warnings.warn(warning, RuntimeWarning)
    for planned_path in (
        paths["planned_target_%s" % release_stage],
        paths["planned_sellable_%s" % release_stage],
        paths["planned_orders_%s" % release_stage],
    ):
        _ensure_new_stage(planned_path, "%s plan" % planning_stage)
    _atomic_csv(final_target, paths["planned_target_%s" % release_stage])
    _atomic_csv(final_sellable, paths["planned_sellable_%s" % release_stage])
    _atomic_csv(phase2_orders, paths["planned_orders_%s" % release_stage])
    _publish(
        target=phase1_target,
        sellable=phase1_sellable,
        orders=phase1_orders,
        audit=audit,
        stage=planning_stage,
        paths=paths,
    )
    rounds[round_spec.name] = {
        "planning_stage": planning_stage,
        "release_stage": release_stage,
        "stock_signal": signal_identity,
        "timing": _timing_audit_payload(timing),
        "requested_timing_exposure": plan.metrics[
            "requested_timing_exposure"
        ],
        "theoretical_target_exposure": plan.metrics[
            "theoretical_target_exposure"
        ],
        "final_exposure": plan.metrics["final_exposure"],
        "maximum_portfolio_exposure": plan.metrics[
            "maximum_portfolio_exposure"
        ],
        "phase1_exposure_change_fraction": float(
            Decimal(str(exposure_change_fraction))
        ),
        "exposure_increase": audit["exposure_increase"],
        "exposure_reduction": audit["exposure_reduction"],
        "max_stage_turnover_rate": (
            rules.max_stage_turnover_cents / rules.capital_cents
        ),
        "target_value_tolerance_peak_rate": float(
            rules.target_value_tolerance_peak_rate
        ),
        "planned_target": str(
            paths["planned_target_%s" % release_stage].resolve()
        ),
        "tradability": loaded.get("tradability", {}),
        "warnings": all_warnings,
    }
    state.update(
        {
            "completed_stages": list(
                STAGES[: STAGES.index(planning_stage) + 1]
            ),
            "latest_stage": planning_stage,
            "warnings": all_warnings,
        }
    )
    if round_spec == AFTERNOON_ROUND:
        state["afternoon_stock_signal"] = signal_identity
    _atomic_json(state, paths["state"])
    return audit


def _run_release_stage(
    *,
    round_spec: RebalanceRound,
    trade_date: pd.Timestamp,
    paths: Dict[str, Path],
    rules: IntradayRules,
) -> Dict[str, object]:
    planning_stage = round_spec.planning_stage
    release_stage = round_spec.release_stage
    state = _read_json(paths["state"])
    expected_completed = _required_completed_before(release_stage)
    if state.get("completed_stages") != expected_completed:
        raise ValueError(
            "%s requires exactly the completed stages %s"
            % (release_stage, expected_completed)
        )
    rounds = state.get("rounds")
    if not isinstance(rounds, dict):
        raise ValueError("intraday state rounds must be an object")
    round_state = _validate_round_state_contract(
        rounds.get(round_spec.name), round_spec
    )
    required = (
        paths["planned_target_%s" % release_stage],
        paths["planned_sellable_%s" % release_stage],
        paths["planned_orders_%s" % release_stage],
        paths["audit_%s" % planning_stage],
    )
    missing = [path for path in required if not path.is_file()]
    if missing:
        raise FileNotFoundError(
            "%s plan artifacts are missing: %s" % (release_stage, missing)
        )
    target = load_target_position(
        paths["planned_target_%s" % release_stage],
        lot_size=rules.lot_size,
        trading_units=rules.trading_units,
        expected_date=trade_date,
    )
    sellable = _load_stage_sellable(
        target=target,
        sellable_path=paths["planned_sellable_%s" % release_stage],
        expected_date=trade_date,
        expected_stage=release_stage,
    )
    locked_sellable = sellable[
        ["symbol", "holding_number", "sellable_number"]
    ].copy()
    before = _load_stage_opening(
        target_path=paths["target_%s" % planning_stage],
        sellable_path=paths["sellable_%s" % planning_stage],
        expected_date=trade_date,
        expected_stage=planning_stage,
        rules=rules,
    )
    orders = _load_locked_orders(
        path=paths["planned_orders_%s" % release_stage],
        expected_date=trade_date,
        expected_stage=release_stage,
        rules=rules,
    )
    _validate_locked_plan_transition(
        before=before,
        target=target,
        locked_sellable=locked_sellable,
        orders=orders,
    )
    phase1_audit = _read_json(paths["audit_%s" % planning_stage])
    audit = {
        **phase1_audit,
        "stage": release_stage,
        "published_from_locked_plan": True,
        "locked_plan_stage": planning_stage,
        "outputs": {
            "target": str(paths["target_%s" % release_stage].resolve()),
            "sellable": str(paths["sellable_%s" % release_stage].resolve()),
            "orders": str(paths["orders_%s" % release_stage].resolve()),
        },
    }
    _publish(
        target=target,
        sellable=sellable,
        orders=orders,
        audit=audit,
        stage=release_stage,
        paths=paths,
    )
    round_state["released"] = True
    state.update(
        {
            "completed_stages": list(
                STAGES[: STAGES.index(release_stage) + 1]
            ),
            "latest_stage": release_stage,
        }
    )
    _atomic_json(state, paths["state"])
    return audit


def run(args: argparse.Namespace) -> Dict[str, object]:
    config = load_config(Path(args.config))
    intraday = _intraday_config(config)
    trade_date = _parse_date(args.trade_date, "trade date")
    policy = policy_from_config(config)
    portfolio = config["portfolio"]
    rules = build_intraday_rules(
        capital=portfolio["capital"],
        max_security_weight=portfolio["max_security_weight"],
        max_industry_weight=portfolio["max_industry_weight"],
        lot_size=policy.quantity_step_shares,
        max_stage_turnover_rate=intraday["max_stage_turnover_rate"],
        target_value_tolerance_peak_rate=intraday[
            "target_value_tolerance_peak_rate"
        ],
        excluded_bottom_count=int(intraday["excluded_bottom_count"]),
        trading_units=policy,
    )
    output_root = (
        Path(_arg(args, "output_root"))
        if _arg(args, "output_root") is not None
        else resolve_path(config["paths"]["output_root"])
    )
    state_root = (
        Path(_arg(args, "state_root"))
        if _arg(args, "state_root") is not None
        else resolve_path(intraday["state_root"])
    )
    order_root = (
        Path(_arg(args, "order_root"))
        if _arg(args, "order_root") is not None
        else resolve_path(intraday["order_root"])
    )
    paths = _stage_paths(
        trade_date=trade_date,
        output_root=output_root,
        state_root=state_root,
        order_root=order_root,
        stage_template=str(intraday["stage_filename_template"]),
    )
    completed_audit = paths["audit_%s" % args.stage]
    if completed_audit.is_file() and paths["state"].is_file():
        existing_state = _read_json(paths["state"])
        completed = existing_state.get("completed_stages", [])
        if isinstance(completed, list) and args.stage in completed:
            audit = _read_json(completed_audit)
            audit["invocation_status"] = "no_op_already_completed"
            return audit
        raise RuntimeError(
            "stage archive exists but state is not committed; inspect %s and %s"
            % (completed_audit, paths["state"])
        )
    if args.stage == "0930":
        return _run_0930(
            args=args,
            config=config,
            intraday=intraday,
            trade_date=trade_date,
            rules=rules,
            paths=paths,
            output_root=output_root,
        )
    if args.stage in PLANNING_ROUNDS:
        return _run_planning_stage(
            round_spec=PLANNING_ROUNDS[args.stage],
            args=args,
            config=config,
            intraday=intraday,
            trade_date=trade_date,
            rules=rules,
            paths=paths,
        )
    return _run_release_stage(
        round_spec=RELEASE_ROUNDS[args.stage],
        trade_date=trade_date,
        paths=paths,
        rules=rules,
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    audit = run(args)
    print(
        "[done] trade_date=%s stage=%s status=%s"
        % (audit["trade_date"], audit["stage"], audit["run_status"])
    )
    for warning in audit.get("warnings", []):
        print("[warning] %s" % warning)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        raise
