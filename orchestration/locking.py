from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class ConcurrentRunError(RuntimeError):
    """Another process already owns the date-level pipeline lock."""


@contextmanager
def intraday_date_lock(lock_root: Path, trade_date: str) -> Iterator[Path]:
    """Serialize automatic and manual intraday mutations for one trade date."""

    date_text = str(trade_date)
    if len(date_text) != 8 or not date_text.isdigit():
        raise ValueError("trade_date must use YYYYMMDD")
    root = Path(lock_root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (date_text + ".lock")
    with path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConcurrentRunError(
                "another automatic or manual intraday run is active for %s"
                % date_text
            ) from exc
        try:
            yield path
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

