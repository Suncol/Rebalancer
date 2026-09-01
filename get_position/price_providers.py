from __future__ import annotations

from abc import ABC, abstractmethod
import csv
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
import time
from typing import Dict, Iterable, Mapping, Optional

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from market_timing.mdl_minute_sampler import parse_business_time


_SEARCH_REMAINDER_BYTES = 4 * 1024 * 1024
_SEARCH_BACKTRACK_BYTES = 8 * 1024 * 1024
_DAY_MILLISECONDS = 24 * 60 * 60 * 1000


@dataclass(frozen=True)
class PriceLoadResult:
    prices: pd.DataFrame
    metadata: Dict[str, object]
    tradability: Optional[pd.DataFrame] = None


class PriceProvider(ABC):
    """Interface for a point-in-time price source used by the allocator."""

    @abstractmethod
    def load_prices(
        self, symbols: Iterable[str], price_date: pd.Timestamp
    ) -> PriceLoadResult:
        """Return symbol, price, price_timestamp, and price_source columns."""


def _path_state(path: Path) -> Dict[str, object]:
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def _positive_price_count(frame: pd.DataFrame) -> int:
    price = pd.to_numeric(frame["price"], errors="coerce")
    return int((price.gt(0) & np.isfinite(price)).sum())


class ReferenceClosePriceProvider(PriceProvider):
    def __init__(self, snapshot_path: Path, price_column: str) -> None:
        self.snapshot_path = Path(snapshot_path)
        self.price_column = str(price_column)

    def load_prices(
        self, symbols: Iterable[str], price_date: pd.Timestamp
    ) -> PriceLoadResult:
        if not self.snapshot_path.is_file():
            raise FileNotFoundError(
                "reference price snapshot does not exist: %s" % self.snapshot_path
            )
        names = pq.ParquetFile(self.snapshot_path).schema_arrow.names
        required = {"wind_code", self.price_column}
        missing = required.difference(names)
        if missing:
            raise ValueError(
                "reference price snapshot is missing columns: %s" % sorted(missing)
            )
        wanted = set(symbols)
        frame = pd.read_parquet(
            self.snapshot_path, columns=["wind_code", self.price_column]
        )
        frame["symbol"] = frame["wind_code"].astype(str).str.strip().str.upper()
        frame = frame.loc[frame["symbol"].isin(wanted)].copy()
        if frame["symbol"].duplicated().any():
            duplicates = (
                frame.loc[frame["symbol"].duplicated(keep=False), "symbol"]
                .unique()
                .tolist()
            )
            raise ValueError("duplicate reference price symbols: %s" % duplicates[:10])
        frame["price"] = pd.to_numeric(frame[self.price_column], errors="coerce")
        frame["price_timestamp"] = pd.Timestamp(price_date).strftime("%Y%m%d")
        frame["price_source"] = "reference_close:%s" % self.price_column
        prices = frame[["symbol", "price", "price_timestamp", "price_source"]]
        return PriceLoadResult(
            prices=prices,
            metadata={
                "provider": "reference_close",
                "price_date": pd.Timestamp(price_date).strftime("%Y%m%d"),
                "price_column": self.price_column,
                "source": _path_state(self.snapshot_path),
                "requested_symbols": int(len(wanted)),
                "returned_symbols": int(len(prices)),
                "positive_prices": _positive_price_count(prices),
            },
        )


@dataclass(frozen=True)
class MdlExchangeSpec:
    suffix: str
    message: str
    filename: str
    security_column: str
    price_column: str
    time_column: str
    sequence_column: str
    filters: Mapping[str, object]
    tradability: Mapping[str, object]


@dataclass(frozen=True)
class MdlTimeSlice:
    lookback_seconds: int
    expanded_lookback_seconds: int
    ordering_grace_milliseconds: int

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "MdlTimeSlice":
        required = {
            "lookback_seconds",
            "expanded_lookback_seconds",
            "ordering_grace_milliseconds",
        }
        missing = required.difference(value)
        if missing:
            raise ValueError("MDL time_slice is missing keys: %s" % sorted(missing))

        parsed: Dict[str, int] = {}
        for key in required:
            try:
                number = Decimal(str(value[key]))
            except (InvalidOperation, ValueError) as exc:
                raise ValueError("MDL time_slice.%s must be an integer" % key) from exc
            if not number.is_finite() or number != number.to_integral_value():
                raise ValueError("MDL time_slice.%s must be an integer" % key)
            parsed[key] = int(number)
        result = cls(**parsed)
        if result.lookback_seconds <= 0:
            raise ValueError("MDL time_slice.lookback_seconds must be positive")
        if result.expanded_lookback_seconds < result.lookback_seconds:
            raise ValueError(
                "MDL time_slice.expanded_lookback_seconds must be at least "
                "lookback_seconds"
            )
        if not 0 <= result.ordering_grace_milliseconds <= 60_000:
            raise ValueError(
                "MDL time_slice.ordering_grace_milliseconds must be in [0, 60000]"
            )
        return result


@dataclass(frozen=True)
class _SlicedPriceObservation:
    code: str
    price: str
    update_time: str
    time_milliseconds: int
    sequence: Decimal
    row_offset: int
    raw_status: Optional[str] = None
    local_time: Optional[str] = None
    high_limit_price: Optional[str] = None
    low_limit_price: Optional[str] = None

    @property
    def ordering_key(self) -> tuple[int, Decimal, int]:
        return self.time_milliseconds, self.sequence, self.row_offset


@dataclass(frozen=True)
class _SlicePhaseResult:
    latest: Dict[str, _SlicedPriceObservation]
    metadata: Dict[str, object]


def _format_business_time(milliseconds: int) -> str:
    hours, remainder = divmod(int(milliseconds), 60 * 60 * 1000)
    minutes, remainder = divmod(remainder, 60 * 1000)
    seconds, millis = divmod(remainder, 1000)
    return "%02d:%02d:%02d.%03d" % (hours, minutes, seconds, millis)


def _time_from_line(line: bytes, cache: Dict[bytes, int]) -> Optional[int]:
    token = line.split(b",", 1)[0].strip()
    if token in cache:
        return cache[token]
    try:
        value = parse_business_time(token.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    cache[token] = value
    return value


def _record_at_or_after(
    handle,
    offset: int,
    header_end: int,
    snapshot_size: int,
    time_cache: Dict[bytes, int],
) -> Optional[tuple[int, int, int]]:
    handle.seek(max(header_end, int(offset)))
    if handle.tell() > header_end:
        handle.readline()
    while handle.tell() < snapshot_size:
        row_start = handle.tell()
        line = handle.readline()
        row_end = handle.tell()
        if not line or row_end > snapshot_size:
            return None
        row_time = _time_from_line(line, time_cache)
        if row_time is not None:
            return row_start, row_end, row_time
    return None


def _locate_window_start(
    handle,
    header_end: int,
    snapshot_size: int,
    start_milliseconds: int,
    time_cache: Dict[bytes, int],
) -> int:
    low = header_end
    high = snapshot_size
    while high - low > _SEARCH_REMAINDER_BYTES:
        middle = low + (high - low) // 2
        record = _record_at_or_after(
            handle, middle, header_end, snapshot_size, time_cache
        )
        if record is None:
            high = middle
            continue
        row_start, row_end, row_time = record
        if row_time < start_milliseconds:
            low = max(low, row_end)
        else:
            high = min(high, row_start)
    approximate = max(header_end, low - _SEARCH_BACKTRACK_BYTES)
    handle.seek(approximate)
    if approximate > header_end:
        handle.readline()
    return handle.tell()


class MdlBackupPriceProvider(PriceProvider):
    """Read the last received A-share snapshot from append-only MDL CSV backups."""

    def __init__(
        self,
        backup_root: Path,
        shanghai: Mapping[str, object],
        shenzhen: Mapping[str, object],
        chunk_rows: int = 250_000,
        encoding: str = "utf-8",
        business_time_cutoff: Optional[str] = None,
        time_slice: Optional[Mapping[str, object]] = None,
        tradability: Optional[Mapping[str, object]] = None,
        strict_dynamic_files: bool = True,
    ) -> None:
        self.backup_root = Path(backup_root)
        self.chunk_rows = int(chunk_rows)
        self.encoding = str(encoding)
        self.strict_dynamic_files = bool(strict_dynamic_files)
        self.business_time_cutoff = (
            str(business_time_cutoff).strip()
            if business_time_cutoff is not None
            else None
        )
        self._cutoff_delta: Optional[pd.Timedelta] = None
        if self.business_time_cutoff is not None:
            parsed_cutoff = pd.to_timedelta(
                pd.Series([self.business_time_cutoff]), errors="coerce"
            ).iloc[0]
            if pd.isna(parsed_cutoff) or not (
                pd.Timedelta(0) <= parsed_cutoff < pd.Timedelta(days=1)
            ):
                raise ValueError("invalid MDL business_time_cutoff")
            self._cutoff_delta = pd.Timedelta(parsed_cutoff)
        self.time_slice = (
            MdlTimeSlice.from_mapping(time_slice)
            if time_slice is not None
            else None
        )
        self._cutoff_milliseconds: Optional[int] = None
        if self.time_slice is not None:
            if self.business_time_cutoff is None:
                raise ValueError(
                    "MDL business_time_cutoff is required with time_slice"
                )
            self._cutoff_milliseconds = parse_business_time(
                self.business_time_cutoff
            )
            if (
                self.time_slice.expanded_lookback_seconds * 1000
                > self._cutoff_milliseconds
            ):
                raise ValueError("MDL time_slice extends before the start of day")
            if (
                self._cutoff_milliseconds
                + self.time_slice.ordering_grace_milliseconds
                >= _DAY_MILLISECONDS
            ):
                raise ValueError("MDL time_slice ordering grace extends past day end")
        if self.chunk_rows <= 0:
            raise ValueError("MDL chunk_rows must be positive")
        self.tradability_policy = dict(tradability or {})
        self.tradability_enabled = bool(
            self.tradability_policy.get("enabled", False)
        )
        self.max_observation_age_seconds = int(
            self.tradability_policy.get("max_observation_age_seconds", 300)
        )
        if self.tradability_enabled and self._cutoff_milliseconds is None:
            if self.business_time_cutoff is None:
                raise ValueError(
                    "MDL business_time_cutoff is required for tradability"
                )
            self._cutoff_milliseconds = parse_business_time(
                self.business_time_cutoff
            )
        if self.tradability_enabled and self.max_observation_age_seconds <= 0:
            raise ValueError(
                "tradability max_observation_age_seconds must be positive"
            )
        self.specs = (
            self._spec(".SH", "4.4", shanghai),
            self._spec(".SZ", "6.28", shenzhen),
        )

    @staticmethod
    def _spec(
        suffix: str, message: str, config: Mapping[str, object]
    ) -> MdlExchangeSpec:
        return MdlExchangeSpec(
            suffix=suffix,
            message=message,
            filename=str(config["filename"]),
            security_column=str(config["security_column"]),
            price_column=str(config["price_column"]),
            time_column=str(config["time_column"]),
            sequence_column=str(config["sequence_column"]),
            filters=dict(config.get("filters", {})),
            tradability=dict(config.get("tradability", {})),
        )

    @staticmethod
    def _optional_tradability_columns(spec: MdlExchangeSpec) -> set[str]:
        if not spec.tradability:
            return set()
        return {
            str(spec.tradability[key])
            for key in (
                "status_column",
                "local_time_column",
                "high_limit_column",
                "low_limit_column",
            )
            if spec.tradability.get(key)
        }

    @staticmethod
    def _optional_value(
        fields: list[str], indexes: Mapping[str, int], column: object
    ) -> Optional[str]:
        if not column or str(column) not in indexes:
            return None
        return fields[indexes[str(column)]].strip()

    def _scan_slice_phase(
        self,
        *,
        handle,
        path: Path,
        header: list[str],
        header_end: int,
        indexes: Mapping[str, int],
        snapshot_size: int,
        spec: MdlExchangeSpec,
        codes: set[str],
        start_milliseconds: int,
        end_milliseconds: int,
        time_cache: Dict[bytes, int],
    ) -> _SlicePhaseResult:
        if self.time_slice is None:
            raise RuntimeError("MDL sliced scan requires time_slice settings")
        scan_start = _locate_window_start(
            handle,
            header_end,
            snapshot_size,
            start_milliseconds,
            time_cache,
        )
        handle.seek(scan_start)
        stop_milliseconds = (
            end_milliseconds + self.time_slice.ordering_grace_milliseconds
        )
        latest: Dict[str, _SlicedPriceObservation] = {}
        rows_scanned = 0
        rows_in_window = 0
        matched_rows = 0
        out_of_order_rows = 0
        previous_time: Optional[int] = None
        first_time: Optional[int] = None
        last_time: Optional[int] = None
        scan_end = scan_start

        while handle.tell() < snapshot_size:
            row_start = handle.tell()
            line = handle.readline()
            row_end = handle.tell()
            if not line or row_end > snapshot_size:
                break
            scan_end = row_end
            row_time = _time_from_line(line, time_cache)
            if row_time is None:
                continue
            if previous_time is not None and row_time < previous_time:
                out_of_order_rows += 1
            previous_time = row_time
            if row_time >= stop_milliseconds:
                break
            rows_scanned += 1
            if not start_milliseconds <= row_time < end_milliseconds:
                continue
            rows_in_window += 1
            try:
                fields = next(csv.reader([line.decode(self.encoding)]))
            except (UnicodeDecodeError, csv.Error) as exc:
                raise ValueError(
                    "invalid MDL row at byte %d in %s" % (row_start, path)
                ) from exc
            if len(fields) < len(header):
                raise ValueError(
                    "short MDL row at byte %d in %s" % (row_start, path)
                )
            code = fields[indexes[spec.security_column]].strip().zfill(6)
            if code not in codes:
                continue
            if any(
                fields[indexes[column]].strip() != str(expected).strip()
                for column, expected in spec.filters.items()
            ):
                continue
            sequence_text = fields[indexes[spec.sequence_column]].strip()
            try:
                sequence = Decimal(sequence_text or "-1")
            except InvalidOperation:
                sequence = Decimal(-1)
            if not sequence.is_finite():
                sequence = Decimal(-1)
            update_time = fields[indexes[spec.time_column]].strip()
            observation = _SlicedPriceObservation(
                code=code,
                price=fields[indexes[spec.price_column]].strip(),
                update_time=update_time,
                time_milliseconds=row_time,
                sequence=sequence,
                row_offset=row_start,
                raw_status=self._optional_value(
                    fields, indexes, spec.tradability.get("status_column")
                ),
                local_time=self._optional_value(
                    fields, indexes, spec.tradability.get("local_time_column")
                ),
                high_limit_price=self._optional_value(
                    fields, indexes, spec.tradability.get("high_limit_column")
                ),
                low_limit_price=self._optional_value(
                    fields, indexes, spec.tradability.get("low_limit_column")
                ),
            )
            previous = latest.get(code)
            if previous is None or observation.ordering_key > previous.ordering_key:
                latest[code] = observation
            matched_rows += 1
            if first_time is None or row_time < first_time:
                first_time = row_time
            if last_time is None or row_time > last_time:
                last_time = row_time

        return _SlicePhaseResult(
            latest=latest,
            metadata={
                "window_start": _format_business_time(start_milliseconds),
                "window_end": _format_business_time(end_milliseconds),
                "scan_start_offset": int(scan_start),
                "scan_end_offset": int(scan_end),
                "bytes_scanned": int(max(0, scan_end - scan_start)),
                "rows_scanned": int(rows_scanned),
                "rows_in_window": int(rows_in_window),
                "matched_rows": int(matched_rows),
                "matched_symbols": int(len(latest)),
                "first_time_seen": (
                    _format_business_time(first_time)
                    if first_time is not None
                    else None
                ),
                "last_time_seen": (
                    _format_business_time(last_time)
                    if last_time is not None
                    else None
                ),
                "out_of_order_rows": int(out_of_order_rows),
            },
        )

    def _load_exchange_sliced(
        self,
        path: Path,
        codes: set[str],
        price_date: pd.Timestamp,
        spec: MdlExchangeSpec,
    ) -> tuple[pd.DataFrame, pd.DataFrame, Dict[str, object]]:
        if self.time_slice is None or self._cutoff_milliseconds is None:
            raise RuntimeError("MDL sliced load requires cutoff and time_slice")
        if not path.is_file():
            raise FileNotFoundError("MDL snapshot file does not exist: %s" % path)
        started = time.perf_counter()
        stat = path.stat()
        snapshot_size = int(stat.st_size)
        state_before = {
            "path": str(path.resolve()),
            "size": snapshot_size,
            "mtime_ns": int(stat.st_mtime_ns),
        }
        time_cache: Dict[bytes, int] = {}
        primary_start = (
            self._cutoff_milliseconds - self.time_slice.lookback_seconds * 1000
        )
        expanded_start = (
            self._cutoff_milliseconds
            - self.time_slice.expanded_lookback_seconds * 1000
        )

        with path.open("rb") as handle:
            header_line = handle.readline()
            header_end = handle.tell()
            if not header_line or header_end > snapshot_size:
                raise ValueError("MDL snapshot file is empty: %s" % path)
            try:
                header = next(csv.reader([header_line.decode(self.encoding)]))
            except (UnicodeDecodeError, csv.Error) as exc:
                raise ValueError("invalid MDL header: %s" % path) from exc
            required = {
                spec.security_column,
                spec.price_column,
                spec.time_column,
                spec.sequence_column,
                *spec.filters.keys(),
            }
            missing_columns = required.difference(header)
            if missing_columns:
                raise ValueError(
                    "MDL snapshot file is missing columns %s: %s"
                    % (sorted(missing_columns), path)
                )
            if header[0] != spec.time_column:
                raise ValueError(
                    "MDL time column must be first for sliced reading: %s" % path
                )
            optional_columns = self._optional_tradability_columns(spec)
            available_optional = optional_columns.intersection(header)
            indexes = {
                column: header.index(column)
                for column in required.union(available_optional)
            }
            primary = self._scan_slice_phase(
                handle=handle,
                path=path,
                header=header,
                header_end=header_end,
                indexes=indexes,
                snapshot_size=snapshot_size,
                spec=spec,
                codes=codes,
                start_milliseconds=primary_start,
                end_milliseconds=self._cutoff_milliseconds,
                time_cache=time_cache,
            )
            recent_missing = codes.difference(primary.latest)
            expanded: Optional[_SlicePhaseResult] = None
            if recent_missing and expanded_start < primary_start:
                expanded = self._scan_slice_phase(
                    handle=handle,
                    path=path,
                    header=header,
                    header_end=header_end,
                    indexes=indexes,
                    snapshot_size=snapshot_size,
                    spec=spec,
                    codes=recent_missing,
                    start_milliseconds=expanded_start,
                    end_milliseconds=primary_start,
                    time_cache=time_cache,
                )

        latest = dict(primary.latest)
        if expanded is not None:
            latest.update(expanded.latest)
        recovered = recent_missing.intersection(latest)
        still_missing = codes.difference(latest)
        records = [
            {
                "symbol": observation.code + spec.suffix,
                "price": observation.price,
                "price_timestamp": "%s %s"
                % (
                    pd.Timestamp(price_date).strftime("%Y%m%d"),
                    observation.update_time,
                ),
                "price_source": "mdl_backup:%s.%s"
                % (spec.message, spec.price_column),
            }
            for observation in sorted(latest.values(), key=lambda item: item.code)
        ]
        prices = pd.DataFrame.from_records(
            records,
            columns=["symbol", "price", "price_timestamp", "price_source"],
        )
        if len(prices):
            prices["price"] = pd.to_numeric(prices["price"], errors="coerce")
        observations = pd.DataFrame.from_records(
            [
                {
                    "symbol": observation.code + spec.suffix,
                    "update_time": observation.update_time,
                    "local_time": observation.local_time,
                    "source_sequence": str(observation.sequence),
                    "raw_trading_status": observation.raw_status,
                    "raw_last_price": observation.price,
                    "raw_high_limit_price": observation.high_limit_price,
                    "raw_low_limit_price": observation.low_limit_price,
                }
                for observation in sorted(
                    latest.values(), key=lambda item: item.code
                )
            ],
            columns=[
                "symbol",
                "update_time",
                "local_time",
                "source_sequence",
                "raw_trading_status",
                "raw_last_price",
                "raw_high_limit_price",
                "raw_low_limit_price",
            ],
        )

        phase_metadata = {"recent": primary.metadata}
        phases = [primary.metadata]
        if expanded is not None:
            phase_metadata["expanded"] = expanded.metadata
            phases.append(expanded.metadata)
        state_after = _path_state(path)
        first_times = [
            item["first_time_seen"]
            for item in phases
            if item["first_time_seen"] is not None
        ]
        last_times = [
            item["last_time_seen"]
            for item in phases
            if item["last_time_seen"] is not None
        ]
        metadata = {
            "message": spec.message,
            "read_strategy": "byte_time_slice",
            "requested_symbols": int(len(codes)),
            "window_start": _format_business_time(primary_start),
            "window_end": _format_business_time(self._cutoff_milliseconds),
            "expanded_window_start": _format_business_time(expanded_start),
            "expanded_window_end": _format_business_time(primary_start),
            "ordering_grace_milliseconds": int(
                self.time_slice.ordering_grace_milliseconds
            ),
            "snapshot_size": snapshot_size,
            "scan_start_offset": int(
                min(item["scan_start_offset"] for item in phases)
            ),
            "scan_end_offset": int(
                max(item["scan_end_offset"] for item in phases)
            ),
            "bytes_scanned": int(sum(item["bytes_scanned"] for item in phases)),
            "rows_scanned": int(sum(item["rows_scanned"] for item in phases)),
            "rows_in_window": int(sum(item["rows_in_window"] for item in phases)),
            "matched_rows": int(sum(item["matched_rows"] for item in phases)),
            "matched_symbols": int(len(latest)),
            "recent_window_missing_symbols": int(len(recent_missing)),
            "expanded_window_recovered_symbols": int(len(recovered)),
            "missing_after_expansion_symbols": int(len(still_missing)),
            "missing_symbol_sample": sorted(still_missing)[:20],
            "returned_symbols": int(len(prices)),
            "positive_prices": _positive_price_count(prices),
            "elapsed_seconds": float(time.perf_counter() - started),
            "first_time_seen": min(first_times) if first_times else None,
            "last_time_seen": max(last_times) if last_times else None,
            "out_of_order_rows": int(
                sum(item["out_of_order_rows"] for item in phases)
            ),
            "source_before_read": state_before,
            "source_after_read": state_after,
            "source_grew_during_read": bool(
                state_before["size"] != state_after["size"]
                or state_before["mtime_ns"] != state_after["mtime_ns"]
            ),
            "filters": dict(spec.filters),
            "tradability_optional_columns_missing": sorted(
                self._optional_tradability_columns(spec).difference(header)
            ),
            "business_time_cutoff": self.business_time_cutoff,
            "phases": phase_metadata,
        }
        return prices, observations, metadata

    def _load_exchange(
        self,
        path: Path,
        codes: set[str],
        price_date: pd.Timestamp,
        spec: MdlExchangeSpec,
    ) -> tuple[pd.DataFrame, pd.DataFrame, Dict[str, object]]:
        if not path.is_file():
            raise FileNotFoundError("MDL snapshot file does not exist: %s" % path)
        state_before = _path_state(path)
        with path.open("r", encoding=self.encoding, newline="") as handle:
            try:
                header = next(csv.reader(handle))
            except (StopIteration, csv.Error, UnicodeDecodeError) as exc:
                raise ValueError("invalid MDL header: %s" % path) from exc
        required = {
            spec.security_column,
            spec.price_column,
            spec.time_column,
            spec.sequence_column,
            *spec.filters.keys(),
        }
        missing_columns = required.difference(header)
        if missing_columns:
            raise ValueError(
                "MDL snapshot file is missing columns %s: %s"
                % (sorted(missing_columns), path)
            )
        optional_columns = self._optional_tradability_columns(spec)
        available_optional = optional_columns.intersection(header)
        usecols = required.union(available_optional)
        dtype = {column: "string" for column in usecols}
        latest = pd.DataFrame()
        rows_read = 0
        matched_rows = 0
        rows_after_cutoff = 0
        reader = pd.read_csv(
            path,
            usecols=list(usecols),
            dtype=dtype,
            chunksize=self.chunk_rows,
            encoding=self.encoding,
            index_col=False,
            on_bad_lines="error",
            low_memory=False,
        )
        for chunk in reader:
            rows_read += len(chunk)
            code = chunk[spec.security_column].astype("string").str.strip().str.zfill(6)
            keep = code.isin(codes)
            if self._cutoff_delta is not None:
                business_time = pd.to_timedelta(
                    chunk[spec.time_column].astype(str).str.strip(), errors="coerce"
                )
                after_cutoff = business_time.gt(self._cutoff_delta)
                rows_after_cutoff += int((keep & after_cutoff.fillna(True)).sum())
                keep &= business_time.notna() & ~after_cutoff
            for column, expected in spec.filters.items():
                values = chunk[column].astype("string").str.strip()
                keep &= values.eq(str(expected).strip())
            matched = chunk.loc[keep].copy()
            if len(matched) == 0:
                continue
            matched_rows += len(matched)
            matched[spec.security_column] = code.loc[keep]
            matched["_business_time"] = (
                matched[spec.time_column].astype(str).str.strip()
            )
            matched["_source_sequence"] = pd.to_numeric(
                matched[spec.sequence_column], errors="coerce"
            ).fillna(-1)
            latest = pd.concat([latest, matched], ignore_index=True)
            latest = latest.sort_values(
                [spec.security_column, "_business_time", "_source_sequence"],
                kind="mergesort",
            ).drop_duplicates(spec.security_column, keep="last")

        state_after = _path_state(path)
        if len(latest):
            latest["symbol"] = latest[spec.security_column] + spec.suffix
            latest["price"] = pd.to_numeric(
                latest[spec.price_column], errors="coerce"
            )
            latest["price_timestamp"] = (
                pd.Timestamp(price_date).strftime("%Y%m%d")
                + " "
                + latest[spec.time_column].astype(str).str.strip()
            )
            latest["price_source"] = "mdl_backup:%s.%s" % (
                spec.message,
                spec.price_column,
            )
            prices = latest[
                ["symbol", "price", "price_timestamp", "price_source"]
            ].copy()
        else:
            prices = pd.DataFrame(
                columns=["symbol", "price", "price_timestamp", "price_source"]
            )
        observation_records = []
        for row in latest.itertuples(index=False):
            values = row._asdict()

            def optional(column: object) -> Optional[str]:
                if not column or str(column) not in values:
                    return None
                value = values[str(column)]
                return None if pd.isna(value) else str(value).strip()

            observation_records.append(
                {
                    "symbol": str(values[spec.security_column]) + spec.suffix,
                    "update_time": str(values[spec.time_column]).strip(),
                    "local_time": optional(
                        spec.tradability.get("local_time_column")
                    ),
                    "source_sequence": str(
                        values[spec.sequence_column]
                    ).strip(),
                    "raw_trading_status": optional(
                        spec.tradability.get("status_column")
                    ),
                    "raw_last_price": str(
                        values[spec.price_column]
                    ).strip(),
                    "raw_high_limit_price": optional(
                        spec.tradability.get("high_limit_column")
                    ),
                    "raw_low_limit_price": optional(
                        spec.tradability.get("low_limit_column")
                    ),
                }
            )
        observations = pd.DataFrame.from_records(
            observation_records,
            columns=[
                "symbol",
                "update_time",
                "local_time",
                "source_sequence",
                "raw_trading_status",
                "raw_last_price",
                "raw_high_limit_price",
                "raw_low_limit_price",
            ],
        )
        metadata = {
            "message": spec.message,
            "read_strategy": "full_csv_chunks",
            "requested_symbols": int(len(codes)),
            "rows_read": int(rows_read),
            "matched_rows": int(matched_rows),
            "requested_rows_after_cutoff": int(rows_after_cutoff),
            "returned_symbols": int(len(prices)),
            "positive_prices": _positive_price_count(prices),
            "source_before_read": state_before,
            "source_after_read": state_after,
            "source_grew_during_read": bool(
                state_before["size"] != state_after["size"]
                or state_before["mtime_ns"] != state_after["mtime_ns"]
            ),
            "filters": dict(spec.filters),
            "tradability_optional_columns_missing": sorted(
                optional_columns.difference(header)
            ),
            "business_time_cutoff": self.business_time_cutoff,
        }
        return prices, observations, metadata

    @staticmethod
    def _positive_decimal(value: object) -> Optional[Decimal]:
        if value is None or pd.isna(value):
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = Decimal(text)
        except InvalidOperation:
            return None
        if not parsed.is_finite() or parsed <= 0:
            return None
        return parsed

    def _load_static_limits(
        self,
        *,
        day_root: Path,
        spec: MdlExchangeSpec,
        codes: set[str],
    ) -> tuple[Dict[str, tuple[Optional[str], Optional[str]]], Dict[str, object]]:
        settings = spec.tradability.get("static_limits")
        if not isinstance(settings, Mapping):
            return {}, {"status": "not_configured"}
        path = day_root / str(settings.get("filename", ""))
        metadata: Dict[str, object] = {
            "status": "unavailable",
            "path": str(path.resolve()),
            "requested_symbols": int(len(codes)),
        }
        if not path.is_file():
            metadata["reason"] = "file_missing"
            return {}, metadata
        try:
            encoding = str(settings.get("encoding", self.encoding))
            with path.open("r", encoding=encoding, newline="") as handle:
                header = next(csv.reader(handle))
            security_column = str(settings["security_column"])
            high_column = str(settings["high_limit_column"])
            low_column = str(settings["low_limit_column"])
            time_column = str(settings["time_column"])
            sequence_column = str(settings["sequence_column"])
            filters = settings.get("filters", {})
            if not isinstance(filters, Mapping):
                raise ValueError("static limit filters must be an object")
            required = {
                security_column,
                high_column,
                low_column,
                time_column,
                sequence_column,
                *[str(column) for column in filters],
            }
            missing = required.difference(header)
            if missing:
                raise ValueError("missing columns: %s" % sorted(missing))
            latest = pd.DataFrame()
            rows_read = 0
            matched_rows = 0
            for chunk in pd.read_csv(
                path,
                usecols=list(required),
                dtype={column: "string" for column in required},
                chunksize=self.chunk_rows,
                encoding=encoding,
                index_col=False,
                on_bad_lines="error",
                low_memory=False,
            ):
                rows_read += len(chunk)
                code = (
                    chunk[security_column]
                    .astype("string")
                    .str.strip()
                    .str.zfill(6)
                )
                keep = code.isin(codes)
                for column, expected in filters.items():
                    values = chunk[str(column)].astype("string").str.strip()
                    allowed = (
                        [str(item).strip() for item in expected]
                        if isinstance(expected, list)
                        else [str(expected).strip()]
                    )
                    keep &= values.isin(allowed)
                matched = chunk.loc[keep].copy()
                if not len(matched):
                    continue
                matched_rows += len(matched)
                matched[security_column] = code.loc[keep]
                matched["_business_time"] = (
                    matched[time_column].astype("string").str.strip()
                )
                matched["_source_sequence"] = pd.to_numeric(
                    matched[sequence_column], errors="coerce"
                ).fillna(-1)
                latest = pd.concat([latest, matched], ignore_index=True)
                latest = latest.sort_values(
                    [security_column, "_business_time", "_source_sequence"],
                    kind="mergesort",
                ).drop_duplicates(security_column, keep="last")
            result = {
                str(row[security_column]): (
                    None if pd.isna(row[high_column]) else str(row[high_column]).strip(),
                    None if pd.isna(row[low_column]) else str(row[low_column]).strip(),
                )
                for _, row in latest.iterrows()
            }
            metadata.update(
                {
                    "status": "loaded",
                    "source": _path_state(path),
                    "rows_read": int(rows_read),
                    "matched_rows": int(matched_rows),
                    "returned_symbols": int(len(result)),
                    "missing_symbols": int(len(codes.difference(result))),
                    "missing_symbol_sample": sorted(codes.difference(result))[:20],
                    "filters": {
                        str(column): list(value) if isinstance(value, list) else value
                        for column, value in filters.items()
                    },
                }
            )
            return result, metadata
        except (
            KeyError,
            OSError,
            UnicodeError,
            csv.Error,
            StopIteration,
            ValueError,
        ) as exc:
            metadata["reason"] = "%s: %s" % (type(exc).__name__, exc)
            return {}, metadata

    def _classify_tradability(
        self,
        *,
        wanted: set[str],
        observations: pd.DataFrame,
        static_limits: Mapping[str, tuple[Optional[str], Optional[str]]],
        price_date: pd.Timestamp,
    ) -> tuple[pd.DataFrame, Dict[str, object]]:
        columns = [
            "symbol",
            "observation_timestamp",
            "observation_age_seconds",
            "update_time",
            "local_time",
            "source_sequence",
            "raw_trading_status",
            "raw_last_price",
            "raw_high_limit_price",
            "raw_low_limit_price",
            "status_quality",
            "tradability_state",
            "tradability_reason",
            "missing_fields",
            "buy_allowed",
            "sell_allowed",
        ]
        if not self.tradability_enabled:
            return pd.DataFrame(columns=columns), {
                "enabled": False,
                "warnings": [],
            }
        if self._cutoff_milliseconds is None:
            raise RuntimeError("tradability cutoff was not initialized")
        by_symbol = (
            observations.set_index("symbol").to_dict("index")
            if len(observations)
            else {}
        )
        date_text = pd.Timestamp(price_date).strftime("%Y%m%d")
        records = []
        partial_symbols = []
        restricted_details = []
        for symbol in sorted(wanted):
            observation = by_symbol.get(symbol)
            record: Dict[str, object] = {
                "symbol": symbol,
                "observation_timestamp": None,
                "observation_age_seconds": None,
                "update_time": None,
                "local_time": None,
                "source_sequence": None,
                "raw_trading_status": None,
                "raw_last_price": None,
                "raw_high_limit_price": None,
                "raw_low_limit_price": None,
                "status_quality": "MISSING",
                "tradability_state": "UNKNOWN",
                "tradability_reason": "dynamic_observation_missing",
                "missing_fields": [],
                "buy_allowed": True,
                "sell_allowed": True,
            }
            if not symbol.endswith((".SH", ".SZ")):
                record["status_quality"] = "UNSUPPORTED"
                record["tradability_reason"] = "unsupported_exchange"
                partial_symbols.append(symbol)
                records.append(record)
                continue
            if observation is None:
                partial_symbols.append(symbol)
                records.append(record)
                continue
            for key in (
                "update_time",
                "local_time",
                "source_sequence",
                "raw_trading_status",
                "raw_last_price",
                "raw_high_limit_price",
                "raw_low_limit_price",
            ):
                value = observation.get(key)
                record[key] = None if pd.isna(value) else value
            if symbol.endswith(".SH"):
                code = symbol.split(".", 1)[0]
                static_high, static_low = static_limits.get(code, (None, None))
                record["raw_high_limit_price"] = static_high
                record["raw_low_limit_price"] = static_low
            update_time = str(record["update_time"] or "").strip()
            try:
                update_milliseconds = parse_business_time(update_time)
            except ValueError:
                record["status_quality"] = "INVALID"
                record["tradability_reason"] = "invalid_observation_time"
                partial_symbols.append(symbol)
                records.append(record)
                continue
            age_seconds = (
                self._cutoff_milliseconds - update_milliseconds
            ) / 1000.0
            record["observation_timestamp"] = "%s %s" % (
                date_text,
                update_time,
            )
            record["observation_age_seconds"] = age_seconds
            if age_seconds < 0:
                record["status_quality"] = "INVALID"
                record["tradability_reason"] = "observation_after_cutoff"
                partial_symbols.append(symbol)
                records.append(record)
                continue
            if age_seconds > self.max_observation_age_seconds:
                record["status_quality"] = "STALE"
                record["tradability_reason"] = "observation_stale"
                partial_symbols.append(symbol)
                records.append(record)
                continue

            raw_status = str(record["raw_trading_status"] or "").strip()
            if symbol.endswith(".SH"):
                halted = raw_status == "SUSP"
            else:
                halted = raw_status == "H0" or (
                    len(raw_status) >= 2 and raw_status[1] == "1"
                )
            last_price = self._positive_decimal(record["raw_last_price"])
            high_limit = self._positive_decimal(record["raw_high_limit_price"])
            low_limit = self._positive_decimal(record["raw_low_limit_price"])
            missing_fields = [
                name
                for name, value in (
                    ("trading_status", raw_status or None),
                    ("last_price", last_price),
                    ("high_limit_price", high_limit),
                    ("low_limit_price", low_limit),
                )
                if value is None
            ]
            record["missing_fields"] = missing_fields
            at_limit_up = (
                last_price is not None
                and high_limit is not None
                and last_price == high_limit
            )
            at_limit_down = (
                last_price is not None
                and low_limit is not None
                and last_price == low_limit
            )
            record["status_quality"] = "FRESH"
            if halted:
                record.update(
                    {
                        "tradability_state": "HALTED",
                        "tradability_reason": "dynamic_halt_status",
                        "buy_allowed": False,
                        "sell_allowed": False,
                    }
                )
            elif at_limit_up and at_limit_down:
                record.update(
                    {
                        "status_quality": "CONTRADICTORY",
                        "tradability_state": "CONTRADICTORY",
                        "tradability_reason": "simultaneous_upper_and_lower_limit",
                        "buy_allowed": False,
                        "sell_allowed": False,
                    }
                )
            elif at_limit_up:
                record.update(
                    {
                        "tradability_state": "LIMIT_UP",
                        "tradability_reason": "last_price_equals_high_limit",
                        "buy_allowed": False,
                        "sell_allowed": False,
                    }
                )
            elif at_limit_down:
                record.update(
                    {
                        "tradability_state": "LIMIT_DOWN",
                        "tradability_reason": "last_price_equals_low_limit",
                        "buy_allowed": False,
                        "sell_allowed": True,
                    }
                )
            elif not raw_status or any(
                value is None for value in (last_price, high_limit, low_limit)
            ):
                record["status_quality"] = "PARTIAL"
                record["tradability_reason"] = "required_state_field_missing"
            else:
                record["tradability_state"] = "NORMAL"
                record["tradability_reason"] = "fresh_normal_state"
            if missing_fields:
                if record["status_quality"] == "FRESH":
                    record["status_quality"] = "PARTIAL"
                partial_symbols.append(symbol)
            if not bool(record["buy_allowed"]) or not bool(record["sell_allowed"]):
                restricted_details.append(
                    {
                        "symbol": symbol,
                        "tradability_state": record["tradability_state"],
                        "tradability_reason": record["tradability_reason"],
                        "buy_allowed": bool(record["buy_allowed"]),
                        "sell_allowed": bool(record["sell_allowed"]),
                        "observation_timestamp": record["observation_timestamp"],
                        "observation_age_seconds": age_seconds,
                        "missing_fields": list(missing_fields),
                    }
                )
            records.append(record)
        result = pd.DataFrame.from_records(records, columns=columns)
        counts = (
            result["tradability_state"].value_counts(dropna=False).to_dict()
            if len(result)
            else {}
        )
        warnings = []
        if partial_symbols:
            warnings.append(
                "tradability_data_partial: encountered partial/stale market-state "
                "data for %d symbols; unavailable per-field constraints were "
                "skipped; sample=%s"
                % (len(partial_symbols), sorted(partial_symbols)[:20])
            )
        contradictory = result.loc[
            result["tradability_state"].eq("CONTRADICTORY"), "symbol"
        ].tolist()
        if contradictory:
            warnings.append(
                "tradability_data_contradictory: froze both sides for %d symbols; "
                "sample=%s" % (len(contradictory), contradictory[:20])
            )
        partial_symbol_set = set(partial_symbols)
        partial_details = [
            {
                "symbol": str(record["symbol"]),
                "status_quality": str(record["status_quality"]),
                "tradability_reason": str(record["tradability_reason"]),
                "observation_timestamp": record["observation_timestamp"],
                "observation_age_seconds": record[
                    "observation_age_seconds"
                ],
                "raw_trading_status": record["raw_trading_status"],
                "missing_fields": list(record["missing_fields"]),
            }
            for record in records
            if record["symbol"] in partial_symbol_set
        ]
        return result, {
            "enabled": True,
            "policy": dict(self.tradability_policy),
            "max_observation_age_seconds": self.max_observation_age_seconds,
            "requested_symbols": int(len(wanted)),
            "classified_symbols": int(len(result)),
            "state_counts": {str(key): int(value) for key, value in counts.items()},
            "restricted_symbol_count": int(len(restricted_details)),
            "restricted_symbols": restricted_details,
            "partial_symbol_count": int(len(partial_symbols)),
            "partial_symbol_sample": sorted(partial_symbols)[:20],
            "partial_symbol_details": partial_details[:20],
            "warnings": warnings,
        }

    def load_prices(
        self, symbols: Iterable[str], price_date: pd.Timestamp
    ) -> PriceLoadResult:
        wanted = {str(symbol).strip().upper() for symbol in symbols}
        day_root = self.backup_root / pd.Timestamp(price_date).strftime("%Y%m%d")
        frames = []
        observation_frames = []
        sources: Dict[str, object] = {}
        selected = []
        for spec in self.specs:
            codes = {
                symbol.split(".", 1)[0]
                for symbol in wanted
                if symbol.endswith(spec.suffix)
            }
            if not codes:
                continue
            selected.append((spec, codes))

        def load_exchange(item):
            spec, codes = item
            loader = (
                self._load_exchange_sliced
                if self.time_slice is not None
                else self._load_exchange
            )
            path = day_root / spec.filename
            try:
                result = loader(path, codes, price_date, spec)
            except (OSError, UnicodeError, csv.Error, ValueError) as exc:
                if self.strict_dynamic_files:
                    raise
                result = (
                    pd.DataFrame(
                        columns=[
                            "symbol",
                            "price",
                            "price_timestamp",
                            "price_source",
                        ]
                    ),
                    pd.DataFrame(
                        columns=[
                            "symbol",
                            "update_time",
                            "local_time",
                            "source_sequence",
                            "raw_trading_status",
                            "raw_last_price",
                            "raw_high_limit_price",
                            "raw_low_limit_price",
                        ]
                    ),
                    {
                        "message": spec.message,
                        "status": "unavailable",
                        "path": str(path.resolve()),
                        "reason": "%s: %s" % (type(exc).__name__, exc),
                        "requested_symbols": int(len(codes)),
                    },
                )
            return spec, result

        if self.time_slice is not None and len(selected) > 1:
            with ThreadPoolExecutor(max_workers=min(2, len(selected))) as executor:
                loaded = list(executor.map(load_exchange, selected))
        else:
            loaded = [load_exchange(item) for item in selected]
        static_limits: Dict[str, tuple[Optional[str], Optional[str]]] = {}
        for spec, (frame, observations, metadata) in loaded:
            if len(frame):
                frames.append(frame)
            if len(observations):
                observation_frames.append(observations)
            sources[spec.message] = metadata
            if self.tradability_enabled and spec.suffix == ".SH":
                codes = {
                    symbol.split(".", 1)[0]
                    for symbol in wanted
                    if symbol.endswith(spec.suffix)
                }
                static_limits, static_metadata = self._load_static_limits(
                    day_root=day_root,
                    spec=spec,
                    codes=codes,
                )
                sources["4.23"] = static_metadata
        prices = (
            pd.concat(frames, ignore_index=True)
            if frames
            else pd.DataFrame(
                columns=["symbol", "price", "price_timestamp", "price_source"]
            )
        )
        if prices["symbol"].duplicated().any():
            duplicates = (
                prices.loc[prices["symbol"].duplicated(keep=False), "symbol"]
                .unique()
                .tolist()
            )
            raise ValueError("duplicate MDL price symbols: %s" % duplicates[:10])
        observations = (
            pd.concat(observation_frames, ignore_index=True)
            if observation_frames
            else pd.DataFrame(
                columns=[
                    "symbol",
                    "update_time",
                    "local_time",
                    "source_sequence",
                    "raw_trading_status",
                    "raw_last_price",
                    "raw_high_limit_price",
                    "raw_low_limit_price",
                ]
            )
        )
        tradability, tradability_metadata = self._classify_tradability(
            wanted=wanted,
            observations=observations,
            static_limits=static_limits,
            price_date=price_date,
        )
        metadata = {
            "provider": "mdl_backup",
            "price_date": pd.Timestamp(price_date).strftime("%Y%m%d"),
            "backup_day_root": str(day_root.resolve()),
            "requested_symbols": int(len(wanted)),
            "returned_symbols": int(len(prices)),
            "positive_prices": _positive_price_count(prices),
            "sources": sources,
            "business_time_cutoff": self.business_time_cutoff,
            "read_strategy": (
                "byte_time_slice"
                if self.time_slice is not None
                else "full_csv_chunks"
            ),
            "time_slice": (
                {
                    "lookback_seconds": self.time_slice.lookback_seconds,
                    "expanded_lookback_seconds": (
                        self.time_slice.expanded_lookback_seconds
                    ),
                    "ordering_grace_milliseconds": (
                        self.time_slice.ordering_grace_milliseconds
                    ),
                }
                if self.time_slice is not None
                else None
            ),
            "missing_symbols": int(len(wanted.difference(prices["symbol"]))),
            "missing_symbol_sample": sorted(
                wanted.difference(prices["symbol"])
            )[:20],
            "tradability": tradability_metadata,
        }
        return PriceLoadResult(
            prices=prices,
            metadata=metadata,
            tradability=tradability if self.tradability_enabled else None,
        )


class RealtimePriceProviderPlaceholder(PriceProvider):
    """Integration point for a future direct realtime quote client."""

    def load_prices(
        self, symbols: Iterable[str], price_date: pd.Timestamp
    ) -> PriceLoadResult:
        raise NotImplementedError(
            "realtime price provider is not connected; implement "
            "PriceProvider.load_prices(symbols, price_date) or use current/mdl_backup"
        )


def apply_reference_fallback(
    current: PriceLoadResult,
    reference: PriceLoadResult,
    enabled: bool,
) -> PriceLoadResult:
    columns = ["symbol", "price", "price_timestamp", "price_source"]
    current_frame = current.prices[columns].copy()
    reference_frame = reference.prices[columns].copy()
    if not enabled:
        metadata = dict(current.metadata)
        metadata["reference_fallback_enabled"] = False
        metadata["reference_fallback_symbols"] = 0
        return PriceLoadResult(
            current_frame, metadata, tradability=current.tradability
        )

    merged = reference_frame.merge(
        current_frame,
        on="symbol",
        how="outer",
        suffixes=("_reference", "_current"),
        validate="one_to_one",
    )
    current_price = pd.to_numeric(merged["price_current"], errors="coerce")
    merged["price_current"] = current_price
    use_current = current_price.gt(0) & np.isfinite(current_price)
    result = pd.DataFrame({"symbol": merged["symbol"]})
    for column in ("price", "price_timestamp", "price_source"):
        result[column] = merged["%s_current" % column].where(
            use_current, merged["%s_reference" % column]
        )
    metadata = dict(current.metadata)
    metadata["reference_fallback_enabled"] = True
    metadata["current_price_symbols"] = int(use_current.sum())
    metadata["reference_fallback_symbols"] = int((~use_current).sum())
    metadata["reference_provider"] = reference.metadata
    return PriceLoadResult(
        result[columns], metadata, tradability=current.tradability
    )
