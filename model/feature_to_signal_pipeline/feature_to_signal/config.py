from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional


def _path(value: str) -> Path:
    return Path(os.path.expandvars(value.strip())).expanduser()


def _optional_path(value: str) -> Optional[Path]:
    value = value.strip()
    return None if not value else _path(value)


def normalize_ymd(value: str) -> str:
    text = str(value).strip().replace("-", "")
    if len(text) != 8 or not text.isdigit():
        raise ValueError("date must be YYYYMMDD or YYYY-MM-DD: %r" % value)
    return text


@dataclass(frozen=True)
class Settings:
    feature_path: Path
    return_y_path: Optional[Path]
    filter_path: Optional[Path]
    output_root: Path
    signal_date: str
    max_daily_universe_diff: int = 30
    allow_feature_universe: bool = False
    fail_on_label_calendar_gap: bool = True
    label_leak_days: int = 5
    seed: int = 42
    n_jobs: int = 32
    num_boost_round: int = 1000
    early_stopping_rounds: int = 10
    overwrite: bool = False
    save_joblib: bool = True
    strict_feature_schema: bool = True
    model_path: Optional[Path] = None
    universe_path: Optional[Path] = None

    def with_overrides(
        self,
        signal_date: Optional[str] = None,
        overwrite: Optional[bool] = None,
        allow_feature_universe: Optional[bool] = None,
        fail_on_label_calendar_gap: Optional[bool] = None,
        model_path: Optional[Path] = None,
        universe_path: Optional[Path] = None,
    ) -> "Settings":
        updates = {}
        if signal_date is not None:
            updates["signal_date"] = normalize_ymd(signal_date)
        if overwrite is not None:
            updates["overwrite"] = overwrite
        if allow_feature_universe is not None:
            updates["allow_feature_universe"] = allow_feature_universe
        if fail_on_label_calendar_gap is not None:
            updates["fail_on_label_calendar_gap"] = fail_on_label_calendar_gap
        if model_path is not None:
            updates["model_path"] = Path(model_path)
        if universe_path is not None:
            updates["universe_path"] = Path(universe_path)
        return replace(self, **updates)


@dataclass(frozen=True)
class LiveSettings:
    feature_path: Path
    return_y_path: Path
    output_root: Path
    signal_export_root: Optional[Path] = None
    calendar_name: str = "XSHG"
    calendar_path: Optional[Path] = None
    timezone: str = "Asia/Shanghai"
    train_window_sessions: int = 500
    label_horizon_sessions: int = 2
    min_end_label_match_ratio: float = 0.85
    min_daily_label_match_ratio: float = 0.80
    expected_feature_count: Optional[int] = None
    feature_poll_seconds: float = 60.0
    source_stability_seconds: float = 10.0
    feature_wait_timeout_0400_seconds: float = 16200.0
    feature_wait_timeout_0910_seconds: float = 900.0
    lock_wait_seconds: float = 30.0
    max_source_read_retries: int = 2
    seed: int = 42
    n_jobs: int = 32
    num_boost_round: int = 1000
    early_stopping_rounds: int = 10
    save_joblib: bool = True

    def feature_wait_timeout(self, slot: str) -> float:
        if slot == "0400":
            return self.feature_wait_timeout_0400_seconds
        if slot == "0910":
            return self.feature_wait_timeout_0910_seconds
        raise ValueError("unknown live slot: %s" % slot)


def load_settings(path: Path) -> Settings:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)

    parser = configparser.ConfigParser(interpolation=None)
    with path.open("r", encoding="utf-8") as handle:
        parser.read_file(handle)

    if not parser.has_section("paths"):
        raise ValueError("config is missing [paths]")
    if not parser.has_section("training"):
        raise ValueError("config is missing [training]")

    feature_path = _path(parser.get("paths", "feature_path"))
    output_root = _path(parser.get("paths", "output_root"))
    return_y_path = _optional_path(
        parser.get("paths", "return_y_path", fallback="")
    )
    filter_path = _optional_path(parser.get("paths", "filter_path", fallback=""))
    model_path = _optional_path(parser.get("paths", "model_path", fallback=""))
    universe_path = _optional_path(
        parser.get("paths", "universe_path", fallback="")
    )

    signal_date = normalize_ymd(parser.get("training", "signal_date"))
    max_diff = parser.getint("universe", "max_daily_universe_diff", fallback=30)
    if max_diff <= 0:
        raise ValueError("max_daily_universe_diff must be a positive integer")

    return Settings(
        feature_path=feature_path,
        return_y_path=return_y_path,
        filter_path=filter_path,
        output_root=output_root,
        signal_date=signal_date,
        max_daily_universe_diff=max_diff,
        allow_feature_universe=parser.getboolean(
            "universe", "allow_feature_universe", fallback=False
        ),
        fail_on_label_calendar_gap=parser.getboolean(
            "universe", "fail_on_label_calendar_gap", fallback=True
        ),
        label_leak_days=parser.getint("training", "label_leak_days", fallback=5),
        seed=parser.getint("training", "seed", fallback=42),
        n_jobs=parser.getint("training", "n_jobs", fallback=32),
        num_boost_round=parser.getint(
            "training", "num_boost_round", fallback=1000
        ),
        early_stopping_rounds=parser.getint(
            "training", "early_stopping_rounds", fallback=10
        ),
        overwrite=parser.getboolean("output", "overwrite", fallback=False),
        save_joblib=parser.getboolean("output", "save_joblib", fallback=True),
        strict_feature_schema=parser.getboolean(
            "prediction", "strict_feature_schema", fallback=True
        ),
        model_path=model_path,
        universe_path=universe_path,
    )


def load_live_settings(path: Path) -> LiveSettings:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    parser = configparser.ConfigParser(interpolation=None)
    with path.open("r", encoding="utf-8") as handle:
        parser.read_file(handle)
    for section in ("paths", "training", "live"):
        if not parser.has_section(section):
            raise ValueError("live config is missing [%s]" % section)

    feature_path = _path(parser.get("paths", "feature_path"))
    return_y_path = _path(parser.get("paths", "return_y_path"))
    output_root = _path(parser.get("paths", "output_root"))
    signal_export_root = _optional_path(
        parser.get("paths", "signal_export_root", fallback="")
    )
    calendar_path = _optional_path(
        parser.get("live", "calendar_path", fallback="")
    )
    expected_text = parser.get("live", "expected_feature_count", fallback="").strip()
    expected_feature_count = int(expected_text) if expected_text else None

    settings = LiveSettings(
        feature_path=feature_path,
        return_y_path=return_y_path,
        output_root=output_root,
        signal_export_root=signal_export_root,
        calendar_name=parser.get("live", "calendar_name", fallback="XSHG"),
        calendar_path=calendar_path,
        timezone=parser.get("live", "timezone", fallback="Asia/Shanghai"),
        train_window_sessions=parser.getint(
            "live", "train_window_sessions", fallback=500
        ),
        label_horizon_sessions=parser.getint(
            "live", "label_horizon_sessions", fallback=2
        ),
        min_end_label_match_ratio=parser.getfloat(
            "live", "min_end_label_match_ratio", fallback=0.85
        ),
        min_daily_label_match_ratio=parser.getfloat(
            "live", "min_daily_label_match_ratio", fallback=0.80
        ),
        expected_feature_count=expected_feature_count,
        feature_poll_seconds=parser.getfloat(
            "live", "feature_poll_seconds", fallback=60.0
        ),
        source_stability_seconds=parser.getfloat(
            "live", "source_stability_seconds", fallback=10.0
        ),
        feature_wait_timeout_0400_seconds=parser.getfloat(
            "live", "feature_wait_timeout_0400_seconds", fallback=16200.0
        ),
        feature_wait_timeout_0910_seconds=parser.getfloat(
            "live",
            "feature_wait_timeout_0910_seconds",
            fallback=parser.getfloat(
                "live", "feature_wait_timeout_0925_seconds", fallback=900.0
            ),
        ),
        lock_wait_seconds=parser.getfloat(
            "live", "lock_wait_seconds", fallback=30.0
        ),
        max_source_read_retries=parser.getint(
            "live", "max_source_read_retries", fallback=2
        ),
        seed=parser.getint("training", "seed", fallback=42),
        n_jobs=parser.getint("training", "n_jobs", fallback=32),
        num_boost_round=parser.getint(
            "training", "num_boost_round", fallback=1000
        ),
        early_stopping_rounds=parser.getint(
            "training", "early_stopping_rounds", fallback=10
        ),
        save_joblib=parser.getboolean("output", "save_joblib", fallback=True),
    )
    positive_values = {
        "train_window_sessions": settings.train_window_sessions,
        "label_horizon_sessions": settings.label_horizon_sessions,
        "feature_poll_seconds": settings.feature_poll_seconds,
        "source_stability_seconds": settings.source_stability_seconds,
        "max_source_read_retries": settings.max_source_read_retries,
        "n_jobs": settings.n_jobs,
        "num_boost_round": settings.num_boost_round,
        "early_stopping_rounds": settings.early_stopping_rounds,
    }
    invalid = [name for name, value in positive_values.items() if value <= 0]
    if invalid:
        raise ValueError("live config values must be positive: %s" % invalid)
    if not 0.0 < settings.min_end_label_match_ratio <= 1.0:
        raise ValueError("min_end_label_match_ratio must be in (0, 1]")
    if not 0.0 < settings.min_daily_label_match_ratio <= 1.0:
        raise ValueError("min_daily_label_match_ratio must be in (0, 1]")
    if settings.expected_feature_count is not None and settings.expected_feature_count <= 0:
        raise ValueError("expected_feature_count must be positive when configured")
    return settings
