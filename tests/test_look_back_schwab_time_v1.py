"""The look-back and the reprice read each value at Schwab's time, on SPY's stream of 2026-12-03.

The operator, message 584: Schwab's timestamp is the single source of truth; our clock only
measures the delay. tests/fixtures/real_spy_option_two_calls_2026_12_03.json: every
LEVELONE_OPTIONS item the record kept of two SPY 0DTE calls (the 550 call over 08:01 CT, deep in
the money, whose volatility and Greeks come in messages of their own with no trade; the 734 call
over the open's burst at 08:33-08:34 CT, when the messages reached us up to 7 s after Schwab sent
them), each put on the bus as the stream puts it and taken by the console's reader of the bus.

Two defects, both of our clock:
- A contract's look-back filed each value in the minute it was received, not the minute Schwab
  sent it: the 734 call's volume Schwab sent through 08:33:59.555 (8547) was filed in 08:34.
- A field counted as new only if the newest message brought it (its receive time the version's):
  a reader that fell behind took a version whose newest message was a quote, and the volatility
  and Greeks an earlier message brought were never taken (the 550 call at 08:01:16.76) and
  priced no levels.
"""

from __future__ import annotations

from itertools import groupby

import pytest

from app.options.order_flow import streaming as ofs
from app.options.order_flow.state import OrderFlowState
from calc.option_window import LookBack
from stream_spine import LATEST, MessageBus
from tests.feed_live_helper import apply_record, on_the_bus
from tests.shared_helpers import fixture_json

FX = fixture_json("real_spy_option_two_calls_2026_12_03.json")
DAY, SVC = "2026-12-03", "LEVELONE_OPTIONS"
DEEP, AT_THE_MONEY = FX["symbols"]
#: 08:34 CT by Schwab's clock, the minute the burst's messages straddle
MINUTE_0834 = 1796308440 // 60
#: the 550 call's message that brought its volatility and Greeks (08:01:16.76 CT received), and
#: the quote received after it (08:01:23.04 CT), which a reader that fell behind took with it
BROUGHT, QUOTE = 1796306476.7612662, 1796306483.0415123


def _messages(symbol: str, until: float | None = None) -> list[dict]:
    """Return the fixture's messages of `symbol`, those received before `until` when given."""
    return [
        m
        for m in FX["messages"]
        if m["content"]["key"] == symbol and (until is None or m["ts_recv"] < until)
    ]


def _take(messages: list[dict], behind: float | None = None) -> OrderFlowState:
    """Put `messages` on a bus a frame at a time and take each version, as the console does.

    The reader takes what changed after each frame (streaming._bus_loop), but after the frame
    received at `behind`: it fell behind there, and takes it with the next one, merged.
    """
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    reader = bus.subscribe("", policy=LATEST)
    for received, frame in groupby(messages, key=lambda m: m["ts_recv"]):
        for m in frame:
            on_the_bus(bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
        if received != behind:
            for record in reader.taken(len(reader.changed)):
                apply_record(state, SVC, record)
    return state


def _look(state: OrderFlowState, symbol: str, start: int) -> LookBack:
    return state.look_back([symbol], DAY, start)[symbol]


def test_a_value_is_filed_in_the_minute_schwab_sent_it():
    """08:34's window starts at the volume Schwab sent by 08:33:59.555 CT: 8547, not 8497.

    By Schwab's clock the last message of 08:33 (sent 08:33:59.555, received 08:34:02.416)
    brought 8547; the first of 08:34 (sent 08:34:00.588) brought 8562. By the receive clock the
    five messages sent 08:33:55-59 fell in 08:34, and its window began at 8497. The volatility in
    force then is the one Schwab sent at 08:33:49.040.
    """
    look = _look(_take(_messages(AT_THE_MONEY)), AT_THE_MONEY, MINUTE_0834)
    assert look.volume_ends == (8547.0, 8604.0)
    assert look.iv_ends == (28.89722028, 28.81422894)


def test_a_reader_that_fell_behind_takes_every_value_the_versions_it_merged_brought():
    """The 550 call's volatility of 08:01:16.76 is taken, though a quote came after it.

    The reader took the two messages as one version, whose newest brought only a quote: the
    volatility is the one Schwab sent, 313.45315934, as the reader that kept up takes it.
    """
    messages = _messages(DEEP, until=QUOTE + 1)
    start = int(messages[0]["timestamp"] // 60_000) + 1  # after the record's one minute: the newest
    kept_up = _look(_take(messages), DEEP, start)
    behind = _look(_take(messages, behind=BROUGHT), DEEP, start)
    assert kept_up.iv_ends == (313.45315934, 313.45315934)
    assert behind.iv_ends == kept_up.iv_ends


@pytest.fixture
def ticks():
    """Return the symbols the console's bus reader ticked (streaming.FEED.on_tick), in order."""
    held, seen = ofs.FEED.on_tick, []
    ofs.FEED.on_tick = seen.append
    try:
        yield seen
    finally:
        ofs.FEED.on_tick = held


@pytest.mark.usefixtures("feed")
def test_a_reader_that_fell_behind_reprices_on_the_greeks_the_versions_it_merged_brought(ticks):
    """The version of the 550 call's Greeks and the quote after them ticks its levels' reprice.

    INDUCED: the reader fell behind over the two messages, as it does when the open's burst
    outruns it (the 734 call's, above).
    """
    bus = MessageBus()
    reader = bus.subscribe("", policy=LATEST)
    for m in _messages(DEEP, until=QUOTE + 1):
        on_the_bus(bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
        if m["ts_recv"] != BROUGHT:
            for topic, record in reader.taken(len(reader.changed)):
                ofs._apply_option_quote(topic, record)
    # the first message brought Greeks; the 08:01:16.76 Greeks came with the quote after them
    assert ticks == [DEEP, DEEP]
