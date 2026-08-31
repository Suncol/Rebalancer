from __future__ import annotations

from typing import Optional

from prefect import flow, get_run_logger

from .contracts import STAGE_CONTRACTS, PortfolioStage, TimingStage
from .locking import intraday_date_lock
from .services import PipelinePaths
from .tasks import (
    manual_eod_task,
    portfolio_task,
    preflight_stage_task,
    resolve_session_task,
    sync_position_task,
    timing_task,
    timing_status_task,
    validate_stage_task,
)


@flow(
    name="manual-timing-backfill",
    retries=0,
    persist_result=False,
    log_prints=True,
)
def manual_timing_flow(
    trade_date: str,
    stage: TimingStage,
    *,
    wait_for_window: bool = False,
    previous_afternoon_code: Optional[str] = None,
    initialize_afternoon: bool = False,
    initial_morning_signal: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    """Read the stage's fixed MDL slice at any later time.

    If invoked just before a slice is complete, ``wait_for_window`` may be used.
    There is intentionally no exact launch-time or late-start restriction.
    """

    session = resolve_session_task(trade_date, require_session=True)
    assert session is not None
    paths = PipelinePaths.from_root(repo_root)
    with intraday_date_lock(paths.lock_root, trade_date):
        result = timing_task(
            trade_date,
            stage,
            wait_for_window=wait_for_window,
            previous_afternoon_code=previous_afternoon_code,
            initialize_afternoon=initialize_afternoon,
            initial_morning_signal=initial_morning_signal,
            repo_root=repo_root,
        )
    return {
        "mode": "manual",
        "operation": "timing",
        "trade_date": trade_date,
        "previous_session": session["previous_session"],
        "stage": stage,
        "result": result,
    }


@flow(
    name="manual-portfolio-stage",
    retries=0,
    persist_result=False,
    log_prints=True,
)
def manual_portfolio_stage_flow(
    trade_date: str,
    stage: PortfolioStage,
    *,
    run_timing_if_missing: bool = False,
    wait_for_window: bool = False,
    sync: bool = False,
    previous_position: Optional[str] = None,
    previous_raw_exposure: Optional[str] = None,
    previous_afternoon_code: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    """Operator-owned stage execution, separate from deployment-owned flows."""

    if (
        previous_position is not None or previous_raw_exposure is not None
    ) and stage != "0930":
        raise ValueError(
            "previous_position/previous_raw_exposure are valid only for stage 0930"
        )
    if previous_afternoon_code is not None and stage != "0936":
        raise ValueError("previous_afternoon_code is valid only for stage 0936")
    if run_timing_if_missing and STAGE_CONTRACTS[stage].timing_stage is None:
        raise ValueError("--with-timing is valid only for stage 0936 or 1310")
    session = resolve_session_task(trade_date, require_session=True)
    assert session is not None
    logger = get_run_logger()
    logger.info(
        "manual portfolio trade_date=%s previous_session=%s stage=%s sync=%s",
        trade_date,
        session["previous_session"],
        stage,
        sync,
    )
    paths = PipelinePaths.from_root(repo_root)
    with intraday_date_lock(paths.lock_root, trade_date):
        preflight = preflight_stage_task(trade_date, stage, repo_root)
        timing_result: Optional[dict[str, object]] = None
        portfolio_result: Optional[dict[str, object]] = None
        if not bool(preflight["already_committed"]):
            timing_stage = STAGE_CONTRACTS[stage].timing_stage
            if timing_stage is not None:
                timing_status = timing_status_task(
                    trade_date, timing_stage, repo_root
                )
                if timing_status != "committed" and run_timing_if_missing:
                    timing_result = timing_task(
                        trade_date,
                        timing_stage,
                        wait_for_window=wait_for_window,
                        previous_afternoon_code=previous_afternoon_code,
                        repo_root=repo_root,
                    )
            portfolio_result = portfolio_task(
                trade_date,
                stage,
                previous_position=previous_position,
                previous_raw_exposure=previous_raw_exposure,
                repo_root=repo_root,
            )
        commit = validate_stage_task(trade_date, stage, repo_root)
        sync_result = (
            sync_position_task(trade_date, stage, repo_root) if sync else None
        )
    return {
        "mode": "manual",
        "operation": "portfolio",
        "trade_date": trade_date,
        "previous_session": session["previous_session"],
        "stage": stage,
        "preflight": preflight,
        "timing": timing_result,
        "portfolio": portfolio_result,
        "commit": commit,
        "sync": sync_result,
        "broker_order_sent": False,
    }


@flow(
    name="manual-level2-eod-backfill",
    retries=0,
    persist_result=False,
    log_prints=True,
    timeout_seconds=6 * 60 * 60,
)
def manual_eod_flow(
    trade_date: str, repo_root: Optional[str] = None
) -> dict[str, object]:
    session = resolve_session_task(trade_date, require_session=True)
    assert session is not None
    return {
        "mode": "manual",
        "operation": "level2_eod",
        "trade_date": trade_date,
        "previous_session": session["previous_session"],
        "command": manual_eod_task(trade_date, repo_root),
    }
