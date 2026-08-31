from __future__ import annotations

from pathlib import Path
from typing import Optional

from prefect import task
from prefect.cache_policies import NO_CACHE

from .calendar import resolve_trade_session
from .contracts import PortfolioStage, TimingStage
from .services import (
    PipelinePaths,
    require_stage_order,
    run_data_sync,
    run_live_signal,
    run_manual_eod,
    run_portfolio_calculation,
    run_scheduled_eod,
    run_timing_calculation,
    sync_position_stage,
    sync_signal,
    timing_commit_status,
    validate_stage_commit,
)


TASK_DEFAULTS = {
    "cache_policy": NO_CACHE,
    "persist_result": False,
    # Mutating trading tasks are deliberately not retried.  A process failure
    # can leave partial artifacts that must be inspected before any rerun.
    "retries": 0,
}


def _paths(repo_root: Optional[str]) -> PipelinePaths:
    return PipelinePaths.from_root(repo_root)


@task(name="resolve-xshg-session", **TASK_DEFAULTS)
def resolve_session_task(
    trade_date: Optional[str] = None, *, require_session: bool = False
) -> Optional[dict[str, str]]:
    session = resolve_trade_session(trade_date, require_session=require_session)
    if session is None:
        return None
    return {
        "trade_date": session.trade_date,
        "previous_session": session.previous_session,
    }


@task(name="preflight-portfolio-stage", **TASK_DEFAULTS)
def preflight_stage_task(
    trade_date: str, stage: PortfolioStage, repo_root: Optional[str] = None
) -> dict[str, object]:
    paths = _paths(repo_root)
    paths.validate_application_files()
    return {
        "trade_date": trade_date,
        "stage": stage,
        "already_committed": require_stage_order(paths, trade_date, stage),
    }


@task(name="inspect-timing-commit", **TASK_DEFAULTS)
def timing_status_task(
    trade_date: str, stage: TimingStage, repo_root: Optional[str] = None
) -> str:
    return timing_commit_status(_paths(repo_root), trade_date, stage)


@task(name="calculate-market-timing", **TASK_DEFAULTS)
def timing_task(
    trade_date: str,
    stage: TimingStage,
    *,
    wait_for_window: bool,
    previous_afternoon_code: Optional[str] = None,
    initialize_afternoon: bool = False,
    initial_morning_signal: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    return run_timing_calculation(
        _paths(repo_root),
        trade_date,
        stage,
        wait_for_window=wait_for_window,
        previous_afternoon_code=previous_afternoon_code,
        initialize_afternoon=initialize_afternoon,
        initial_morning_signal=(
            Path(initial_morning_signal) if initial_morning_signal else None
        ),
    )


@task(name="calculate-portfolio-stage", **TASK_DEFAULTS)
def portfolio_task(
    trade_date: str,
    stage: PortfolioStage,
    *,
    previous_position: Optional[str] = None,
    previous_raw_exposure: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    return run_portfolio_calculation(
        _paths(repo_root),
        trade_date,
        stage,
        previous_position=Path(previous_position) if previous_position else None,
        previous_raw_exposure=previous_raw_exposure,
    )


@task(name="validate-portfolio-commit", **TASK_DEFAULTS)
def validate_stage_task(
    trade_date: str, stage: PortfolioStage, repo_root: Optional[str] = None
) -> dict[str, object]:
    return validate_stage_commit(_paths(repo_root), trade_date, stage)


@task(name="sync-canonical-signal", **TASK_DEFAULTS)
def sync_signal_task(
    trade_date: str, repo_root: Optional[str] = None
) -> dict[str, object]:
    return sync_signal(_paths(repo_root), trade_date).to_dict()


@task(name="sync-public-target", **TASK_DEFAULTS)
def sync_position_task(
    trade_date: str, stage: PortfolioStage, repo_root: Optional[str] = None
) -> dict[str, object]:
    return sync_position_stage(_paths(repo_root), trade_date, stage).to_dict()


@task(name="sync-source-data", **TASK_DEFAULTS)
def data_sync_task(
    job: str,
    trade_date: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    return run_data_sync(_paths(repo_root), job, trade_date).to_dict()


@task(name="build-live-stock-signal", **TASK_DEFAULTS)
def live_signal_task(
    slot: str,
    trade_date: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    return run_live_signal(_paths(repo_root), slot, trade_date).to_dict()


@task(name="run-scheduled-level2-accounting", **TASK_DEFAULTS)
def scheduled_eod_task(repo_root: Optional[str] = None) -> dict[str, object]:
    return run_scheduled_eod(_paths(repo_root)).to_dict()


@task(name="run-manual-level2-accounting", **TASK_DEFAULTS)
def manual_eod_task(
    trade_date: str, repo_root: Optional[str] = None
) -> dict[str, object]:
    return run_manual_eod(_paths(repo_root), trade_date).to_dict()
