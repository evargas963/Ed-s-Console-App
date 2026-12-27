"""Each ticker's calls of the Confluence matrix for its newest session, and its marked sessions.

Loaded from matrix_calls and matrix_days at the console's start
(server._load_stored_matrix_record), then each call as it is made and each session as it is marked
(add_call from server._keep_matrix_record, add_day from server._mark_matrix_day). Every reader
reads them here, never the database (docs/DATA_FLOW.md).
"""

from __future__ import annotations

import threading
from collections import Counter

from calc.matrix_report import CallSheet, DayMark, kept_slot, quarterly

_calls: dict[str, tuple[str, list[CallSheet]]] = {}
_days: dict[str, list[DayMark]] = {}
#: how many calls each ticker's session made, and in how many of its quarter hours a session
#: before its newest made one, by (ticker, ET date)
_made: Counter[tuple[str, str]] = Counter()
_quarters: Counter[tuple[str, str]] = Counter()
_lock = threading.Lock()


def add_call(tk: str, call_et_date: str, sheet: CallSheet) -> None:
    """Hold a call of `tk`'s matrix made on `call_et_date` (an ET date), after those held.

    Held: each quarter hour's first call, each minute's first call of the time left to the
    close inside a session's last 15 minutes, and the newest: the ones every reader reads
    (the scores: calc.matrix_report.quarterly, minutely, hourly, sheet_at; the last value:
    the newest; the slots: kept_slot). A
    page records every forecast it is sent, one a second or more, and the database holds
    each; a session of them held here would be 15 to 24 KB a call (measured 2026-12-27). A
    call of a newer session starts that session's list: the one before it is let go, but for
    how many it made and in how many quarter hours (its marked row is the record's).
    """
    with _lock:
        _made[tk, call_et_date] += 1
        held = _calls.get(tk)
        if held is None or held[0] != call_et_date:
            if held is not None:
                _quarters[tk, held[0]] = len(quarterly(held[1]))
            _calls[tk] = (call_et_date, [sheet])
            return
        sheets = held[1]
        # the newest held is let go when it is not its slot's first: an earlier one is
        if len(sheets) > 1 and kept_slot(sheets[-1]) == kept_slot(sheets[-2]):
            sheets.pop()
        sheets.append(sheet)


def hold_calls_made(tk: str, call_et_date: str, count: int) -> None:
    """Hold how many calls `tk`'s matrix made on `call_et_date`, as the Recorder kept them."""
    with _lock:
        _made[tk, call_et_date] = count


def hold_quarters_called(tk: str, call_et_date: str, quarters: int) -> None:
    """Hold in how many quarter hours of `call_et_date` `tk`'s matrix made a call.

    As the Recorder kept them.
    """
    with _lock:
        _quarters[tk, call_et_date] = quarters


def calls_made(tk: str, call_et_date: str) -> int:
    """Return how many calls `tk`'s matrix made on `call_et_date`; 0 with none recorded."""
    with _lock:
        return _made[tk, call_et_date]


def quarters_called(tk: str, call_et_date: str) -> int:
    """Return how many quarter hours of `call_et_date` hold a call of `tk`'s matrix.

    A session is whole when each of its quarter hours holds one (push.report_card): a page
    that shows the matrix records every forecast it is sent, many a quarter hour, and they
    are not a whole session's while a quarter hour has none.
    """
    with _lock:
        held = _calls.get(tk)
        if held is not None and held[0] == call_et_date:
            return len(quarterly(held[1]))
        return _quarters[tk, call_et_date]


def calls(tk: str) -> tuple[str | None, list[CallSheet]]:
    """Return (`tk`'s newest session with a call, its calls oldest first); (None, []) with none."""
    with _lock:
        held = _calls.get(tk)
        return (None, []) if held is None else (held[0], list(held[1]))


def tickers() -> list[str]:
    """Return every ticker with a call held."""
    with _lock:
        return list(_calls)


def add_day(tk: str, day: DayMark) -> bool:
    """Hold a marked session of `tk`, after those held (oldest first). True when it is new.

    A session already held (its `call_et_date`) is not held twice.
    """
    with _lock:
        held = _days.setdefault(tk, [])
        if any(known["call_et_date"] == day["call_et_date"] for known in held):
            return False
        held.append(day)
        return True


def days(tk: str) -> list[DayMark]:
    """Return `tk`'s marked sessions, oldest first."""
    with _lock:
        return list(_days[tk]) if tk in _days else []
