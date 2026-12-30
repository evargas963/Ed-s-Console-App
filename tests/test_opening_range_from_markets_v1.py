"""The opening range is measured from the regular open Schwab's /markets sent for the date.

The sessions are Schwab's captured /markets answers (tests/conftest.py holds them through
time_et.record_markets): 2026-10-05 an open day (regular 09:30-16:00 ET), 2026-10-03 a closed
one. The answers held run from 2026-09-30 to 2027-10-07; none is held for 2025-06-02, so its
open is unknown.
"""

from datetime import datetime

from calc.liquidity_value_engine import Bar, OpeningRange, compute_opening_range
from calc.micro_structure import Candle
from time_et import ET, sessions


def _bar(day: str, hhmm: str, high: float, low: float) -> Bar:
    """Return a one-minute bar (bars_from_candles' own) starting at `hhmm` ET on `day`.

    It opens at its low and closes at its high: the opening range reads neither.
    """
    start = datetime.fromisoformat(f"{day}T{hhmm}").replace(tzinfo=ET)
    return start, Candle(start.timestamp(), low, high, low, high)


def test_the_range_is_the_bars_from_schwabs_open_for_the_configured_minutes():
    day = "2026-10-05"
    bars = [
        _bar(day, "09:29", 120, 80),  # before the open Schwab sent: not the range
        _bar(day, "09:30", 104, 101),
        _bar(day, "09:44", 106, 100),
        _bar(day, "09:45", 130, 70),  # the 16th minute: not the range
    ]
    day = datetime(2026, 10, 5).date()
    assert compute_opening_range(bars, day, sessions=sessions()) == (
        OpeningRange(orb_high=106, orb_low=100, orb_mid=103.0)
    )


def test_the_range_so_far_is_not_the_opening_range_before_its_minutes_pass():
    """At 09:44 ET, with the 09:45 bar not yet held, the 15 minutes have not passed.

    The range of the bars so far is not the opening range, served under its name: none is,
    until a bar from the window's end on is held (register audit, task 3 row 36).
    """
    day = "2026-10-05"
    bars = [_bar(day, "09:30", 104, 101), _bar(day, "09:44", 106, 100)]
    on = datetime(2026, 10, 5).date()
    assert compute_opening_range(bars, on, sessions=sessions()) is None
    bars.append(_bar(day, "09:45", 130, 70))
    assert compute_opening_range(bars, on, sessions=sessions()) == (
        OpeningRange(orb_high=106, orb_low=100, orb_mid=103.0)
    )


def test_a_closed_date_has_no_opening_range():
    bars = [_bar("2026-10-03", "09:35", 104, 101)]
    day = datetime(2026, 10, 3).date()
    assert compute_opening_range(bars, day, sessions=sessions()) is None


def test_a_date_whose_open_is_not_known_has_no_opening_range():
    bars = [_bar("2025-06-02", "09:35", 104, 101)]
    day = datetime(2025, 6, 2).date()
    assert compute_opening_range(bars, day, sessions=sessions()) is None
