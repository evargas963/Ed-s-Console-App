"""The matrix's visits read the session's 1-minute bars alone, never every bar the store holds.

Real data: Schwab's SPY 1-minute bars of 2026-09-24 to 10-06 (10,567,
tests/fixtures/real_pricehistory_spy_tsla_2026_10_07.json), held oldest first as the bar store
holds them, and Schwab's /markets sessions (tests/conftest.py). Each strike's touches and holds
are worked out from that session's bars by the hold rates' rule (level_touches, touches_held).
"""

from __future__ import annotations

from datetime import datetime

from calc.liquidity_value_engine import (
    HOLD_MINUTES,
    bars_from_candles,
    level_touches,
    regular_open,
    touches_held,
    visits,
)
from calc.micro_structure import Candle
from calc.obligations import session_bars
from push import confluence as push_confluence
from state import bar_store, level_store
from tests.feed_live_helper import price_history
from tests.test_rest_quotes_reach_the_levels_v1 import _BEGUN as _RQ_BEGUN
from tests.test_rest_quotes_reach_the_levels_v1 import TK as _RQ_TK
from tests.test_rest_quotes_reach_the_levels_v1 import _daemon as _rq_daemon
from tests.test_rest_quotes_reach_the_levels_v1 import _put_chain as _rq_put_chain
from time_et import ET, sessions

#: 13:00 ET on Tuesday 2026-10-06, inside its regular session
NOON = datetime(2026, 10, 6, 13, 0, tzinfo=ET)


def _candles() -> list[Candle]:
    """SPY's captured 1-minute bars as the bar store holds them, oldest first."""
    sent = price_history("SPY", "1m")["body"]["candles"]
    return [
        Candle(c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
        for c in sorted(sent, key=lambda c: c["datetime"])
    ]


def test_the_visits_read_only_the_sessions_bars_and_count_them_as_before():
    """Each strike's touches and holds in the session so far; only its bars are read as bars.

    Before, the matrix read every held bar (10,567 here, up to the store's 50,000) into the
    bars' form on each build, to keep the one session's.
    """
    held = _candles()
    read: set[float] = set()

    class Counted(Candle):
        def __getattribute__(self, name: str) -> object:
            if name == "HIGH_PRICE":  # a bar whose range is read is a bar read as a bar
                read.add(super().__getattribute__("bar_start_ts"))
            return super().__getattribute__(name)

    counted: list[Candle] = [Counted(**c.__dict__) for c in held]
    hours = regular_open(sessions(), NOON)
    assert not isinstance(hours, str), hours
    session = [b for b in bars_from_candles(held) if hours[0] <= b[0] < hours[1]]
    assert 0 < len(session) < len(held) // 10, "one session among many held"
    strikes: list[float] = sorted({round(c.CLOSE_PRICE) for _at, c in session})
    got = visits(counted, strikes, NOON, sessions())
    assert not isinstance(got, str), got
    # the session's first bar has no bar before it, so it is no touch and its range is not read
    assert read == {c.bar_start_ts for _at, c in session[1:]}
    alone = {s: level_touches(session, [s], hours[0])[s] for s in strikes}
    by_time = dict(session)
    assert got == {s: touches_held(alone[s], s, by_time, HOLD_MINUTES[0]) for s in strikes}
    assert any(touches for touches, _holds in got.values()), "not vacuous: the price visited"


def test_a_matrix_build_reads_the_sessions_bars_not_every_bar_held():
    """A build of the matrix reads the session's bars and the newest sessions', never all held.

    SPY's 2026-11-20 chain published as tests/test_rest_quotes_reach_the_levels_v1 publishes it,
    and SPY's captured bars held in the bar store; the matrix built twice at 13:00 ET on 10-06.
    The second build is counted, the hold counts it shows answered then from their store.
    """
    read: set[float] = set()

    class Counted(Candle):
        def __getattribute__(self, name: str) -> object:
            if name == "HIGH_PRICE":
                read.add(super().__getattribute__("bar_start_ts"))
            return super().__getattribute__(name)

    held = _candles()
    hours = regular_open(sessions(), NOON)
    assert not isinstance(hours, str), hours
    session = [c for c in held if hours[0].timestamp() <= c.bar_start_ts < hours[1].timestamp()]
    _rq_daemon(_RQ_BEGUN)
    _rq_put_chain()
    for c in held:
        bar_store.keep_bar(_RQ_TK, Counted(**c.__dict__))
    published = level_store.published_levels(_RQ_TK)
    assert published is not None, "the chain published"
    expiry = next(iter({c.expirationDate for c in published.sent_chain}))
    first = push_confluence.confluence_payload(_RQ_TK, expiry, NOON)
    assert "rows" in first, first
    read.clear()
    again = push_confluence.confluence_payload(_RQ_TK, expiry, NOON)
    # the visits read the session's bars; what the market traded at each strike reads the
    # regular-hours bars of the newest sessions (calc.obligations.session_bars)
    traded = [b for b in session_bars(held, sessions(), NOON) if b.VOLUME is not None]
    assert len(session) < len(traded) < len(held) // 4, "the newest sessions, never all held"
    assert read == {c.bar_start_ts for c in session + traded}, (
        f"{len(read)} bars read as bars, of {len(held)} held"
    )
    assert again == first
