from __future__ import annotations

from pathlib import Path
from typing import Optional

import pandas as pd


def _normalize_session(value: object) -> pd.Timestamp:
    session = pd.Timestamp(value)
    if session.tzinfo is not None:
        session = session.tz_localize(None)
    return session.normalize()


def _load_local_sessions(path: Path) -> pd.DatetimeIndex:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    if path.suffix.lower() == ".csv":
        frame = pd.read_csv(path)
    elif path.suffix.lower() in {".pkl", ".pickle"}:
        frame = pd.read_pickle(path)
    else:
        frame = pd.read_parquet(path)

    for flag in ("is_session", "is_open"):
        if flag in frame.columns:
            values = frame[flag]
            if pd.api.types.is_bool_dtype(values):
                mask = values
            else:
                mask = values.astype(str).str.strip().str.lower().isin(
                    {"1", "true", "open", "trading"}
                )
            frame = frame.loc[mask]
            break
    if "date" in frame.columns:
        values = frame["date"]
    elif len(frame.columns) == 1:
        values = frame.iloc[:, 0]
    else:
        values = frame.index
    sessions = pd.DatetimeIndex(pd.to_datetime(values))
    if sessions.tz is not None:
        sessions = sessions.tz_localize(None)
    sessions = sessions.normalize().unique().sort_values()
    if len(sessions) == 0:
        raise ValueError("trading calendar contains no sessions: %s" % path)
    return sessions


class TradingCalendar:
    """Session-date operations backed by XSHG or an authoritative local file."""

    def __init__(
        self, name: str = "XSHG", local_path: Optional[Path] = None
    ) -> None:
        self.name = str(name).strip() or "XSHG"
        self.local_path = Path(local_path) if local_path is not None else None
        self._sessions: Optional[pd.DatetimeIndex] = None
        self._calendar = None
        if self.local_path is not None:
            self._sessions = _load_local_sessions(self.local_path)
            self.source = str(self.local_path.resolve())
        else:
            import exchange_calendars as xcals

            self._calendar = xcals.get_calendar(self.name)
            self.source = "exchange_calendars:%s" % self.name

    def is_session(self, value: object) -> bool:
        session = _normalize_session(value)
        if self._sessions is not None:
            return session in self._sessions
        return bool(self._calendar.is_session(session))

    def session_offset(self, value: object, count: int) -> pd.Timestamp:
        session = _normalize_session(value)
        if not self.is_session(session):
            raise ValueError("date is not a trading session: %s" % session.date())
        if self._sessions is not None:
            position = int(self._sessions.get_loc(session))
            target = position + int(count)
            if target < 0 or target >= len(self._sessions):
                raise ValueError("trading calendar does not cover requested offset")
            return pd.Timestamp(self._sessions[target])
        return _normalize_session(self._calendar.session_offset(session, int(count)))

    def previous_session(self, value: object) -> pd.Timestamp:
        return self.session_offset(value, -1)

    def next_session(self, value: object) -> pd.Timestamp:
        return self.session_offset(value, 1)

    def ending_window(self, end: object, count: int) -> pd.DatetimeIndex:
        end_session = _normalize_session(end)
        if count <= 0:
            raise ValueError("session window count must be positive")
        if not self.is_session(end_session):
            raise ValueError("window end is not a trading session: %s" % end_session.date())
        if self._sessions is not None:
            position = int(self._sessions.get_loc(end_session))
            start = position - int(count) + 1
            if start < 0:
                raise ValueError("trading calendar has fewer than %d prior sessions" % count)
            result = self._sessions[start : position + 1]
        else:
            result = self._calendar.sessions_window(end_session, -int(count))
        result = pd.DatetimeIndex(result)
        if result.tz is not None:
            result = result.tz_localize(None)
        if len(result) != count:
            raise ValueError("expected %d sessions, got %d" % (count, len(result)))
        return result.normalize()

    def sessions_in_range(self, start: object, end: object) -> pd.DatetimeIndex:
        start_session = _normalize_session(start)
        end_session = _normalize_session(end)
        if self._sessions is not None:
            result = self._sessions[
                (self._sessions >= start_session) & (self._sessions <= end_session)
            ]
        else:
            result = self._calendar.sessions_in_range(start_session, end_session)
        result = pd.DatetimeIndex(result)
        if result.tz is not None:
            result = result.tz_localize(None)
        return result.normalize()

    def session_distance(self, start: object, end: object) -> int:
        start_session = _normalize_session(start)
        end_session = _normalize_session(end)
        if start_session > end_session:
            raise ValueError("session distance start is after end")
        sessions = self.sessions_in_range(start_session, end_session)
        if len(sessions) == 0 or sessions[0] != start_session or sessions[-1] != end_session:
            raise ValueError("session distance endpoints must both be sessions")
        return int(len(sessions) - 1)
