from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict

import joblib
import lightgbm as lgb
import pandas as pd


def _prepare(path: Path, overwrite: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not overwrite:
        raise FileExistsError("output exists; use --overwrite: %s" % path)


def _tmp_path(path: Path) -> Path:
    return path.with_name(".%s.tmp-%d" % (path.name, os.getpid()))


def atomic_parquet(frame: pd.DataFrame, path: Path, overwrite: bool = False) -> Path:
    path = Path(path)
    _prepare(path, overwrite)
    tmp = _tmp_path(path)
    try:
        frame.to_parquet(tmp, index=False)
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


def atomic_csv(frame: pd.DataFrame, path: Path, overwrite: bool = False) -> Path:
    path = Path(path)
    _prepare(path, overwrite)
    tmp = _tmp_path(path)
    try:
        frame.to_csv(tmp, index=False)
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


def atomic_json(payload: Dict[str, Any], path: Path, overwrite: bool = False) -> Path:
    path = Path(path)
    _prepare(path, overwrite)
    tmp = _tmp_path(path)
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


def atomic_lightgbm_model(
    model: lgb.Booster, path: Path, overwrite: bool = False
) -> Path:
    path = Path(path)
    _prepare(path, overwrite)
    tmp = _tmp_path(path)
    try:
        model.save_model(str(tmp))
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


def atomic_joblib(value: Any, path: Path, overwrite: bool = False) -> Path:
    path = Path(path)
    _prepare(path, overwrite)
    tmp = _tmp_path(path)
    try:
        joblib.dump(value, tmp)
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


def signal_to_wide(signal: pd.Series) -> pd.DataFrame:
    if not isinstance(signal.index, pd.MultiIndex):
        raise ValueError("signal index must be MultiIndex(date, stockcode)")
    wide = signal.sort_index().unstack("stockcode").sort_index(axis=1)
    wide.index = pd.to_datetime(wide.index)
    wide.index.name = "date"
    return wide.reset_index()


def universe_to_frame(index: pd.MultiIndex) -> pd.DataFrame:
    frame = index.to_frame(index=False)
    frame["date"] = pd.to_datetime(frame["date"])
    frame["stockcode"] = frame["stockcode"].astype(str)
    return frame.sort_values(["date", "stockcode"]).reset_index(drop=True)
