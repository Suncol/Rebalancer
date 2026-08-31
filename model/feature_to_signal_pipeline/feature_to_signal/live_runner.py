from __future__ import annotations

import fcntl
import json
import os
import platform
import shutil
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple
from zoneinfo import ZoneInfo

import joblib
import lightgbm
import numpy as np
import pandas as pd
import pyarrow
import pyarrow.parquet as pq
import sklearn

from feature_to_signal import __version__
from feature_to_signal.artifacts import (
    atomic_csv,
    atomic_joblib,
    atomic_json,
    atomic_lightgbm_model,
    atomic_parquet,
    signal_to_wide,
    universe_to_frame,
)
from feature_to_signal.config import LiveSettings
from feature_to_signal.data import (
    file_identity,
    load_feature_index,
    load_features,
    load_return_y,
)
from feature_to_signal.labels import prepare_baseline_labels
from feature_to_signal.live import (
    LiveDates,
    LiveTrainingWindow,
    live_run_id,
    move_signal_to_trade_date,
    resolve_live_dates,
    select_live_training_window,
    validate_factor_values,
)
from feature_to_signal.modeling import train_model_on_dates
from feature_to_signal.trading_calendar import TradingCalendar


def _iso_now(timezone: str) -> str:
    return datetime.now(ZoneInfo(timezone)).isoformat()


def probe_feature_file(path: Path) -> Dict[str, object]:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("feature_path must be a parquet file: %s" % path)
    parquet = pq.ParquetFile(path)
    schema = parquet.schema_arrow
    required = {"date", "stockcode"}
    if not required.issubset(schema.names):
        raise ValueError("feature parquet is missing date/stockcode columns")
    date_column = schema.names.index("date")
    minima = []
    maxima = []
    for row_group in range(parquet.metadata.num_row_groups):
        statistics = parquet.metadata.row_group(row_group).column(date_column).statistics
        if statistics is not None and statistics.has_min_max:
            minima.append(pd.Timestamp(statistics.min))
            maxima.append(pd.Timestamp(statistics.max))
    if minima and maxima:
        first_date = min(minima).normalize()
        last_date = max(maxima).normalize()
    else:
        dates = pd.DatetimeIndex(pd.read_parquet(path, columns=["date"])["date"])
        first_date = dates.min().normalize()
        last_date = dates.max().normalize()
    model_columns = [name for name in schema.names if name not in required]
    identity = file_identity(path)
    identity.update(
        {
            "parquet_rows": int(parquet.metadata.num_rows),
            "parquet_row_groups": int(parquet.metadata.num_row_groups),
            "first_feature_date": str(first_date.date()),
            "last_feature_date": str(last_date.date()),
            "model_feature_count": int(len(model_columns)),
            "model_feature_names": model_columns,
        }
    )
    return identity


def _identity_key(identity: Dict[str, object]) -> Tuple[object, ...]:
    return (
        identity.get("path"),
        identity.get("size"),
        identity.get("mtime_ns"),
        identity.get("parquet_schema_sha256"),
    )


def wait_for_feature(
    path: Path,
    required_date: pd.Timestamp,
    timeout_seconds: float,
    poll_seconds: float,
    stability_seconds: float,
) -> Dict[str, object]:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    last_error: Optional[Exception] = None
    while True:
        try:
            first = probe_feature_file(path)
            published = pd.Timestamp(first["last_feature_date"])
            if published < pd.Timestamp(required_date):
                raise RuntimeError(
                    "feature watermark is %s; waiting for %s"
                    % (published.date(), pd.Timestamp(required_date).date())
                )
            if stability_seconds > 0:
                time.sleep(stability_seconds)
                second = probe_feature_file(path)
                if _identity_key(first) != _identity_key(second):
                    raise RuntimeError("feature file changed during stability check")
                first = second
            return first
        except Exception as exc:
            last_error = exc
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    "feature was not ready by timeout: %s" % last_error
                ) from last_error
            print("[wait-feature] %s" % exc, flush=True)
            time.sleep(min(poll_seconds, max(0.0, deadline - time.monotonic())))


def wait_for_stable_file(
    path: Path,
    timeout_seconds: float,
    poll_seconds: float,
    stability_seconds: float,
) -> Dict[str, object]:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    last_error: Optional[Exception] = None
    while True:
        try:
            first = file_identity(path)
            if stability_seconds > 0:
                time.sleep(stability_seconds)
                second = file_identity(path)
                if _identity_key(first) != _identity_key(second):
                    raise RuntimeError("source file changed during stability check")
                first = second
            return first
        except Exception as exc:
            last_error = exc
            if time.monotonic() >= deadline:
                raise TimeoutError("source file did not become stable: %s" % exc) from exc
            print("[wait-source] %s" % exc, flush=True)
            time.sleep(min(poll_seconds, max(0.0, deadline - time.monotonic())))


@contextmanager
def exclusive_run_lock(path: Path, timeout_seconds: float) -> Iterator[None]:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("another live pipeline run holds %s" % path)
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _load_consistent_inputs(
    settings: LiveSettings,
    calendar: TradingCalendar,
    dates: LiveDates,
) -> Dict[str, object]:
    last_error: Optional[Exception] = None
    for attempt in range(1, settings.max_source_read_retries + 1):
        try:
            feature_before = file_identity(settings.feature_path)
            label_before = file_identity(settings.return_y_path)

            feature_index = load_feature_index(
                settings.feature_path, end_date=dates.feature_date
            )
            feature_dates = pd.DatetimeIndex(
                feature_index.get_level_values("date").unique()
            ).sort_values()
            if dates.feature_date not in feature_dates:
                raise ValueError(
                    "required feature date is absent: %s" % dates.feature_date.date()
                )
            return_y, mapping_stats = load_return_y(
                settings.return_y_path,
                feature_index.get_level_values("stockcode").unique(),
            )
            window = select_live_training_window(
                calendar=calendar,
                feature_index=feature_index,
                return_y=return_y,
                label_cutoff=dates.label_cutoff,
                train_window_sessions=settings.train_window_sessions,
                min_end_label_match_ratio=settings.min_end_label_match_ratio,
                min_daily_label_match_ratio=settings.min_daily_label_match_ratio,
            )
            selected_dates = window.train_dates.union(
                pd.DatetimeIndex([dates.feature_date])
            ).sort_values()
            factors = load_features(settings.feature_path, dates=selected_dates)

            feature_after = file_identity(settings.feature_path)
            label_after = file_identity(settings.return_y_path)
            if _identity_key(feature_before) != _identity_key(feature_after):
                raise RuntimeError("feature source changed while it was being read")
            if _identity_key(label_before) != _identity_key(label_after):
                raise RuntimeError("return_y source changed while it was being read")

            loaded_dates = pd.DatetimeIndex(
                factors.index.get_level_values("date").unique()
            ).sort_values()
            missing = selected_dates.difference(loaded_dates)
            extra = loaded_dates.difference(selected_dates)
            if len(missing) or len(extra):
                raise ValueError(
                    "loaded feature calendar differs from requested dates: missing=%s extra=%s"
                    % (
                        [x.strftime("%Y%m%d") for x in missing],
                        [x.strftime("%Y%m%d") for x in extra],
                    )
                )
            factor_quality = validate_factor_values(factors)
            if (
                settings.expected_feature_count is not None
                and factor_quality["feature_count"] != settings.expected_feature_count
            ):
                raise ValueError(
                    "feature count changed: %d != %d"
                    % (
                        factor_quality["feature_count"],
                        settings.expected_feature_count,
                    )
                )

            factor_date_values = factors.index.get_level_values("date")
            train_index = factors.index[factor_date_values.isin(window.train_dates)]
            label, label_quality = prepare_baseline_labels(
                return_y, train_index, window.train_dates
            )
            expected_labels = int(window.daily_quality["matched_label_count"].sum())
            if int(label.notna().sum()) != expected_labels:
                raise ValueError(
                    "prepared label count differs from X/Y audit: %d != %d"
                    % (int(label.notna().sum()), expected_labels)
                )
            return {
                "feature_identity": feature_after,
                "label_identity": label_after,
                "feature_index": feature_index,
                "return_y": return_y,
                "mapping_stats": mapping_stats,
                "window": window,
                "factors": factors,
                "factor_quality": factor_quality,
                "label": label,
                "label_quality": label_quality,
            }
        except Exception as exc:
            last_error = exc
            if attempt >= settings.max_source_read_retries:
                raise
            print(
                "[retry-input] attempt=%d reason=%s" % (attempt, exc), flush=True
            )
    raise RuntimeError("input loading failed: %s" % last_error)


def _run_spec(
    settings: LiveSettings,
    slot: str,
    calendar: TradingCalendar,
    dates: LiveDates,
    loaded: Dict[str, object],
) -> Dict[str, object]:
    window: LiveTrainingWindow = loaded["window"]
    return {
        "pipeline_version": __version__,
        "slot": slot,
        "calendar_source": calendar.source,
        "trade_date": str(dates.trade_date.date()),
        "feature_date": str(dates.feature_date.date()),
        "label_cutoff": str(dates.label_cutoff.date()),
        "expected_sell_date": str(dates.expected_sell_date.date()),
        "label_horizon_sessions": dates.label_horizon_sessions,
        "train_start": str(window.train_dates.min().date()),
        "train_end": str(window.train_end.date()),
        "train_window_sessions": int(len(window.train_dates)),
        "feature": loaded["feature_identity"],
        "return_y": loaded["label_identity"],
        "signal_export_root": (
            str(settings.signal_export_root.resolve())
            if settings.signal_export_root is not None
            else None
        ),
        "feature_count": loaded["factor_quality"]["feature_count"],
        "min_end_label_match_ratio": settings.min_end_label_match_ratio,
        "min_daily_label_match_ratio": settings.min_daily_label_match_ratio,
        "seed": settings.seed,
        "n_jobs": settings.n_jobs,
        "num_boost_round": settings.num_boost_round,
        "early_stopping_rounds": settings.early_stopping_rounds,
    }


def _published_run_path(
    settings: LiveSettings, dates: LiveDates, slot: str, run_id: str
) -> Path:
    return (
        settings.output_root
        / ("trade_date=%s" % dates.trade_date.strftime("%Y%m%d"))
        / ("slot=%s" % slot)
        / ("run_id=%s" % run_id)
    )


def _export_canonical_signal(
    settings: LiveSettings,
    dates: LiveDates,
    slot: str,
    final_root: Path,
) -> Optional[Path]:
    if settings.signal_export_root is None:
        return None
    trade_root = final_root.parent.parent
    final_signal_exists = any(
        (trade_root / ("latest_%s.json" % final_slot)).exists()
        or any(
            (trade_root / ("slot=%s" % final_slot)).glob("run_id=*/manifest.json")
        )
        for final_slot in ("0910", "0925")
    )
    if slot == "0400" and final_signal_exists:
        print(
            "[export] keep existing final canonical signal for %s"
            % dates.trade_date.date(),
            flush=True,
        )
        return None
    saved = pd.read_parquet(final_root / "signal.parquet")
    output = settings.signal_export_root / (
        "%s_signal.csv" % dates.trade_date.strftime("%Y%m%d")
    )
    atomic_csv(saved, output, overwrite=True)
    print("[export] canonical_signal=%s" % output, flush=True)
    return output


def _update_live_references(
    settings: LiveSettings,
    dates: LiveDates,
    slot: str,
    run_id: str,
    final_root: Path,
    manifest: Dict[str, object],
) -> None:
    _export_canonical_signal(settings, dates, slot, final_root)
    pointer = {
        "run_status": manifest["run_status"],
        "data_freshness_status": manifest["data_freshness_status"],
        "trade_date": str(dates.trade_date.date()),
        "slot": slot,
        "run_id": run_id,
        "run_path": str(final_root.resolve()),
        "manifest_path": str((final_root / "manifest.json").resolve()),
        "updated_at": _iso_now(settings.timezone),
    }
    pointer_path = final_root.parent.parent / ("latest_%s.json" % slot)
    atomic_json(pointer, pointer_path, overwrite=True)


def _publish(
    settings: LiveSettings,
    slot: str,
    dates: LiveDates,
    run_id: str,
    result: object,
    signal: pd.Series,
    loaded: Dict[str, object],
    manifest: Dict[str, object],
) -> Path:
    final_root = _published_run_path(settings, dates, slot, run_id)
    if (final_root / "manifest.json").exists():
        return final_root
    if final_root.exists():
        raise FileExistsError("incomplete immutable run directory exists: %s" % final_root)
    final_root.parent.mkdir(parents=True, exist_ok=True)
    temp_root = Path(
        tempfile.mkdtemp(prefix=".%s-" % run_id, dir=str(final_root.parent))
    )
    try:
        atomic_lightgbm_model(result.model, temp_root / "model.txt")
        if settings.save_joblib:
            atomic_joblib(result.model, temp_root / "model.joblib")
        atomic_parquet(signal_to_wide(signal), temp_root / "signal.parquet")
        atomic_parquet(
            universe_to_frame(signal.index), temp_root / "prediction_universe.parquet"
        )
        window: LiveTrainingWindow = loaded["window"]
        atomic_parquet(
            window.daily_quality, temp_root / "training_window_quality.parquet"
        )
        atomic_json(loaded["label_quality"], temp_root / "label_quality.json")
        atomic_json(manifest, temp_root / "manifest.json")
        os.replace(str(temp_root), str(final_root))
    finally:
        if temp_root.exists():
            shutil.rmtree(temp_root)

    _update_live_references(settings, dates, slot, run_id, final_root, manifest)
    return final_root


def run_live_pipeline(
    settings: LiveSettings,
    slot: str,
    trade_date: pd.Timestamp,
    check_only: bool = False,
    no_wait: bool = False,
) -> int:
    if slot not in {"0400", "0910"}:
        raise ValueError("slot must be 0400 or 0910")
    calendar = TradingCalendar(settings.calendar_name, settings.calendar_path)
    trade_date = pd.Timestamp(trade_date).normalize()
    if not calendar.is_session(trade_date):
        print("[noop] %s is not an exchange session" % trade_date.date(), flush=True)
        return 0
    dates = resolve_live_dates(
        calendar, trade_date, settings.label_horizon_sessions
    )
    started_at = _iso_now(settings.timezone)
    print(
        "[dates] trade=%s feature=%s label_cutoff=%s sell=%s slot=%s"
        % (
            dates.trade_date.date(),
            dates.feature_date.date(),
            dates.label_cutoff.date(),
            dates.expected_sell_date.date(),
            slot,
        ),
        flush=True,
    )

    feature_timeout = 0.0 if no_wait else settings.feature_wait_timeout(slot)
    stability = 0.0 if no_wait else settings.source_stability_seconds
    wait_for_feature(
        settings.feature_path,
        dates.feature_date,
        timeout_seconds=feature_timeout,
        poll_seconds=settings.feature_poll_seconds,
        stability_seconds=stability,
    )
    wait_for_stable_file(
        settings.return_y_path,
        timeout_seconds=0.0 if no_wait else max(300.0, stability * 3),
        poll_seconds=settings.feature_poll_seconds,
        stability_seconds=stability,
    )
    loaded = _load_consistent_inputs(settings, calendar, dates)
    window: LiveTrainingWindow = loaded["window"]
    total_x = int(window.daily_quality["feature_count"].sum())
    total_xy = int(window.daily_quality["matched_label_count"].sum())
    window_ratio = float(total_xy / total_x)
    print(
        "[window] %s..%s sessions=%d X=%d XY=%d coverage=%.6f stale=%d"
        % (
            window.train_dates.min().date(),
            window.train_dates.max().date(),
            len(window.train_dates),
            total_x,
            total_xy,
            window_ratio,
            window.label_staleness_sessions,
        ),
        flush=True,
    )
    if check_only:
        print("[check-only] validated inputs; no model or files written", flush=True)
        return 0

    spec = _run_spec(settings, slot, calendar, dates, loaded)
    run_id = live_run_id(spec)
    final_root = _published_run_path(settings, dates, slot, run_id)
    if (final_root / "manifest.json").exists():
        with (final_root / "manifest.json").open(encoding="utf-8") as handle:
            existing_manifest = json.load(handle)
        _update_live_references(
            settings, dates, slot, run_id, final_root, existing_manifest
        )
        print("[noop] immutable run already exists: %s" % final_root, flush=True)
        return 0

    between = calendar.sessions_in_range(window.train_end, dates.feature_date)
    excluded_dates = between[1:-1]
    print("[train] run_id=%s" % run_id, flush=True)
    result = train_model_on_dates(
        factors=loaded["factors"],
        label=loaded["label"],
        train_dates=window.train_dates,
        prediction_date=dates.feature_date,
        excluded_dates=excluded_dates,
        seed=settings.seed,
        n_jobs=settings.n_jobs,
        num_boost_round=settings.num_boost_round,
        early_stopping_rounds=settings.early_stopping_rounds,
    )
    signal = move_signal_to_trade_date(result.signal, dates.trade_date)
    signal_values = signal.to_numpy(copy=False)
    if signal.isna().any() or not np.isfinite(signal_values).all():
        raise ValueError("model prediction contains NaN or infinity")

    label_quality = dict(loaded["label_quality"])
    label_quality.update(
        {
            "mapping": loaded["mapping_stats"],
            "published_label_max": str(window.published_label_max.date()),
            "available_mature_label_max": str(
                window.available_mature_label_max.date()
            ),
            "selected_train_end": str(window.train_end.date()),
            "theoretical_label_cutoff": str(window.label_cutoff.date()),
            "label_staleness_sessions": window.label_staleness_sessions,
            "window_feature_rows": total_x,
            "window_matched_label_rows": total_xy,
            "window_match_ratio": window_ratio,
            "daily_match_ratio_min": float(window.daily_quality["match_ratio"].min()),
            "rejected_end_dates": window.rejected_end_dates,
        }
    )
    loaded["label_quality"] = label_quality
    non_null = signal.dropna()
    manifest: Dict[str, object] = {
        "pipeline_version": __version__,
        "run_status": "ok",
        "data_freshness_status": (
            "fresh" if window.label_staleness_sessions == 0 else "stale_label"
        ),
        "run_id": run_id,
        "slot": slot,
        "started_at": started_at,
        "completed_at": _iso_now(settings.timezone),
        "timezone": settings.timezone,
        "semantics": {
            "feature_anchor": str(dates.feature_date.date()),
            "trade_buy_date": str(dates.trade_date.date()),
            "expected_sell_date": str(dates.expected_sell_date.date()),
            "label_definition": "X[d] predicts return from session d+1 buy to session d+2 sell",
            "post_prediction_processing": "none",
        },
        "calendar": {"name": calendar.name, "source": calendar.source},
        "dates": {
            "trade_date": str(dates.trade_date.date()),
            "feature_date": str(dates.feature_date.date()),
            "label_cutoff": str(dates.label_cutoff.date()),
            "expected_sell_date": str(dates.expected_sell_date.date()),
        },
        "sources": {
            "feature": loaded["feature_identity"],
            "return_y": loaded["label_identity"],
        },
        "factor_quality": loaded["factor_quality"],
        "label_quality": label_quality,
        "training": result.stats,
        "signal": {
            "rows": int(len(signal)),
            "non_null": int(signal.notna().sum()),
            "mean": float(non_null.mean()),
            "std_ddof0": float(non_null.std(ddof=0)),
            "min": float(non_null.min()),
            "max": float(non_null.max()),
        },
        "run_spec": spec,
        "outputs": {
            "immutable_run_root": str(final_root.resolve()),
            "canonical_signal_csv": (
                str(
                    (
                        settings.signal_export_root
                        / ("%s_signal.csv" % dates.trade_date.strftime("%Y%m%d"))
                    ).resolve()
                )
                if settings.signal_export_root is not None
                else None
            ),
        },
        "versions": {
            "python": platform.python_version(),
            "numpy": np.__version__,
            "pandas": pd.__version__,
            "pyarrow": pyarrow.__version__,
            "lightgbm": lightgbm.__version__,
            "scikit_learn": sklearn.__version__,
            "joblib": joblib.__version__,
        },
    }
    published = _publish(
        settings, slot, dates, run_id, result, signal, loaded, manifest
    )
    print(
        "[done] run=%s signal_rows=%d best_iteration=%s"
        % (published, len(signal), result.stats["best_iteration"]),
        flush=True,
    )
    return 0


def run_with_lock(
    settings: LiveSettings,
    slot: str,
    trade_date: pd.Timestamp,
    check_only: bool = False,
    no_wait: bool = False,
) -> int:
    if check_only:
        return run_live_pipeline(settings, slot, trade_date, True, no_wait)
    lock_path = settings.output_root / ".live_pipeline.lock"
    with exclusive_run_lock(lock_path, settings.lock_wait_seconds):
        return run_live_pipeline(settings, slot, trade_date, False, no_wait)
