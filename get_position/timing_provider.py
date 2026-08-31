from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Mapping, Optional

import pandas as pd


TIMING_STAGES = ("0936", "1310")
_STATE_SECTION = {"0936": "morning", "1310": "afternoon"}


def _decimal(value: object, label: str) -> Decimal:
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("%s must be numeric" % label) from exc
    if not result.is_finite():
        raise ValueError("%s must be finite" % label)
    return result


def _optional_decimal(value: object, label: str) -> Optional[Decimal]:
    if value is None or pd.isna(value):
        return None
    text = str(value).strip()
    if text.lower() in {"", "nan", "na", "n/a", "null", "none"}:
        return None
    return _decimal(text, label)


def _date_text(value: object, label: str) -> str:
    text = str(value).strip()
    try:
        parsed = datetime.strptime(text, "%Y%m%d") if len(text) == 8 else pd.Timestamp(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("%s must contain a valid date" % label) from exc
    return pd.Timestamp(parsed).normalize().strftime("%Y%m%d")


def _read_json(path: Path, label: str) -> Dict[str, object]:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("%s does not exist: %s" % (label, path))
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("%s root must be an object: %s" % (label, path))
    return payload


def _file_identity(path: Path) -> Dict[str, object]:
    resolved = Path(path).resolve()
    stat = resolved.stat()
    return {
        "path": str(resolved),
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def _require_mapping(
    parent: Mapping[str, object], key: str, label: str
) -> Mapping[str, object]:
    value = parent.get(key)
    if not isinstance(value, Mapping):
        raise ValueError("%s must contain an object at %s" % (label, key))
    return value


def _require_output_path(
    outputs: Mapping[str, object], key: str, expected: Path, label: str
) -> None:
    value = outputs.get(key)
    if (
        value is None
        or Path(str(value)).expanduser().resolve() != Path(expected).resolve()
    ):
        raise ValueError("%s output path %s does not match %s" % (label, key, expected))


@dataclass(frozen=True)
class CommittedTimingSignal:
    trade_date: pd.Timestamp
    stage: str
    target_exposure: Decimal
    raw_position: Decimal
    multiplier: Decimal
    signal_code: str
    combined_state: str
    mean_return: Optional[Decimal]
    input_mode: str
    row: Dict[str, object]
    sources: Dict[str, Dict[str, object]]


def load_committed_timing_signal(
    *,
    position_path: Path,
    state_path: Path,
    audit_path: Path,
    trade_date: object,
    stage: str,
) -> CommittedTimingSignal:
    stage = str(stage)
    if stage not in TIMING_STAGES:
        raise ValueError("unsupported committed timing stage: %s" % stage)
    wanted_date = pd.Timestamp(trade_date).normalize()
    wanted_text = wanted_date.strftime("%Y%m%d")
    position_path = Path(position_path)
    state_path = Path(state_path)
    audit_path = Path(audit_path)

    if not position_path.is_file():
        raise FileNotFoundError("timing position does not exist: %s" % position_path)
    for path, label in ((state_path, "timing state"), (audit_path, "timing audit")):
        if not path.is_file():
            raise FileNotFoundError("%s does not exist: %s" % (label, path))
    identities_before = {
        "position": _file_identity(position_path),
        "state": _file_identity(state_path),
        "audit": _file_identity(audit_path),
    }
    frame = pd.read_csv(position_path, dtype="string")
    required = {
        "date",
        "stage",
        "target_exposure",
        "raw_position",
        "multiplier",
        "signal_code",
        "combined_state",
        "mean_return",
    }
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError("timing position is missing columns: %s" % sorted(missing))
    if len(frame) != 1:
        raise ValueError("timing position must contain exactly one row: %s" % position_path)
    row = {str(key): value for key, value in frame.iloc[0].to_dict().items()}
    if _date_text(row["date"], "timing position date") != wanted_text:
        raise ValueError("timing position date does not match %s" % wanted_text)
    if str(row["stage"]).strip() != stage:
        raise ValueError("timing position stage must be %s" % stage)

    target = _decimal(row["target_exposure"], "target_exposure")
    raw = _decimal(row["raw_position"], "raw_position")
    multiplier = _decimal(row["multiplier"], "multiplier")
    for value, label in ((target, "target_exposure"), (raw, "raw_position")):
        if not Decimal(0) <= value <= Decimal(1):
            raise ValueError("%s must be in [0, 1]" % label)
    if not Decimal(0) < multiplier <= Decimal(1):
        raise ValueError("multiplier must be in (0, 1]")
    if target != raw * multiplier:
        raise ValueError("timing target_exposure does not equal raw_position * multiplier")

    state = _read_json(state_path, "timing state")
    audit = _read_json(audit_path, "timing audit")
    if _date_text(state.get("trade_date"), "timing state trade_date") != wanted_text:
        raise ValueError("timing state trade_date does not match %s" % wanted_text)
    if _date_text(audit.get("trade_date"), "timing audit trade_date") != wanted_text:
        raise ValueError("timing audit trade_date does not match %s" % wanted_text)
    if str(audit.get("stage", "")).strip() != stage:
        raise ValueError("timing audit stage must be %s" % stage)
    if audit.get("run_status") != "ok":
        raise ValueError("timing audit run_status must be ok")
    input_mode = str(audit.get("input_mode", "market_data")).strip()
    if input_mode not in {"market_data", "manual_signal_code"}:
        raise ValueError("timing audit has an unsupported input_mode")
    mean_return = _optional_decimal(row["mean_return"], "mean_return")
    if input_mode == "market_data" and mean_return is None:
        raise ValueError("market-data timing position requires mean_return")
    if input_mode == "manual_signal_code" and mean_return is not None:
        raise ValueError("manual timing position mean_return must be empty")

    state_section = _require_mapping(state, _STATE_SECTION[stage], "timing state")
    state_input_mode = str(state_section.get("input_mode", "market_data")).strip()
    if state_input_mode != input_mode:
        raise ValueError("timing state input_mode disagrees with the audit")
    if input_mode == "manual_signal_code":
        if str(row.get("input_mode", "")).strip() != input_mode:
            raise ValueError("manual timing position input_mode is missing or invalid")
    state_position = _require_mapping(state_section, "position", "timing state stage")
    audit_position = _require_mapping(audit, "position", "timing audit")
    for payload, label in (
        (state_position, "timing state position"),
        (audit_position, "timing audit position"),
    ):
        if str(payload.get("stage", "")).strip() != stage:
            raise ValueError("%s stage must be %s" % (label, stage))
        if _decimal(payload.get("target_position"), "%s target_position" % label) != target:
            raise ValueError("%s target_position disagrees with the position CSV" % label)
        if _decimal(payload.get("raw_position"), "%s raw_position" % label) != raw:
            raise ValueError("%s raw_position disagrees with the position CSV" % label)
        if _decimal(payload.get("multiplier"), "%s multiplier" % label) != multiplier:
            raise ValueError("%s multiplier disagrees with the position CSV" % label)

    state_audit = state_section.get("audit")
    if (
        state_audit is None
        or Path(str(state_audit)).expanduser().resolve() != audit_path.resolve()
    ):
        raise ValueError("timing state does not commit the expected audit file")
    outputs = _require_mapping(audit, "outputs", "timing audit")
    _require_output_path(outputs, "state", state_path, "timing audit")
    _require_output_path(outputs, "audit", audit_path, "timing audit")
    _require_output_path(outputs, "position", position_path, "timing audit")

    state_decision = _require_mapping(state_section, "decision", "timing state stage")
    audit_decision = _require_mapping(audit, "decision", "timing audit")
    signal_code = str(row["signal_code"]).strip()
    combined_state = str(row["combined_state"]).strip()
    if str(state_decision.get("code", "")).strip() != signal_code:
        raise ValueError("timing state signal code disagrees with the position CSV")
    if str(audit_decision.get("code", "")).strip() != signal_code:
        raise ValueError("timing audit signal code disagrees with the position CSV")
    if str(state_position.get("combined_state", "")).strip() != combined_state:
        raise ValueError("timing state combined_state disagrees with the position CSV")
    if str(audit_position.get("combined_state", "")).strip() != combined_state:
        raise ValueError("timing audit combined_state disagrees with the position CSV")
    audit_returns = _require_mapping(audit, "return_calculation", "timing audit")
    if input_mode == "manual_signal_code":
        if state_section.get("mean_return") is not None:
            raise ValueError("manual timing state mean_return must be null")
        if audit_returns.get("status") != "not_used_manual_override":
            raise ValueError("manual timing audit must mark returns as unused")
        if audit_returns.get("mean_return") is not None:
            raise ValueError("manual timing audit mean_return must be null")
        if str(state_decision.get("source", "")) != "manual_operator_override":
            raise ValueError("manual timing state decision source is invalid")
        if str(audit_decision.get("source", "")) != "manual_operator_override":
            raise ValueError("manual timing audit decision source is invalid")
    else:
        if _decimal(state_section.get("mean_return"), "timing state mean_return") != mean_return:
            raise ValueError("timing state mean_return disagrees with the position CSV")
        if _decimal(audit_returns.get("mean_return"), "timing audit mean_return") != mean_return:
            raise ValueError("timing audit mean_return disagrees with the position CSV")

    identities_after = {
        "position": _file_identity(position_path),
        "state": _file_identity(state_path),
        "audit": _file_identity(audit_path),
    }
    if identities_before != identities_after:
        raise RuntimeError("timing artifacts changed while the committed set was read")

    return CommittedTimingSignal(
        trade_date=wanted_date,
        stage=stage,
        target_exposure=target,
        raw_position=raw,
        multiplier=multiplier,
        signal_code=signal_code,
        combined_state=combined_state,
        mean_return=mean_return,
        input_mode=input_mode,
        row=row,
        sources=identities_after,
    )
