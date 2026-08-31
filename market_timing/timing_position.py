from __future__ import annotations

import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple


MORNING_STAGE = "0936"
AFTERNOON_STAGE = "1310"
NO_SIGNAL = "NONE"
EXPECTED_CODES = frozenset({"00", "01", "10", "11"})
MDL_PREVIOUS_CLOSE_REQUIRED = "mdl_previous_close_required"
REFERENCE_SIGNAL_CLOSE_REQUIRED = "reference_signal_close_required"
REFERENCE_SIGNAL_CLOSE_WITH_MDL_FALLBACK = (
    "reference_signal_close_with_mdl_fallback"
)
REFERENCE_PRICE_POLICIES = frozenset(
    {
        MDL_PREVIOUS_CLOSE_REQUIRED,
        REFERENCE_SIGNAL_CLOSE_REQUIRED,
        REFERENCE_SIGNAL_CLOSE_WITH_MDL_FALLBACK,
    }
)


def _decimal(value: object, label: str) -> Decimal:
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("%s must be numeric" % label) from exc
    if not result.is_finite():
        raise ValueError("%s must be finite" % label)
    return result


def _optional_decimal(value: object, label: str) -> Optional[Decimal]:
    text = str(value).strip()
    if text.lower() in {"", "nan", "na", "n/a", "null", "none"}:
        return None
    return _decimal(text, label)


@dataclass(frozen=True)
class TimingRule:
    code: str
    threshold: Decimal
    position: Decimal


@dataclass(frozen=True)
class TimingConfig:
    rules: Mapping[str, TimingRule]
    afternoon_multiplier: Decimal

    def pair_for_stage(self, stage: str) -> Tuple[TimingRule, TimingRule]:
        if stage == MORNING_STAGE:
            return self.rules["00"], self.rules["01"]
        if stage == AFTERNOON_STAGE:
            return self.rules["10"], self.rules["11"]
        raise ValueError("unsupported timing stage: %s" % stage)

    def component_for_code(self, code: Optional[str]) -> Decimal:
        if code in (None, "", NO_SIGNAL):
            return Decimal(0)
        if code not in self.rules:
            raise ValueError("unknown timing signal code: %s" % code)
        return self.rules[str(code)].position


def load_timing_config(path: Path) -> TimingConfig:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("timing config does not exist: %s" % path)
    rows = []
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        content = line.split("#", 1)[0].strip()
        if content:
            rows.append((line_number, content.split()))
    if len(rows) != 5:
        raise ValueError(
            "timing config must contain four rule rows and one multiplier row"
        )

    parsed: Dict[str, TimingRule] = {}
    for line_number, fields in rows[:4]:
        if len(fields) != 3:
            raise ValueError(
                "timing rule at line %d must contain code, threshold, position"
                % line_number
            )
        code = fields[0]
        if code in parsed:
            raise ValueError("duplicate timing rule code: %s" % code)
        threshold = _decimal(fields[1], "%s threshold" % code)
        position = _decimal(fields[2], "%s position" % code)
        if not Decimal(0) <= position <= Decimal(1):
            raise ValueError("%s position must be in [0, 1]" % code)
        parsed[code] = TimingRule(code, threshold, position)
    if frozenset(parsed) != EXPECTED_CODES:
        raise ValueError(
            "timing config codes must be exactly: %s" % sorted(EXPECTED_CODES)
        )

    multiplier_line, multiplier_fields = rows[4]
    if len(multiplier_fields) != 1:
        raise ValueError(
            "afternoon multiplier at line %d must contain one value"
            % multiplier_line
        )
    multiplier = _decimal(multiplier_fields[0], "afternoon multiplier")
    if not Decimal(0) < multiplier <= Decimal(1):
        raise ValueError("afternoon multiplier must be in (0, 1]")

    for first_code, second_code in (("00", "01"), ("10", "11")):
        first = parsed[first_code]
        second = parsed[second_code]
        if first.position > second.position:
            raise ValueError(
                "%s position must not exceed %s position"
                % (first_code, second_code)
            )

    maximum_morning = parsed["01"].position + parsed["11"].position
    maximum_afternoon = (
        parsed["01"].position + parsed["11"].position
    ) * multiplier
    if maximum_morning > Decimal(1):
        raise ValueError("configured maximum morning position exceeds 1")
    if maximum_afternoon > Decimal(1):
        raise ValueError("configured maximum afternoon position exceeds 1")
    return TimingConfig(dict(parsed), multiplier)


@dataclass(frozen=True)
class SecurityReference:
    code: str
    symbol: str
    exchange: str
    close_price: Optional[Decimal]
    source_row: int


def _symbol_for_code(code: str) -> Tuple[str, str]:
    if len(code) != 6 or not code.isdigit():
        raise ValueError("invalid six-digit security code: %s" % code)
    if code[0] in {"5", "6", "9"}:
        return code + ".SH", "SH"
    if code[0] in {"0", "1", "2", "3"}:
        return code + ".SZ", "SZ"
    raise ValueError("unsupported exchange prefix for security code: %s" % code)


def load_reference_universe(
    path: Path,
    universe_size: int = 391,
    *,
    require_delisted_flag: bool = True,
    require_close_price: bool = False,
    load_close_price: bool = True,
) -> Tuple[SecurityReference, ...]:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("reference signal does not exist: %s" % path)
    if int(universe_size) <= 0:
        raise ValueError("universe_size must be positive")

    references = []
    scores = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("reference signal has no header")
        symbol_column = reader.fieldnames[0]
        required = {symbol_column, "total rank"}
        if load_close_price:
            required.add("close_price")
        if require_close_price and not load_close_price:
            raise ValueError(
                "require_close_price cannot be used when load_close_price is false"
            )
        if require_delisted_flag:
            required.add("是否退市")
        missing = required.difference(reader.fieldnames)
        if missing:
            raise ValueError(
                "reference signal is missing columns: %s" % sorted(missing)
            )
        for source_row, row in enumerate(reader, start=2):
            if len(references) >= int(universe_size):
                break
            code = str(row[symbol_column]).strip().zfill(6)
            symbol, exchange = _symbol_for_code(code)
            if "是否退市" in reader.fieldnames:
                delisted = str(row["是否退市"]).strip().lower()
                if delisted not in {"false", "0", "no"}:
                    raise ValueError(
                        "top-%d universe contains delisted/invalid flag at row %d: %s"
                        % (int(universe_size), source_row, code)
                    )
            close_price = (
                _optional_decimal(row["close_price"], "%s close_price" % code)
                if load_close_price
                else None
            )
            if require_close_price and close_price is None:
                raise ValueError("%s close_price is required" % code)
            if close_price is not None and close_price <= 0:
                raise ValueError("%s close_price must be positive" % code)
            score = _decimal(row["total rank"], "%s total rank" % code)
            references.append(
                SecurityReference(code, symbol, exchange, close_price, source_row)
            )
            scores.append(score)

    if len(references) != int(universe_size):
        raise ValueError(
            "reference signal contains only %d rows; expected %d"
            % (len(references), int(universe_size))
        )
    symbols = [item.symbol for item in references]
    if len(set(symbols)) != len(symbols):
        duplicates = sorted(
            symbol for symbol in set(symbols) if symbols.count(symbol) > 1
        )
        raise ValueError("top universe contains duplicate symbols: %s" % duplicates[:10])
    if any(left < right for left, right in zip(scores, scores[1:])):
        raise ValueError("reference signal top rows are not sorted by total rank descending")
    return tuple(references)


@dataclass(frozen=True)
class QuoteObservation:
    symbol: str
    update_time: str
    time_milliseconds: int
    sequence: int
    last_price: Decimal
    previous_close: Optional[Decimal]


@dataclass(frozen=True)
class SecurityMinuteReturn:
    symbol: str
    close_price: Decimal
    close_price_source: str
    average_price: Decimal
    minute_return: Decimal
    sample_count: int
    invalid_sample_count: int
    first_update_time: str
    last_update_time: str


@dataclass(frozen=True)
class MinuteReturnResult:
    mean_return: Decimal
    securities: Tuple[SecurityMinuteReturn, ...]
    missing_observation_symbols: Tuple[str, ...]
    no_valid_price_symbols: Tuple[str, ...]
    insufficient_sample_symbols: Tuple[str, ...]
    valid_symbol_ratio: Decimal
    minimum_valid_symbol_ratio: Decimal
    total_valid_samples: int
    total_invalid_samples: int
    minimum_samples: int
    maximum_samples: int


def calculate_mean_return(
    references: Sequence[SecurityReference],
    observations: Mapping[str, Sequence[QuoteObservation]],
    *,
    minimum_samples_per_symbol: int = 1,
    minimum_valid_symbol_ratio: Decimal = Decimal("0.8"),
    reference_price_policy: str = REFERENCE_SIGNAL_CLOSE_WITH_MDL_FALLBACK,
) -> MinuteReturnResult:
    if int(minimum_samples_per_symbol) <= 0:
        raise ValueError("minimum_samples_per_symbol must be positive")
    if not references:
        raise ValueError("reference universe is empty")
    required_valid_ratio = _decimal(
        minimum_valid_symbol_ratio, "minimum_valid_symbol_ratio"
    )
    if not Decimal(0) < required_valid_ratio <= Decimal(1):
        raise ValueError("minimum_valid_symbol_ratio must be in (0, 1]")
    if reference_price_policy not in REFERENCE_PRICE_POLICIES:
        raise ValueError(
            "unsupported reference_price_policy: %s" % reference_price_policy
        )

    details = []
    missing = []
    no_valid_price = []
    insufficient = []
    for reference in references:
        if reference.symbol not in observations:
            missing.append(reference.symbol)
            continue
        series = list(observations[reference.symbol])
        if not series:
            no_valid_price.append(reference.symbol)
            continue
        series.sort(key=lambda item: (item.time_milliseconds, item.sequence))
        unique_by_time: Dict[int, QuoteObservation] = {}
        for item in series:
            existing = unique_by_time.get(item.time_milliseconds)
            if existing is None or item.sequence > existing.sequence:
                unique_by_time[item.time_milliseconds] = item
        deduplicated = [unique_by_time[key] for key in sorted(unique_by_time)]

        valid = []
        invalid_count = 0
        for item in deduplicated:
            if item.last_price <= 0:
                invalid_count += 1
                continue
            valid.append(item)
        if not valid:
            no_valid_price.append(reference.symbol)
            continue
        if len(valid) < int(minimum_samples_per_symbol):
            insufficient.append(reference.symbol)
            continue

        if reference_price_policy == MDL_PREVIOUS_CLOSE_REQUIRED:
            mdl_previous_closes = {
                item.previous_close
                for item in deduplicated
                if item.previous_close is not None
            }
            if (
                len(mdl_previous_closes) != 1
                or next(iter(mdl_previous_closes)) <= 0
            ):
                raise ValueError(
                    "%s MDL PreCloPrice must be one consistent positive value; "
                    "found %s"
                    % (
                        reference.symbol,
                        sorted(str(value) for value in mdl_previous_closes),
                    )
                )
            close_price = next(iter(mdl_previous_closes))
            close_price_source = "mdl_previous_close"
        elif reference.close_price is not None:
            close_price = reference.close_price
            close_price_source = "reference_signal"
        elif reference_price_policy == REFERENCE_SIGNAL_CLOSE_REQUIRED:
            raise ValueError(
                "%s reference signal close_price is required" % reference.symbol
            )
        else:
            mdl_previous_closes = {
                item.previous_close
                for item in deduplicated
                if item.previous_close is not None
            }
            if (
                len(mdl_previous_closes) != 1
                or next(iter(mdl_previous_closes)) <= 0
            ):
                raise ValueError(
                    "%s MDL PreCloPrice must be one consistent positive value; "
                    "found %s"
                    % (
                        reference.symbol,
                        sorted(str(value) for value in mdl_previous_closes),
                    )
                )
            close_price = next(iter(mdl_previous_closes))
            close_price_source = "mdl_previous_close"

        average_price = sum(
            (item.last_price for item in valid), Decimal(0)
        ) / Decimal(len(valid))
        minute_return = average_price / close_price - Decimal(1)
        details.append(
            SecurityMinuteReturn(
                symbol=reference.symbol,
                close_price=close_price,
                close_price_source=close_price_source,
                average_price=average_price,
                minute_return=minute_return,
                sample_count=len(valid),
                invalid_sample_count=invalid_count,
                first_update_time=valid[0].update_time,
                last_update_time=valid[-1].update_time,
            )
        )

    valid_symbol_ratio = Decimal(len(details)) / Decimal(len(references))
    if valid_symbol_ratio < required_valid_ratio:
        raise ValueError(
            "valid symbol coverage %d/%d (%s) is below required %s; "
            "no_observations=%d, no_valid_price=%d, insufficient_samples=%d"
            % (
                len(details),
                len(references),
                valid_symbol_ratio,
                required_valid_ratio,
                len(missing),
                len(no_valid_price),
                len(insufficient),
            )
        )
    if (
        len(details) + len(missing) + len(no_valid_price) + len(insufficient)
        != len(references)
    ):
        raise AssertionError("minute return coverage validation is inconsistent")

    mean_return = sum(
        (item.minute_return for item in details), Decimal(0)
    ) / Decimal(len(details))
    counts = [item.sample_count for item in details]
    return MinuteReturnResult(
        mean_return=mean_return,
        securities=tuple(details),
        missing_observation_symbols=tuple(missing),
        no_valid_price_symbols=tuple(no_valid_price),
        insufficient_sample_symbols=tuple(insufficient),
        valid_symbol_ratio=valid_symbol_ratio,
        minimum_valid_symbol_ratio=required_valid_ratio,
        total_valid_samples=sum(counts),
        total_invalid_samples=sum(item.invalid_sample_count for item in details),
        minimum_samples=min(counts),
        maximum_samples=max(counts),
    )


@dataclass(frozen=True)
class SignalDecision:
    stage: str
    code: str
    threshold_bucket: str
    component: Decimal


def classify_return(
    config: TimingConfig, stage: str, mean_return: object
) -> SignalDecision:
    value = _decimal(mean_return, "mean_return")
    first, second = config.pair_for_stage(stage)
    if value < first.threshold:
        return SignalDecision(
            stage, NO_SIGNAL, "below_%s" % first.code, Decimal(0)
        )
    if value < second.threshold:
        return SignalDecision(
            stage, first.code, first.code, first.position
        )
    return SignalDecision(
        stage, second.code, second.code, second.position
    )


@dataclass(frozen=True)
class PositionResult:
    stage: str
    current_code: str
    current_component: Decimal
    base_code: str
    base_component: Decimal
    combined_state: str
    raw_position: Decimal
    multiplier: Decimal
    target_position: Decimal
    carry_forward_code: str
    carry_forward_component: Decimal


def _combined_state(first_code: str, second_code: str) -> str:
    selected = [code for code in (first_code, second_code) if code != NO_SIGNAL]
    return "+".join(selected) if selected else NO_SIGNAL


def _validate_position(value: Decimal, label: str) -> None:
    if not value.is_finite() or not Decimal(0) <= value <= Decimal(1):
        raise ValueError("%s must be in [0, 1], got %s" % (label, value))


def calculate_morning_position(
    config: TimingConfig,
    decision: SignalDecision,
    previous_afternoon_code: Optional[str],
) -> PositionResult:
    if decision.stage != MORNING_STAGE:
        raise ValueError("morning position requires a 0936 decision")
    base_code = previous_afternoon_code or NO_SIGNAL
    if base_code not in {NO_SIGNAL, "10", "11"}:
        raise ValueError("previous afternoon code must be NONE, 10, or 11")
    base_component = config.component_for_code(base_code)
    raw_position = base_component + decision.component
    _validate_position(raw_position, "morning target position")
    return PositionResult(
        stage=MORNING_STAGE,
        current_code=decision.code,
        current_component=decision.component,
        base_code=base_code,
        base_component=base_component,
        combined_state=_combined_state(base_code, decision.code),
        raw_position=raw_position,
        multiplier=Decimal(1),
        target_position=raw_position,
        carry_forward_code=base_code,
        carry_forward_component=base_component,
    )


def calculate_afternoon_position(
    config: TimingConfig,
    decision: SignalDecision,
    morning_code: Optional[str],
) -> PositionResult:
    if decision.stage != AFTERNOON_STAGE:
        raise ValueError("afternoon position requires a 1310 decision")
    base_code = morning_code or NO_SIGNAL
    if base_code not in {NO_SIGNAL, "00", "01"}:
        raise ValueError("morning code must be NONE, 00, or 01")
    base_component = config.component_for_code(base_code)
    raw_position = base_component + decision.component
    target_position = raw_position * config.afternoon_multiplier
    _validate_position(raw_position, "afternoon raw position")
    _validate_position(target_position, "afternoon target position")
    return PositionResult(
        stage=AFTERNOON_STAGE,
        current_code=decision.code,
        current_component=decision.component,
        base_code=base_code,
        base_component=base_component,
        combined_state=_combined_state(base_code, decision.code),
        raw_position=raw_position,
        multiplier=config.afternoon_multiplier,
        target_position=target_position,
        carry_forward_code=decision.code,
        carry_forward_component=decision.component,
    )
