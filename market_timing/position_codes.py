from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .timing_position import (
    AFTERNOON_STAGE,
    MORNING_STAGE,
    NO_SIGNAL,
    PositionResult,
    SignalDecision,
    TimingConfig,
    calculate_afternoon_position,
    calculate_morning_position,
)


PositionPhase = Literal["auto", "morning", "afternoon"]
MORNING_CODES = frozenset({"00", "01"})
AFTERNOON_CODES = frozenset({"10", "11"})
ALL_CODES = MORNING_CODES | AFTERNOON_CODES | {NO_SIGNAL}


@dataclass(frozen=True)
class CodePositionCalculation:
    expression: str
    phase: Literal["morning", "afternoon"]
    morning_code: str
    afternoon_code: str
    result: PositionResult

    def to_dict(self) -> dict[str, object]:
        return {
            "expression": self.expression,
            "phase": self.phase,
            "stage": self.result.stage,
            "morning_code": self.morning_code,
            "afternoon_code": self.afternoon_code,
            "current_code": self.result.current_code,
            "current_component": str(self.result.current_component),
            "base_code": self.result.base_code,
            "base_component": str(self.result.base_component),
            "combined_state": self.result.combined_state,
            "raw_position": str(self.result.raw_position),
            "multiplier": str(self.result.multiplier),
            "target_position": str(self.result.target_position),
            "carry_forward_code": self.result.carry_forward_code,
            "carry_forward_component": str(
                self.result.carry_forward_component
            ),
        }


def _parse_expression(expression: str) -> tuple[list[str], str, str]:
    raw = str(expression).strip().upper()
    if not raw:
        raise ValueError("position code expression must not be empty")
    tokens = [token.strip() for token in raw.split("+")]
    if not tokens or any(not token for token in tokens):
        raise ValueError("position code expression must use CODE or CODE+CODE")
    if len(tokens) > 2:
        raise ValueError("position code expression contains more than two codes")
    unknown = [token for token in tokens if token not in ALL_CODES]
    if unknown:
        raise ValueError("unknown position code(s): %s" % unknown)
    morning = [token for token in tokens if token in MORNING_CODES]
    afternoon = [token for token in tokens if token in AFTERNOON_CODES]
    if len(morning) > 1:
        raise ValueError("expression contains more than one morning code")
    if len(afternoon) > 1:
        raise ValueError("expression contains more than one afternoon code")
    if tokens.count(NO_SIGNAL) > 1:
        raise ValueError("expression contains duplicate NONE codes")
    if NO_SIGNAL in tokens and len(tokens) == 2:
        if morning and afternoon:
            raise ValueError("NONE cannot be added to two explicit component codes")
        if morning:
            afternoon = [NO_SIGNAL]
        elif afternoon:
            morning = [NO_SIGNAL]
        else:
            raise ValueError("NONE+NONE is not a meaningful expression")
    return tokens, morning[0] if morning else NO_SIGNAL, afternoon[0] if afternoon else NO_SIGNAL


def _resolve_phase(
    tokens: list[str],
    morning_code: str,
    afternoon_code: str,
    requested: PositionPhase,
) -> Literal["morning", "afternoon"]:
    if requested in {"morning", "afternoon"}:
        return requested
    if requested != "auto":
        raise ValueError("phase must be auto, morning, or afternoon")
    if morning_code != NO_SIGNAL and afternoon_code != NO_SIGNAL:
        # 00+10 is the afternoon target after applying the multiplier; 10+00
        # is the next morning's carry plus the new morning component.
        return "afternoon" if tokens[0] in MORNING_CODES else "morning"
    if morning_code != NO_SIGNAL:
        return "morning"
    if afternoon_code != NO_SIGNAL:
        return "afternoon"
    return "afternoon"


def _decision(config: TimingConfig, stage: str, code: str) -> SignalDecision:
    component = (
        Decimal(0) if code == NO_SIGNAL else config.component_for_code(code)
    )
    return SignalDecision(
        stage=stage,
        code=code,
        threshold_bucket="direct_position_code",
        component=component,
    )


def calculate_position_codes(
    config: TimingConfig,
    expression: str,
    *,
    phase: PositionPhase = "auto",
) -> CodePositionCalculation:
    """Calculate a coded position by delegating to the production math.

    Examples:

    * ``00+10`` infers the afternoon calculation and applies the configured
      afternoon multiplier.
    * ``10+00`` infers the next-morning calculation and does not apply that
      multiplier.
    * ``--phase`` can make the intended carry direction explicit.

    This function is read-only and never publishes timing state or orders.
    """

    tokens, morning_code, afternoon_code = _parse_expression(expression)
    resolved_phase = _resolve_phase(tokens, morning_code, afternoon_code, phase)
    if resolved_phase == "morning":
        result = calculate_morning_position(
            config,
            _decision(config, MORNING_STAGE, morning_code),
            None if afternoon_code == NO_SIGNAL else afternoon_code,
        )
    else:
        result = calculate_afternoon_position(
            config,
            _decision(config, AFTERNOON_STAGE, afternoon_code),
            None if morning_code == NO_SIGNAL else morning_code,
        )
    canonical = "+".join(tokens)
    return CodePositionCalculation(
        expression=canonical,
        phase=resolved_phase,
        morning_code=morning_code,
        afternoon_code=afternoon_code,
        result=result,
    )
