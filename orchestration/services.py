from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence

from .contracts import (
    PORTFOLIO_STAGES,
    STAGE_CONTRACTS,
    PortfolioStage,
    TimingStage,
)


class BlockedError(RuntimeError):
    """A state or artifact precondition makes mutation unsafe."""


class ExternalCommandError(RuntimeError):
    def __init__(self, outcome: "CommandOutcome"):
        self.outcome = outcome
        super().__init__(
            "command failed with exit code %d: %s"
            % (outcome.exit_code, shlex.join(outcome.command))
        )


@dataclass(frozen=True)
class PipelinePaths:
    repo_root: Path
    python: Path
    position_config: Path
    timing_config: Path
    portfolio_state_root: Path
    timing_state_root: Path
    timing_audit_root: Path
    timing_signal_root: Path
    target_root: Path
    order_root: Path
    lock_root: Path
    sync_script: Path
    training_sync_script: Path
    market_timing_sync_script: Path
    noon_sync_script: Path
    live_signal_root: Path
    live_signal_config: Path
    eod_event_script: Path
    fake_portfolio_config: Path

    @classmethod
    def from_root(cls, root: Optional[Path | str] = None) -> "PipelinePaths":
        repo_root = (
            Path(root).expanduser().resolve()
            if root is not None
            else Path(__file__).resolve().parents[1]
        )
        return cls(
            repo_root=repo_root,
            python=Path(sys.executable).resolve(),
            position_config=repo_root / "get_position" / "config.json",
            timing_config=repo_root / "market_timing" / "ti_cofig",
            portfolio_state_root=repo_root / "target_position" / "intraday",
            timing_state_root=repo_root / "market_timing" / "state",
            timing_audit_root=repo_root / "market_timing" / "output",
            timing_signal_root=repo_root / "timing_signals",
            target_root=repo_root / "target_position",
            order_root=repo_root / "rebalance_plan",
            lock_root=repo_root / "logs" / "prefect" / "locks",
            sync_script=repo_root / "sync_data" / "copy_daily_outputs.sh",
            training_sync_script=repo_root / "sync_data" / "copy_train_data.sh",
            market_timing_sync_script=(
                repo_root / "sync_data" / "copy_market_timing_data.sh"
            ),
            noon_sync_script=repo_root / "sync_data" / "copy_noon_data.sh",
            live_signal_root=repo_root / "model" / "feature_to_signal_pipeline",
            live_signal_config=(
                repo_root
                / "model"
                / "feature_to_signal_pipeline"
                / "config.live.ini"
            ),
            eod_event_script=(
                repo_root / "fake_portfolio" / "deploy" / "cron" / "run_eod_event.py"
            ),
            fake_portfolio_config=repo_root / "fake_portfolio" / "config.json",
        )

    def validate_application_files(self) -> None:
        required = (
            self.position_config,
            self.timing_config,
            self.sync_script,
            self.training_sync_script,
            self.market_timing_sync_script,
            self.noon_sync_script,
            self.live_signal_config,
            self.eod_event_script,
            self.fake_portfolio_config,
        )
        missing = [str(path) for path in required if not path.is_file()]
        if missing:
            raise FileNotFoundError("required pipeline files are missing: %s" % missing)


@dataclass(frozen=True)
class CommandOutcome:
    command: tuple[str, ...]
    cwd: str
    exit_code: int
    output: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def run_checked_command(
    command: Sequence[str | Path],
    *,
    cwd: Path,
    timeout_seconds: Optional[float] = None,
    extra_environment: Optional[Mapping[str, str]] = None,
) -> CommandOutcome:
    normalized = tuple(str(item) for item in command)
    environment = os.environ.copy()
    environment.update({"PYTHONUNBUFFERED": "1", "TZ": "Asia/Shanghai"})
    if extra_environment:
        environment.update(
            {str(key): str(value) for key, value in extra_environment.items()}
        )
    completed = subprocess.run(
        normalized,
        cwd=Path(cwd),
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
        timeout=timeout_seconds,
    )
    output = completed.stdout or ""
    if output:
        print(output, end="" if output.endswith("\n") else "\n", flush=True)
    outcome = CommandOutcome(
        command=normalized,
        cwd=str(Path(cwd).resolve()),
        exit_code=int(completed.returncode),
        output=output,
    )
    if completed.returncode != 0:
        raise ExternalCommandError(outcome)
    return outcome


def read_json_object(path: Path) -> dict[str, object]:
    with Path(path).open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("JSON root must be an object: %s" % path)
    return payload


def portfolio_state(
    paths: PipelinePaths, trade_date: str
) -> tuple[bool, tuple[str, ...]]:
    path = paths.portfolio_state_root / trade_date / "state.json"
    if not path.is_file():
        return False, ()
    state = read_json_object(path)
    if str(state.get("trade_date")) != trade_date:
        raise ValueError("portfolio state has the wrong trade_date: %s" % path)
    completed = state.get("completed_stages")
    if not isinstance(completed, list) or not all(
        isinstance(item, str) for item in completed
    ):
        raise ValueError("portfolio state has invalid completed_stages: %s" % path)
    completed_tuple = tuple(completed)
    if completed_tuple != PORTFOLIO_STAGES[: len(completed_tuple)]:
        raise ValueError("portfolio completed_stages is not a valid prefix: %s" % path)

    rounds = state.get("rounds")
    expected_rounds = {
        "morning": ("0936", "1035"),
        "afternoon": ("1310", "1405"),
    }
    for name, expected in expected_rounds.items():
        if expected[0] not in completed_tuple:
            continue
        round_state = rounds.get(name) if isinstance(rounds, dict) else None
        actual = (
            str(round_state.get("planning_stage", "")),
            str(round_state.get("release_stage", "")),
        ) if isinstance(round_state, dict) else ("", "")
        if actual != expected:
            raise ValueError(
                "portfolio state uses an incompatible %s schedule: expected %s->%s, "
                "found %s->%s; manual migration is required: %s"
                % (name, *expected, *actual, path)
            )
    return True, completed_tuple


def stage_artifacts(
    paths: PipelinePaths, trade_date: str, stage: PortfolioStage
) -> tuple[Path, Path, Path, Path]:
    window = STAGE_CONTRACTS[stage].execution_window
    stem = "zzq_portfolio_%s_%s" % (trade_date, window)
    return (
        paths.target_root / (stem + ".csv"),
        paths.target_root / (stem + "_sellable.csv"),
        paths.target_root / (stem + "_audit.json"),
        paths.order_root / (stem + "_orders.csv"),
    )


def timing_commit_status(
    paths: PipelinePaths, trade_date: str, stage: TimingStage
) -> str:
    state_path = paths.timing_state_root / (trade_date + ".json")
    audit_path = paths.timing_audit_root / (trade_date + "_" + stage + "_timing.json")
    signal_path = paths.timing_signal_root / (trade_date + "_" + stage + "_timing.csv")
    state = read_json_object(state_path) if state_path.is_file() else None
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
    if stage == "1310" and (
        not isinstance(state, dict) or not isinstance(state.get("morning"), dict)
    ):
        return "missing_morning"
    return "missing"


def require_stage_order(
    paths: PipelinePaths, trade_date: str, stage: PortfolioStage
) -> bool:
    """Return True for an already committed stage; otherwise validate its prefix."""

    state_exists, completed = portfolio_state(paths, trade_date)
    if stage in completed:
        return True
    if stage == "0930" and state_exists:
        raise BlockedError("0930 state exists without a committed 0930 stage")
    required = STAGE_CONTRACTS[stage].required_completed
    if completed != required:
        raise BlockedError(
            "stage %s requires completed_stages=%s, found %s"
            % (stage, list(required), list(completed))
        )
    partial = [
        str(path)
        for path in stage_artifacts(paths, trade_date, stage)
        if path.exists()
    ]
    if partial:
        raise BlockedError(
            "stage %s has public artifacts without committed state; manual inspection "
            "is required: %s" % (stage, partial)
        )
    return False


def validate_stage_commit(
    paths: PipelinePaths, trade_date: str, stage: PortfolioStage
) -> dict[str, object]:
    state_exists, completed = portfolio_state(paths, trade_date)
    if not state_exists or stage not in completed:
        raise RuntimeError("stage %s did not commit portfolio state" % stage)
    artifacts = stage_artifacts(paths, trade_date, stage)
    missing = [str(path) for path in artifacts if not path.is_file()]
    if missing:
        raise RuntimeError("committed stage is missing public artifacts: %s" % missing)
    audit = read_json_object(artifacts[2])
    return {
        "trade_date": trade_date,
        "stage": stage,
        "run_status": str(audit.get("run_status", "missing")),
        "warnings": audit.get("warnings", []),
        "artifacts": [str(path.resolve()) for path in artifacts],
    }


def run_timing_calculation(
    paths: PipelinePaths,
    trade_date: str,
    stage: TimingStage,
    *,
    wait_for_window: bool,
    window_flush_delay_seconds: float = 6.0,
    previous_afternoon_code: Optional[str] = None,
    initialize_afternoon: bool = False,
    initial_morning_signal: Optional[Path] = None,
) -> dict[str, object]:
    """Run the fixed-slice timing application without any launch-time gate."""

    status = timing_commit_status(paths, trade_date, stage)
    if status == "committed":
        return {
            "trade_date": trade_date,
            "stage": stage,
            "invocation_status": "no_op_already_committed",
        }
    if status == "partial":
        raise BlockedError(
            "timing stage %s has partial artifacts; manual inspection is required"
            % stage
        )
    if initialize_afternoon and stage != "1310":
        raise ValueError("afternoon-only initialization is valid only for stage 1310")
    if previous_afternoon_code is not None and stage != "0936":
        raise ValueError("previous_afternoon_code is valid only for stage 0936")
    if initial_morning_signal is not None and not initialize_afternoon:
        raise ValueError("initial_morning_signal requires initialize_afternoon")
    if status == "missing_morning" and not initialize_afternoon:
        raise BlockedError("1310 timing requires committed current-day 0936 timing")

    from market_timing.run_timing_position import _parser, run

    argv = [
        "--trade-date",
        trade_date,
        "--stage",
        stage,
        "--timing-config",
        str(paths.timing_config),
        "--position-config",
        str(paths.position_config),
        "--state-root",
        str(paths.timing_state_root),
        "--audit-root",
        str(paths.timing_audit_root),
        "--position-output-root",
        str(paths.timing_signal_root),
        "--window-flush-delay-seconds",
        str(window_flush_delay_seconds),
        "--min-valid-symbol-ratio",
        "0.8",
    ]
    if wait_for_window:
        argv.append("--wait-for-window")
    if previous_afternoon_code is not None:
        argv.extend(("--previous-afternoon-code", previous_afternoon_code))
    if initialize_afternoon:
        argv.append("--initialize-afternoon")
    if initial_morning_signal is not None:
        argv.extend(("--initial-morning-signal", str(initial_morning_signal)))
    result = run(_parser().parse_args(argv))
    if timing_commit_status(paths, trade_date, stage) != "committed":
        raise RuntimeError(
            "timing calculation returned without a complete CSV/state/audit triplet"
        )
    return dict(result)


def run_portfolio_calculation(
    paths: PipelinePaths,
    trade_date: str,
    stage: PortfolioStage,
    *,
    previous_position: Optional[Path] = None,
    previous_raw_exposure: Optional[str] = None,
) -> dict[str, object]:
    """Call the unchanged portfolio application core through its public run path."""

    already_committed = require_stage_order(paths, trade_date, stage)
    if already_committed:
        commit = validate_stage_commit(paths, trade_date, stage)
        commit["invocation_status"] = "no_op_already_completed"
        return commit

    timing_stage = STAGE_CONTRACTS[stage].timing_stage
    if timing_stage is not None:
        timing_status = timing_commit_status(paths, trade_date, timing_stage)
        if timing_status != "committed":
            raise BlockedError(
                "portfolio stage %s requires committed %s timing, found %s"
                % (stage, timing_stage, timing_status)
            )

    from get_position.run_intraday_rebalance import _parser, run

    argv = [
        "--config",
        str(paths.position_config),
        "--trade-date",
        trade_date,
        "--stage",
        stage,
    ]
    price_mode = STAGE_CONTRACTS[stage].price_mode
    if price_mode is not None:
        argv.extend(("--price-mode", price_mode))
    if previous_position is not None:
        argv.extend(("--previous-position", str(Path(previous_position))))
    if previous_raw_exposure is not None:
        argv.extend(("--previous-raw-exposure", str(previous_raw_exposure)))
    result = dict(run(_parser().parse_args(argv)))
    result["commit"] = validate_stage_commit(paths, trade_date, stage)
    return result


def sync_signal(paths: PipelinePaths, trade_date: str) -> CommandOutcome:
    return run_checked_command(
        (paths.sync_script, "signal", trade_date), cwd=paths.repo_root
    )


def sync_position_stage(
    paths: PipelinePaths, trade_date: str, stage: PortfolioStage
) -> CommandOutcome:
    validate_stage_commit(paths, trade_date, stage)
    return run_checked_command(
        (paths.sync_script, "position-stage", stage, trade_date),
        cwd=paths.repo_root,
    )


def run_data_sync(
    paths: PipelinePaths, job: str, trade_date: Optional[str] = None
) -> CommandOutcome:
    commands = {
        "training": paths.training_sync_script,
        "market_timing": paths.market_timing_sync_script,
        "noon": paths.noon_sync_script,
    }
    try:
        script = commands[job]
    except KeyError as exc:
        raise ValueError("unsupported data sync job: %s" % job) from exc
    command: tuple[str | Path, ...] = (script,)
    if trade_date is not None and job in {"market_timing", "noon"}:
        command += (trade_date,)
    return run_checked_command(command, cwd=paths.repo_root)


def run_live_signal(
    paths: PipelinePaths, slot: str, trade_date: Optional[str] = None
) -> CommandOutcome:
    if slot not in {"0400", "0910"}:
        raise ValueError("slot must be 0400 or 0910")
    command: list[str | Path] = [
        paths.python,
        paths.live_signal_root / "run_live_daily_signal.py",
        "--config",
        paths.live_signal_config,
        "--slot",
        slot,
    ]
    if trade_date is not None:
        command.extend(("--trade-date", trade_date))
    return run_checked_command(
        command,
        cwd=paths.live_signal_root,
        timeout_seconds=6 * 60 * 60,
    )


def run_scheduled_eod(paths: PipelinePaths) -> CommandOutcome:
    """Use the hardened EOD preflight/permission wrapper for scheduled runs."""

    return run_checked_command(
        (paths.python, paths.eod_event_script),
        cwd=paths.repo_root,
        timeout_seconds=6 * 60 * 60,
    )


def run_manual_eod(paths: PipelinePaths, trade_date: str) -> CommandOutcome:
    """Explicit backfill entry point; unlike the scheduled wrapper it has no clock gate."""

    return run_checked_command(
        (
            paths.python,
            "-m",
            "fake_portfolio.run_eod",
            "--config",
            paths.fake_portfolio_config,
            "--trade-date",
            trade_date,
        ),
        cwd=paths.repo_root,
        timeout_seconds=6 * 60 * 60,
    )
