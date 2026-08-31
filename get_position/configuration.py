from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Mapping


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = Path(__file__).resolve().with_name("config.json")
PRICE_MODES = frozenset({"reference_close", "current", "realtime_placeholder"})


def _mapping(parent: Mapping[str, object], key: str) -> Dict[str, object]:
    value = parent.get(key)
    if not isinstance(value, dict):
        raise ValueError("config.%s must be an object" % key)
    return value


def _require_keys(section: Mapping[str, object], name: str, keys: set[str]) -> None:
    missing = sorted(keys.difference(section))
    if missing:
        raise ValueError("config.%s is missing keys: %s" % (name, missing))


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, object]:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("position config does not exist: %s" % path)
    try:
        with path.open("r", encoding="utf-8") as handle:
            config = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid position config JSON: %s" % exc) from exc
    if not isinstance(config, dict):
        raise ValueError("position config root must be an object")

    _require_keys(
        config,
        "root",
        {"portfolio", "paths", "industry", "price", "output"},
    )
    portfolio = _mapping(config, "portfolio")
    paths = _mapping(config, "paths")
    industry = _mapping(config, "industry")
    price = _mapping(config, "price")
    output = _mapping(config, "output")
    _require_keys(
        portfolio,
        "portfolio",
        {
            "capital",
            "account_nominal_value_peak",
            "timing_exposure_scale",
            "invest_ratio",
            "max_security_weight",
            "max_industry_weight",
            "lot_size",
            "minimum_signal",
        },
    )
    try:
        account_nominal_value_peak = float(portfolio["account_nominal_value_peak"])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "config.portfolio.account_nominal_value_peak must be numeric"
        ) from exc
    if not account_nominal_value_peak > 0:
        raise ValueError(
            "config.portfolio.account_nominal_value_peak must be positive"
        )
    try:
        timing_exposure_scale = float(portfolio["timing_exposure_scale"])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "config.portfolio.timing_exposure_scale must be numeric"
        ) from exc
    if not 0 < timing_exposure_scale <= 1:
        raise ValueError(
            "config.portfolio.timing_exposure_scale must be in (0, 1]"
        )
    _require_keys(
        paths,
        "paths",
        {"feature_path", "signal_root", "daily_his_root", "output_root"},
    )
    _require_keys(
        industry,
        "industry",
        {"snapshot_filename", "exposure_prefix"},
    )
    _require_keys(
        price,
        "price",
        {"mode", "reference_close", "current", "realtime"},
    )
    _require_keys(output, "output", {"filename_template", "write_audit"})

    mode = str(price["mode"])
    if mode not in PRICE_MODES:
        raise ValueError(
            "config.price.mode must be one of: %s" % sorted(PRICE_MODES)
        )
    reference = price["reference_close"]
    current = price["current"]
    realtime = price["realtime"]
    if not isinstance(reference, dict) or "column" not in reference:
        raise ValueError("config.price.reference_close.column is required")
    if not isinstance(current, dict):
        raise ValueError("config.price.current must be an object")
    _require_keys(
        current,
        "price.current",
        {
            "provider",
            "backup_root",
            "date",
            "fallback_to_reference_close",
            "chunk_rows",
            "encoding",
            "shanghai",
            "shenzhen",
        },
    )
    if current["provider"] != "mdl_backup":
        raise ValueError("config.price.current.provider must be mdl_backup")
    if current["date"] not in {"signal_date", "market_date"}:
        raise ValueError(
            "config.price.current.date must be signal_date or market_date"
        )
    if not isinstance(current["fallback_to_reference_close"], bool):
        raise ValueError(
            "config.price.current.fallback_to_reference_close must be boolean"
        )
    if int(current["chunk_rows"]) <= 0:
        raise ValueError("config.price.current.chunk_rows must be positive")
    for exchange in ("shanghai", "shenzhen"):
        exchange_config = current[exchange]
        if not isinstance(exchange_config, dict):
            raise ValueError("config.price.current.%s must be an object" % exchange)
        _require_keys(
            exchange_config,
            "price.current.%s" % exchange,
            {
                "filename",
                "security_column",
                "price_column",
                "time_column",
                "sequence_column",
                "filters",
            },
        )
        if not isinstance(exchange_config["filters"], dict):
            raise ValueError(
                "config.price.current.%s.filters must be an object" % exchange
            )
    if not isinstance(realtime, dict) or realtime.get("provider") != "placeholder":
        raise ValueError("config.price.realtime.provider must be placeholder")

    filename_template = str(output["filename_template"])
    if "{signal_date}" not in filename_template:
        raise ValueError(
            "config.output.filename_template must contain {signal_date}"
        )
    if not isinstance(output["write_audit"], bool):
        raise ValueError("config.output.write_audit must be boolean")
    return config


def resolve_path(value: object) -> Path:
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path
