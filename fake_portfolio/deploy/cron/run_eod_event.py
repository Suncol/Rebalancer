#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import errno
import json
import logging
import os
import resource
import shlex
import stat
import subprocess
import sys
import time
from datetime import datetime, time as wall_time
from pathlib import Path
from typing import Mapping, Optional, Sequence
from zoneinfo import ZoneInfo


REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fake_portfolio.configuration import (  # noqa: E402
    FakePortfolioConfig,
    load_fake_portfolio_config,
)
from fake_portfolio.cost_basis import (  # noqa: E402
    ACCOUNTING_SCHEMA_VERSION,
    accounting_contract,
    load_previous_cost_basis,
)
from fake_portfolio.targets import build_target_chain  # noqa: E402
from fake_portfolio.recording import validate_record_copy  # noqa: E402


PYTHON = REPO_ROOT / ".venv" / "bin" / "python"
CONFIG = REPO_ROOT / "fake_portfolio" / "config.json"
LOG_ROOT = REPO_ROOT / "fake_portfolio" / "data" / "logs"
SUDO = Path("/usr/bin/sudo")
TRUSTED_LEVEL2_ROOT = Path("/home/level2_his")
PRIVILEGED_PERMISSION_HELPER = Path(
    "/usr/local/libexec/trading-pipeline/fake-portfolio-level2-permissions"
)
PRIVILEGED_HELPER_ANCHOR = Path("/usr/local/libexec")
LEVEL2_PERMISSION_MODE = "0777"
PERMISSION_COMMAND_TIMEOUT_SECONDS = 300
PRIVILEGED_HELPER_MAX_PINNED_ENTRIES = 100_000
PRIVILEGED_HELPER_FILE_DESCRIPTOR_RESERVE = 256
REQUIRED_NOFILE_SOFT_LIMIT = (
    PRIVILEGED_HELPER_MAX_PINNED_ENTRIES
    + PRIVILEGED_HELPER_FILE_DESCRIPTOR_RESERVE
)
SHANGHAI = ZoneInfo("Asia/Shanghai")
NOT_BEFORE = wall_time(20, 30)
REQUIRED_DAY_OUTPUTS = (
    "audit.json",
    "cost_basis_state.json",
    "daily_summary.json",
    "estimated_fills.csv",
    "final_positions.csv",
    "input_manifest.json",
    "portfolio_timeline.csv",
    "symbol_pnl.csv",
)


class BlockedError(RuntimeError):
    """The scheduled accounting run cannot safely start yet."""


def _limit_text(value: int) -> str:
    if value == resource.RLIM_INFINITY:
        return "infinity"
    return str(value)


def _limit_is_sufficient(value: int, required: int) -> bool:
    return value == resource.RLIM_INFINITY or value >= required


def _os_error_details(exc: OSError) -> str:
    error_number = exc.errno
    error_name = errno.errorcode.get(error_number, "UNKNOWN")
    description = exc.strerror or str(exc)
    return f"errno={error_number} ({error_name}) strerror={description!r}"


def _ensure_nofile_capacity(logger: logging.Logger) -> tuple[int, int, bool]:
    initial_soft, initial_hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if not _limit_is_sufficient(initial_hard, REQUIRED_NOFILE_SOFT_LIMIT):
        raise RuntimeError(
            "RLIMIT_NOFILE hard limit is too low for the privileged Level 2 "
            f"preflight: soft={_limit_text(initial_soft)} "
            f"hard={_limit_text(initial_hard)} "
            f"required={REQUIRED_NOFILE_SOFT_LIMIT}"
        )

    raised = not _limit_is_sufficient(
        initial_soft, REQUIRED_NOFILE_SOFT_LIMIT
    )
    if raised:
        try:
            resource.setrlimit(
                resource.RLIMIT_NOFILE,
                (REQUIRED_NOFILE_SOFT_LIMIT, initial_hard),
            )
        except OSError as exc:
            raise RuntimeError(
                "cannot raise RLIMIT_NOFILE before the privileged Level 2 "
                f"preflight: soft={_limit_text(initial_soft)} "
                f"hard={_limit_text(initial_hard)} "
                f"required={REQUIRED_NOFILE_SOFT_LIMIT} "
                f"{_os_error_details(exc)}"
            ) from exc
        except ValueError as exc:
            raise RuntimeError(
                "cannot raise RLIMIT_NOFILE before the privileged Level 2 "
                f"preflight: soft={_limit_text(initial_soft)} "
                f"hard={_limit_text(initial_hard)} "
                f"required={REQUIRED_NOFILE_SOFT_LIMIT} reason={exc}"
            ) from exc

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if not _limit_is_sufficient(soft, REQUIRED_NOFILE_SOFT_LIMIT):
        raise RuntimeError(
            "RLIMIT_NOFILE soft limit remains too low after adjustment: "
            f"soft={_limit_text(soft)} hard={_limit_text(hard)} "
            f"required={REQUIRED_NOFILE_SOFT_LIMIT}"
        )
    logger.info(
        "nofile_limit_ready soft=%s hard=%s required=%d raised=%s",
        _limit_text(soft),
        _limit_text(hard),
        REQUIRED_NOFILE_SOFT_LIMIT,
        str(raised).lower(),
    )
    return soft, hard, raised


def _configure_logging(trade_date: str) -> logging.Logger:
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("fake_portfolio_eod_cron")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for handler in (
        logging.FileHandler(LOG_ROOT / f"{trade_date}.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def _validate_privileged_helper() -> None:
    path = PRIVILEGED_PERMISSION_HELPER
    if not path.is_absolute():
        raise RuntimeError("privileged Level 2 helper path must be absolute")
    try:
        path.relative_to(PRIVILEGED_HELPER_ANCHOR)
    except ValueError as exc:
        raise RuntimeError(
            "privileged Level 2 helper must remain below the fixed system anchor: "
            f"{PRIVILEGED_HELPER_ANCHOR}"
        ) from exc
    anchor_metadata = PRIVILEGED_HELPER_ANCHOR.lstat()
    if not stat.S_ISDIR(anchor_metadata.st_mode):
        raise RuntimeError(
            f"privileged helper anchor is not a directory: {PRIVILEGED_HELPER_ANCHOR}"
        )
    if anchor_metadata.st_uid == os.geteuid():
        raise PermissionError(
            "privileged helper anchor must not be owned by the accounting user: "
            f"{PRIVILEGED_HELPER_ANCHOR}"
        )
    trusted_owner_uids = {0, anchor_metadata.st_uid}
    for component in (path, *path.parents):
        try:
            metadata = component.lstat()
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"privileged Level 2 helper path is missing: {component}"
            ) from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise RuntimeError(
                f"privileged Level 2 helper path must not contain symlinks: {component}"
            )
        if metadata.st_uid not in trusted_owner_uids:
            raise PermissionError(
                "privileged Level 2 helper path has an untrusted owner: "
                f"uid={metadata.st_uid} path={component}"
            )
        if stat.S_IMODE(metadata.st_mode) & 0o022:
            raise PermissionError(
                "privileged Level 2 helper path must not be group/world writable: "
                f"{component}"
            )
        if os.access(
            component,
            os.W_OK,
            effective_ids=True,
            follow_symlinks=False,
        ):
            raise PermissionError(
                "privileged Level 2 helper path must not be writable by the "
                f"accounting user: {component}"
            )
        if component == Path(component.anchor):
            break
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(f"privileged Level 2 helper is not a regular file: {path}")
    if metadata.st_nlink != 1:
        raise PermissionError(
            f"privileged Level 2 helper must have exactly one hard link: {path}"
        )
    if stat.S_IMODE(metadata.st_mode) != 0o755:
        raise PermissionError(
            f"privileged Level 2 helper mode must be 0755: {path}"
        )
    if not os.access(path, os.X_OK):
        raise PermissionError(f"privileged Level 2 helper is not executable: {path}")


def _validate_runtime_paths() -> FakePortfolioConfig:
    required_files = (PYTHON, CONFIG, SUDO)
    missing = [str(path) for path in required_files if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"required runtime files are missing: {missing}")
    not_executable = [
        str(path) for path in (PYTHON, SUDO) if not os.access(path, os.X_OK)
    ]
    if not_executable:
        raise PermissionError(f"required executables are not executable: {not_executable}")
    _validate_privileged_helper()
    config = load_fake_portfolio_config(CONFIG)
    if config.repository_root != REPO_ROOT:
        raise ValueError(
            "fake portfolio config repository_root does not match the cron deployment"
        )
    return config


def _trade_context(now: datetime) -> tuple[Optional[str], Optional[str]]:
    import exchange_calendars as xcals

    trade_date = now.astimezone(SHANGHAI).strftime("%Y%m%d")
    calendar = xcals.get_calendar("XSHG")
    if not calendar.is_session(trade_date):
        return None, None
    previous = calendar.previous_session(trade_date).strftime("%Y%m%d")
    return trade_date, previous


def _validate_event_time(now: datetime) -> None:
    current = now.astimezone(SHANGHAI).time().replace(tzinfo=None)
    if current < NOT_BEFORE:
        raise BlockedError(
            "fake portfolio EOD accounting cannot start before "
            f"{NOT_BEFORE.strftime('%H:%M:%S')} Asia/Shanghai"
        )


def _validated_level2_target(
    config: FakePortfolioConfig, trade_date: str
) -> Path:
    trade_date = str(trade_date)
    if len(trade_date) != 8 or not trade_date.isdigit():
        raise ValueError("Level 2 permission trade date must use YYYYMMDD")
    try:
        parsed_date = datetime.strptime(trade_date, "%Y%m%d")
    except ValueError as exc:
        raise ValueError("Level 2 permission trade date is not a valid date") from exc
    if parsed_date.strftime("%Y%m%d") != trade_date:
        raise ValueError("Level 2 permission trade date is not canonical YYYYMMDD")

    configured_root = Path(config.level2.root)
    if configured_root != TRUSTED_LEVEL2_ROOT:
        raise ValueError(
            "configured Level 2 root is outside the trusted permission boundary: "
            f"configured={configured_root}, trusted={TRUSTED_LEVEL2_ROOT}"
        )
    return TRUSTED_LEVEL2_ROOT / trade_date


def _prepare_level2_permissions(
    config: FakePortfolioConfig,
    trade_date: str,
    logger: logging.Logger,
) -> Path:
    date_root = _validated_level2_target(config, trade_date)
    _ensure_nofile_capacity(logger)
    command = [str(SUDO), "-n", "--", str(PRIVILEGED_PERMISSION_HELPER), trade_date]
    logger.info(
        "level2_permission_start path=%s mode=%s recursive=true privileged_preflight=true",
        date_root,
        LEVEL2_PERMISSION_MODE,
    )
    try:
        completed = subprocess.run(
            command,
            cwd=Path("/"),
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=PERMISSION_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "timed out during privileged Level 2 preflight after "
            f"{PERMISSION_COMMAND_TIMEOUT_SECONDS} seconds: {date_root}"
        ) from exc
    output_lines = [line for line in completed.stdout.splitlines() if line.strip()]
    for line in output_lines:
        logger.info("level2_permission_output %s", line)
    if completed.returncode != 0:
        raise RuntimeError(
            "privileged Level 2 preflight failed with exit code "
            f"{completed.returncode}: {shlex.join(command)}"
        )
    payload: Mapping[str, object] | None = None
    for line in reversed(output_lines):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break
    if payload is None:
        raise RuntimeError("privileged Level 2 preflight returned no JSON result")
    expected = {
        "schema_version": 1,
        "trade_date": trade_date,
        "date_root": str(date_root),
        "mode": LEVEL2_PERMISSION_MODE,
        "nofile_required": REQUIRED_NOFILE_SOFT_LIMIT,
    }
    mismatched = {
        key: {"expected": value, "actual": payload.get(key)}
        for key, value in expected.items()
        if payload.get(key) != value
    }
    if mismatched:
        raise RuntimeError(
            f"privileged Level 2 preflight returned an invalid result: {mismatched}"
        )
    for key in ("pinned_device", "pinned_inode", "entries_scanned", "entries_changed"):
        if not isinstance(payload.get(key), int) or int(payload[key]) < 0:
            raise RuntimeError(
                f"privileged Level 2 preflight returned invalid {key}: {payload.get(key)!r}"
            )
    helper_soft = payload.get("nofile_soft_limit")
    helper_hard = payload.get("nofile_hard_limit")
    helper_raised = payload.get("nofile_soft_limit_raised")
    if type(helper_soft) is not int or not _limit_is_sufficient(
        helper_soft, REQUIRED_NOFILE_SOFT_LIMIT
    ):
        raise RuntimeError(
            "privileged Level 2 preflight returned an invalid nofile soft limit: "
            f"{helper_soft!r}"
        )
    if type(helper_hard) is not int or not _limit_is_sufficient(
        helper_hard, REQUIRED_NOFILE_SOFT_LIMIT
    ):
        raise RuntimeError(
            "privileged Level 2 preflight returned an invalid nofile hard limit: "
            f"{helper_hard!r}"
        )
    if type(helper_raised) is not bool:
        raise RuntimeError(
            "privileged Level 2 preflight returned an invalid nofile raised flag: "
            f"{helper_raised!r}"
        )
    logger.info(
        "level2_permission_complete path=%s mode=%s entries=%s changed=%s "
        "symlinks_skipped=%s pinned_inode=%s:%s nofile_soft=%s "
        "nofile_hard=%s nofile_required=%s nofile_raised=%s",
        date_root,
        LEVEL2_PERMISSION_MODE,
        payload["entries_scanned"],
        payload["entries_changed"],
        payload.get("symlinks_skipped", 0),
        payload["pinned_device"],
        payload["pinned_inode"],
        _limit_text(helper_soft),
        _limit_text(helper_hard),
        payload["nofile_required"],
        str(helper_raised).lower(),
    )
    return date_root


def _validate_target_readiness(
    config: FakePortfolioConfig,
    trade_date: str,
    logger: logging.Logger,
) -> None:
    chain = build_target_chain(config, trade_date, requested_mode="auto")
    if chain.mode == "intraday":
        previous_cost = load_previous_cost_basis(
            config.data_root, str(chain.previous_trade_date)
        )
        logger.info(
            "cost_basis_ready previous_trade_date=%s source=%s positions=%d",
            chain.previous_trade_date,
            previous_cost.source,
            len(previous_cost.states),
        )
    logger.info(
        "target_chain_ready trade_date=%s mode=%s transitions=%d",
        trade_date,
        chain.mode,
        len(chain.transitions),
    )


def _validate_level2_readiness(
    config: FakePortfolioConfig,
    trade_date: str,
    logger: logging.Logger,
) -> None:
    date_root = config.level2.root / trade_date
    if not date_root.is_dir():
        raise BlockedError(f"Level 2 date directory is not ready: {date_root}")
    if not os.access(date_root, os.R_OK | os.X_OK):
        raise PermissionError(
            "Level 2 date directory is not accessible by the accounting user: "
            f"{date_root}"
        )
    logger.info(
        "level2_day_ready path=%s source=direct_parquet",
        date_root,
    )


def _accounting_command(trade_date: str) -> list[str]:
    return [
        str(PYTHON),
        "-m",
        "fake_portfolio.run_eod",
        "--config",
        "fake_portfolio/config.json",
        "--trade-date",
        trade_date,
        "--mode",
        "auto",
    ]


def _run_command(command: Sequence[str], logger: logging.Logger) -> None:
    logger.info("command_start command=%s", shlex.join(command))
    environment = os.environ.copy()
    environment.update({"PYTHONUNBUFFERED": "1", "TZ": "Asia/Shanghai"})
    completed = subprocess.run(
        list(command),
        cwd=REPO_ROOT,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    for line in completed.stdout.splitlines():
        logger.info("command_output %s", line)
    logger.info("command_end exit_code=%d", completed.returncode)
    if completed.returncode != 0:
        raise RuntimeError(
            "accounting command failed with exit code "
            f"{completed.returncode}: {shlex.join(command)}"
        )


def _read_json_object(path: Path) -> Mapping[str, object]:
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"JSON root must be an object: {path}")
    return payload


def _validate_outputs(
    config: FakePortfolioConfig,
    trade_date: str,
    logger: logging.Logger,
) -> None:
    day_root = config.data_root / trade_date
    required = tuple(day_root / filename for filename in REQUIRED_DAY_OUTPUTS)
    required += (
        config.data_root / "daily_account.csv",
        config.data_root / "account_equity_nav.png",
    )
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise RuntimeError(f"accounting completed without required outputs: {missing}")

    summary = _read_json_object(day_root / "daily_summary.json")
    if summary.get("schema_version") != ACCOUNTING_SCHEMA_VERSION:
        raise ValueError(
            f"daily summary accounting schema is invalid: {day_root}"
        )
    if summary.get("accounting_contract") != dict(accounting_contract()):
        raise ValueError(f"daily summary accounting contract is invalid: {day_root}")
    if str(summary.get("trade_date")) != trade_date:
        raise ValueError(
            f"daily summary trade_date does not match output directory: {day_root}"
        )
    performance = summary.get("performance")
    trading = summary.get("trading")
    if not isinstance(performance, dict) or not isinstance(trading, dict):
        raise ValueError(f"daily summary is missing accounting sections: {day_root}")
    required_performance = {
        "net_pnl",
        "daily_return",
        "position_notional_change",
        "realized_pnl",
        "cumulative_realized_pnl",
        "cumulative_pnl",
    }
    missing_performance = required_performance.difference(performance)
    if missing_performance:
        raise ValueError(
            f"daily summary is missing PnL fields {sorted(missing_performance)}: {day_root}"
        )
    closing = summary.get("closing")
    if not isinstance(closing, dict) or "unrealized_pnl" not in closing:
        raise ValueError(
            f"daily summary is missing closing unrealized PnL: {day_root}"
        )
    audit = _read_json_object(day_root / "audit.json")
    if audit.get("schema_version") != ACCOUNTING_SCHEMA_VERSION:
        raise ValueError(f"accounting audit schema is invalid: {day_root}")
    if audit.get("accounting_contract") != dict(accounting_contract()):
        raise ValueError(f"accounting audit contract is invalid: {day_root}")
    reconciliation = audit.get("reconciliation")
    required_reconciliation = {
        "cost_basis_quantity_equals_holdings",
        "daily_pnl_equals_realized_plus_unrealized_change",
        "cumulative_pnl_equals_realized_plus_unrealized",
        "fully_closed_positions_have_zero_cost_basis",
    }
    if not isinstance(reconciliation, dict) or any(
        reconciliation.get(key) is not True for key in required_reconciliation
    ):
        raise ValueError(f"accounting cost basis reconciliation is invalid: {day_root}")
    current_cost = load_previous_cost_basis(config.data_root, trade_date)
    logger.info(
        "cost_basis_state_validated trade_date=%s positions=%d",
        trade_date,
        len(current_cost.states),
    )
    logger.info(
        "accounting_summary trade_date=%s mode=%s net_pnl=%s daily_return=%s "
        "position_notional_change=%s gross_trade_notional=%s "
        "realized_pnl=%s closing_unrealized_pnl=%s cumulative_pnl=%s",
        trade_date,
        summary.get("mode"),
        performance.get("net_pnl"),
        performance.get("daily_return"),
        performance.get("position_notional_change"),
        trading.get("gross_trade_notional"),
        performance.get("realized_pnl"),
        closing.get("unrealized_pnl"),
        performance.get("cumulative_pnl"),
    )
    warnings = summary.get("warnings", [])
    if isinstance(warnings, list):
        for warning in warnings:
            logger.warning("accounting_warning %s", warning)
    record_day = validate_record_copy(config, trade_date)
    logger.info("record_copy_validated path=%s", record_day)


def main() -> int:
    os.environ["TZ"] = "Asia/Shanghai"
    if hasattr(time, "tzset"):
        time.tzset()
    now = datetime.now(SHANGHAI)
    provisional_date = now.strftime("%Y%m%d")
    logger = _configure_logging(provisional_date)
    try:
        config = _validate_runtime_paths()
        trade_date, previous_session = _trade_context(now)
        if trade_date is None:
            logger.info(
                "event_skip_non_session calendar=XSHG date=%s", provisional_date
            )
            return 0
        _validate_event_time(now)
        logger.info(
            "event_start trade_date=%s previous_session=%s scheduled_time=20:30 "
            "timezone=Asia/Shanghai",
            trade_date,
            previous_session,
        )
        lock_path = LOG_ROOT / f"{trade_date}.lock"
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise BlockedError(
                    f"another fake portfolio EOD run is active for {trade_date}"
                ) from exc
            _validate_target_readiness(config, trade_date, logger)
            _prepare_level2_permissions(config, trade_date, logger)
            _validate_level2_readiness(config, trade_date, logger)
            _run_command(_accounting_command(trade_date), logger)
            _validate_outputs(config, trade_date, logger)
        logger.info(
            "event_complete trade_date=%s broker_orders_sent=false", trade_date
        )
        return 0
    except BlockedError as exc:
        logger.error("event_blocked reason=%s", exc)
        return 75
    except Exception:
        logger.exception("event_failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
