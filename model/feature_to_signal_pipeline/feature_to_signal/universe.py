from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

import pandas as pd


@dataclass
class UniverseResult:
    effective_index: pd.MultiIndex
    report: pd.DataFrame
    reproduction_mode: str


class UniverseMismatchError(RuntimeError):
    def __init__(self, message: str, report: pd.DataFrame):
        super().__init__(message)
        self.report = report


def _counts_by_date(index: pd.MultiIndex) -> pd.Series:
    if len(index) == 0:
        return pd.Series(dtype="int64")
    dates = index.get_level_values("date")
    return pd.Series(1, index=dates).groupby(level=0).sum().astype("int64")


def _samples_by_date(index: pd.MultiIndex, limit: int = 20) -> Dict[pd.Timestamp, str]:
    samples: Dict[pd.Timestamp, List[str]] = {}
    for date, code in index:
        bucket = samples.setdefault(pd.Timestamp(date), [])
        if len(bucket) < limit:
            bucket.append(str(code))
    return {date: ",".join(codes) for date, codes in samples.items()}


def assumed_feature_universe(feature_index: pd.MultiIndex) -> UniverseResult:
    dates = pd.DatetimeIndex(
        feature_index.get_level_values("date").unique()
    ).sort_values()
    counts = _counts_by_date(feature_index).reindex(dates, fill_value=0)
    report = pd.DataFrame(
        {
            "date": dates,
            "feature_count": counts.to_numpy(dtype="int64"),
            "filter_count": counts.to_numpy(dtype="int64"),
            "common_count": counts.to_numpy(dtype="int64"),
            "feature_only_count": 0,
            "filter_only_count": 0,
            "diff_count": 0,
            "action": "feature_assumed_no_filter",
            "feature_only_sample": "",
            "filter_only_sample": "",
        }
    )
    return UniverseResult(
        effective_index=feature_index.sort_values(),
        report=report,
        reproduction_mode="feature_assumed_no_filter",
    )


def reconcile_universes(
    feature_index: pd.MultiIndex,
    filter_index: pd.MultiIndex,
    max_daily_diff: int = 30,
) -> UniverseResult:
    if max_daily_diff <= 0:
        raise ValueError("max_daily_diff must be positive")
    feature_index = feature_index.sort_values()
    filter_index = filter_index.sort_values()

    feature_dates = feature_index.get_level_values("date")
    if len(feature_dates) == 0:
        raise ValueError("empty feature universe")
    start, end = feature_dates.min(), feature_dates.max()
    filter_dates = filter_index.get_level_values("date")
    filter_index = filter_index[(filter_dates >= start) & (filter_dates <= end)]

    feature_in_filter = feature_index.isin(filter_index)
    filter_in_feature = filter_index.isin(feature_index)
    effective_index = feature_index[feature_in_filter].sort_values()
    feature_only = feature_index[~feature_in_filter]
    filter_only = filter_index[~filter_in_feature]

    dates = pd.DatetimeIndex(
        feature_index.get_level_values("date").unique()
    ).union(
        pd.DatetimeIndex(filter_index.get_level_values("date").unique())
    ).sort_values()
    feature_count = _counts_by_date(feature_index).reindex(dates, fill_value=0)
    filter_count = _counts_by_date(filter_index).reindex(dates, fill_value=0)
    common_count = _counts_by_date(effective_index).reindex(dates, fill_value=0)
    feature_only_count = _counts_by_date(feature_only).reindex(dates, fill_value=0)
    filter_only_count = _counts_by_date(filter_only).reindex(dates, fill_value=0)
    diff_count = feature_only_count + filter_only_count

    actions = []
    for value in diff_count.to_numpy(dtype="int64"):
        if value == 0:
            actions.append("equal")
        elif value < max_daily_diff:
            actions.append("intersection_below_threshold")
        else:
            actions.append("stopped_at_threshold")

    feature_samples = _samples_by_date(feature_only)
    filter_samples = _samples_by_date(filter_only)
    report = pd.DataFrame(
        {
            "date": dates,
            "feature_count": feature_count.to_numpy(dtype="int64"),
            "filter_count": filter_count.to_numpy(dtype="int64"),
            "common_count": common_count.to_numpy(dtype="int64"),
            "feature_only_count": feature_only_count.to_numpy(dtype="int64"),
            "filter_only_count": filter_only_count.to_numpy(dtype="int64"),
            "diff_count": diff_count.to_numpy(dtype="int64"),
            "action": actions,
            "feature_only_sample": [feature_samples.get(d, "") for d in dates],
            "filter_only_sample": [filter_samples.get(d, "") for d in dates],
        }
    )

    violations = report.loc[report["diff_count"] >= max_daily_diff]
    if len(violations):
        first = violations.iloc[0]
        raise UniverseMismatchError(
            "universe difference reached threshold on %s: %d >= %d"
            % (
                pd.Timestamp(first["date"]).date(),
                int(first["diff_count"]),
                max_daily_diff,
            ),
            report,
        )

    mode = (
        "exact"
        if int(report["diff_count"].max()) == 0
        else "compatible_intersection"
    )
    return UniverseResult(
        effective_index=effective_index,
        report=report,
        reproduction_mode=mode,
    )


def label_calendar_gaps(
    feature_dates: pd.DatetimeIndex,
    return_y: pd.DataFrame,
    signal_date: pd.Timestamp,
) -> pd.DatetimeIndex:
    if len(return_y) == 0:
        return pd.DatetimeIndex([])
    valid_label_dates = pd.DatetimeIndex(
        return_y.index[return_y.notna().any(axis=1)]
    ).sort_values()
    if len(valid_label_dates) == 0:
        return pd.DatetimeIndex([])
    feature_dates = pd.DatetimeIndex(feature_dates).sort_values()
    upper = min(pd.Timestamp(signal_date), valid_label_dates.max())
    expected = valid_label_dates[
        (valid_label_dates >= feature_dates.min()) & (valid_label_dates <= upper)
    ]
    return expected.difference(feature_dates)
