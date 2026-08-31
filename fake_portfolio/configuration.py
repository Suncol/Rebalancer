from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping


DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.json")
MILLISECONDS_PER_DAY = 24 * 60 * 60 * 1000


def parse_time_ms(value: object, label: str) -> int:
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) != 3:
        raise ValueError(f"{label} must use HH:MM:SS[.mmm]")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second_text = parts[2].split(".", 1)
        second = int(second_text[0])
        milliseconds = int((second_text[1] if len(second_text) == 2 else "0").ljust(3, "0"))
    except ValueError as exc:
        raise ValueError(f"{label} must use HH:MM:SS[.mmm]") from exc
    if len(second_text) == 2 and len(second_text[1]) > 3:
        raise ValueError(f"{label} supports millisecond precision")
    if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60):
        raise ValueError(f"{label} is outside a valid day")
    return ((hour * 60 + minute) * 60 + second) * 1000 + milliseconds


def format_time_ms(value: int) -> str:
    if not 0 <= value < MILLISECONDS_PER_DAY:
        raise ValueError("time milliseconds are outside a valid day")
    seconds, milliseconds = divmod(value, 1000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}.{milliseconds:03d}"


def _decimal(value: object, label: str, *, nonnegative: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be numeric") from exc
    if not result.is_finite():
        raise ValueError(f"{label} must be finite")
    if nonnegative and result < 0:
        raise ValueError(f"{label} cannot be negative")
    return result


def _object(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def _resolve(root: Path, value: object, label: str) -> Path:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{label} cannot be empty")
    path = Path(text)
    return path if path.is_absolute() else root / path


@dataclass(frozen=True)
class CostConfig:
    commission_rate: Decimal
    minimum_commission_p4: int
    sell_stamp_duty_rate: Decimal
    transfer_fee_rate: Decimal


@dataclass(frozen=True)
class Level2Config:
    root: Path
    schema_name: str
    schema_version: str
    price_scale: int
    quantity_scale: int
    amount_scale: int
    allow_reference_price_fallback: bool


@dataclass(frozen=True)
class FakePortfolioConfig:
    source_path: Path
    repository_root: Path
    position_config_path: Path
    target_root: Path
    state_root: Path
    data_root: Path
    record_root: Path
    initial_filename_template: str
    stage_filename_template: str
    capital_p4: int
    bootstrap_start_ms: int
    bootstrap_target_ms: int
    level2: Level2Config
    costs: CostConfig


def load_fake_portfolio_config(path: Path = DEFAULT_CONFIG_PATH) -> FakePortfolioConfig:
    source_path = Path(path).resolve()
    payload = json.loads(source_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("fake portfolio config must be an object")

    repository_root = _resolve(
        source_path.parent,
        payload.get("repository_root", ".."),
        "repository_root",
    ).resolve()
    position_config_path = _resolve(
        repository_root,
        payload.get("position_config", "get_position/config.json"),
        "position_config",
    ).resolve()
    position = json.loads(position_config_path.read_text(encoding="utf-8"))
    if not isinstance(position, dict):
        raise ValueError("position config must be an object")
    portfolio = _object(position.get("portfolio"), "position_config.portfolio")
    paths = _object(position.get("paths"), "position_config.paths")
    intraday = _object(position.get("intraday"), "position_config.intraday")
    output = _object(position.get("output"), "position_config.output")

    capital = _decimal(portfolio.get("capital"), "portfolio.capital")
    capital_scaled = capital * Decimal(10000)
    if capital <= 0 or capital_scaled != capital_scaled.to_integral_value():
        raise ValueError("portfolio.capital must be positive with at most four decimals")

    initial_template = str(output.get("filename_template", ""))
    if "{signal_date}" not in initial_template:
        raise ValueError("output.filename_template must contain {signal_date}")
    stage_template = str(intraday.get("stage_filename_template", ""))
    if "{trade_date}" not in stage_template or "{window}" not in stage_template:
        raise ValueError(
            "intraday.stage_filename_template must contain {trade_date} and {window}"
        )

    bootstrap = _object(payload.get("bootstrap"), "bootstrap")
    bootstrap_start = parse_time_ms(bootstrap.get("window_start"), "bootstrap.window_start")
    bootstrap_target = parse_time_ms(bootstrap.get("target_time"), "bootstrap.target_time")
    if bootstrap_start >= bootstrap_target:
        raise ValueError("bootstrap.window_start must be before bootstrap.target_time")

    level2_payload = _object(payload.get("level2"), "level2")
    price_scale = int(level2_payload.get("price_scale", 0))
    quantity_scale = int(level2_payload.get("quantity_scale", 0))
    amount_scale = int(level2_payload.get("amount_scale", 0))
    if price_scale <= 0 or amount_scale <= 0 or quantity_scale != 1:
        raise ValueError("level2 scales must be positive and quantity_scale must be 1")
    if price_scale != amount_scale:
        raise ValueError("price_scale and amount_scale must match for VWAP accounting")

    costs_payload = _object(payload.get("costs", {}), "costs")
    minimum_commission = _decimal(
        costs_payload.get("minimum_commission", 0), "costs.minimum_commission"
    )
    minimum_scaled = minimum_commission * Decimal(price_scale)
    if minimum_scaled != minimum_scaled.to_integral_value():
        raise ValueError("minimum_commission has more precision than the money scale")
    costs = CostConfig(
        commission_rate=_decimal(
            costs_payload.get("commission_rate", 0), "costs.commission_rate"
        ),
        minimum_commission_p4=int(minimum_scaled),
        sell_stamp_duty_rate=_decimal(
            costs_payload.get("sell_stamp_duty_rate", 0),
            "costs.sell_stamp_duty_rate",
        ),
        transfer_fee_rate=_decimal(
            costs_payload.get("transfer_fee_rate", 0),
            "costs.transfer_fee_rate",
        ),
    )
    for label, rate in (
        ("commission_rate", costs.commission_rate),
        ("sell_stamp_duty_rate", costs.sell_stamp_duty_rate),
        ("transfer_fee_rate", costs.transfer_fee_rate),
    ):
        if rate > 1:
            raise ValueError(f"costs.{label} must be no greater than 1")

    target_root = _resolve(repository_root, paths.get("output_root"), "paths.output_root")
    state_root = _resolve(repository_root, intraday.get("state_root"), "intraday.state_root")
    data_root = _resolve(
        repository_root,
        payload.get("data_root", "fake_portfolio/data"),
        "data_root",
    )
    if "record_root" not in payload:
        raise ValueError("record_root must be explicitly configured")
    record_root = _resolve(repository_root, payload["record_root"], "record_root")
    level2_root = _resolve(
        repository_root,
        payload.get("level2_root", "/home/level2_his"),
        "level2_root",
    )

    return FakePortfolioConfig(
        source_path=source_path,
        repository_root=repository_root,
        position_config_path=position_config_path,
        target_root=target_root.resolve(),
        state_root=state_root.resolve(),
        data_root=data_root.resolve(),
        record_root=record_root.resolve(),
        initial_filename_template=initial_template,
        stage_filename_template=stage_template,
        capital_p4=int(capital_scaled),
        bootstrap_start_ms=bootstrap_start,
        bootstrap_target_ms=bootstrap_target,
        level2=Level2Config(
            root=level2_root.resolve(),
            schema_name=str(level2_payload.get("schema_name", "canonical_mdl_events")),
            schema_version=str(level2_payload.get("schema_version", "4")),
            price_scale=price_scale,
            quantity_scale=quantity_scale,
            amount_scale=amount_scale,
            allow_reference_price_fallback=bool(
                level2_payload.get("allow_reference_price_fallback", True)
            ),
        ),
        costs=costs,
    )
