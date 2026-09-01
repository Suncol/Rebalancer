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
        tradability = exchange_config.get("tradability")
        if not isinstance(tradability, dict):
            raise ValueError(
                "config.price.current.%s.tradability must be an object"
                % exchange
            )
        common_tradability_keys = {"status_column", "local_time_column"}
        exchange_keys = (
            common_tradability_keys.union({"static_limits"})
            if exchange == "shanghai"
            else common_tradability_keys.union(
                {"high_limit_column", "low_limit_column"}
            )
        )
        _require_keys(
            tradability,
            "price.current.%s.tradability" % exchange,
            exchange_keys,
        )
        for key in exchange_keys.difference({"static_limits"}):
            if not str(tradability[key]).strip():
                raise ValueError(
                    "config.price.current.%s.tradability.%s must be non-empty"
                    % (exchange, key)
                )
        if exchange == "shanghai":
            static_limits = tradability["static_limits"]
            if not isinstance(static_limits, dict):
                raise ValueError(
                    "config.price.current.shanghai.tradability.static_limits "
                    "must be an object"
                )
            static_keys = {
                "filename",
                "encoding",
                "security_column",
                "time_column",
                "sequence_column",
                "high_limit_column",
                "low_limit_column",
                "filters",
            }
            _require_keys(
                static_limits,
                "price.current.shanghai.tradability.static_limits",
                static_keys,
            )
            if not isinstance(static_limits["filters"], dict):
                raise ValueError(
                    "config.price.current.shanghai.tradability.static_limits.filters "
                    "must be an object"
                )
            for column, allowed in static_limits["filters"].items():
                if not isinstance(allowed, list) or not allowed or not all(
                    isinstance(item, str) and item.strip() for item in allowed
                ):
                    raise ValueError(
                        "config.price.current.shanghai.tradability.static_limits."
                        "filters.%s must be a non-empty list of strings" % column
                    )
    if not isinstance(realtime, dict) or realtime.get("provider") != "placeholder":
        raise ValueError("config.price.realtime.provider must be placeholder")

    intraday = config.get("intraday")
    if not isinstance(intraday, dict):
        raise ValueError("config.intraday must be an object")
    tradability_policy = intraday.get("tradability")
    if not isinstance(tradability_policy, dict):
        raise ValueError("config.intraday.tradability must be an object")
    _require_keys(
        tradability_policy,
        "intraday.tradability",
        {
            "enabled",
            "max_observation_age_seconds",
            "missing_data_policy",
            "halt_policy",
            "limit_up_policy",
            "limit_down_policy",
        },
    )
    if not isinstance(tradability_policy["enabled"], bool):
        raise ValueError("config.intraday.tradability.enabled must be boolean")
    age = tradability_policy["max_observation_age_seconds"]
    if isinstance(age, bool):
        raise ValueError(
            "config.intraday.tradability.max_observation_age_seconds must be "
            "a positive integer"
        )
    try:
        parsed_age = int(age)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "config.intraday.tradability.max_observation_age_seconds must be "
            "a positive integer"
        ) from exc
    if parsed_age <= 0 or str(parsed_age) != str(age):
        raise ValueError(
            "config.intraday.tradability.max_observation_age_seconds must be "
            "a positive integer"
        )
    expected_policies = {
        "missing_data_policy": "skip_constraint",
        "halt_policy": "freeze_both_sides",
        "limit_up_policy": "freeze_both_sides",
        "limit_down_policy": "block_buy_allow_normal_sell",
    }
    for key, expected in expected_policies.items():
        if tradability_policy[key] != expected:
            raise ValueError(
                "config.intraday.tradability.%s must be %s" % (key, expected)
            )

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
