#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, time as wall_time
from pathlib import Path
from typing import Optional, Sequence
from zoneinfo import ZoneInfo


REPO_ROOT = Path(__file__).resolve().parents[3]
PYTHON = REPO_ROOT / ".venv" / "bin" / "python"
POSITION_CONFIG = REPO_ROOT / "get_position" / "config.json"
SYNC_SCRIPT = REPO_ROOT / "sync_data" / "copy_daily_outputs.sh"
LOG_ROOT = REPO_ROOT / "logs" / "intraday_cron"
PORTFOLIO_STATE_ROOT = REPO_ROOT / "target_position" / "intraday"
TIMING_STATE_ROOT = REPO_ROOT / "market_timing" / "state"
TIMING_AUDIT_ROOT = REPO_ROOT / "market_timing" / "output"
TIMING_SIGNAL_ROOT = REPO_ROOT / "timing_signals"
SHANGHAI = ZoneInfo("Asia/Shanghai")

STAGES = ("0930", "0936", "1035", "1310", "1405")
ROUND_STAGES = {
    "morning": ("0936", "1035"),
    "afternoon": ("1310", "1405"),
}
WINDOWS = {
    "0930": "0930_0936",
    "0936": "0936_1035",
    "1035": "1035_1130",
    "1310": "1310_1405",
    "1405": "1405_1455",
}


class BlockedError(RuntimeError):
    """The scheduled event is unsafe to run from the current committed state."""


@dataclass(frozen=True)
class EventSpec:
    event: str
    stage: Optional[str]
    required_completed: tuple[str, ...]
    launch_at: wall_time
    must_start_before: Optional[wall_time] = None
    timing_stage: Optional[str] = None
    run_stage: bool = True
    sync_stage: bool = True


EVENTS = {
    "signal": EventSpec("signal", None, (), wall_time(9, 20)),
    "0930": EventSpec(
        "0930",
        "0930",
        (),
        wall_time(9, 25),
        wall_time(9, 30),
        sync_stage=False,
    ),
    "0930_sync": EventSpec(
        "0930_sync",
        "0930",
        ("0930",),
        wall_time(9, 29),
        wall_time(9, 30),
        run_stage=False,
    ),
    "0936": EventSpec(
        "0936", "0936", ("0930",), wall_time(9, 34, 30), timing_stage="0936"
    ),
    "1035": EventSpec("1035", "1035", ("0930", "0936"), wall_time(10, 35)),
    "1310": EventSpec(
        "1310",
        "1310",
        ("0930", "0936", "1035"),
        wall_time(13, 8, 13),
        timing_stage="1310",
    ),
    "1405": EventSpec(
        "1405",
        "1405",
        ("0930", "0936", "1035", "1310"),
        wall_time(14, 4),
    ),
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run one scheduled intraday timing/portfolio event"
    )
    parser.add_argument("--event", required=True, choices=tuple(EVENTS))
    return parser


def _configure_logging(trade_date: str) -> logging.Logger:
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("intraday_cron")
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


def _validate_runtime_paths() -> None:
    required_files = (PYTHON, POSITION_CONFIG, SYNC_SCRIPT)
    missing = [str(path) for path in required_files if not path.is_file()]
    if missing:
        raise FileNotFoundError("required runtime files are missing: %s" % missing)
    if not os.access(PYTHON, os.X_OK):
        raise PermissionError("virtualenv Python is not executable: %s" % PYTHON)
    if not os.access(SYNC_SCRIPT, os.X_OK):
        raise PermissionError("sync script is not executable: %s" % SYNC_SCRIPT)


def _trade_context(now: datetime) -> tuple[Optional[str], Optional[str]]:
    import exchange_calendars as xcals

    trade_date = now.strftime("%Y%m%d")
    calendar = xcals.get_calendar("XSHG")
    if not calendar.is_session(trade_date):
        return None, None
    previous = calendar.previous_session(trade_date).strftime("%Y%m%d")
    return trade_date, previous


def _seconds_until_launch(spec: EventSpec, now: datetime) -> float:
    current = now.time().replace(tzinfo=None)
    launch_datetime = datetime.combine(now.date(), spec.launch_at, tzinfo=SHANGHAI)
    remaining = (launch_datetime - now.astimezone(SHANGHAI)).total_seconds()
    if remaining > 60.0:
        raise BlockedError(
            "event %s was invoked too early for %s Asia/Shanghai"
            % (spec.event, spec.launch_at.strftime("%H:%M:%S"))
        )
    if spec.must_start_before is not None and current >= spec.must_start_before:
        raise BlockedError(
            "event %s must start before %s Asia/Shanghai"
            % (spec.event, spec.must_start_before.strftime("%H:%M:%S"))
        )
    return max(0.0, remaining)


def _read_json(path: Path) -> dict[str, object]:
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("JSON root must be an object: %s" % path)
    return payload


def _portfolio_state(trade_date: str) -> tuple[bool, tuple[str, ...]]:
    path = PORTFOLIO_STATE_ROOT / trade_date / "state.json"
    if not path.is_file():
        return False, ()
    state = _read_json(path)
    if str(state.get("trade_date")) != trade_date:
        raise ValueError("portfolio state has the wrong trade_date: %s" % path)
    completed = state.get("completed_stages")
    if not isinstance(completed, list) or not all(
        isinstance(item, str) for item in completed
    ):
        raise ValueError("portfolio state has invalid completed_stages: %s" % path)
    completed_tuple = tuple(completed)
    if completed_tuple != STAGES[: len(completed_tuple)]:
        raise ValueError("portfolio completed_stages is not a valid prefix: %s" % path)
    rounds = state.get("rounds")
    for name, (planning_stage, release_stage) in ROUND_STAGES.items():
        if planning_stage not in completed_tuple:
            continue
        round_state = rounds.get(name) if isinstance(rounds, dict) else None
        actual = (
            str(round_state.get("planning_stage", "")),
            str(round_state.get("release_stage", "")),
        ) if isinstance(round_state, dict) else ("", "")
        expected = (planning_stage, release_stage)
        if actual != expected:
            raise ValueError(
                "portfolio state uses an incompatible %s schedule: expected %s->%s, "
                "found %s->%s; manual migration is required: %s"
                % (name, *expected, *actual, path)
            )
    return True, completed_tuple


def _require_portfolio_prerequisites(
    spec: EventSpec, state_exists: bool, completed: tuple[str, ...]
) -> bool:
    if spec.stage is None:
        return False
    if spec.stage in completed:
        return True
    if spec.stage == "0930" and state_exists:
        raise BlockedError("0930 state exists without a committed 0930 stage")
    if completed != spec.required_completed:
        raise BlockedError(
            "event %s requires completed_stages=%s, found %s"
            % (spec.event, list(spec.required_completed), list(completed))
        )
    return False


def _timing_commit_status(trade_date: str, stage: str) -> str:
    state_path = TIMING_STATE_ROOT / f"{trade_date}.json"
    audit_path = TIMING_AUDIT_ROOT / f"{trade_date}_{stage}_timing.json"
    signal_path = TIMING_SIGNAL_ROOT / f"{trade_date}_{stage}_timing.csv"
    state = _read_json(state_path) if state_path.is_file() else None
    component_name = "morning" if stage == "0936" else "afternoon"
    component_present = isinstance(state, dict) and isinstance(
        state.get(component_name), dict
    )
    audit_present = audit_path.is_file()
    signal_present = signal_path.is_file()
    if component_present and audit_present and signal_present:
        return "committed"
    if component_present or audit_present or signal_present:
        return "partial"
    if stage == "0936" and state is not None:
        return "partial"
    if stage == "1310":
        if not isinstance(state, dict) or not isinstance(state.get("morning"), dict):
            return "missing_morning"
    return "missing"


def _timing_command(trade_date: str, stage: str) -> list[str]:
    return [
        str(PYTHON),
        "-m",
        "market_timing.run_timing_position",
        "--trade-date",
        trade_date,
        "--stage",
        stage,
        "--position-config",
        "get_position/config.json",
        "--wait-for-window",
        "--window-flush-delay-seconds",
        "6",
        "--min-valid-symbol-ratio",
        "0.8",
    ]


def _portfolio_command(trade_date: str, stage: str) -> list[str]:
    command = [
        str(PYTHON),
        "-m",
        "get_position.run_intraday_rebalance",
        "--config",
        "get_position/config.json",
        "--trade-date",
        trade_date,
        "--stage",
        stage,
    ]
    if stage == "0930":
        command.extend(("--price-mode", "reference_close"))
    elif stage in {"0936", "1310"}:
        command.extend(("--price-mode", "current"))
    return command


def _sync_command(trade_date: str, stage: Optional[str] = None) -> list[str]:
    if stage is None:
        return [str(SYNC_SCRIPT), "signal", trade_date]
    return [str(SYNC_SCRIPT), "position-stage", stage, trade_date]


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
            "command failed with exit code %d: %s"
            % (completed.returncode, shlex.join(command))
        )


def _stage_artifacts(trade_date: str, stage: str) -> tuple[Path, ...]:
    stem = f"zzq_portfolio_{trade_date}_{WINDOWS[stage]}"
    return (
        REPO_ROOT / "target_position" / f"{stem}.csv",
        REPO_ROOT / "target_position" / f"{stem}_sellable.csv",
        REPO_ROOT / "target_position" / f"{stem}_audit.json",
        REPO_ROOT / "rebalance_plan" / f"{stem}_orders.csv",
    )


def _validate_stage_commit(
    trade_date: str, stage: str, logger: logging.Logger
) -> None:
    state_exists, completed = _portfolio_state(trade_date)
    if not state_exists or stage not in completed:
        raise RuntimeError("stage %s did not commit portfolio state" % stage)
    artifacts = _stage_artifacts(trade_date, stage)
    missing = [str(path) for path in artifacts if not path.is_file()]
    if missing:
        raise RuntimeError("committed stage is missing public artifacts: %s" % missing)
    audit = _read_json(artifacts[2])
    run_status = str(audit.get("run_status", "missing"))
    logger.info("stage_commit stage=%s run_status=%s", stage, run_status)
    warnings = audit.get("warnings", [])
    if isinstance(warnings, list):
        for warning in warnings:
            logger.warning("stage_warning stage=%s warning=%s", stage, warning)


def _run_event(spec: EventSpec, trade_date: str, logger: logging.Logger) -> None:
    if spec.event == "signal":
        _run_command(_sync_command(trade_date), logger)
        logger.info("signal_sync_complete trade_date=%s", trade_date)
        return

    assert spec.stage is not None
    if spec.run_stage:
        state_exists, completed = _portfolio_state(trade_date)
        already_completed = _require_portfolio_prerequisites(
            spec, state_exists, completed
        )
        if not already_completed:
            if spec.timing_stage is not None:
                timing_status = _timing_commit_status(trade_date, spec.timing_stage)
                if timing_status == "partial":
                    raise BlockedError(
                        "timing stage %s has partial artifacts; manual inspection is required"
                        % spec.timing_stage
                    )
                if timing_status == "missing_morning":
                    raise BlockedError(
                        "1310 timing requires the committed current-day 0936 timing state"
                    )
                if timing_status == "missing":
                    _run_command(
                        _timing_command(trade_date, spec.timing_stage), logger
                    )
                    if _timing_commit_status(trade_date, spec.timing_stage) != "committed":
                        raise RuntimeError(
                            "timing command returned success without a complete timing triplet"
                        )
                else:
                    logger.info(
                        "timing_already_committed stage=%s", spec.timing_stage
                    )
            _run_command(_portfolio_command(trade_date, spec.stage), logger)
        else:
            logger.info("portfolio_already_committed stage=%s", spec.stage)

    _validate_stage_commit(trade_date, spec.stage, logger)
    if spec.sync_stage:
        _run_command(_sync_command(trade_date, spec.stage), logger)
        logger.info("position_sync_complete stage=%s", spec.stage)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    os.environ["TZ"] = "Asia/Shanghai"
    if hasattr(time, "tzset"):
        time.tzset()
    now = datetime.now(SHANGHAI)
    provisional_date = now.strftime("%Y%m%d")
    logger = _configure_logging(provisional_date)
    spec = EVENTS[args.event]
    try:
        _validate_runtime_paths()
        trade_date, previous_session = _trade_context(now)
        if trade_date is None:
            logger.info(
                "event_skip_non_session event=%s calendar=XSHG date=%s",
                spec.event,
                provisional_date,
            )
            return 0
        launch_wait = _seconds_until_launch(spec, now)
        if launch_wait > 0:
            logger.info(
                "event_wait event=%s seconds=%.3f launch_at=%s",
                spec.event,
                launch_wait,
                spec.launch_at.strftime("%H:%M:%S"),
            )
            time.sleep(launch_wait)
        logger.info(
            "event_start event=%s trade_date=%s previous_session=%s",
            spec.event,
            trade_date,
            previous_session,
        )
        lock_path = LOG_ROOT / f"{trade_date}.lock"
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise BlockedError(
                    "another intraday cron event is still running for %s" % trade_date
                ) from exc
            _run_event(spec, trade_date, logger)
        logger.info("event_complete event=%s trade_date=%s", spec.event, trade_date)
        return 0
    except BlockedError as exc:
        logger.error("event_blocked event=%s reason=%s", spec.event, exc)
        return 75
    except Exception:
        logger.exception("event_failed event=%s", spec.event)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
