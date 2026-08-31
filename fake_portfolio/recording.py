from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

from .configuration import FakePortfolioConfig


ROOT_RECORD_FILENAMES = ("account_equity_nav.png", "daily_account.csv")


def _validate_trade_date(trade_date: str) -> str:
    text = str(trade_date)
    if len(text) != 8 or not text.isdigit():
        raise ValueError("record copy trade date must use YYYYMMDD")
    return text


def _digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            result.update(chunk)
    return result.hexdigest()


def _validate_regular_file(path: Path, label: str) -> None:
    if not path.is_file() or path.is_symlink():
        raise FileNotFoundError(f"{label} is missing or invalid: {path}")


def _compare_files(source: Path, destination: Path, label: str) -> None:
    _validate_regular_file(source, label)
    _validate_regular_file(destination, f"recorded {label}")
    if (
        source.stat().st_size != destination.stat().st_size
        or _digest(source) != _digest(destination)
    ):
        raise ValueError(f"recorded {source.name} differs from the local {label}")


def _atomic_copy_file(source: Path, destination_root: Path) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{source.name}.tmp-", dir=destination_root
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        shutil.copy2(source, temporary)
        temporary.chmod(0o644)
        if _digest(source) != _digest(temporary):
            raise OSError(f"{source.name} record copy verification failed")
        os.replace(temporary, destination_root / source.name)
    finally:
        if temporary.exists():
            temporary.unlink()


def _regular_files(root: Path) -> Mapping[str, Path]:
    if not root.is_dir() or root.is_symlink():
        raise FileNotFoundError(f"record copy directory is missing or invalid: {root}")
    files: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"record copy only accepts regular files: {path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f"record copy only accepts regular files: {path}")
        relative = path.relative_to(root).as_posix()
        files[relative] = path
    if not files:
        raise ValueError(f"record copy source directory is empty: {root}")
    return files


def _compare_directories(source: Path, destination: Path) -> None:
    source_files = _regular_files(source)
    destination_files = _regular_files(destination)
    if set(source_files) != set(destination_files):
        raise FileExistsError(
            "record copy files differ from local accounting outputs: "
            f"source={source} destination={destination}"
        )
    for relative, source_path in source_files.items():
        destination_path = destination_files[relative]
        if (
            source_path.stat().st_size != destination_path.stat().st_size
            or _digest(source_path) != _digest(destination_path)
        ):
            raise FileExistsError(
                "record copy content differs from local accounting output: "
                f"file={relative} destination={destination}"
            )


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _validate_roots(config: FakePortfolioConfig) -> tuple[Path, Path]:
    if config.record_root.is_symlink():
        raise ValueError(f"record_root cannot be a symbolic link: {config.record_root}")
    data_root = config.data_root.resolve()
    record_root = config.record_root.resolve()
    if data_root == record_root:
        raise ValueError("fake portfolio data_root and record_root must differ")
    if data_root in record_root.parents or record_root in data_root.parents:
        raise ValueError(
            "fake portfolio data_root and record_root cannot contain one another"
        )
    return data_root, record_root


def validate_record_copy(config: FakePortfolioConfig, trade_date: str) -> Path:
    trade_date = _validate_trade_date(trade_date)
    data_root, record_root = _validate_roots(config)
    source_day = data_root / trade_date
    destination_day = record_root / trade_date
    _compare_directories(source_day, destination_day)

    for filename in ROOT_RECORD_FILENAMES:
        _compare_files(data_root / filename, record_root / filename, filename)
    return destination_day


def publish_record_copy(
    config: FakePortfolioConfig,
    trade_date: str,
) -> tuple[str, Path]:
    trade_date = _validate_trade_date(trade_date)
    data_root, record_root = _validate_roots(config)
    source_day = data_root / trade_date
    root_outputs = [data_root / filename for filename in ROOT_RECORD_FILENAMES]
    for source in root_outputs:
        _validate_regular_file(source, source.name)

    record_root.mkdir(parents=True, exist_ok=True)

    with _exclusive_lock(data_root / ".publish.lock"):
        source_files = _regular_files(source_day)
        with _exclusive_lock(record_root / ".fake_portfolio_record.lock"):
            destination_day = record_root / trade_date
            if destination_day.exists():
                _compare_directories(source_day, destination_day)
                status = "no_op_same_day"
            else:
                temporary_day = Path(
                    tempfile.mkdtemp(prefix=f".{trade_date}.tmp-", dir=record_root)
                )
                try:
                    temporary_day.chmod(0o755)
                    for relative, source_path in source_files.items():
                        destination_path = temporary_day / relative
                        destination_path.parent.mkdir(parents=True, exist_ok=True)
                        destination_path.parent.chmod(0o755)
                        shutil.copy2(source_path, destination_path)
                        destination_path.chmod(0o644)
                    _compare_directories(source_day, temporary_day)
                    os.replace(temporary_day, destination_day)
                finally:
                    if temporary_day.exists():
                        shutil.rmtree(temporary_day)
                status = "published"

            for source in root_outputs:
                _atomic_copy_file(source, record_root)

    validate_record_copy(config, trade_date)
    return status, destination_day
