#!/usr/bin/env python3
from __future__ import annotations

import argparse
import platform
import sys
from pathlib import Path
from typing import Dict, List

import lightgbm
import numpy as np
import pandas as pd

from feature_to_signal import __version__
from feature_to_signal.artifacts import atomic_json, atomic_parquet, signal_to_wide
from feature_to_signal.config import Settings, load_settings
from feature_to_signal.data import (
    file_identity,
    load_features_for_date,
    load_universe_index,
)
from feature_to_signal.modeling import load_model, predict_daily_model


def _default_model(settings: Settings) -> Path:
    return settings.output_root / "models" / ("model_%s.txt" % settings.signal_date)


def _default_universe(settings: Settings) -> Path:
    return (
        settings.output_root
        / "audit"
        / ("effective_universe_%s.parquet" % settings.signal_date)
    )


def run(settings: Settings, output_path: Path = None) -> int:
    signal_date = pd.Timestamp(settings.signal_date)
    model_path = settings.model_path or _default_model(settings)
    universe_path = settings.universe_path or _default_universe(settings)
    signal_path = output_path or (
        settings.output_root / "signal" / ("signal_%s.parquet" % settings.signal_date)
    )
    manifest_path = signal_path.with_suffix(".predict_manifest.json")
    if (signal_path.exists() or manifest_path.exists()) and not settings.overwrite:
        raise FileExistsError("prediction output exists; use --overwrite")

    factors = load_features_for_date(settings.feature_path, signal_date)
    if len(factors) == 0:
        raise ValueError("no feature rows on %s" % signal_date.date())

    universe_source = "effective_universe"
    if universe_path.exists():
        universe = load_universe_index(universe_path)
        universe = universe[
            universe.get_level_values("date") == signal_date
        ].sort_values()
        if len(universe) == 0:
            raise ValueError("effective universe has no rows on signal date")
        factors = factors.loc[factors.index.isin(universe)]
        if len(factors) != len(universe):
            raise ValueError(
                "feature/effective-universe mismatch on signal date: %d != %d"
                % (len(factors), len(universe))
            )
    elif settings.allow_feature_universe:
        universe_source = "feature_assumed_no_universe_artifact"
    else:
        raise FileNotFoundError(
            "effective universe is required for prediction: %s" % universe_path
        )

    model = load_model(model_path)
    signal, stats = predict_daily_model(
        factors, model, strict_feature_schema=settings.strict_feature_schema
    )
    atomic_parquet(
        signal_to_wide(signal), signal_path, overwrite=settings.overwrite
    )

    non_null = signal.dropna()
    payload: Dict[str, object] = {
        "pipeline_version": __version__,
        "run_status": "ok",
        "signal_date": settings.signal_date,
        "timing": "feature uses full signal-day data; signal is available after close",
        "feature": file_identity(settings.feature_path),
        "model": file_identity(model_path),
        "universe_path": str(universe_path.resolve()) if universe_path.exists() else None,
        "universe_source": universe_source,
        "model_prediction": stats,
        "signal": {
            "path": str(signal_path.resolve()),
            "rows": int(len(signal)),
            "non_null": int(signal.notna().sum()),
            "mean": float(non_null.mean()) if len(non_null) else None,
            "std_ddof0": float(non_null.std(ddof=0)) if len(non_null) else None,
            "min": float(non_null.min()) if len(non_null) else None,
            "max": float(non_null.max()) if len(non_null) else None,
        },
        "versions": {
            "python": platform.python_version(),
            "numpy": np.__version__,
            "pandas": pd.__version__,
            "lightgbm": lightgbm.__version__,
        },
    }
    atomic_json(payload, manifest_path, overwrite=settings.overwrite)
    print(
        "[done] signal=%s rows=%d best_iteration=%s"
        % (signal_path, len(signal), stats["best_iteration"]),
        flush=True,
    )
    return 0


def main(argv: List[str] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Predict a raw daily signal from features and an existing model"
    )
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--date", default=None, help="YYYYMMDD override")
    parser.add_argument("--model", type=Path, default=None)
    parser.add_argument("--universe", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--allow-feature-universe", action="store_true")
    args = parser.parse_args(argv)

    settings = load_settings(args.config).with_overrides(
        signal_date=args.date,
        overwrite=True if args.overwrite else None,
        allow_feature_universe=True if args.allow_feature_universe else None,
        model_path=args.model,
        universe_path=args.universe,
    )
    return run(settings, output_path=args.output)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        raise

