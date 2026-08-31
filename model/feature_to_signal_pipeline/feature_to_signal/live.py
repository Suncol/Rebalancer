from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from feature_to_signal.trading_calendar import TradingCalendar


@dataclass(frozen=True)
class LiveDates:
    trade_date: pd.Timestamp
    feature_date: pd.Timestamp
    label_cutoff: pd.Timestamp
    expected_sell_date: pd.Timestamp
    label_horizon_sessions: int


@dataclass
class LiveTrainingWindow:
    train_dates: pd.DatetimeIndex
    train_end: pd.Timestamp
    published_label_max: pd.Timestamp
    available_mature_label_max: pd.Timestamp
    label_cutoff: pd.Timestamp
    label_staleness_sessions: int
    rejected_end_dates: List[Dict[str, object]]
    daily_quality: pd.DataFrame


def resolve_live_dates(
    calendar: TradingCalendar,
    trade_date: object,
    label_horizon_sessions: int = 2,
) -> LiveDates:
    trade_date = pd.Timestamp(trade_date).normalize()
    if label_horizon_sessions < 1:
        raise ValueError("label_horizon_sessions must be positive")
    if not calendar.is_session(trade_date):
        raise ValueError("trade date is not a trading session: %s" % trade_date.date())
    feature_date = calendar.previous_session(trade_date)
    label_cutoff = calendar.session_offset(feature_date, -label_horizon_sessions)
    expected_sell_date = calendar.session_offset(
        feature_date, label_horizon_sessions
    )
    if calendar.next_session(feature_date) != trade_date:
        raise AssertionError("feature date is not immediately before trade date")
    return LiveDates(
        trade_date=trade_date,
        feature_date=feature_date,
        label_cutoff=label_cutoff,
        expected_sell_date=expected_sell_date,
        label_horizon_sessions=int(label_horizon_sessions),
    )


def _codes_for_date(index: pd.MultiIndex, date: pd.Timestamp) -> pd.Index:
    date_values = pd.DatetimeIndex(index.get_level_values("date"))
    return pd.Index(index[date_values == pd.Timestamp(date)].get_level_values("stockcode"))


def _match_quality(
    feature_index: pd.MultiIndex,
    return_y: pd.DataFrame,
    date: pd.Timestamp,
) -> Dict[str, object]:
    codes = _codes_for_date(feature_index, date)
    if len(codes) == 0:
        return {
            "date": pd.Timestamp(date),
            "feature_count": 0,
            "matched_label_count": 0,
            "match_ratio": 0.0,
        }
    if date not in return_y.index:
        matched = 0
    else:
        matched = int(return_y.loc[date].reindex(codes).notna().sum())
    return {
        "date": pd.Timestamp(date),
        "feature_count": int(len(codes)),
        "matched_label_count": matched,
        "match_ratio": float(matched / len(codes)),
    }


def _match_quality_for_dates(
    feature_index: pd.MultiIndex,
    return_y: pd.DataFrame,
    dates: pd.DatetimeIndex,
) -> pd.DataFrame:
    wanted = pd.DatetimeIndex(dates).normalize().unique().sort_values()
    feature_frame = feature_index.to_frame(index=False)
    feature_frame["date"] = pd.to_datetime(feature_frame["date"]).dt.normalize()
    feature_frame = feature_frame.loc[feature_frame["date"].isin(wanted)]
    grouped = {
        pd.Timestamp(date): pd.Index(group["stockcode"].to_numpy())
        for date, group in feature_frame.groupby("date", sort=False)
    }
    rows = []
    for date in wanted:
        date = pd.Timestamp(date)
        codes = grouped.get(date, pd.Index([], dtype="object"))
        matched = (
            int(return_y.loc[date].reindex(codes).notna().sum())
            if len(codes) and date in return_y.index
            else 0
        )
        rows.append(
            {
                "date": date,
                "feature_count": int(len(codes)),
                "matched_label_count": matched,
                "match_ratio": float(matched / len(codes)) if len(codes) else 0.0,
            }
        )
    return pd.DataFrame(rows)


def select_live_training_window(
    calendar: TradingCalendar,
    feature_index: pd.MultiIndex,
    return_y: pd.DataFrame,
    label_cutoff: pd.Timestamp,
    train_window_sessions: int = 500,
    min_end_label_match_ratio: float = 0.85,
    min_daily_label_match_ratio: float = 0.80,
) -> LiveTrainingWindow:
    if train_window_sessions <= 0:
        raise ValueError("train_window_sessions must be positive")
    if not 0.0 < min_end_label_match_ratio <= 1.0:
        raise ValueError("min_end_label_match_ratio must be in (0, 1]")
    if not 0.0 < min_daily_label_match_ratio <= 1.0:
        raise ValueError("min_daily_label_match_ratio must be in (0, 1]")
    if len(feature_index) == 0:
        raise ValueError("feature index is empty")
    if len(return_y) == 0:
        raise ValueError("return_y is empty")

    label_cutoff = pd.Timestamp(label_cutoff).normalize()
    feature_dates = pd.DatetimeIndex(
        feature_index.get_level_values("date").unique()
    ).normalize().sort_values()
    valid_label_dates = pd.DatetimeIndex(
        return_y.index[return_y.notna().any(axis=1)]
    ).normalize().sort_values()
    available = valid_label_dates[valid_label_dates <= label_cutoff]
    if len(available) == 0:
        raise ValueError("no published label is mature by %s" % label_cutoff.date())
    published_label_max = pd.Timestamp(valid_label_dates.max())
    available_mature_label_max = pd.Timestamp(available.max())

    rejected: List[Dict[str, object]] = []
    train_end = None
    for candidate in reversed(available):
        candidate = pd.Timestamp(candidate)
        if not calendar.is_session(candidate):
            rejected.append(
                {"date": str(candidate.date()), "reason": "not_calendar_session"}
            )
            continue
        if candidate not in feature_dates:
            rejected.append(
                {"date": str(candidate.date()), "reason": "feature_date_missing"}
            )
            continue
        quality = _match_quality(feature_index, return_y, candidate)
        if float(quality["match_ratio"]) < min_end_label_match_ratio:
            rejected.append(
                {
                    "date": str(candidate.date()),
                    "reason": "label_match_ratio_below_threshold",
                    "match_ratio": float(quality["match_ratio"]),
                }
            )
            continue
        train_end = candidate
        break
    if train_end is None:
        raise ValueError("no mature label date passes the match-ratio threshold")

    train_dates = calendar.ending_window(train_end, train_window_sessions)
    missing_feature = train_dates.difference(feature_dates)
    missing_label = train_dates.difference(valid_label_dates)
    if len(missing_feature):
        raise ValueError(
            "training sessions missing from feature: %s"
            % ",".join(x.strftime("%Y%m%d") for x in missing_feature)
        )
    if len(missing_label):
        raise ValueError(
            "training sessions missing from return_y: %s"
            % ",".join(x.strftime("%Y%m%d") for x in missing_label)
        )

    daily_quality = _match_quality_for_dates(
        feature_index, return_y, train_dates
    ).sort_values("date").reset_index(drop=True)
    failures = daily_quality.loc[
        daily_quality["match_ratio"] < float(min_daily_label_match_ratio)
    ]
    if len(failures):
        sample = failures.head(10)[["date", "match_ratio"]].to_dict("records")
        raise ValueError("historical X/Y match ratio is below threshold: %s" % sample)

    staleness = calendar.session_distance(train_end, label_cutoff)
    return LiveTrainingWindow(
        train_dates=train_dates,
        train_end=pd.Timestamp(train_end),
        published_label_max=published_label_max,
        available_mature_label_max=available_mature_label_max,
        label_cutoff=label_cutoff,
        label_staleness_sessions=staleness,
        rejected_end_dates=rejected,
        daily_quality=daily_quality,
    )


def move_signal_to_trade_date(
    signal: pd.Series, trade_date: pd.Timestamp
) -> pd.Series:
    if not isinstance(signal.index, pd.MultiIndex):
        raise ValueError("signal index must be MultiIndex(date, stockcode)")
    moved = signal.copy()
    moved.index = pd.MultiIndex.from_arrays(
        [
            pd.DatetimeIndex([pd.Timestamp(trade_date)] * len(moved)),
            moved.index.get_level_values("stockcode"),
        ],
        names=["date", "stockcode"],
    )
    moved.name = "signal"
    return moved.sort_index()


def validate_factor_values(factors: pd.DataFrame) -> Dict[str, object]:
    if factors.index.duplicated().any():
        raise ValueError("duplicate feature stock-days")
    if factors.columns.duplicated().any():
        raise ValueError("duplicate feature columns")
    non_numeric = [
        column
        for column in factors.columns
        if not pd.api.types.is_numeric_dtype(factors[column])
    ]
    if non_numeric:
        raise ValueError("non-numeric model features: %s" % non_numeric[:20])
    values = factors.to_numpy(copy=False)
    infinity_count = int(np.isinf(values).sum())
    if infinity_count:
        raise ValueError("feature values contain %d infinities" % infinity_count)
    return {
        "rows": int(len(factors)),
        "feature_count": int(len(factors.columns)),
        "feature_names": list(factors.columns),
        "nan_count": int(pd.isna(values).sum()),
        "infinity_count": infinity_count,
    }


def live_run_id(payload: Dict[str, object], length: int = 16) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:length]
