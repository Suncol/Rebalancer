from __future__ import annotations

from typing import Dict, Tuple

import numpy as np
import pandas as pd


def _stack_non_null(frame: pd.DataFrame) -> pd.Series:
    try:
        return frame.stack(future_stack=True).dropna()
    except TypeError:
        return frame.stack(dropna=True)


def prepare_baseline_labels(
    return_y: pd.DataFrame,
    effective_index: pd.MultiIndex,
    feature_dates: pd.DatetimeIndex,
) -> Tuple[pd.Series, Dict[str, object]]:
    """Daily cross-sectional z-score on the reconciled stock universe."""
    future_rets = (
        _stack_non_null(return_y)
        .reindex(effective_index)
        .unstack()
        .dropna(how="all")
        .reindex(pd.DatetimeIndex(feature_dates).sort_values())
    )
    mean = future_rets.mean(axis=1)
    std = future_rets.std(axis=1, ddof=0).replace(0, np.nan)
    label_wide = future_rets.sub(mean, axis=0).div(std, axis=0)
    label = _stack_non_null(label_wide).reindex(effective_index)
    label.name = "label"

    daily_mean = label_wide.mean(axis=1).abs().dropna()
    daily_std_error = (label_wide.std(axis=1, ddof=0) - 1.0).abs().dropna()
    quality: Dict[str, object] = {
        "effective_index_rows": int(len(effective_index)),
        "label_non_null": int(label.notna().sum()),
        "label_nan_after_align": int(label.isna().sum()),
        "daily_mean_abs_max": float(daily_mean.max()) if len(daily_mean) else None,
        "daily_std_error_max": (
            float(daily_std_error.max()) if len(daily_std_error) else None
        ),
        "ddof": 0,
        "industry_processing": False,
        "filled_nan": False,
    }
    return label, quality


def label_to_frame(label: pd.Series) -> pd.DataFrame:
    frame = label.dropna().rename("label").reset_index()
    frame["date"] = pd.to_datetime(frame["date"])
    frame["stockcode"] = frame["stockcode"].astype(str)
    frame["label"] = frame["label"].astype(np.float64)
    return frame.sort_values(["date", "stockcode"]).reset_index(drop=True)
