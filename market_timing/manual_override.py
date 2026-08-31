from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Dict

import pandas as pd

from .run_timing_position import (
    STAGE_WINDOWS,
    _atomic_csv,
    _atomic_json,
    _decimal_text,
    _decision_payload,
    _file_identity,
    _position_payload,
    _previous_afternoon_code,
)
from .timing_position import (
    MORNING_STAGE,
    PositionResult,
    SignalDecision,
    TimingConfig,
    calculate_morning_position,
)


def _manual_return_payload() -> Dict[str, object]:
    return {
        "status": "not_used_manual_override",
        "mean_return": None,
        "reference_security_count": 0,
        "security_count": 0,
        "valid_symbol_ratio": None,
        "minimum_valid_symbol_ratio": None,
        "ignored_security_count": 0,
        "ignored_missing_observation_count": 0,
        "ignored_missing_observation_symbols": [],
        "ignored_no_valid_price_count": 0,
        "ignored_no_valid_price_symbols": [],
        "ignored_insufficient_sample_count": 0,
        "ignored_insufficient_sample_symbols": [],
        "close_price_source_counts": {},
        "total_valid_samples": 0,
        "total_invalid_samples": 0,
        "minimum_samples_per_symbol": 0,
        "maximum_samples_per_symbol": 0,
        "securities": [],
    }


def _manual_position_row(
    *,
    trade_date: pd.Timestamp,
    decision: SignalDecision,
    position: PositionResult,
) -> Dict[str, object]:
    return {
        "date": trade_date.strftime("%Y%m%d"),
        "stage": position.stage,
        "target_exposure": _decimal_text(position.target_position),
        "signal_code": decision.code,
        "combined_state": position.combined_state,
        "mean_return": "",
        "reference_price_type": "manual_operator_override",
        "current_component": _decimal_text(position.current_component),
        "base_code": position.base_code,
        "base_component": _decimal_text(position.base_component),
        "m_t": _decimal_text(position.current_component),
        "a_t": "",
        "previous_afternoon_component": _decimal_text(position.base_component),
        "raw_position": _decimal_text(position.raw_position),
        "multiplier": _decimal_text(position.multiplier),
        "position_formula": "previous_a_t + m_t",
        "security_count": 0,
        "reference_security_count": 0,
        "valid_symbol_ratio": "",
        "minimum_valid_symbol_ratio": "",
        "total_samples": 0,
        "min_samples_per_symbol": 0,
        "max_samples_per_symbol": 0,
        "input_mode": "manual_signal_code",
    }


def run_manual_morning(
    *,
    args: argparse.Namespace,
    started: float,
    trade_date: pd.Timestamp,
    previous_session: pd.Timestamp,
    timing_config_path: Path,
    timing_config: TimingConfig,
    signal_code: str,
    reason: str,
) -> Dict[str, object]:
    date_text = trade_date.strftime("%Y%m%d")
    state_root = Path(args.state_root)
    audit_root = Path(args.audit_root)
    position_root = Path(args.position_output_root)
    state_path = state_root / (date_text + ".json")
    previous_state_path = state_root / (
        previous_session.strftime("%Y%m%d") + ".json"
    )
    audit_path = audit_root / (date_text + "_" + MORNING_STAGE + "_timing.json")
    position_path = position_root / (
        date_text + "_" + MORNING_STAGE + "_timing.csv"
    )
    compatibility_path = position_root / (date_text + "_timing.csv")
    existing = [
        path
        for path in (state_path, audit_path, position_path, compatibility_path)
        if path.exists()
    ]
    if existing:
        raise FileExistsError(
            "manual 0936 timing requires no current timing artifacts: %s" % existing
        )

    previous_code, inheritance_source = _previous_afternoon_code(
        previous_state_path=previous_state_path,
        expected_date=previous_session,
        bootstrap_code=args.previous_afternoon_code,
    )
    rule = timing_config.rules[signal_code]
    decision = SignalDecision(
        MORNING_STAGE,
        signal_code,
        "manual_operator_override",
        rule.position,
    )
    position = calculate_morning_position(timing_config, decision, previous_code)
    decision_payload = {
        **_decision_payload(decision),
        "source": "manual_operator_override",
    }
    position_payload = _position_payload(position)
    state: Dict[str, object] = {
        "version": 1,
        "trade_date": date_text,
        "morning": {
            "signal_date": None,
            "reference_price_type": "manual_operator_override",
            "input_mode": "manual_signal_code",
            "decision": decision_payload,
            "mean_return": None,
            "position": position_payload,
            "inheritance": inheritance_source,
            "manual_override": {
                "reason": reason,
                "market_data_used": False,
            },
            "audit": str(audit_path.resolve()),
        },
    }
    window = STAGE_WINDOWS[MORNING_STAGE]
    elapsed = time.perf_counter() - started
    audit: Dict[str, object] = {
        "version": 1,
        "run_status": "ok",
        "trade_date": date_text,
        "signal_date": None,
        "stage": MORNING_STAGE,
        "input_mode": "manual_signal_code",
        "sample_window": {
            "start_inclusive": window.start,
            "end_exclusive": window.end,
            "status": "bypassed_manual_override",
            "market_data_used": False,
        },
        "decision": decision_payload,
        "position": position_payload,
        "return_calculation": _manual_return_payload(),
        "manual_override": {
            "reason": reason,
            "signal_code": signal_code,
            "component": _decimal_text(rule.position),
            "market_data_used": False,
        },
        "sources": {
            "timing_config": _file_identity(timing_config_path),
            "reference_signal": None,
            "mdl": [],
            "previous_timing_state": inheritance_source.get("state"),
        },
        "elapsed_seconds": elapsed,
        "outputs": {
            "state": str(state_path.resolve()),
            "audit": str(audit_path.resolve()),
            "position": str(position_path.resolve()),
            "morning_compatibility_position": str(compatibility_path.resolve()),
        },
    }
    row = _manual_position_row(
        trade_date=trade_date,
        decision=decision,
        position=position,
    )
    _atomic_json(audit_path, audit)
    _atomic_csv(position_path, row)
    _atomic_csv(compatibility_path, row)
    _atomic_json(state_path, state)
    return {
        "trade_date": date_text,
        "stage": MORNING_STAGE,
        "input_mode": "manual_signal_code",
        "mean_return": None,
        "signal_code": decision.code,
        "combined_state": position.combined_state,
        "target_exposure": _decimal_text(position.target_position),
        "valid_symbol_ratio": None,
        "minimum_valid_symbol_ratio": None,
        "elapsed_seconds": elapsed,
        "position_output": str(position_path.resolve()),
        "audit_output": str(audit_path.resolve()),
        "state_output": str(state_path.resolve()),
    }

