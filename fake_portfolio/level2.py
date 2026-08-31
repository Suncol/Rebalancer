from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .configuration import Level2Config


TRADE_RECORD_TYPE = 2
SYMBOL_PATTERN = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
EVENTS_FILENAME = "events.parquet"
EVENTS_MANIFEST_FILENAME = "_events_manifest.json"
REQUIRED_EVENT_COLUMNS = {
    "RecordType",
    "EventSeqNo",
    "EventTime",
    "Price",
    "Qty",
    "Amount",
}


@dataclass(frozen=True)
class WindowTrades:
    market_quantity: int
    market_amount_p4: int
    trade_count: int


@dataclass(frozen=True)
class ObservedPrice:
    price_p4: int
    source: str
    event_time_ms: Optional[int]


@dataclass(frozen=True)
class TradeSeries:
    event_time_ms: np.ndarray
    event_sequence: np.ndarray
    price_p4: np.ndarray
    quantity: np.ndarray
    amount_p4: np.ndarray

    @classmethod
    def empty(cls) -> "TradeSeries":
        values = np.array([], dtype=np.int64)
        return cls(values, values, values, values, values)

    def window(self, start_ms: int, end_ms: int) -> WindowTrades:
        mask = (self.event_time_ms >= start_ms) & (self.event_time_ms < end_ms)
        return WindowTrades(
            market_quantity=int(self.quantity[mask].sum(dtype=np.int64)),
            market_amount_p4=int(self.amount_p4[mask].sum(dtype=np.int64)),
            trade_count=int(np.count_nonzero(mask)),
        )

    def last_before(self, end_ms: int) -> Optional[ObservedPrice]:
        indices = np.flatnonzero(self.event_time_ms < end_ms)
        if len(indices) == 0:
            return None
        times = self.event_time_ms[indices]
        latest_time = int(times.max())
        at_time = indices[times == latest_time]
        sequences = self.event_sequence[at_time]
        index = int(at_time[int(np.argmax(sequences))])
        return ObservedPrice(
            price_p4=int(self.price_p4[index]),
            source="last_trade_before_target",
            event_time_ms=int(self.event_time_ms[index]),
        )

    def closing_price(self) -> Optional[ObservedPrice]:
        if len(self.event_time_ms) == 0:
            return None
        latest_time = int(self.event_time_ms.max())
        indices = np.flatnonzero(self.event_time_ms == latest_time)
        sequences = self.event_sequence[indices]
        index = int(indices[int(np.argmax(sequences))])
        return ObservedPrice(
            price_p4=int(self.price_p4[index]),
            source="last_trade",
            event_time_ms=int(self.event_time_ms[index]),
        )


class Level2Day:
    def __init__(self, config: Level2Config, trade_date: str):
        self.config = config
        self.trade_date = str(trade_date)
        if len(self.trade_date) != 8 or not self.trade_date.isdigit():
            raise ValueError("Level 2 trade date must use YYYYMMDD")
        self.date_root = config.root / self.trade_date
        self._cache: Dict[str, TradeSeries] = {}
        self._input_paths: Dict[str, Path] = {}
        self._manifest_loaded = False
        self._manifest_symbols: Optional[frozenset[str]] = None
        self._manifest_input_path: Optional[Path] = None
        self._suspended_symbols: set[str] = set()

    @property
    def event_paths(self) -> Tuple[Path, ...]:
        return tuple(self._input_paths[symbol] for symbol in sorted(self._input_paths))

    @property
    def input_paths(self) -> Tuple[Path, ...]:
        paths = self.event_paths
        if self._manifest_input_path is not None:
            paths += (self._manifest_input_path,)
        return paths

    @property
    def manifest_path(self) -> Optional[Path]:
        return self._manifest_input_path

    @property
    def suspended_symbols(self) -> Tuple[str, ...]:
        return tuple(sorted(self._suspended_symbols))

    def _events_path(self, symbol: str) -> Path:
        if SYMBOL_PATTERN.fullmatch(symbol) is None:
            raise ValueError(f"invalid Level 2 symbol: {symbol!r}")
        path = self.date_root / symbol / EVENTS_FILENAME
        try:
            path.resolve().relative_to(self.date_root.resolve())
        except ValueError as exc:
            raise ValueError(f"Level 2 events path escapes the date root: {path}") from exc
        return path

    def _load_manifest_symbols(self) -> Optional[frozenset[str]]:
        if self._manifest_loaded:
            return self._manifest_symbols
        self._manifest_loaded = True
        path = self.date_root / EVENTS_MANIFEST_FILENAME
        try:
            exists = path.is_file()
        except PermissionError as exc:
            raise PermissionError(
                f"Level 2 events manifest is not accessible: {path}"
            ) from exc
        if not exists:
            return None
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except PermissionError as exc:
            raise PermissionError(
                f"Level 2 events manifest is not readable: {path}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"Level 2 events manifest is not valid JSON: {path}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"Level 2 events manifest root must be an object: {path}")
        if str(payload.get("trading_date")) != self.trade_date:
            raise ValueError(f"Level 2 events manifest trade date is invalid: {path}")
        if str(payload.get("schema_version")) != self.config.schema_version:
            raise ValueError(f"Level 2 events manifest schema version is invalid: {path}")
        raw_results = payload.get("results")
        if not isinstance(raw_results, list):
            raise ValueError(f"Level 2 events manifest results must be an array: {path}")
        symbols: set[str] = set()
        for index, result in enumerate(raw_results):
            if not isinstance(result, dict):
                raise ValueError(
                    f"Level 2 events manifest result {index} must be an object: {path}"
                )
            symbol = str(result.get("symbol", "")).strip().upper()
            if SYMBOL_PATTERN.fullmatch(symbol) is None:
                raise ValueError(
                    f"Level 2 events manifest result {index} has an invalid symbol: {path}"
                )
            if symbol in symbols:
                raise ValueError(
                    f"Level 2 events manifest contains duplicate symbol {symbol}: {path}"
                )
            symbols.add(symbol)
        self._manifest_symbols = frozenset(symbols)
        self._manifest_input_path = path
        return self._manifest_symbols

    def is_suspended(self, symbol: str) -> bool:
        symbol = str(symbol).strip().upper()
        path = self._events_path(symbol)
        try:
            if path.is_file():
                return False
        except PermissionError as exc:
            raise PermissionError(
                f"Level 2 events path is not accessible: {path}; "
                "grant the accounting user directory access instead of running the job as root"
            ) from exc
        manifest_symbols = self._load_manifest_symbols()
        suspended = manifest_symbols is not None and symbol not in manifest_symbols
        if suspended:
            self._suspended_symbols.add(symbol)
        return suspended

    def trades(self, symbol: str) -> TradeSeries:
        symbol = str(symbol).strip().upper()
        cached = self._cache.get(symbol)
        if cached is not None:
            return cached
        path = self._events_path(symbol)
        try:
            exists = path.is_file()
        except PermissionError as exc:
            raise PermissionError(
                f"Level 2 events path is not accessible: {path}; "
                "grant the accounting user directory access instead of running the job as root"
            ) from exc
        if not exists:
            if self.is_suspended(symbol):
                series = TradeSeries.empty()
                self._cache[symbol] = series
                return series
            raise FileNotFoundError(f"Level 2 events file does not exist: {path}")
        try:
            schema = pq.read_schema(path)
            self._validate_schema(schema, path)
            table = pq.read_table(
                path,
                columns=sorted(REQUIRED_EVENT_COLUMNS),
                filters=[("RecordType", "=", TRADE_RECORD_TYPE)],
            )
        except PermissionError as exc:
            raise PermissionError(
                f"Level 2 events file is not readable: {path}; "
                "grant the accounting user read access instead of running the job as root"
            ) from exc
        if table.num_rows == 0:
            series = TradeSeries.empty()
            self._cache[symbol] = series
            self._input_paths[symbol] = path
            return series
        null_columns = [
            name for name in REQUIRED_EVENT_COLUMNS if table[name].null_count
        ]
        if null_columns:
            raise ValueError(
                f"Level 2 trades contain null required values for {symbol}: "
                f"{sorted(null_columns)}"
            )

        event_time_ms = np.asarray(
            pc.cast(table["EventTime"], pa.int32()).to_numpy(zero_copy_only=False),
            dtype=np.int64,
        )
        event_sequence = np.asarray(
            table["EventSeqNo"].to_numpy(zero_copy_only=False), dtype=np.int64
        )
        price_p4 = np.asarray(table["Price"].to_numpy(zero_copy_only=False), dtype=np.int64)
        quantity = np.asarray(table["Qty"].to_numpy(zero_copy_only=False), dtype=np.int64)
        amount_p4 = np.asarray(table["Amount"].to_numpy(zero_copy_only=False), dtype=np.int64)
        if (
            np.any(event_time_ms < 0)
            or np.any(price_p4 <= 0)
            or np.any(quantity <= 0)
            or np.any(amount_p4 <= 0)
        ):
            raise ValueError(f"Level 2 trades contain invalid values for {symbol}")
        if len(np.unique(event_sequence)) != len(event_sequence):
            raise ValueError(f"Level 2 EventSeqNo is not unique for {symbol}")
        series = TradeSeries(
            event_time_ms=event_time_ms,
            event_sequence=event_sequence,
            price_p4=price_p4,
            quantity=quantity,
            amount_p4=amount_p4,
        )
        self._cache[symbol] = series
        self._input_paths[symbol] = path
        return series

    def _validate_schema(self, schema: pa.Schema, path: Path) -> None:
        missing = REQUIRED_EVENT_COLUMNS.difference(schema.names)
        if missing:
            raise ValueError(f"Level 2 events schema is missing {sorted(missing)}: {path}")
        metadata = {
            key.decode("utf-8"): value.decode("utf-8")
            for key, value in (schema.metadata or {}).items()
        }
        expected = {
            "schema_name": self.config.schema_name,
            "schema_version": self.config.schema_version,
            "price_scale": str(self.config.price_scale),
            "qty_scale": str(self.config.quantity_scale),
            "amount_scale": str(self.config.amount_scale),
        }
        mismatched = {
            key: {"expected": value, "actual": metadata.get(key)}
            for key, value in expected.items()
            if metadata.get(key) != value
        }
        if mismatched:
            raise ValueError(f"unsupported Level 2 schema metadata for {path}: {mismatched}")
