from __future__ import annotations

import csv
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple

from .timing_position import (
    MDL_PREVIOUS_CLOSE_REQUIRED,
    REFERENCE_PRICE_POLICIES,
    REFERENCE_SIGNAL_CLOSE_REQUIRED,
    REFERENCE_SIGNAL_CLOSE_WITH_MDL_FALLBACK,
    QuoteObservation,
    SecurityReference,
)


SEARCH_REMAINDER_BYTES = 4 * 1024 * 1024
SEARCH_BACKTRACK_BYTES = 8 * 1024 * 1024
ORDERING_GRACE_MILLISECONDS = 5_000


def parse_business_time(value: str) -> int:
    fields = str(value).strip().split(":")
    if len(fields) != 3:
        raise ValueError("invalid business time: %s" % value)
    try:
        hour = int(fields[0])
        minute = int(fields[1])
        seconds = Decimal(fields[2])
    except (ValueError, InvalidOperation) as exc:
        raise ValueError("invalid business time: %s" % value) from exc
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("invalid business time: %s" % value)
    if not Decimal(0) <= seconds < Decimal(60):
        raise ValueError("invalid business time: %s" % value)
    milliseconds = seconds * Decimal(1000)
    if milliseconds != milliseconds.to_integral_value():
        raise ValueError("business time supports milliseconds only: %s" % value)
    return ((hour * 60 + minute) * 60 * 1000) + int(milliseconds)


@dataclass(frozen=True)
class MdlExchangeSpec:
    exchange: str
    suffix: str
    filename: str
    security_column: str
    price_column: str
    previous_close_column: str
    time_column: str
    sequence_column: str
    filters: Mapping[str, str]


@dataclass(frozen=True)
class MinuteWindow:
    start: str
    end: str

    @property
    def start_milliseconds(self) -> int:
        return parse_business_time(self.start)

    @property
    def end_milliseconds(self) -> int:
        return parse_business_time(self.end)

    def validate(self) -> None:
        if self.end_milliseconds <= self.start_milliseconds:
            raise ValueError("minute window end must follow its start")
        if self.end_milliseconds - self.start_milliseconds != 60_000:
            raise ValueError("timing sample window must be exactly one minute")


@dataclass(frozen=True)
class ExchangeSampleMetadata:
    exchange: str
    path: str
    snapshot_size: int
    snapshot_mtime_ns: int
    scan_start_offset: int
    scan_end_offset: int
    rows_scanned: int
    rows_in_window: int
    matched_rows: int
    matched_symbols: int
    first_time_seen: Optional[str]
    last_time_seen: Optional[str]
    out_of_order_rows: int
    rejected_last_price_rows: int
    rejected_last_price_symbols: Tuple[str, ...]


@dataclass(frozen=True)
class MinuteSampleResult:
    observations: Mapping[str, Tuple[QuoteObservation, ...]]
    sources: Tuple[ExchangeSampleMetadata, ...]


def load_mdl_configuration(
    config_path: Path,
    backup_root_override: Optional[Path] = None,
) -> Tuple[Path, Tuple[MdlExchangeSpec, ...], str]:
    config_path = Path(config_path)
    if not config_path.is_file():
        raise FileNotFoundError("position config does not exist: %s" % config_path)
    with config_path.open("r", encoding="utf-8") as handle:
        config = json.load(handle)
    try:
        current = config["price"]["current"]
        encoding = str(current["encoding"])
    except (KeyError, TypeError) as exc:
        raise ValueError("position config has no price.current MDL settings") from exc
    if current.get("provider") != "mdl_backup":
        raise ValueError("price.current.provider must be mdl_backup")
    root = (
        Path(backup_root_override)
        if backup_root_override is not None
        else Path(str(current["backup_root"])).expanduser()
    )
    if not root.is_absolute():
        root = config_path.resolve().parents[1] / root

    specs = []
    for exchange, suffix, key in (
        ("SH", ".SH", "shanghai"),
        ("SZ", ".SZ", "shenzhen"),
    ):
        try:
            item = current[key]
            filters = {
                str(column): str(value).strip()
                for column, value in dict(item.get("filters", {})).items()
            }
            specs.append(
                MdlExchangeSpec(
                    exchange=exchange,
                    suffix=suffix,
                    filename=str(item["filename"]),
                    security_column=str(item["security_column"]),
                    price_column=str(item["price_column"]),
                    previous_close_column=str(
                        item.get("previous_close_column", "PreCloPrice")
                    ),
                    time_column=str(item["time_column"]),
                    sequence_column=str(item["sequence_column"]),
                    filters=filters,
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid price.current.%s settings" % key) from exc
    return root, tuple(specs), encoding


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
) -> Optional[Tuple[int, int, int]]:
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
    while high - low > SEARCH_REMAINDER_BYTES:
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
    approximate = max(header_end, low - SEARCH_BACKTRACK_BYTES)
    handle.seek(approximate)
    if approximate > header_end:
        handle.readline()
    return handle.tell()


def _parse_decimal(value: str, label: str) -> Decimal:
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid %s: %s" % (label, value)) from exc
    if not result.is_finite():
        raise ValueError("invalid %s: %s" % (label, value))
    return result


def _parse_optional_decimal(value: str, label: str) -> Optional[Decimal]:
    text = str(value).strip()
    if text.lower() in {"", "nan", "na", "n/a", "null", "none"}:
        return None
    return _parse_decimal(text, label)


def _sample_exchange(
    path: Path,
    spec: MdlExchangeSpec,
    wanted_codes: Mapping[str, bool],
    window: MinuteWindow,
    encoding: str,
) -> Tuple[Dict[str, Tuple[QuoteObservation, ...]], ExchangeSampleMetadata]:
    if not path.is_file():
        raise FileNotFoundError("MDL quote file does not exist: %s" % path)
    stat = path.stat()
    snapshot_size = int(stat.st_size)
    time_cache: Dict[bytes, int] = {}
    observations: Dict[str, Dict[int, QuoteObservation]] = {}

    with path.open("rb") as handle:
        header_line = handle.readline()
        header_end = handle.tell()
        if not header_line:
            raise ValueError("MDL quote file is empty: %s" % path)
        try:
            header = next(csv.reader([header_line.decode(encoding)]))
        except (UnicodeDecodeError, csv.Error) as exc:
            raise ValueError("invalid MDL header: %s" % path) from exc
        required = {
            spec.security_column,
            spec.price_column,
            spec.time_column,
            spec.sequence_column,
            *spec.filters.keys(),
        }
        if any(wanted_codes.values()):
            required.add(spec.previous_close_column)
        missing = required.difference(header)
        if missing:
            raise ValueError(
                "MDL quote file is missing columns %s: %s" % (sorted(missing), path)
            )
        if header[0] != spec.time_column:
            raise ValueError(
                "MDL time column must be first for indexed minute sampling: %s"
                % path
            )
        indexes = {column: header.index(column) for column in required}
        scan_start = _locate_window_start(
            handle,
            header_end,
            snapshot_size,
            window.start_milliseconds,
            time_cache,
        )
        handle.seek(scan_start)

        rows_scanned = 0
        rows_in_window = 0
        matched_rows = 0
        rejected_last_price_rows = 0
        rejected_last_price_symbols = set()
        out_of_order_rows = 0
        previous_time: Optional[int] = None
        first_time_seen: Optional[str] = None
        last_time_seen: Optional[str] = None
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
            if row_time >= window.end_milliseconds + ORDERING_GRACE_MILLISECONDS:
                break
            rows_scanned += 1
            if not window.start_milliseconds <= row_time < window.end_milliseconds:
                continue
            rows_in_window += 1
            try:
                fields = next(csv.reader([line.decode(encoding)]))
            except (UnicodeDecodeError, csv.Error) as exc:
                raise ValueError(
                    "invalid MDL row at byte %d in %s" % (row_start, path)
                ) from exc
            if len(fields) < len(header):
                raise ValueError(
                    "short MDL row at byte %d in %s" % (row_start, path)
                )
            code = fields[indexes[spec.security_column]].strip().zfill(6)
            if code not in wanted_codes:
                continue
            if any(
                fields[indexes[column]].strip() != expected
                for column, expected in spec.filters.items()
            ):
                continue
            update_time = fields[indexes[spec.time_column]].strip()
            symbol = code + spec.suffix
            try:
                last_price = _parse_decimal(
                    fields[indexes[spec.price_column]], "%s LastPrice" % code
                )
            except ValueError:
                observations.setdefault(symbol, {})
                rejected_last_price_rows += 1
                rejected_last_price_symbols.add(symbol)
                continue
            try:
                sequence = int(
                    Decimal(fields[indexes[spec.sequence_column]].strip() or "-1")
                )
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(
                    "invalid sequence for %s at byte %d in %s"
                    % (code, row_start, path)
                ) from exc
            observation = QuoteObservation(
                symbol=symbol,
                update_time=update_time,
                time_milliseconds=row_time,
                sequence=sequence,
                last_price=last_price,
                previous_close=(
                    _parse_optional_decimal(
                        fields[indexes[spec.previous_close_column]],
                        "%s previous close" % code,
                    )
                    if wanted_codes[code]
                    else None
                ),
            )
            by_time = observations.setdefault(observation.symbol, {})
            existing = by_time.get(row_time)
            if existing is None or observation.sequence > existing.sequence:
                by_time[row_time] = observation
            matched_rows += 1
            if first_time_seen is None or update_time < first_time_seen:
                first_time_seen = update_time
            if last_time_seen is None or update_time > last_time_seen:
                last_time_seen = update_time

    flattened = {
        symbol: tuple(by_time[key] for key in sorted(by_time))
        for symbol, by_time in observations.items()
    }
    metadata = ExchangeSampleMetadata(
        exchange=spec.exchange,
        path=str(path.resolve()),
        snapshot_size=snapshot_size,
        snapshot_mtime_ns=int(stat.st_mtime_ns),
        scan_start_offset=scan_start,
        scan_end_offset=scan_end,
        rows_scanned=rows_scanned,
        rows_in_window=rows_in_window,
        matched_rows=matched_rows,
        matched_symbols=sum(bool(series) for series in flattened.values()),
        first_time_seen=first_time_seen,
        last_time_seen=last_time_seen,
        out_of_order_rows=out_of_order_rows,
        rejected_last_price_rows=rejected_last_price_rows,
        rejected_last_price_symbols=tuple(sorted(rejected_last_price_symbols)),
    )
    return flattened, metadata


def sample_mdl_minute(
    *,
    references: Sequence[SecurityReference],
    trade_date: str,
    backup_root: Path,
    specs: Sequence[MdlExchangeSpec],
    window: MinuteWindow,
    encoding: str = "utf-8",
    reference_price_policy: str = REFERENCE_SIGNAL_CLOSE_WITH_MDL_FALLBACK,
) -> MinuteSampleResult:
    window.validate()
    date_text = str(trade_date).replace("-", "")
    if len(date_text) != 8 or not date_text.isdigit():
        raise ValueError("trade_date must be YYYYMMDD")
    if reference_price_policy not in REFERENCE_PRICE_POLICIES:
        raise ValueError(
            "unsupported reference_price_policy: %s" % reference_price_policy
        )
    day_root = Path(backup_root) / date_text

    def needs_mdl_previous_close(reference: SecurityReference) -> bool:
        if reference_price_policy == MDL_PREVIOUS_CLOSE_REQUIRED:
            return True
        if reference_price_policy == REFERENCE_SIGNAL_CLOSE_REQUIRED:
            return False
        return reference.close_price is None

    wanted_by_exchange = {
        exchange: {
            item.code: needs_mdl_previous_close(item)
            for item in references
            if item.exchange == exchange
        }
        for exchange in {item.exchange for item in references}
    }
    selected_specs = [
        spec for spec in specs if wanted_by_exchange.get(spec.exchange)
    ]
    configured_exchanges = {spec.exchange for spec in selected_specs}
    missing_exchanges = set(wanted_by_exchange).difference(configured_exchanges)
    if missing_exchanges:
        raise ValueError(
            "no MDL configuration for exchanges: %s" % sorted(missing_exchanges)
        )

    def load(spec: MdlExchangeSpec):
        return _sample_exchange(
            day_root / spec.filename,
            spec,
            wanted_by_exchange[spec.exchange],
            window,
            encoding,
        )

    worker_count = max(1, min(2, len(selected_specs)))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        loaded = list(executor.map(load, selected_specs))
    combined: Dict[str, Tuple[QuoteObservation, ...]] = {}
    metadata = []
    for frame, source in loaded:
        overlap = set(combined).intersection(frame)
        if overlap:
            raise ValueError("duplicate symbols across MDL sources: %s" % sorted(overlap))
        combined.update(frame)
        metadata.append(source)
    return MinuteSampleResult(combined, tuple(metadata))
