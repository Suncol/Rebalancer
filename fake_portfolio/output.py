from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Tuple

import pandas as pd

from .accounting import AccountingResult
from .configuration import FakePortfolioConfig
from .cost_basis import (
    ACCOUNTING_SCHEMA_VERSION,
    accounting_contract,
    replay_cost_basis_history,
)


def _file_identity(path: Path) -> Mapping[str, object]:
    stat = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return {
        "path": str(path.resolve()),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": digest.hexdigest(),
    }


def _input_manifest(result: AccountingResult) -> Mapping[str, object]:
    identities = [_file_identity(path) for path in dict.fromkeys(result.input_paths)]
    fingerprint_payload = {
        "schema_version": ACCOUNTING_SCHEMA_VERSION,
        "trade_date": result.trade_date,
        "mode": result.mode,
        "accounting_contract": dict(accounting_contract()),
        "files": identities,
    }
    encoded = json.dumps(
        fingerprint_payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return {
        "schema_version": ACCOUNTING_SCHEMA_VERSION,
        "trade_date": result.trade_date,
        "mode": result.mode,
        "accounting_contract": dict(accounting_contract()),
        "input_fingerprint": hashlib.sha256(encoded).hexdigest(),
        "files": identities,
    }


def _write_json(payload: Mapping[str, object], path: Path) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


@contextmanager
def _publish_lock(data_root: Path) -> Iterator[None]:
    data_root.mkdir(parents=True, exist_ok=True)
    lock_path = data_root / ".publish.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _rebuild_daily_account(data_root: Path) -> Path:
    summaries: List[Mapping[str, object]] = []
    for directory in sorted(data_root.iterdir()):
        if not directory.is_dir() or len(directory.name) != 8 or not directory.name.isdigit():
            continue
        path = directory / "daily_summary.json"
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if str(payload.get("trade_date")) != directory.name:
                raise ValueError(f"daily summary date does not match directory: {path}")
            summaries.append(payload)
    history = (
        replay_cost_basis_history(data_root, str(summaries[-1]["trade_date"]))
        if summaries
        else None
    )
    rows: List[Dict[str, object]] = []
    initial_nav = None
    for summary in summaries:
        opening = summary["opening"]
        trading = summary["trading"]
        closing = summary["closing"]
        performance = summary["performance"]
        raw = summary["raw"]
        scale = int(raw["money_scale"])
        if history is None:
            raise AssertionError("daily account history is unexpectedly empty")
        metrics = history.daily_metrics[str(summary["trade_date"])]
        if initial_nav is None:
            initial_nav = float(opening["nav"])
        closing_nav = float(closing["nav"])
        cumulative_return = (
            closing_nav / initial_nav - 1 if initial_nav and initial_nav != 0 else None
        )
        rows.append(
            {
                "trade_date": summary["trade_date"],
                "mode": summary["mode"],
                "opening_cash": opening["cash"],
                "opening_position_notional": opening["position_notional"],
                "opening_nav": opening["nav"],
                "buy_notional": trading["buy_notional"],
                "sell_notional": trading["sell_notional"],
                "net_trade_notional": trading["net_trade_notional"],
                "gross_trade_notional": trading["gross_trade_notional"],
                "turnover": trading["turnover"],
                "total_cost": trading["total_cost"],
                "closing_cash": closing["cash"],
                "closing_position_notional": closing["position_notional"],
                "position_notional_change": performance["position_notional_change"],
                "closing_nav": closing["nav"],
                "gross_pnl": performance["gross_pnl"],
                "net_pnl": performance["net_pnl"],
                "daily_return": performance["daily_return"],
                "cumulative_return": cumulative_return,
                "position_count": closing["position_count"],
                "warning_count": len(summary.get("warnings", [])),
                "released_cost_basis": (
                    metrics.released_net_cost_basis_p4 / scale
                ),
                "realized_pnl": metrics.realized_net_pnl_p4 / scale,
                "realized_return_on_released_cost": (
                    metrics.realized_net_pnl_p4
                    / metrics.released_net_cost_basis_p4
                    if metrics.released_net_cost_basis_p4
                    else None
                ),
                "opening_unrealized_pnl": (
                    metrics.opening_unrealized_net_pnl_p4 / scale
                ),
                "closing_unrealized_pnl": (
                    metrics.closing_unrealized_net_pnl_p4 / scale
                ),
                "unrealized_pnl_change": (
                    metrics.closing_unrealized_net_pnl_p4
                    - metrics.opening_unrealized_net_pnl_p4
                )
                / scale,
                "cumulative_realized_pnl": (
                    metrics.cumulative_realized_net_pnl_p4 / scale
                ),
                "cumulative_cost": metrics.cumulative_cost_p4 / scale,
                "cumulative_pnl": (
                    metrics.cumulative_realized_net_pnl_p4
                    + metrics.closing_unrealized_net_pnl_p4
                )
                / scale,
            }
        )
    output = data_root / "daily_account.csv"
    temporary = data_root / ".daily_account.csv.tmp"
    pd.DataFrame(rows).to_csv(temporary, index=False)
    os.replace(temporary, output)
    return output


def publish_accounting_result(
    result: AccountingResult,
    config: FakePortfolioConfig,
) -> Tuple[str, Path]:
    data_root = config.data_root
    day_root = data_root / result.trade_date
    with _publish_lock(data_root):
        manifest = _input_manifest(result)
        fingerprint = str(manifest["input_fingerprint"])
        if day_root.exists():
            audit_path = day_root / "audit.json"
            if not audit_path.is_file():
                raise FileExistsError(
                    f"date output exists without an audit and will not be overwritten: {day_root}"
                )
            existing = json.loads(audit_path.read_text(encoding="utf-8"))
            if existing.get("schema_version") != ACCOUNTING_SCHEMA_VERSION:
                raise FileExistsError(
                    "date output is immutable and uses an older accounting schema: "
                    f"existing={existing.get('schema_version')}, "
                    f"requested={ACCOUNTING_SCHEMA_VERSION}, path={day_root}"
                )
            if existing.get("accounting_contract") != dict(accounting_contract()):
                raise FileExistsError(
                    "date output is immutable and uses a different accounting "
                    f"contract: {day_root}"
                )
            if existing.get("input_fingerprint") != fingerprint:
                raise FileExistsError(
                    f"date output is immutable and inputs changed: {day_root}"
                )
            _rebuild_daily_account(data_root)
            return "no_op_same_inputs", day_root

        temporary = Path(
            tempfile.mkdtemp(prefix=f".{result.trade_date}.tmp-", dir=data_root)
        )
        try:
            result.fills.to_csv(temporary / "estimated_fills.csv", index=False)
            result.timeline.to_csv(temporary / "portfolio_timeline.csv", index=False)
            result.final_positions.to_csv(
                temporary / "final_positions.csv", index=False
            )
            result.symbol_pnl.to_csv(temporary / "symbol_pnl.csv", index=False)
            _write_json(result.cost_basis_state, temporary / "cost_basis_state.json")
            for filename, frame in result.stage_positions.items():
                frame.to_csv(temporary / filename, index=False)

            summary = dict(result.summary)
            summary["input_fingerprint"] = fingerprint
            audit = dict(result.audit)
            audit["input_fingerprint"] = fingerprint
            audit["outputs"] = {
                "root": str(day_root),
                "fills": str(day_root / "estimated_fills.csv"),
                "timeline": str(day_root / "portfolio_timeline.csv"),
                "final_positions": str(day_root / "final_positions.csv"),
                "symbol_pnl": str(day_root / "symbol_pnl.csv"),
                "cost_basis_state": str(day_root / "cost_basis_state.json"),
                "stage_positions": [
                    str(day_root / filename)
                    for filename in sorted(result.stage_positions)
                ],
            }
            _write_json(manifest, temporary / "input_manifest.json")
            _write_json(summary, temporary / "daily_summary.json")
            _write_json(audit, temporary / "audit.json")
            os.replace(temporary, day_root)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        _rebuild_daily_account(data_root)
    return "published", day_root
