from __future__ import annotations

import gc
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split


@dataclass
class TrainResult:
    model: lgb.Booster
    signal: pd.Series
    train_dates: pd.DatetimeIndex
    purge_dates: pd.DatetimeIndex
    stats: Dict[str, object]


def select_train_dates(
    trading_dates: pd.DatetimeIndex,
    signal_date: pd.Timestamp,
    label_leak_days: int,
) -> Tuple[pd.DatetimeIndex, pd.DatetimeIndex]:
    trading_dates = pd.DatetimeIndex(trading_dates).sort_values()
    signal_date = pd.Timestamp(signal_date)
    if signal_date not in set(trading_dates):
        raise ValueError("signal date is not present in feature calendar: %s" % signal_date)
    candidates = trading_dates[trading_dates < signal_date]
    if len(candidates) <= label_leak_days:
        raise ValueError("not enough dates before signal date")
    if label_leak_days > 0:
        purge = candidates[-label_leak_days:]
        train = candidates[:-label_leak_days]
    else:
        purge = pd.DatetimeIndex([])
        train = candidates
    if len(train) == 0:
        raise ValueError("empty training calendar after label purge")
    return train, purge


def _best_iteration(model: lgb.Booster) -> int:
    best = int(getattr(model, "best_iteration", 0) or 0)
    return best if best > 0 else int(model.current_iteration())


def train_daily_model(
    factors: pd.DataFrame,
    label: pd.Series,
    signal_date: pd.Timestamp,
    label_leak_days: int = 5,
    seed: int = 42,
    n_jobs: int = 32,
    num_boost_round: int = 1000,
    early_stopping_rounds: int = 10,
) -> TrainResult:
    trading_dates = pd.DatetimeIndex(
        factors.index.get_level_values("date").unique()
    ).sort_values()
    train_dates, purge_dates = select_train_dates(
        trading_dates, signal_date, label_leak_days
    )
    return train_model_on_dates(
        factors=factors,
        label=label,
        train_dates=train_dates,
        prediction_date=signal_date,
        excluded_dates=purge_dates,
        seed=seed,
        n_jobs=n_jobs,
        num_boost_round=num_boost_round,
        early_stopping_rounds=early_stopping_rounds,
    )


def train_model_on_dates(
    factors: pd.DataFrame,
    label: pd.Series,
    train_dates: pd.DatetimeIndex,
    prediction_date: pd.Timestamp,
    excluded_dates: Optional[pd.DatetimeIndex] = None,
    seed: int = 42,
    n_jobs: int = 32,
    num_boost_round: int = 1000,
    early_stopping_rounds: int = 10,
) -> TrainResult:
    if factors.index.duplicated().any():
        raise ValueError("duplicate feature index")
    if factors.columns.duplicated().any():
        raise ValueError("duplicate feature columns")

    train_dates = pd.DatetimeIndex(train_dates).unique().sort_values()
    prediction_date = pd.Timestamp(prediction_date)
    excluded_dates = (
        pd.DatetimeIndex([])
        if excluded_dates is None
        else pd.DatetimeIndex(excluded_dates).unique().sort_values()
    )
    if len(train_dates) == 0:
        raise ValueError("train_dates cannot be empty")
    if prediction_date in train_dates:
        raise ValueError("prediction date cannot be a training date")
    if len(train_dates.intersection(excluded_dates)):
        raise ValueError("excluded dates overlap training dates")

    factor_dates = pd.DatetimeIndex(
        factors.index.get_level_values("date").unique()
    ).sort_values()
    missing_dates = train_dates.difference(factor_dates)
    if len(missing_dates):
        raise ValueError(
            "training dates absent from factors: %s"
            % ",".join(x.strftime("%Y%m%d") for x in missing_dates)
        )
    if prediction_date not in factor_dates:
        raise ValueError("prediction date is absent from factors")

    date_values = factors.index.get_level_values("date")
    X_train = factors.loc[date_values.isin(train_dates)]
    y_train = label.reindex(X_train.index)
    valid_label = y_train.notna()
    X_train = X_train.loc[valid_label]
    y_train = y_train.loc[valid_label].astype(np.float64)
    X_test = factors.loc[date_values == prediction_date]

    if len(X_train) < 4:
        raise ValueError("fewer than four valid training rows")
    if len(X_test) == 0:
        raise ValueError("no prediction rows for signal date")

    X_fit, X_valid, y_fit, y_valid = train_test_split(
        X_train, y_train, random_state=seed
    )
    gc.collect()

    train_set = lgb.Dataset(X_fit, label=y_fit)
    valid_set = lgb.Dataset(X_valid, label=y_valid, reference=train_set)
    params = {
        "n_jobs": n_jobs,
        "num_leaves": 17,
        "learning_rate": 0.01,
        "deterministic": True,
        "bagging_fraction": 0.8,
        "bagging_freq": 1,
        "feature_fraction": 0.8,
        "seed": seed,
        "objective": "regression",
        "verbose": -1,
    }
    model = lgb.train(
        params,
        train_set,
        valid_sets=[valid_set],
        valid_names=["valid"],
        num_boost_round=num_boost_round,
        callbacks=[lgb.early_stopping(early_stopping_rounds, verbose=True)],
    )
    best_iteration = _best_iteration(model)
    values = model.predict(X_test, num_iteration=best_iteration)
    signal = pd.Series(values, index=X_test.index, name="signal")

    y_test = label.reindex(signal.index)
    common = y_test.notna() & signal.notna()
    test_corr: Optional[float] = None
    if int(common.sum()) >= 2:
        test_corr = float(signal.loc[common].corr(y_test.loc[common]))

    stats: Dict[str, object] = {
        "train_start": str(train_dates.min().date()),
        "train_end": str(train_dates.max().date()),
        "train_days": int(len(train_dates)),
        "purge_dates": [str(x.date()) for x in excluded_dates],
        "excluded_dates": [str(x.date()) for x in excluded_dates],
        "prediction_feature_date": str(prediction_date.date()),
        "train_rows": int(len(X_train)),
        "fit_rows": int(len(X_fit)),
        "validation_rows": int(len(X_valid)),
        "prediction_rows": int(len(X_test)),
        "test_label_rows": int(common.sum()),
        "test_corr": test_corr,
        "best_iteration": best_iteration,
        "feature_count": int(len(factors.columns)),
        "feature_names": list(factors.columns),
        "params": params,
        "num_boost_round": int(num_boost_round),
        "early_stopping_rounds": int(early_stopping_rounds),
    }
    return TrainResult(model, signal, train_dates, excluded_dates, stats)


def load_model(path: Path) -> lgb.Booster:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    if path.suffix.lower() == ".joblib":
        model = joblib.load(path)
        if not isinstance(model, lgb.Booster):
            raise TypeError("joblib does not contain lightgbm.Booster: %s" % type(model))
        return model
    return lgb.Booster(model_file=str(path))


def align_features_to_model(
    factors: pd.DataFrame,
    model: lgb.Booster,
    strict: bool = True,
) -> Tuple[pd.DataFrame, Dict[str, List[str]]]:
    model_names = list(model.feature_name())
    missing = [name for name in model_names if name not in factors.columns]
    extra = [name for name in factors.columns if name not in model_names]
    if missing and strict:
        raise ValueError("feature columns missing for model: %s" % missing[:20])
    aligned = factors.reindex(columns=model_names)
    for column in aligned.columns:
        if pd.api.types.is_float_dtype(aligned[column]):
            aligned[column] = aligned[column].astype(np.float32)
    return aligned, {"missing": missing, "extra": extra}


def predict_daily_model(
    factors: pd.DataFrame,
    model: lgb.Booster,
    strict_feature_schema: bool = True,
) -> Tuple[pd.Series, Dict[str, object]]:
    aligned, schema = align_features_to_model(
        factors, model, strict=strict_feature_schema
    )
    best_iteration = _best_iteration(model)
    signal = pd.Series(
        model.predict(aligned, num_iteration=best_iteration),
        index=aligned.index,
        name="signal",
    )
    stats: Dict[str, object] = {
        "prediction_rows": int(len(signal)),
        "prediction_nan": int(signal.isna().sum()),
        "best_iteration": best_iteration,
        "missing_model_features": schema["missing"],
        "ignored_extra_features": schema["extra"],
    }
    return signal, stats
