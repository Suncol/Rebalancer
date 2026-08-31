from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

import pandas as pd

from feature_to_signal.modeling import (
    TrainResult,
    predict_daily_model,
    train_daily_model,
)


@dataclass
class WalkForwardStep:
    model_date: pd.Timestamp
    feature_date: pd.Timestamp
    signal_date: pd.Timestamp
    train_result: TrainResult
    signal: pd.Series


@dataclass
class WalkForwardPrediction:
    model_date: pd.Timestamp
    feature_date: pd.Timestamp
    signal_date: pd.Timestamp
    signal: pd.Series
    stats: dict


@dataclass
class WalkForwardBatchPrediction:
    model_date: pd.Timestamp
    signal: pd.Series
    stats: dict


def build_walk_forward_schedule(
    trading_dates: Iterable[pd.Timestamp],
    warmup_days: int = 100,
    retrain_every: int = 10,
    model_first_signal_lag: int = 2,
    start_date: Optional[pd.Timestamp] = None,
    end_date: Optional[pd.Timestamp] = None,
) -> pd.DataFrame:
    """Schedule daily signals using the latest model eligible for each date."""
    dates = pd.DatetimeIndex(pd.to_datetime(list(trading_dates))).unique().sort_values()
    if warmup_days <= 0:
        raise ValueError("warmup_days must be positive")
    if retrain_every <= 0:
        raise ValueError("retrain_every must be positive")
    if model_first_signal_lag < 2:
        raise ValueError("model_first_signal_lag must be at least 2")
    if len(dates) < warmup_days + model_first_signal_lag:
        raise ValueError(
            "not enough trading dates: need at least %d, got %d"
            % (warmup_days + model_first_signal_lag, len(dates))
        )

    rows = []
    first_model_position = warmup_days - 1
    first_signal_position = first_model_position + model_first_signal_lag
    for prediction_number, signal_position in enumerate(
        range(first_signal_position, len(dates))
    ):
        feature_position = signal_position - 1
        model_number = (
            signal_position - first_signal_position
        ) // retrain_every
        model_position = first_model_position + model_number * retrain_every
        model_age = signal_position - model_position
        rows.append(
            {
                "model_date": dates[model_position],
                "feature_date": dates[feature_position],
                "signal_date": dates[signal_position],
                "model_number": model_number,
                "prediction_number": prediction_number,
                "is_model_activation_day": model_age == model_first_signal_lag,
                "days_since_retrain": feature_position - model_position,
                "days_since_model_activation": model_age - model_first_signal_lag,
                "model_age_at_signal": model_age,
                "history_days_at_retrain": model_position + 1,
            }
        )

    schedule = pd.DataFrame(rows)
    if start_date is not None:
        schedule = schedule.loc[
            schedule["signal_date"] >= pd.Timestamp(start_date)
        ]
    if end_date is not None:
        schedule = schedule.loc[schedule["signal_date"] <= pd.Timestamp(end_date)]
    if len(schedule) == 0:
        raise ValueError("no signal dates remain after applying start/end dates")
    return schedule.reset_index(drop=True)


def _move_signal_to_next_date(
    signal: pd.Series, signal_date: pd.Timestamp
) -> pd.Series:
    if not isinstance(signal.index, pd.MultiIndex):
        raise ValueError("signal index must be MultiIndex(date, stockcode)")
    moved = signal.copy()
    moved.index = pd.MultiIndex.from_arrays(
        [
            pd.DatetimeIndex([pd.Timestamp(signal_date)] * len(moved)),
            moved.index.get_level_values("stockcode"),
        ],
        names=["date", "stockcode"],
    )
    moved.name = "signal"
    return moved.sort_index()


def train_walk_forward_step(
    factors: pd.DataFrame,
    label: pd.Series,
    model_date: pd.Timestamp,
    signal_date: pd.Timestamp,
    label_leak_days: int = 5,
    seed: int = 42,
    n_jobs: int = 32,
    num_boost_round: int = 1000,
    early_stopping_rounds: int = 10,
) -> WalkForwardStep:
    """Fit on T, first predict T+1 features, and assign that prediction to T+2."""
    model_date = pd.Timestamp(model_date)
    signal_date = pd.Timestamp(signal_date)
    trading_dates = pd.DatetimeIndex(
        factors.index.get_level_values("date").unique()
    ).sort_values()
    if model_date not in set(trading_dates):
        raise ValueError("model date is absent from feature calendar: %s" % model_date.date())
    position = trading_dates.get_loc(model_date)
    if not isinstance(position, int) or position + 2 >= len(trading_dates):
        raise ValueError("model date has no T+2 trading day")
    feature_date = trading_dates[position + 1]
    expected_signal_date = trading_dates[position + 2]
    if signal_date != expected_signal_date:
        raise ValueError(
            "first signal date must be T+2 after model date: %s != %s"
            % (signal_date.date(), expected_signal_date.date())
        )

    train_result = train_daily_model(
        factors=factors,
        label=label,
        signal_date=model_date,
        label_leak_days=label_leak_days,
        seed=seed,
        n_jobs=n_jobs,
        num_boost_round=num_boost_round,
        early_stopping_rounds=early_stopping_rounds,
    )
    prediction = predict_walk_forward_day(
        factors=factors,
        model=train_result.model,
        model_date=model_date,
        feature_date=feature_date,
        signal_date=signal_date,
    )
    return WalkForwardStep(
        model_date=model_date,
        feature_date=feature_date,
        signal_date=signal_date,
        train_result=train_result,
        signal=prediction.signal,
    )


def predict_walk_forward_day(
    factors: pd.DataFrame,
    model: object,
    model_date: pd.Timestamp,
    feature_date: pd.Timestamp,
    signal_date: pd.Timestamp,
    strict_feature_schema: bool = True,
) -> WalkForwardPrediction:
    """Predict one feature day with the latest model and assign it to T+1."""
    model_date = pd.Timestamp(model_date)
    feature_date = pd.Timestamp(feature_date)
    signal_date = pd.Timestamp(signal_date)
    trading_dates = pd.DatetimeIndex(
        factors.index.get_level_values("date").unique()
    ).sort_values()
    if model_date not in set(trading_dates):
        raise ValueError(
            "model date is absent from feature calendar: %s" % model_date.date()
        )
    if feature_date not in set(trading_dates):
        raise ValueError(
            "feature date is absent from feature calendar: %s" % feature_date.date()
        )
    model_position = trading_dates.get_loc(model_date)
    position = trading_dates.get_loc(feature_date)
    if not isinstance(model_position, int) or not isinstance(position, int):
        raise ValueError("model and feature dates must resolve to one calendar position")
    if position <= model_position:
        raise ValueError("model can only predict feature dates after its model date")
    if position + 1 >= len(trading_dates):
        raise ValueError("feature date has no next trading day")
    expected_signal_date = trading_dates[position + 1]
    if signal_date != expected_signal_date:
        raise ValueError(
            "signal date must be the next trading day after feature date: %s != %s"
            % (signal_date.date(), expected_signal_date.date())
        )

    date_values = factors.index.get_level_values("date")
    daily_factors = factors.loc[date_values == feature_date]
    signal, stats = predict_daily_model(
        daily_factors,
        model,
        strict_feature_schema=strict_feature_schema,
    )
    moved = _move_signal_to_next_date(signal, signal_date)
    stats = dict(stats)
    stats.update(
        {
            "model_date": str(model_date.date()),
            "feature_date": str(feature_date.date()),
            "signal_date": str(signal_date.date()),
        }
    )
    return WalkForwardPrediction(
        model_date=model_date,
        feature_date=feature_date,
        signal_date=signal_date,
        signal=moved,
        stats=stats,
    )


def predict_walk_forward_batch(
    factors: pd.DataFrame,
    model: object,
    model_date: pd.Timestamp,
    schedule: pd.DataFrame,
    strict_feature_schema: bool = True,
) -> WalkForwardBatchPrediction:
    """Predict all daily feature rows assigned to one model in one call."""
    required = {"feature_date", "signal_date"}
    if not required.issubset(schedule.columns):
        raise ValueError("schedule must contain feature_date and signal_date")
    if len(schedule) == 0:
        raise ValueError("cannot predict an empty schedule")

    model_date = pd.Timestamp(model_date)
    feature_dates = pd.DatetimeIndex(pd.to_datetime(schedule["feature_date"]))
    signal_dates = pd.DatetimeIndex(pd.to_datetime(schedule["signal_date"]))
    if feature_dates.duplicated().any() or signal_dates.duplicated().any():
        raise ValueError("batch schedule dates must be unique")

    trading_dates = pd.DatetimeIndex(
        factors.index.get_level_values("date").unique()
    ).sort_values()
    positions = {date: position for position, date in enumerate(trading_dates)}
    if model_date not in positions:
        raise ValueError("model date is absent from feature calendar")
    model_position = positions[model_date]
    for feature_date, signal_date in zip(feature_dates, signal_dates):
        if feature_date not in positions or signal_date not in positions:
            raise ValueError("batch schedule date is absent from feature calendar")
        feature_position = positions[feature_date]
        if feature_position <= model_position:
            raise ValueError("model can only predict feature dates after its model date")
        if positions[signal_date] != feature_position + 1:
            raise ValueError("each signal date must be feature date + 1 trading day")

    date_values = factors.index.get_level_values("date")
    batch_factors = factors.loc[date_values.isin(feature_dates)]
    signal, stats = predict_daily_model(
        batch_factors,
        model,
        strict_feature_schema=strict_feature_schema,
    )
    date_mapping = dict(zip(feature_dates, signal_dates))
    moved_dates = signal.index.get_level_values("date").map(date_mapping)
    if pd.isna(moved_dates).any():
        raise ValueError("predicted feature date is missing from batch schedule")
    moved = signal.copy()
    moved.index = pd.MultiIndex.from_arrays(
        [
            pd.DatetimeIndex(moved_dates),
            signal.index.get_level_values("stockcode"),
        ],
        names=["date", "stockcode"],
    )
    moved.name = "signal"
    stats = dict(stats)
    stats.update(
        {
            "model_date": str(model_date.date()),
            "feature_dates": int(len(feature_dates)),
            "first_feature_date": str(feature_dates.min().date()),
            "last_feature_date": str(feature_dates.max().date()),
            "first_signal_date": str(signal_dates.min().date()),
            "last_signal_date": str(signal_dates.max().date()),
        }
    )
    return WalkForwardBatchPrediction(model_date, moved.sort_index(), stats)
