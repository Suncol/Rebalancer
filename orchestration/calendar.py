from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd


SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class TradeSession:
    trade_date: str
    previous_session: str


def _normalize_date(value: str) -> pd.Timestamp:
    text = str(value).strip()
    if len(text) != 8 or not text.isdigit():
        raise ValueError("trade_date must use YYYYMMDD")
    try:
        return pd.Timestamp(datetime.strptime(text, "%Y%m%d")).normalize()
    except ValueError as exc:
        raise ValueError("trade_date must use YYYYMMDD") from exc


def resolve_trade_session(
    trade_date: Optional[str] = None,
    *,
    now: Optional[datetime] = None,
    require_session: bool = False,
) -> Optional[TradeSession]:
    """Resolve a date with the XSHG calendar, never calendar-day arithmetic."""

    if trade_date is None:
        current = now if now is not None else datetime.now(SHANGHAI)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        session_date = pd.Timestamp(current.astimezone(SHANGHAI).date())
    else:
        session_date = _normalize_date(trade_date)
    calendar = xcals.get_calendar("XSHG")
    if not calendar.is_session(session_date):
        if require_session:
            raise ValueError(
                "%s is not an XSHG session" % session_date.strftime("%Y%m%d")
            )
        return None
    previous = calendar.previous_session(session_date)
    return TradeSession(
        trade_date=session_date.strftime("%Y%m%d"),
        previous_session=previous.strftime("%Y%m%d"),
    )

