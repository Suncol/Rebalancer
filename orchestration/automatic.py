from __future__ import annotations

from datetime import datetime
from typing import Optional

from prefect import flow, get_run_logger
from prefect.runtime import flow_run

from .calendar import SHANGHAI
from .contracts import (
    AUTOMATIC_INTRADAY_EVENTS,
    STAGE_CONTRACTS,
    IntradayEvent,
)
from .locking import intraday_date_lock
from .services import BlockedError, PipelinePaths
from .tasks import (
    data_sync_task,
    live_signal_task,
    portfolio_task,
    preflight_stage_task,
    resolve_session_task,
    scheduled_eod_task,
    sync_position_task,
    sync_signal_task,
    timing_task,
    validate_stage_task,
)


def _scheduled_trade_date(explicit: Optional[str] = None) -> str:
    if explicit is not None:
        return str(explicit)
    scheduled = flow_run.scheduled_start_time
    if scheduled.tzinfo is None:
        raise ValueError("Prefect scheduled_start_time must be timezone-aware")
    return scheduled.astimezone(SHANGHAI).strftime("%Y%m%d")


def _is_stale_automatic_date(trade_date: str) -> bool:
    return datetime.now(SHANGHAI).strftime("%Y%m%d") != trade_date


def _enforce_automatic_deadline(event: IntradayEvent, trade_date: str) -> None:
    contract = AUTOMATIC_INTRADAY_EVENTS[event]
    current = datetime.now(SHANGHAI)
    if current.strftime("%Y%m%d") != trade_date:
        raise BlockedError(
            "automatic event %s is stale for %s; use the manual entry point"
            % (event, trade_date)
        )
    deadline = contract.latest_automatic_start
    if deadline is None:
        return
    if current.time().replace(tzinfo=None) >= deadline:
        raise BlockedError(
            "automatic event %s must start before %s Asia/Shanghai; use manual "
            "recovery after checking execution state"
            % (event, deadline.strftime("%H:%M:%S"))
        )


@flow(
    name="automatic-intraday-event",
    retries=0,
    persist_result=False,
    log_prints=True,
)
def automatic_intraday_event_flow(
    event: IntradayEvent,
    trade_date: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    """Run one deployment-owned event; this flow is never used for manual runs."""

    if event not in AUTOMATIC_INTRADAY_EVENTS:
        raise ValueError("unsupported automatic intraday event: %s" % event)
    scheduled_date = _scheduled_trade_date(trade_date)
    session = resolve_session_task(scheduled_date)
    if session is None:
        return {
            "event": event,
            "trade_date": scheduled_date,
            "status": "skipped_non_session",
        }
    date_text = session["trade_date"]
    logger = get_run_logger()
    logger.info(
        "automatic event=%s trade_date=%s previous_session=%s",
        event,
        date_text,
        session["previous_session"],
    )
    _enforce_automatic_deadline(event, date_text)

    if event == "signal":
        sync_result = sync_signal_task(date_text, repo_root)
        return {
            "event": event,
            "trade_date": date_text,
            "status": "completed",
            "sync": sync_result,
        }

    contract = AUTOMATIC_INTRADAY_EVENTS[event]
    assert contract.stage is not None
    paths = PipelinePaths.from_root(repo_root)
    with intraday_date_lock(paths.lock_root, date_text):
        if not contract.run_stage:
            commit = validate_stage_task(date_text, contract.stage, repo_root)
            sync_result = sync_position_task(date_text, contract.stage, repo_root)
            return {
                "event": event,
                "trade_date": date_text,
                "status": "completed",
                "commit": commit,
                "sync": sync_result,
            }

        preflight = preflight_stage_task(date_text, contract.stage, repo_root)
        timing_result: Optional[dict[str, object]] = None
        portfolio_result: Optional[dict[str, object]] = None
        if not bool(preflight["already_committed"]):
            timing_stage = STAGE_CONTRACTS[contract.stage].timing_stage
            if timing_stage is not None:
                timing_result = timing_task(
                    date_text,
                    timing_stage,
                    wait_for_window=True,
                    repo_root=repo_root,
                )
            portfolio_result = portfolio_task(
                date_text, contract.stage, repo_root=repo_root
            )
        commit = validate_stage_task(date_text, contract.stage, repo_root)
        sync_result = (
            sync_position_task(date_text, contract.stage, repo_root)
            if contract.sync_stage
            else None
        )
    return {
        "event": event,
        "trade_date": date_text,
        "previous_session": session["previous_session"],
        "status": "completed",
        "preflight": preflight,
        "timing": timing_result,
        "portfolio": portfolio_result,
        "commit": commit,
        "sync": sync_result,
    }


@flow(
    name="automatic-data-sync",
    retries=0,
    persist_result=False,
    log_prints=True,
)
def automatic_data_sync_flow(
    job: str,
    scheduled_date: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    date_text = _scheduled_trade_date(scheduled_date)
    if _is_stale_automatic_date(date_text):
        return {"job": job, "trade_date": date_text, "status": "skipped_stale_schedule"}
    return {
        "job": job,
        "trade_date": date_text,
        "status": "completed",
        "command": data_sync_task(job, date_text, repo_root),
    }


@flow(
    name="automatic-live-signal",
    retries=0,
    persist_result=False,
    log_prints=True,
    timeout_seconds=6 * 60 * 60,
)
def automatic_live_signal_flow(
    slot: str,
    trade_date: Optional[str] = None,
    repo_root: Optional[str] = None,
) -> dict[str, object]:
    date_text = _scheduled_trade_date(trade_date)
    if _is_stale_automatic_date(date_text):
        return {
            "slot": slot,
            "trade_date": date_text,
            "status": "skipped_stale_schedule",
        }
    return {
        "slot": slot,
        "trade_date": date_text,
        "status": "completed",
        "command": live_signal_task(slot, date_text, repo_root),
    }


@flow(
    name="automatic-level2-eod",
    retries=0,
    persist_result=False,
    log_prints=True,
    timeout_seconds=6 * 60 * 60,
)
def automatic_eod_flow(
    trade_date: Optional[str] = None, repo_root: Optional[str] = None
) -> dict[str, object]:
    scheduled_date = _scheduled_trade_date(trade_date)
    if _is_stale_automatic_date(scheduled_date):
        return {"trade_date": scheduled_date, "status": "skipped_stale_schedule"}
    session = resolve_session_task(scheduled_date)
    if session is None:
        return {"status": "skipped_non_session"}
    return {
        "trade_date": session["trade_date"],
        "status": "completed",
        "command": scheduled_eod_task(repo_root),
    }
