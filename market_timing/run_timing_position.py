#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import tempfile
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

if __package__:
    from .mdl_minute_sampler import (
        MinuteWindow,
        load_mdl_configuration,
        sample_mdl_minute,
    )
    from .timing_position import (
        AFTERNOON_STAGE,
        MORNING_STAGE,
        MDL_PREVIOUS_CLOSE_REQUIRED,
        NO_SIGNAL,
        REFERENCE_SIGNAL_CLOSE_REQUIRED,
        MinuteReturnResult,
        PositionResult,
        SignalDecision,
        calculate_afternoon_position,
        calculate_mean_return,
        calculate_morning_position,
        classify_return,
        load_reference_universe,
        load_timing_config,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from market_timing.mdl_minute_sampler import (
        MinuteWindow,
        load_mdl_configuration,
        sample_mdl_minute,
    )
    from market_timing.timing_position import (
        AFTERNOON_STAGE,
        MORNING_STAGE,
        MDL_PREVIOUS_CLOSE_REQUIRED,
        NO_SIGNAL,
        REFERENCE_SIGNAL_CLOSE_REQUIRED,
        MinuteReturnResult,
        PositionResult,
        SignalDecision,
        calculate_afternoon_position,
        calculate_mean_return,
        calculate_morning_position,
        classify_return,
        load_reference_universe,
        load_timing_config,
    )


MODULE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = MODULE_ROOT.parent
DEFAULT_TIMING_CONFIG = MODULE_ROOT / "ti_cofig"
DEFAULT_POSITION_CONFIG = REPO_ROOT / "get_position" / "config.json"
DEFAULT_STATE_ROOT = MODULE_ROOT / "state"
DEFAULT_AUDIT_ROOT = MODULE_ROOT / "output"
DEFAULT_POSITION_OUTPUT_ROOT = REPO_ROOT / "timing_signals"
STAGE_WINDOWS = {
    MORNING_STAGE: MinuteWindow("09:34:30.000", "09:35:30.000"),
    AFTERNOON_STAGE: MinuteWindow("13:08:13.000", "13:09:13.000"),
}
WINDOW_TIMEZONE = ZoneInfo("Asia/Shanghai")
DEFAULT_WINDOW_FLUSH_DELAY_SECONDS = 6.0
DEFAULT_MIN_VALID_SYMBOL_RATIO = Decimal("0.8")
MAX_WINDOW_WAIT_SECONDS = 180.0


def _return_reference_price_policy(stage: str) -> str:
    if stage == MORNING_STAGE:
        return MDL_PREVIOUS_CLOSE_REQUIRED
    if stage == AFTERNOON_STAGE:
        return REFERENCE_SIGNAL_CLOSE_REQUIRED
    raise ValueError("unsupported timing stage: %s" % stage)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Calculate a one-minute smoothed market-timing position"
    )
    parser.add_argument("--stage", required=True, choices=tuple(STAGE_WINDOWS))
    parser.add_argument("--trade-date", required=True, help="YYYYMMDD")
    parser.add_argument("--signal", type=Path, default=None)
    parser.add_argument("--timing-config", type=Path, default=DEFAULT_TIMING_CONFIG)
    parser.add_argument("--position-config", type=Path, default=DEFAULT_POSITION_CONFIG)
    parser.add_argument("--backup-root", type=Path, default=None)
    parser.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    parser.add_argument("--audit-root", type=Path, default=DEFAULT_AUDIT_ROOT)
    parser.add_argument(
        "--position-output-root", type=Path, default=DEFAULT_POSITION_OUTPUT_ROOT
    )
    parser.add_argument("--universe-size", type=int, default=391)
    parser.add_argument("--min-samples-per-symbol", type=int, default=1)
    parser.add_argument(
        "--min-valid-symbol-ratio",
        type=Decimal,
        default=DEFAULT_MIN_VALID_SYMBOL_RATIO,
        help="minimum usable reference-universe coverage (default: 0.8)",
    )
    parser.add_argument(
        "--wait-for-window",
        action="store_true",
        help=(
            "wait until the stage's fixed historical minute is complete before "
            "reading the append-only MDL snapshot; delayed runs read immediately"
        ),
    )
    parser.add_argument(
        "--window-flush-delay-seconds",
        type=float,
        default=DEFAULT_WINDOW_FLUSH_DELAY_SECONDS,
        help="additional MDL flush delay after the window end (default: 6 seconds)",
    )
    parser.add_argument(
        "--previous-afternoon-code",
        choices=(NO_SIGNAL, "10", "11"),
        default=None,
        help="One-time bootstrap used only when the prior-session state is absent",
    )
    parser.add_argument(
        "--initialize-afternoon",
        action="store_true",
        help=(
            "one-time 1310 bootstrap when no current-session timing state exists; "
            "recalculates the observed 0936 decision without publishing a 0936 stage"
        ),
    )
    parser.add_argument(
        "--initial-morning-signal",
        type=Path,
        default=None,
        help=(
            "optional second-prior-session close signal override for "
            "--initialize-afternoon"
        ),
    )
    return parser


def _parse_trade_date(value: str) -> pd.Timestamp:
    text = str(value).strip()
    try:
        parsed = datetime.strptime(text, "%Y%m%d")
    except ValueError as exc:
        raise ValueError("trade_date must be YYYYMMDD") from exc
    trade_date = pd.Timestamp(parsed).normalize()
    try:
        import exchange_calendars as xcals
    except ImportError as exc:
        raise RuntimeError("exchange_calendars is required") from exc
    calendar = xcals.get_calendar("XSHG")
    if not calendar.is_session(trade_date):
        raise ValueError("trade_date is not an XSHG session: %s" % text)
    return trade_date


def _previous_session(trade_date: pd.Timestamp) -> pd.Timestamp:
    import exchange_calendars as xcals

    previous = xcals.get_calendar("XSHG").previous_session(trade_date)
    if previous.tzinfo is not None:
        previous = previous.tz_localize(None)
    return pd.Timestamp(previous).normalize()


def _wait_until_window_ready(
    *,
    trade_date: pd.Timestamp,
    window: MinuteWindow,
    allow_wait: bool,
    flush_delay_seconds: float,
    now: Optional[datetime] = None,
) -> float:
    delay = float(flush_delay_seconds)
    if not 0.0 <= delay <= 30.0:
        raise ValueError("window flush delay must be in [0, 30] seconds")
    window_end = datetime.strptime(window.end, "%H:%M:%S.%f").time()
    ready_at = datetime.combine(
        trade_date.date(), window_end, tzinfo=WINDOW_TIMEZONE
    ) + timedelta(seconds=delay)
    current = now if now is not None else datetime.now(WINDOW_TIMEZONE)
    if current.tzinfo is None:
        raise ValueError("window readiness clock must be timezone-aware")
    current = current.astimezone(WINDOW_TIMEZONE)
    remaining = (ready_at - current).total_seconds()
    if remaining <= 0:
        return 0.0
    if not allow_wait:
        raise RuntimeError(
            "timing window is not complete; ready at %s"
            % ready_at.isoformat(timespec="seconds")
        )
    if remaining > MAX_WINDOW_WAIT_SECONDS:
        raise RuntimeError(
            "refusing to wait %.3f seconds for timing window; maximum is %.0f"
            % (remaining, MAX_WINDOW_WAIT_SECONDS)
        )
    time.sleep(remaining)
    return remaining


def _discover_signal(
    *,
    explicit: Optional[Path],
    stage: str,
    trade_date: pd.Timestamp,
) -> Tuple[Path, pd.Timestamp, str]:
    previous_session = _previous_session(trade_date)
    if stage == MORNING_STAGE:
        expected = _previous_session(previous_session)
        marker = "_signal_close_t5_remove_tui.csv"
        reference_type = "second_prior_session_close"
    elif stage == AFTERNOON_STAGE:
        expected = previous_session
        marker = "_signal_noon_type0_basic_risk_control.csv"
        reference_type = "prior_session_noon_close"
    else:
        raise ValueError("unsupported timing stage: %s" % stage)
    expected_date = expected.strftime("%Y-%m-%d")
    expected_name = expected_date + marker
    path = Path(explicit) if explicit is not None else MODULE_ROOT / expected_name
    if not path.is_file():
        raise FileNotFoundError("reference signal does not exist: %s" % path)
    if path.name != expected_name:
        raise ValueError(
            "stage %s reference signal filename must be %s, got %s"
            % (stage, expected_name, path.name)
        )
    return path, expected, reference_type


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _atomic_text(path: Path, content: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".%s." % path.name, suffix=".tmp", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _atomic_json(path: Path, payload: Dict[str, object]) -> None:
    _atomic_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )


def _atomic_csv(path: Path, row: Dict[str, object]) -> None:
    from io import StringIO

    buffer = StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(row))
    writer.writeheader()
    writer.writerow(row)
    _atomic_text(path, buffer.getvalue())


def _read_state(path: Path) -> Dict[str, object]:
    if not path.is_file():
        raise FileNotFoundError("timing state does not exist: %s" % path)
    with path.open("r", encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict):
        raise ValueError("timing state root must be an object: %s" % path)
    return state


def _file_identity(path: Path) -> Dict[str, object]:
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def _position_payload(position: PositionResult) -> Dict[str, object]:
    payload: Dict[str, object] = {
        "stage": position.stage,
        "current_code": position.current_code,
        "current_component": _decimal_text(position.current_component),
        "base_code": position.base_code,
        "base_component": _decimal_text(position.base_component),
        "combined_state": position.combined_state,
        "raw_position": _decimal_text(position.raw_position),
        "multiplier": _decimal_text(position.multiplier),
        "target_position": _decimal_text(position.target_position),
        "carry_forward_code": position.carry_forward_code,
        "carry_forward_component": _decimal_text(
            position.carry_forward_component
        ),
    }
    if position.stage == AFTERNOON_STAGE:
        payload.update(
            {
                "m_t": _decimal_text(position.base_component),
                "a_t": _decimal_text(position.current_component),
                "formula": "target_position = multiplier * (m_t + a_t)",
            }
        )
    return payload


def _decision_payload(decision: SignalDecision) -> Dict[str, object]:
    return {
        "code": decision.code,
        "threshold_bucket": decision.threshold_bucket,
        "component": _decimal_text(decision.component),
    }


def _return_payload(result: MinuteReturnResult) -> Dict[str, object]:
    reference_signal_count = sum(
        item.close_price_source == "reference_signal"
        for item in result.securities
    )
    mdl_fallback_count = sum(
        item.close_price_source == "mdl_previous_close"
        for item in result.securities
    )
    missing_symbols = list(result.missing_observation_symbols)
    no_valid_price_symbols = list(result.no_valid_price_symbols)
    insufficient_sample_symbols = list(result.insufficient_sample_symbols)
    return {
        "mean_return": _decimal_text(result.mean_return),
        "reference_security_count": (
            len(result.securities)
            + len(missing_symbols)
            + len(no_valid_price_symbols)
            + len(insufficient_sample_symbols)
        ),
        "security_count": len(result.securities),
        "valid_symbol_ratio": _decimal_text(result.valid_symbol_ratio),
        "minimum_valid_symbol_ratio": _decimal_text(
            result.minimum_valid_symbol_ratio
        ),
        "ignored_security_count": (
            len(missing_symbols)
            + len(no_valid_price_symbols)
            + len(insufficient_sample_symbols)
        ),
        "ignored_missing_observation_count": len(missing_symbols),
        "ignored_missing_observation_symbols": missing_symbols,
        "ignored_no_valid_price_count": len(no_valid_price_symbols),
        "ignored_no_valid_price_symbols": no_valid_price_symbols,
        "ignored_insufficient_sample_count": len(insufficient_sample_symbols),
        "ignored_insufficient_sample_symbols": insufficient_sample_symbols,
        "close_price_source_counts": {
            "reference_signal": reference_signal_count,
            "mdl_previous_close": mdl_fallback_count,
        },
        "total_valid_samples": result.total_valid_samples,
        "total_invalid_samples": result.total_invalid_samples,
        "minimum_samples_per_symbol": result.minimum_samples,
        "maximum_samples_per_symbol": result.maximum_samples,
        "securities": [
            {
                "symbol": item.symbol,
                "close_price": _decimal_text(item.close_price),
                "close_price_source": item.close_price_source,
                "average_price": _decimal_text(item.average_price),
                "minute_return": _decimal_text(item.minute_return),
                "sample_count": item.sample_count,
                "invalid_sample_count": item.invalid_sample_count,
                "first_update_time": item.first_update_time,
                "last_update_time": item.last_update_time,
            }
            for item in result.securities
        ],
    }


def _previous_afternoon_code(
    *,
    previous_state_path: Path,
    expected_date: pd.Timestamp,
    bootstrap_code: Optional[str],
) -> Tuple[str, Dict[str, object]]:
    if previous_state_path.is_file():
        if bootstrap_code is not None:
            raise ValueError(
                "--previous-afternoon-code is not allowed when prior state exists"
            )
        state = _read_state(previous_state_path)
        if str(state.get("trade_date")) != expected_date.strftime("%Y%m%d"):
            raise ValueError("prior timing state has an unexpected trade_date")
        carry = state.get("carry_forward")
        if not isinstance(carry, dict):
            raise ValueError("prior timing state has no afternoon carry_forward")
        code = str(carry.get("code", ""))
        if code not in {NO_SIGNAL, "10", "11"}:
            raise ValueError("prior timing state has an invalid carry_forward code")
        return code, {
            "type": "prior_session_state",
            "state": _file_identity(previous_state_path),
        }
    if bootstrap_code is None:
        raise FileNotFoundError(
            "prior afternoon state is required; use --previous-afternoon-code "
            "only for the first bootstrap run: %s" % previous_state_path
        )
    return bootstrap_code, {
        "type": "manual_bootstrap",
        "previous_session": expected_date.strftime("%Y%m%d"),
        "code": bootstrap_code,
    }


def _position_row(
    *,
    trade_date: pd.Timestamp,
    decision: SignalDecision,
    position: PositionResult,
    returns: MinuteReturnResult,
    reference_price_type: str,
) -> Dict[str, object]:
    is_afternoon = position.stage == AFTERNOON_STAGE
    return {
        "date": trade_date.strftime("%Y%m%d"),
        "stage": position.stage,
        "target_exposure": _decimal_text(position.target_position),
        "signal_code": decision.code,
        "combined_state": position.combined_state,
        "mean_return": _decimal_text(returns.mean_return),
        "reference_price_type": reference_price_type,
        "return_reference_price_policy": _return_reference_price_policy(
            position.stage
        ),
        "current_component": _decimal_text(position.current_component),
        "base_code": position.base_code,
        "base_component": _decimal_text(position.base_component),
        "m_t": _decimal_text(
            position.base_component if is_afternoon else position.current_component
        ),
        "a_t": _decimal_text(position.current_component) if is_afternoon else "",
        "previous_afternoon_component": (
            "" if is_afternoon else _decimal_text(position.base_component)
        ),
        "raw_position": _decimal_text(position.raw_position),
        "multiplier": _decimal_text(position.multiplier),
        "position_formula": (
            "multiplier * (m_t + a_t)" if is_afternoon else "previous_a_t + m_t"
        ),
        "security_count": len(returns.securities),
        "reference_security_count": (
            len(returns.securities)
            + len(returns.missing_observation_symbols)
            + len(returns.no_valid_price_symbols)
            + len(returns.insufficient_sample_symbols)
        ),
        "valid_symbol_ratio": _decimal_text(returns.valid_symbol_ratio),
        "minimum_valid_symbol_ratio": _decimal_text(
            returns.minimum_valid_symbol_ratio
        ),
        "total_samples": returns.total_valid_samples,
        "min_samples_per_symbol": returns.minimum_samples,
        "max_samples_per_symbol": returns.maximum_samples,
    }


def run(args: argparse.Namespace) -> Dict[str, object]:
    started = time.perf_counter()
    trade_date = _parse_trade_date(args.trade_date)
    date_text = trade_date.strftime("%Y%m%d")
    previous_session = _previous_session(trade_date)
    initialize_afternoon = bool(getattr(args, "initialize_afternoon", False))
    initial_morning_signal = getattr(args, "initial_morning_signal", None)
    if initialize_afternoon and args.stage != AFTERNOON_STAGE:
        raise ValueError("--initialize-afternoon is valid only for stage 1310")
    if initial_morning_signal is not None and not initialize_afternoon:
        raise ValueError(
            "--initial-morning-signal requires --initialize-afternoon"
        )
    signal_path, signal_date, reference_price_type = _discover_signal(
        explicit=args.signal,
        stage=args.stage,
        trade_date=trade_date,
    )
    timing_config_path = Path(args.timing_config)
    timing_config = load_timing_config(timing_config_path)
    references = load_reference_universe(
        signal_path,
        int(args.universe_size),
        require_delisted_flag=args.stage == MORNING_STAGE,
        require_close_price=args.stage == AFTERNOON_STAGE,
        load_close_price=args.stage == AFTERNOON_STAGE,
    )
    backup_root, specs, encoding = load_mdl_configuration(
        Path(args.position_config), args.backup_root
    )
    window = STAGE_WINDOWS[args.stage]
    _wait_until_window_ready(
        trade_date=trade_date,
        window=window,
        allow_wait=bool(getattr(args, "wait_for_window", False)),
        flush_delay_seconds=float(
            getattr(
                args,
                "window_flush_delay_seconds",
                DEFAULT_WINDOW_FLUSH_DELAY_SECONDS,
            )
        ),
    )
    sample = sample_mdl_minute(
        references=references,
        trade_date=date_text,
        backup_root=backup_root,
        specs=specs,
        window=window,
        encoding=encoding,
        reference_price_policy=_return_reference_price_policy(args.stage),
    )
    returns = calculate_mean_return(
        references,
        sample.observations,
        minimum_samples_per_symbol=int(args.min_samples_per_symbol),
        minimum_valid_symbol_ratio=getattr(
            args, "min_valid_symbol_ratio", DEFAULT_MIN_VALID_SYMBOL_RATIO
        ),
        reference_price_policy=_return_reference_price_policy(args.stage),
    )
    decision = classify_return(timing_config, args.stage, returns.mean_return)

    state_root = Path(args.state_root)
    audit_root = Path(args.audit_root)
    position_root = Path(args.position_output_root)
    state_path = state_root / (date_text + ".json")
    previous_state_path = state_root / (
        previous_session.strftime("%Y%m%d") + ".json"
    )
    audit_path = audit_root / (date_text + "_" + args.stage + "_timing.json")
    position_path = position_root / (
        date_text + "_" + args.stage + "_timing.csv"
    )
    if initialize_afternoon:
        initialization_conflicts = [
            state_path,
            audit_path,
            position_path,
            audit_root / (date_text + "_" + MORNING_STAGE + "_timing.json"),
            position_root / (date_text + "_" + MORNING_STAGE + "_timing.csv"),
            position_root / (date_text + "_timing.csv"),
        ]
        existing_conflicts = [
            path for path in initialization_conflicts if path.exists()
        ]
        if existing_conflicts:
            raise FileExistsError(
                "afternoon initialization requires no current timing artifacts: %s"
                % existing_conflicts
            )
    initialization: Optional[Dict[str, object]] = None
    initialization_sources: Dict[str, object] = {}

    if args.stage == MORNING_STAGE:
        if state_path.is_file():
            existing = _read_state(state_path)
            if "morning" in existing:
                raise FileExistsError("0936 timing stage is already committed: %s" % state_path)
            raise ValueError("current timing state exists without a morning stage")
        previous_code, inheritance_source = _previous_afternoon_code(
            previous_state_path=previous_state_path,
            expected_date=previous_session,
            bootstrap_code=args.previous_afternoon_code,
        )
        position = calculate_morning_position(
            timing_config, decision, previous_code
        )
        state: Dict[str, object] = {
            "version": 1,
            "trade_date": date_text,
            "morning": {
                "signal_date": signal_date.strftime("%Y%m%d"),
                "reference_price_type": reference_price_type,
                "return_reference_price_policy": _return_reference_price_policy(
                    MORNING_STAGE
                ),
                "decision": _decision_payload(decision),
                "mean_return": _decimal_text(returns.mean_return),
                "position": _position_payload(position),
                "inheritance": inheritance_source,
                "audit": str(audit_path.resolve()),
            },
        }
    else:
        if args.previous_afternoon_code is not None:
            raise ValueError("--previous-afternoon-code is valid only for stage 0936")
        if initialize_afternoon:
            (
                morning_signal_path,
                morning_signal_date,
                morning_reference_price_type,
            ) = _discover_signal(
                explicit=(
                    Path(initial_morning_signal)
                    if initial_morning_signal is not None
                    else None
                ),
                stage=MORNING_STAGE,
                trade_date=trade_date,
            )
            morning_references = load_reference_universe(
                morning_signal_path,
                int(args.universe_size),
                require_delisted_flag=True,
                require_close_price=False,
                load_close_price=False,
            )
            morning_window = STAGE_WINDOWS[MORNING_STAGE]
            _wait_until_window_ready(
                trade_date=trade_date,
                window=morning_window,
                allow_wait=bool(getattr(args, "wait_for_window", False)),
                flush_delay_seconds=float(
                    getattr(
                        args,
                        "window_flush_delay_seconds",
                        DEFAULT_WINDOW_FLUSH_DELAY_SECONDS,
                    )
                ),
            )
            morning_sample = sample_mdl_minute(
                references=morning_references,
                trade_date=date_text,
                backup_root=backup_root,
                specs=specs,
                window=morning_window,
                encoding=encoding,
                reference_price_policy=MDL_PREVIOUS_CLOSE_REQUIRED,
            )
            morning_returns = calculate_mean_return(
                morning_references,
                morning_sample.observations,
                minimum_samples_per_symbol=int(args.min_samples_per_symbol),
                minimum_valid_symbol_ratio=getattr(
                    args,
                    "min_valid_symbol_ratio",
                    DEFAULT_MIN_VALID_SYMBOL_RATIO,
                ),
                reference_price_policy=MDL_PREVIOUS_CLOSE_REQUIRED,
            )
            morning_decision = classify_return(
                timing_config, MORNING_STAGE, morning_returns.mean_return
            )
            morning_code = morning_decision.code
            initialization = {
                "type": "afternoon_only_bootstrap",
                "purpose": "seed_next_session_afternoon_carry",
                "morning_observation": {
                    "signal_date": morning_signal_date.strftime("%Y%m%d"),
                    "reference_price_type": morning_reference_price_type,
                    "return_reference_price_policy": (
                        _return_reference_price_policy(MORNING_STAGE)
                    ),
                    "decision": _decision_payload(morning_decision),
                    "mean_return": _decimal_text(morning_returns.mean_return),
                    "sample_window": {
                        "start_inclusive": morning_window.start,
                        "end_exclusive": morning_window.end,
                    },
                    "security_count": len(morning_returns.securities),
                    "total_samples": morning_returns.total_valid_samples,
                },
                "published_morning_stage": False,
            }
            initialization_sources = {
                "initialization_morning_reference_signal": _file_identity(
                    morning_signal_path
                ),
                "initialization_morning_mdl": [
                    asdict(item) for item in morning_sample.sources
                ],
            }
            state = {
                "version": 1,
                "trade_date": date_text,
                "initialization": initialization,
            }
        else:
            state = _read_state(state_path)
            if str(state.get("trade_date")) != date_text:
                raise ValueError("current timing state has an unexpected trade_date")
            if "afternoon" in state:
                raise FileExistsError(
                    "1310 timing stage is already committed: %s" % state_path
                )
            morning = state.get("morning")
            if not isinstance(morning, dict):
                raise ValueError("1310 timing stage requires the committed 0936 state")
            morning_decision = morning.get("decision")
            if not isinstance(morning_decision, dict):
                raise ValueError("morning state has no decision")
            morning_code = str(morning_decision.get("code", ""))
        position = calculate_afternoon_position(
            timing_config, decision, morning_code
        )
        state["afternoon"] = {
            "signal_date": signal_date.strftime("%Y%m%d"),
            "reference_price_type": reference_price_type,
            "return_reference_price_policy": _return_reference_price_policy(
                AFTERNOON_STAGE
            ),
            "decision": _decision_payload(decision),
            "mean_return": _decimal_text(returns.mean_return),
            "position": _position_payload(position),
            "audit": str(audit_path.resolve()),
        }
        state["carry_forward"] = {
            "code": position.carry_forward_code,
            "component": _decimal_text(position.carry_forward_component),
        }

    elapsed = time.perf_counter() - started
    audit: Dict[str, object] = {
        "version": 1,
        "run_status": "ok",
        "trade_date": date_text,
        "signal_date": signal_date.strftime("%Y%m%d"),
        "stage": args.stage,
        "sample_window": {
            "start_inclusive": window.start,
            "end_exclusive": window.end,
            "aggregation": "per_symbol_snapshot_mean_then_cross_section_equal_mean",
            "reference_price_type": reference_price_type,
            "return_reference_price_policy": _return_reference_price_policy(
                args.stage
            ),
            "minimum_samples_per_symbol": int(args.min_samples_per_symbol),
            "minimum_valid_symbol_ratio": _decimal_text(
                returns.minimum_valid_symbol_ratio
            ),
        },
        "decision": _decision_payload(decision),
        "position": _position_payload(position),
        "return_calculation": _return_payload(returns),
        "sources": {
            "timing_config": _file_identity(timing_config_path),
            "reference_signal": _file_identity(signal_path),
            "mdl": [asdict(item) for item in sample.sources],
            **initialization_sources,
        },
        "elapsed_seconds": elapsed,
        "outputs": {
            "state": str(state_path.resolve()),
            "audit": str(audit_path.resolve()),
            "position": str(position_path.resolve()),
        },
    }
    if initialization is not None:
        audit["initialization"] = initialization
    row = _position_row(
        trade_date=trade_date,
        decision=decision,
        position=position,
        returns=returns,
        reference_price_type=reference_price_type,
    )

    _atomic_json(audit_path, audit)
    _atomic_csv(position_path, row)
    if args.stage == MORNING_STAGE:
        compatibility_path = position_root / (date_text + "_timing.csv")
        _atomic_csv(compatibility_path, row)
        audit["outputs"]["morning_compatibility_position"] = str(
            compatibility_path.resolve()
        )
        _atomic_json(audit_path, audit)
    _atomic_json(state_path, state)
    result = {
        "trade_date": date_text,
        "stage": args.stage,
        "mean_return": _decimal_text(returns.mean_return),
        "signal_code": decision.code,
        "combined_state": position.combined_state,
        "target_exposure": _decimal_text(position.target_position),
        "valid_symbol_ratio": _decimal_text(returns.valid_symbol_ratio),
        "minimum_valid_symbol_ratio": _decimal_text(
            returns.minimum_valid_symbol_ratio
        ),
        "ignored_missing_observation_count": len(
            returns.missing_observation_symbols
        ),
        "ignored_missing_observation_symbols": list(
            returns.missing_observation_symbols
        ),
        "ignored_no_valid_price_count": len(returns.no_valid_price_symbols),
        "ignored_no_valid_price_symbols": list(returns.no_valid_price_symbols),
        "ignored_insufficient_sample_count": len(
            returns.insufficient_sample_symbols
        ),
        "ignored_insufficient_sample_symbols": list(
            returns.insufficient_sample_symbols
        ),
        "elapsed_seconds": elapsed,
        "position_output": str(position_path.resolve()),
        "audit_output": str(audit_path.resolve()),
        "state_output": str(state_path.resolve()),
    }
    if args.stage == AFTERNOON_STAGE:
        result["m_t"] = _decimal_text(position.base_component)
        result["a_t"] = _decimal_text(position.current_component)
        result["multiplier"] = _decimal_text(position.multiplier)
        result["initialization_mode"] = (
            "afternoon_only_bootstrap" if initialize_afternoon else "normal"
        )
    return result


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = run(args)
    except Exception as exc:
        print("[error] %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
