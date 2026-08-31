from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import numpy as np
import pandas as pd


INDEX_NAMES = ["date", "stockcode"]


def _normalize_feature_code(value: object) -> str:
    text = str(value).strip().upper()
    if "." in text:
        number, separator, market = text.partition(".")
        if number.isdigit():
            number = number.zfill(6)
        return number + separator + market
    return text.zfill(6) if text.isdigit() else text


def _normalize_code_index(codes: Iterable[object]) -> pd.Index:
    raw_codes = pd.Index(codes).astype(str).str.strip().str.upper()
    mapping = {code: _normalize_feature_code(code) for code in raw_codes.unique()}
    return raw_codes.map(mapping.get)


def _canonical_index(dates: Iterable[object], codes: Iterable[object]) -> pd.MultiIndex:
    date_index = pd.DatetimeIndex(pd.to_datetime(dates))
    code_index = _normalize_code_index(codes)
    return pd.MultiIndex.from_arrays(
        [date_index, code_index],
        names=INDEX_NAMES,
    )


def _frame_to_index(df: pd.DataFrame, source: Path) -> pd.MultiIndex:
    if {"date", "stockcode"}.issubset(df.columns):
        index = _canonical_index(df["date"], df["stockcode"])
    elif isinstance(df.index, pd.MultiIndex) and len(df.index.levels) >= 2:
        index = _canonical_index(
            df.index.get_level_values(0), df.index.get_level_values(1)
        )
    else:
        raise ValueError(
            "unexpected date/stockcode layout in %s: columns=%s index=%s"
            % (source, list(df.columns)[:10], df.index.names)
        )
    if index.duplicated().any():
        sample = list(index[index.duplicated(keep=False)][:5])
        raise ValueError("duplicate stock-days in %s: %s" % (source, sample))
    return index.sort_values()


def _parquet_date_filters(
    start_date: Optional[pd.Timestamp], end_date: Optional[pd.Timestamp]
) -> List[Tuple[str, str, pd.Timestamp]]:
    filters: List[Tuple[str, str, pd.Timestamp]] = []
    if start_date is not None:
        filters.append(("date", ">=", pd.Timestamp(start_date)))
    if end_date is not None:
        filters.append(("date", "<=", pd.Timestamp(end_date)))
    return filters


def load_feature_index(
    path: Path,
    end_date: Optional[pd.Timestamp] = None,
    start_date: Optional[pd.Timestamp] = None,
) -> pd.MultiIndex:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    filters = _parquet_date_filters(start_date, end_date)
    try:
        df = pd.read_parquet(
            path, columns=INDEX_NAMES, filters=filters if filters else None
        )
    except Exception:
        try:
            df = pd.read_parquet(path, columns=INDEX_NAMES)
        except Exception:
            df = pd.read_parquet(path)
    index = _frame_to_index(df, path)
    if start_date is not None:
        index = index[index.get_level_values("date") >= pd.Timestamp(start_date)]
    if end_date is not None:
        index = index[index.get_level_values("date") <= pd.Timestamp(end_date)]
    return index


def _normalize_feature_frame(df: pd.DataFrame, source: Path) -> pd.DataFrame:
    if {"date", "stockcode"}.issubset(df.columns):
        df = df.copy()
        df["date"] = pd.to_datetime(df["date"])
        df["stockcode"] = df["stockcode"].map(_normalize_feature_code)
        df = df.set_index(INDEX_NAMES)
    elif isinstance(df.index, pd.MultiIndex) and len(df.index.levels) >= 2:
        df = df.copy()
        df.index = _canonical_index(
            df.index.get_level_values(0), df.index.get_level_values(1)
        )
    else:
        raise ValueError("unexpected feature layout in %s" % source)

    if df.index.duplicated().any():
        sample = list(df.index[df.index.duplicated(keep=False)][:5])
        raise ValueError("duplicate feature stock-days in %s: %s" % (source, sample))
    if df.columns.duplicated().any():
        duplicates = list(df.columns[df.columns.duplicated(keep=False)])
        raise ValueError("duplicate feature columns: %s" % duplicates[:10])
    if len(df.columns) == 0:
        raise ValueError("feature file has no model columns: %s" % source)

    for column in df.columns:
        if pd.api.types.is_float_dtype(df[column]):
            df[column] = df[column].astype(np.float32)
    return df.sort_index()


def load_features(
    path: Path,
    end_date: Optional[pd.Timestamp] = None,
    dates: Optional[Iterable[pd.Timestamp]] = None,
    start_date: Optional[pd.Timestamp] = None,
) -> pd.DataFrame:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    wanted = None
    if dates is not None:
        wanted = pd.DatetimeIndex(pd.to_datetime(list(dates))).unique().sort_values()
        if len(wanted) == 0:
            raise ValueError("dates cannot be empty")
        start_date = max(pd.Timestamp(start_date), wanted.min()) if start_date is not None else wanted.min()
        end_date = min(pd.Timestamp(end_date), wanted.max()) if end_date is not None else wanted.max()
    filters = _parquet_date_filters(start_date, end_date)
    try:
        df = pd.read_parquet(path, filters=filters if filters else None)
    except Exception:
        df = pd.read_parquet(path)
    df = _normalize_feature_frame(df, path)
    if start_date is not None:
        df = df.loc[df.index.get_level_values("date") >= pd.Timestamp(start_date)]
    if end_date is not None:
        df = df.loc[df.index.get_level_values("date") <= pd.Timestamp(end_date)]
    if wanted is not None:
        df = df.loc[df.index.get_level_values("date").isin(wanted)]
    return df


def load_features_for_date(path: Path, date: pd.Timestamp) -> pd.DataFrame:
    path = Path(path)
    target = pd.Timestamp(date)
    candidates = [target, target.strftime("%Y%m%d"), target.strftime("%Y-%m-%d")]
    for value in candidates:
        try:
            df = pd.read_parquet(path, filters=[("date", "==", value)])
            if len(df):
                normalized = _normalize_feature_frame(df, path)
                return normalized.loc[
                    normalized.index.get_level_values("date") == target
                ]
        except Exception:
            continue
    return load_features(path, dates=[target])


def load_filter_index(
    path: Path,
    start_date: Optional[pd.Timestamp] = None,
    end_date: Optional[pd.Timestamp] = None,
    feature_codes: Optional[Iterable[str]] = None,
) -> pd.MultiIndex:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    try:
        df = pd.read_parquet(path, columns=INDEX_NAMES)
    except Exception:
        df = pd.read_parquet(path)
    index = _frame_to_index(df, path)
    dates = index.get_level_values("date")
    if start_date is not None:
        index = index[dates >= pd.Timestamp(start_date)]
        dates = index.get_level_values("date")
    if end_date is not None:
        index = index[dates <= pd.Timestamp(end_date)]
    if feature_codes is not None:
        index = align_index_to_feature_codes(index, feature_codes)
    return index


def _core_code(code: str) -> str:
    return code.split(".", 1)[0]


def _feature_code_lookup(feature_codes: Iterable[str]) -> Tuple[Set[str], Dict[str, str]]:
    exact = {_normalize_feature_code(code) for code in feature_codes}
    by_core: Dict[str, str] = {}
    ambiguous: Set[str] = set()
    for code in exact:
        core = _core_code(code)
        if core in by_core and by_core[core] != code:
            ambiguous.add(core)
        else:
            by_core[core] = code
    for core in ambiguous:
        by_core.pop(core, None)
    return exact, by_core


def align_index_to_feature_codes(
    index: pd.MultiIndex, feature_codes: Iterable[str]
) -> pd.MultiIndex:
    exact, by_core = _feature_code_lookup(feature_codes)
    source_index = _normalize_code_index(index.get_level_values("stockcode"))
    source_codes = source_index.unique()
    mapping: Dict[str, str] = {}
    for source in source_codes:
        text = _normalize_feature_code(source)
        if text in exact:
            mapping[text] = text
        else:
            mapping[text] = by_core.get(_core_code(text), text)
    normalized = source_index.map(mapping.get)
    aligned = pd.MultiIndex.from_arrays(
        [pd.to_datetime(index.get_level_values("date")), normalized],
        names=INDEX_NAMES,
    )
    if aligned.duplicated().any():
        sample = list(aligned[aligned.duplicated(keep=False)][:5])
        raise ValueError("filter code mapping created duplicate stock-days: %s" % sample)
    return aligned.sort_values()


def load_return_y(
    path: Path, feature_codes: Iterable[str]
) -> Tuple[pd.DataFrame, Dict[str, object]]:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    if path.suffix.lower() == ".parquet":
        frame = pd.read_parquet(path)
    else:
        frame = pd.read_pickle(path)
    if "date" in frame.columns:
        frame = frame.set_index("date")
    if isinstance(frame.index, pd.MultiIndex):
        raise ValueError("return_y must be a wide date-by-stock table")
    frame.index = pd.to_datetime(frame.index)
    if frame.index.duplicated().any():
        raise ValueError("return_y contains duplicate dates")

    exact, by_core = _feature_code_lookup(feature_codes)
    rename: Dict[object, str] = {}
    unknown: List[str] = []
    for column in frame.columns:
        text = _normalize_feature_code(column)
        if text in exact:
            rename[column] = text
            continue
        core = _core_code(text)
        mapped = by_core.get(core)
        if mapped is None:
            unknown.append(text)
        else:
            rename[column] = mapped

    mapped = frame.loc[:, list(rename)].rename(columns=rename)
    if mapped.columns.duplicated().any():
        duplicates = list(mapped.columns[mapped.columns.duplicated(keep=False)])
        raise ValueError("return_y stock mapping is not unique: %s" % duplicates[:10])
    mapped = mapped.replace([np.inf, -np.inf], np.nan)
    mapped = mapped.sort_index().sort_index(axis=1)
    stats: Dict[str, object] = {
        "raw_rows": int(len(frame)),
        "raw_stock_columns": int(len(frame.columns)),
        "mapped_stock_columns": int(len(mapped.columns)),
        "unmapped_stock_columns": int(len(unknown)),
        "unmapped_samples": unknown[:20],
    }
    return mapped, stats


def load_universe_index(path: Path) -> pd.MultiIndex:
    return load_filter_index(path)


def file_identity(path: Path) -> Dict[str, object]:
    path = Path(path)
    stat = path.stat()
    schema_digest = None
    if path.suffix.lower() == ".parquet":
        try:
            import pyarrow.parquet as pq

            schema = str(pq.read_schema(path)).encode("utf-8")
            schema_digest = hashlib.sha256(schema).hexdigest()
        except Exception:
            schema_digest = None
    return {
        "path": str(path.resolve()),
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "parquet_schema_sha256": schema_digest,
    }
