#!/usr/bin/env python3
from __future__ import annotations

import argparse
import platform
import sys
from pathlib import Path
from typing import Dict, List

import joblib
import lightgbm
import numpy as np
import pandas as pd
import pyarrow
import sklearn

from feature_to_signal import __version__
from feature_to_signal.artifacts import (
    atomic_joblib,
    atomic_json,
    atomic_lightgbm_model,
    atomic_parquet,
    signal_to_wide,
    universe_to_frame,
)
from feature_to_signal.config import Settings, load_settings
from feature_to_signal.data import (
    file_identity,
    load_feature_index,
    load_features,
    load_filter_index,
    load_return_y,
)
from feature_to_signal.labels import label_to_frame, prepare_baseline_labels
from feature_to_signal.modeling import train_daily_model
from feature_to_signal.universe import (
    UniverseMismatchError,
    assumed_feature_universe,
    label_calendar_gaps,
    reconcile_universes,
)


def _paths(settings: Settings) -> Dict[str, Path]:
    day = settings.signal_date
    root = settings.output_root
    return {
        "effective_universe": root / "audit" / ("effective_universe_%s.parquet" % day),
        "reconciliation": root / "audit" / ("universe_reconciliation_%s.parquet" % day),
        "failed_reconciliation": root
        / "audit"
        / ("universe_reconciliation_%s_FAILED.parquet" % day),
        "failed_report": root / "audit" / ("run_%s_FAILED.json" % day),
        "label": root / "labels" / ("label_baseline_%s.parquet" % day),
        "label_quality": root / "labels" / ("label_quality_%s.json" % day),
        "model_txt": root / "models" / ("model_%s.txt" % day),
        "model_joblib": root / "models" / ("model_%s.joblib" % day),
        "manifest": root / "models" / ("model_%s.manifest.json" % day),
        "signal": root / "signal" / ("signal_%s.parquet" % day),
    }


def _preflight(paths: List[Path], overwrite: bool) -> None:
    existing = [path for path in paths if path.exists()]
    if existing and not overwrite:
        raise FileExistsError(
            "outputs already exist; use --overwrite: %s"
            % ", ".join(str(path) for path in existing)
        )


def _print_reconciliation(report: pd.DataFrame) -> None:
    changed = report.loc[report["diff_count"] > 0]
    print(
        "[universe] dates=%d max_daily_diff=%d changed_dates=%d"
        % (
            len(report),
            int(report["diff_count"].max()) if len(report) else 0,
            len(changed),
        ),
        flush=True,
    )
    if len(changed):
        print(changed.head(20).to_string(index=False), flush=True)


def run(settings: Settings, check_only: bool = False) -> int:
    signal_date = pd.Timestamp(settings.signal_date)
    if not settings.feature_path.exists():
        raise FileNotFoundError(settings.feature_path)
    if settings.return_y_path is None:
        raise ValueError("return_y_path is required for training")

    print("[1/5] read feature universe", flush=True)
    feature_index = load_feature_index(settings.feature_path, end_date=signal_date)
    feature_dates = pd.DatetimeIndex(
        feature_index.get_level_values("date").unique()
    ).sort_values()
    if signal_date not in set(feature_dates):
        raise ValueError("signal date is absent from feature: %s" % signal_date.date())
    print(
        "[feature] rows=%d dates=%d %s..%s signal_rows=%d"
        % (
            len(feature_index),
            len(feature_dates),
            feature_dates.min().date(),
            feature_dates.max().date(),
            int((feature_index.get_level_values("date") == signal_date).sum()),
        ),
        flush=True,
    )

    print("[2/5] read return_y and check trading-date coverage", flush=True)
    return_y, mapping_stats = load_return_y(
        settings.return_y_path,
        feature_index.get_level_values("stockcode").unique(),
    )
    gaps = label_calendar_gaps(feature_dates, return_y, signal_date)
    if len(gaps):
        print(
            "[calendar] return_y dates missing from feature: %s"
            % ",".join(x.strftime("%Y%m%d") for x in gaps),
            flush=True,
        )
        if settings.fail_on_label_calendar_gap:
            print(
                "[stop] repair the missing feature dates or use "
                "--allow-label-calendar-gap for an explicitly non-exact run",
                flush=True,
            )
            return 2

    print("[3/5] reconcile feature/filter universe", flush=True)
    try:
        if settings.filter_path is not None and settings.filter_path.exists():
            filter_index = load_filter_index(
                settings.filter_path,
                start_date=feature_dates.min(),
                end_date=signal_date,
                feature_codes=feature_index.get_level_values("stockcode").unique(),
            )
            universe = reconcile_universes(
                feature_index,
                filter_index,
                max_daily_diff=settings.max_daily_universe_diff,
            )
        elif settings.allow_feature_universe:
            universe = assumed_feature_universe(feature_index)
        else:
            missing = settings.filter_path or "<empty filter_path>"
            raise FileNotFoundError(
                "filter is required unless allow_feature_universe=true: %s" % missing
            )
    except UniverseMismatchError as exc:
        print("[stop] %s" % exc, flush=True)
        _print_reconciliation(exc.report)
        if not check_only:
            paths = _paths(settings)
            atomic_parquet(
                exc.report.assign(run_status="failed"),
                paths["failed_reconciliation"],
                overwrite=settings.overwrite,
            )
            atomic_json(
                {
                    "run_status": "failed",
                    "reason": str(exc),
                    "signal_date": settings.signal_date,
                    "max_daily_universe_diff": settings.max_daily_universe_diff,
                },
                paths["failed_report"],
                overwrite=settings.overwrite,
            )
        return 2

    _print_reconciliation(universe.report)
    print(
        "[universe] mode=%s effective_rows=%d"
        % (universe.reproduction_mode, len(universe.effective_index)),
        flush=True,
    )
    if check_only:
        print("[check-only] no files written", flush=True)
        return 0

    outputs = _paths(settings)
    success_paths = [
        outputs["effective_universe"],
        outputs["reconciliation"],
        outputs["label"],
        outputs["label_quality"],
        outputs["model_txt"],
        outputs["manifest"],
        outputs["signal"],
    ]
    if settings.save_joblib:
        success_paths.append(outputs["model_joblib"])
    _preflight(success_paths, settings.overwrite)

    atomic_parquet(
        universe_to_frame(universe.effective_index),
        outputs["effective_universe"],
        overwrite=settings.overwrite,
    )
    atomic_parquet(
        universe.report.assign(run_status="ok"),
        outputs["reconciliation"],
        overwrite=settings.overwrite,
    )

    print("[4/5] prepare baseline label and load model features", flush=True)
    label, label_quality = prepare_baseline_labels(
        return_y, universe.effective_index, feature_dates
    )
    atomic_parquet(
        label_to_frame(label), outputs["label"], overwrite=settings.overwrite
    )
    label_quality.update(
        {
            "mapping": mapping_stats,
            "calendar_gaps": [x.strftime("%Y%m%d") for x in gaps],
            "reproduction_mode": universe.reproduction_mode,
            "max_daily_universe_diff": settings.max_daily_universe_diff,
        }
    )
    atomic_json(
        label_quality, outputs["label_quality"], overwrite=settings.overwrite
    )

    factors = load_features(settings.feature_path, end_date=signal_date)
    factors = factors.loc[factors.index.isin(universe.effective_index)]
    if len(factors) != len(universe.effective_index):
        raise ValueError(
            "loaded feature rows do not match effective universe: %d != %d"
            % (len(factors), len(universe.effective_index))
        )

    print("[5/5] train LightGBM and predict raw signal", flush=True)
    result = train_daily_model(
        factors=factors,
        label=label,
        signal_date=signal_date,
        label_leak_days=settings.label_leak_days,
        seed=settings.seed,
        n_jobs=settings.n_jobs,
        num_boost_round=settings.num_boost_round,
        early_stopping_rounds=settings.early_stopping_rounds,
    )

    atomic_lightgbm_model(
        result.model, outputs["model_txt"], overwrite=settings.overwrite
    )
    if settings.save_joblib:
        atomic_joblib(
            result.model, outputs["model_joblib"], overwrite=settings.overwrite
        )
    atomic_parquet(
        signal_to_wide(result.signal), outputs["signal"], overwrite=settings.overwrite
    )

    signal_non_null = result.signal.dropna()
    manifest: Dict[str, object] = {
        "pipeline_version": __version__,
        "run_status": "ok",
        "signal_date": settings.signal_date,
        "timing": "feature uses full signal-day data; signal is available after close",
        "reproduction_mode": universe.reproduction_mode,
        "calendar_gaps_allowed": not settings.fail_on_label_calendar_gap,
        "calendar_gaps": [x.strftime("%Y%m%d") for x in gaps],
        "max_daily_universe_diff": settings.max_daily_universe_diff,
        "feature": file_identity(settings.feature_path),
        "return_y": file_identity(settings.return_y_path),
        "filter": (
            file_identity(settings.filter_path)
            if settings.filter_path is not None and settings.filter_path.exists()
            else None
        ),
        "feature_rows_through_signal_date": int(len(feature_index)),
        "effective_rows": int(len(universe.effective_index)),
        "universe_changed_dates": int((universe.report["diff_count"] > 0).sum()),
        "universe_max_daily_diff": int(universe.report["diff_count"].max()),
        "label_quality": label_quality,
        "training": result.stats,
        "signal": {
            "rows": int(len(result.signal)),
            "non_null": int(result.signal.notna().sum()),
            "mean": float(signal_non_null.mean()) if len(signal_non_null) else None,
            "std_ddof0": (
                float(signal_non_null.std(ddof=0)) if len(signal_non_null) else None
            ),
            "min": float(signal_non_null.min()) if len(signal_non_null) else None,
            "max": float(signal_non_null.max()) if len(signal_non_null) else None,
        },
        "outputs": {key: str(value.resolve()) for key, value in outputs.items()},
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
    atomic_json(manifest, outputs["manifest"], overwrite=settings.overwrite)
    print(
        "[done] model=%s signal=%s best_iteration=%s rows=%d"
        % (
            outputs["model_txt"],
            outputs["signal"],
            result.stats["best_iteration"],
            len(result.signal),
        ),
        flush=True,
    )
    return 0


def main(argv: List[str] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Train one all-history daily LightGBM model from existing features"
    )
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--date", default=None, help="YYYYMMDD override")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--allow-feature-universe", action="store_true")
    parser.add_argument(
        "--allow-label-calendar-gap",
        action="store_true",
        help="continue despite return_y dates missing from feature",
    )
    args = parser.parse_args(argv)

    settings = load_settings(args.config).with_overrides(
        signal_date=args.date,
        overwrite=True if args.overwrite else None,
        allow_feature_universe=True if args.allow_feature_universe else None,
        fail_on_label_calendar_gap=False if args.allow_label_calendar_gap else None,
    )
    return run(settings, check_only=args.check_only)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        raise
