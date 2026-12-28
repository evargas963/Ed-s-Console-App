"""The dealer position's morning check against Schwab's new open interest (redesign build, step 4).

A session's estimate of what its trades added to the dealers' side of each strike is kept with
that morning's open interest, and checked the next session against the open interest Schwab
then sends: the share of strikes whose estimated and real changes have one sign. On Schwab's own
/chains answers of two mornings (tests/fixtures/real_spy_open_interest_two_mornings_2026_12_24
.json: SPY's 2026-12-31 contracts at 680, 690 and 700), through the real code.
"""

from __future__ import annotations

from datetime import datetime

import pytest

import server
import time_et
from app.options.order_flow import state as ofls
from calc.dealer_position import PositionMark, position_check, position_marks
from calc.leveraged_funds import FUNDS, Fund, fund_marks
from calc.matrix_report import DayMark, fund_trust, position_match, side_trust
from option_contract import read_chain
from push import report_card
from state import matrix_record_store
from tests.feed_live_helper import publish_capture
from tests.shared_helpers import fixture_json
from time_et import ET

_SENT = fixture_json("real_spy_open_interest_two_mornings_2026_12_24.json")
#: the contracts as Schwab sent them after the close of 2026-12-23 and on the next morning
BEFORE = read_chain(_SENT["session_before"]["contracts"])
AFTER = read_chain(_SENT["morning_after"]["contracts"])
EXPIRY = BEFORE[0].expirationDate
#: INDUCED: what the trades of 2026-12-23 were estimated to add to the dealers' side, by contract
#: (the record of that day's signed trades is not captured): 680 up, 690 down, 700 up
CHANGES = {
    "SPY   261231C00680000": 40.0,
    "SPY   261231P00680000": 10.0,
    "SPY   261231C00690000": -25.0,
    "SPY   261231C00700000": 300.0,
    "SPY   261231P00700000": -100.0,
}
TK = "SPY"


def _day(call_et_date: str) -> DayMark:
    """Return a marked session of `call_et_date` that judged nothing (INDUCED)."""
    return {
        "call_et_date": call_et_date,
        "scores_judged": 0,
        "scores_beat": 0,
        "tweaks": {
            "moved_ratio": None,
            "stretch_ratio": None,
            "drift_slope": None,
            "lean_right": None,
            "hold_right_pct": None,
            "first_hour_pct": None,
        },
        "strike_days": [],
    }


def _marks() -> list[PositionMark]:
    return position_marks(BEFORE, CHANGES)


def test_a_strikes_mark_is_its_contracts_changes_and_that_mornings_open_interest():
    """Each strike's contracts summed: the change, and Schwab's openInterest of 2026-12-23."""
    assert EXPIRY is not None
    assert _marks() == [
        {
            "expirationDate": EXPIRY,
            "strikePrice": 680.0,
            "position_change": 50.0,
            "strike_open_interest": 837 + 26848,
        },
        {
            "expirationDate": EXPIRY,
            "strikePrice": 690.0,
            "position_change": -25.0,
            "strike_open_interest": 1526 + 31035,
        },
        {
            "expirationDate": EXPIRY,
            "strikePrice": 700.0,
            "position_change": 200.0,
            "strike_open_interest": 5953 + 40416,
        },
    ]
    # a strike whose changes sum to 0 is not kept, nor one no trade moved
    even = {"SPY   261231C00680000": 40.0, "SPY   261231P00680000": -40.0}
    assert position_marks(BEFORE, even) == []
    assert position_marks(BEFORE, {}) == []


def test_the_morning_check_counts_the_strikes_whose_two_changes_have_one_sign():
    """Schwab's open interest fell at 680 and 690 and rose at 700 by the next morning.

    680: 27,685 to 26,348; 690: 32,561 to 31,066; 700: 46,369 to 47,678. The estimate said up,
    down, up: 690 and 700 match, 680 does not.
    """
    assert position_check(_marks(), AFTER) == {"strikes_checked": 3, "strikes_matched": 2}
    # against the same morning's open interest no strike changed: none is checked
    assert position_check(_marks(), BEFORE) == {"strikes_checked": 0, "strikes_matched": 0}
    # a strike no longer listed (an expiry that settled) is not checked
    listed = [c for c in AFTER if c.strikePrice != 700.0]
    assert position_check(_marks(), listed) == {"strikes_checked": 2, "strikes_matched": 1}
    # nor one whose open interest Schwab did not send for a contract (INDUCED)
    unsent = read_chain(
        [
            {**c, "openInterest": None} if c["symbol"] == "SPY   261231P00690000" else c
            for c in _SENT["morning_after"]["contracts"]
        ]
    )
    assert position_check(_marks(), unsent) == {"strikes_checked": 2, "strikes_matched": 1}


def test_the_record_of_mornings_says_the_share_matched_and_how_many_mornings():
    """The mornings together; a morning that checked no strike is not one; none: said why."""
    none = position_match([_day("2026-12-22")])
    assert (none.mornings_checked, none.matched_pct, none.match_limits) == (0, None, None)
    assert report_card._position_said([_day("2026-12-22")]) == (
        None,
        report_card.NO_MORNING_CHECKED,
    )
    days: list[DayMark] = [
        {**_day("2026-12-23"), "position_marks": _marks()},
        {**_day("2026-12-24"), "position_check": position_check(_marks(), AFTER)},
        # INDUCED: a later morning that checked 1 strike and matched it, and one that checked none
        {**_day("2026-12-28"), "position_check": {"strikes_checked": 1, "strikes_matched": 1}},
        {**_day("2026-12-29"), "position_check": {"strikes_checked": 0, "strikes_matched": 0}},
    ]
    match = position_match(days)
    assert (match.mornings_checked, match.matched_pct, match.match_limits) == (2, 75.0, None)
    assert report_card._position_said(days) == (
        "75% of strikes matched",
        "chance alone gives 50% · 2 mornings",
    )


def test_each_parts_own_mornings_set_its_trust():
    """INDUCED mornings: the measured and the estimated sides are checked apart.

    No morning of a part: its prior alone (the measured sides' published 72.30%, a coin for
    the estimated). A morning of the whole position (position_check) moves neither: it cannot
    say which part was right.
    """
    none = side_trust([{**_day("2026-12-28"), "position_check": position_check(_marks(), AFTER)}])
    assert (none.measured, none.estimated) == (pytest.approx(0.446), 0.0)
    assert (none.measured_mornings, none.estimated_mornings) == (0, 0)
    days: list[DayMark] = [
        {
            **_day(f"2027-01-{n + 1:02d}"),
            "measured_check": {"strikes_checked": 10, "strikes_matched": 5},
            "estimated_check": {"strikes_checked": 10, "strikes_matched": 6},
        }
        for n in range(20)
    ]
    # a morning that checked no strike of a part is not one of its mornings
    days.append(
        {
            **_day("2027-01-21"),
            "measured_check": {"strikes_checked": 0, "strikes_matched": 0},
        }
    )
    trust = side_trust(days)
    assert (trust.measured_mornings, trust.estimated_mornings) == (20, 20)
    # measured: (72.30 + 50) / 2 = 61.15% right, the gain 22.3%; estimated: 55%, the gain 10%
    assert (trust.measured, trust.estimated) == (pytest.approx(0.223), pytest.approx(0.10))


def test_twenty_mornings_give_the_range_of_their_mean():
    """INDUCED: twenty mornings, ten matching 6 of 10 strikes and ten 7 of 10."""
    days: list[DayMark] = [
        {
            **_day(f"2027-01-{n + 1:02d}"),
            "position_check": {"strikes_checked": 10, "strikes_matched": 6 + n % 2},
        }
        for n in range(20)
    ]
    match = position_match(days)
    assert match.matched_pct == 65.0
    assert match.match_limits is not None
    low, high = match.match_limits
    assert 60 < low < 65 < high < 70
    text, said = report_card._position_said(days)
    assert text == "65% of strikes matched"
    assert said == "chance alone gives 50% · range 63% to 67% · 20 mornings"


def test_a_sessions_mark_keeps_its_marks_and_checks_the_session_before():
    """2026-12-24's mark, with its chain published: the check of 2026-12-23's marks.

    INDUCED: the price the chain is published at (690.00), and no trade of 2026-12-24 held, so
    its own marks are none. A mark made on a later date than the session's own keeps nothing.
    """
    at = datetime(2026, 12, 24, 13, 5, tzinfo=ET)  # after that day's 13:00 ET close
    publish_capture(
        TK, _SENT["morning_after"]["contracts"], at.timestamp(), 690.0, "2026-12-24", at
    )
    # INDUCED: the session before kept its two parts apart, the measured sides' the marks of
    # the whole and the estimated sides' one strike (700, said up; its open interest rose)
    estimated = position_marks(BEFORE, {"SPY   261231C00700000": 60.0})
    assert matrix_record_store.add_day(
        TK,
        {
            **_day("2026-12-23"),
            "position_marks": _marks(),
            "measured_marks": _marks(),
            "estimated_marks": estimated,
        },
    )
    day = _day("2026-12-24")
    server._position_record(TK, day, at)
    assert day.get("position_marks") == []
    assert day.get("position_check") == {"strikes_checked": 3, "strikes_matched": 2}
    # each part is marked and checked alone, the same way
    assert (day.get("measured_marks"), day.get("estimated_marks")) == ([], [])
    assert day.get("measured_check") == {"strikes_checked": 3, "strikes_matched": 2}
    assert day.get("estimated_check") == {"strikes_checked": 1, "strikes_matched": 1}
    late = _day("2026-12-24")
    server._position_record(TK, late, datetime(2026, 12, 25, 9, 0, tzinfo=ET))
    assert "position_marks" not in late and "position_check" not in late
    assert "measured_marks" not in late and "estimated_check" not in late


def test_a_sessions_mark_checks_the_funds_of_the_session_before():
    """INDUCED funds: SPY's listed funds of 2026-12-23 against those held on 2026-12-24.

    Each fund held with the shares it had and its close moved by its multiple of the day's
    1%: no money in or out, so the trade the rule worked out is the one the check finds. A
    mark made on a later date than the session's own keeps nothing, and neither does one
    while a listed fund is not held.
    """
    at = datetime(2026, 12, 24, 13, 5, tzinfo=ET)
    before = [Fund(s, 200.0, 1_000_000.0, 50.0) for s in FUNDS[TK]]
    after = [Fund(f.symbol, 200.0, 1_000_000.0, 50.0 * 1.02) for f in before]
    assert matrix_record_store.add_day(
        TK,
        {
            **_day("2026-12-23"),
            "fund_marks": fund_marks(before),
            "REGULAR_MARKET_CHANGE_PERCENT": 1.0,
        },
    )
    try:
        ofls.push_funds(after, {}, at.timestamp())
        day = _day("2026-12-24")
        server._fund_record(TK, day, at)
        owed = len(before) * 1_000_000.0 * 50.0 * 2 * 0.01
        assert day.get("fund_check") == {
            "calculated_trade": pytest.approx(owed),
            "actual_trade": pytest.approx(owed),
        }
        assert fund_trust([day]).mornings == 1
        late = _day("2026-12-24")
        server._fund_record(TK, late, datetime(2026, 12, 25, 9, 0, tzinfo=ET))
        assert "fund_check" not in late and "fund_marks" not in late
        ofls.push_funds(after[1:], {}, at.timestamp())
        part = _day("2026-12-24")
        server._fund_record(TK, part, at)
        assert "fund_check" not in part and "fund_marks" not in part
    finally:
        ofls.push_funds([], {}, at.timestamp())


def test_a_check_is_made_only_when_schwabs_hours_say_no_session_lies_between():
    """On Schwab's captured hours (tests/fixtures/real_schwab_markets_2026_10_07.json).

    Two sessions in a row, a Friday and its Monday, and 2026-12-24 and 2026-12-28 (Schwab
    answered the holiday and both weekend dates: no regular session): checked. A session
    between, or a date between whose hours Schwab has not answered (unknown, after days off):
    no check.
    """
    assert server._no_session_between("2026-10-08", "2026-10-09") is True
    assert server._no_session_between("2026-10-09", "2026-10-12") is True
    assert server._no_session_between("2026-10-07", "2026-10-09") is False
    assert server._no_session_between("2026-12-24", "2026-12-28") is True
    assert time_et.session("2030-03-02") is None
    assert server._no_session_between("2030-03-01", "2030-03-04") is False


def test_marks_a_session_apart_are_not_checked():
    """2026-12-22's marks at 2026-12-24's mark: 2026-12-23 was a session, no check."""
    at = datetime(2026, 12, 24, 13, 5, tzinfo=ET)
    publish_capture(
        TK, _SENT["morning_after"]["contracts"], at.timestamp(), 690.0, "2026-12-24", at
    )
    assert matrix_record_store.add_day(TK, {**_day("2026-12-22"), "position_marks": _marks()})
    day = _day("2026-12-24")
    server._position_record(TK, day, at)
    assert day.get("position_marks") == []
    assert "position_check" not in day
