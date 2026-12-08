"""Schwab -> the tape. A print's size is the count Schwab sent; the screen rounds it.

Real data: SPY's LEVELONE_EQUITIES messages of 2026-11-13 from 10:00 ET as the capture daemon
recorded them (tests/fixtures/real_spy_levelone_2026_11_13_1000et.json).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

import calc.l1_trade_observation as l1
from app.options.order_flow.state import OrderFlowState
from calc.order_flow import FlowInput, OrderFlowEngine, compute_cum_delta_slope
from stream_spine import MessageBus
from tests.feed_live_helper import apply_record, on_the_bus

EQ = "LEVELONE_EQUITIES"

_MSGS = json.loads(
    (Path(__file__).parent / "fixtures" / "real_spy_levelone_2026_11_13_1000et.json").read_text(
        encoding="utf-8"
    )
)["messages"]


def test_a_print_keeps_the_size_schwab_sent():
    """LAST_SIZE is the count Schwab sent, and the signed size on the tape is that same count.

    The stream's first three messages hold one sized print: 92 shares at 754.29. Its own
    message's quote, 754.30 / 754.32, Schwab timed 6 ms after the trade; the quote in force when
    it traded is the second message's 754.25 / 754.28. The print is above that midpoint, so it
    signs +1 (each message on the bus as the daemon puts it, and its record to the live state as
    the console takes it).
    """
    printed = l1.extract_vendor_print(_MSGS[2]["content"])
    assert printed is not None and printed.LAST_SIZE == 92
    sent = _MSGS[2]["content"]
    assert sent["QUOTE_TIME_MILLIS"] - sent["TRADE_TIME_MILLIS"] == 6
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    for m in _MSGS[:3]:
        apply_record(state, EQ, on_the_bus(bus, EQ, m["content"], m["ts_recv"]))
    points = l1.iter_signed_cum_points(
        state.prints("SPY"), _MSGS[2]["content"]["TRADE_TIME_MILLIS"]
    )
    assert points[-1][1] == 92


def _tape(messages: list[dict]) -> list[l1.KeptPrint]:
    """SPY's prints as the console holds them after `messages` (each on the bus, then taken in)."""
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    for m in messages:
        apply_record(state, EQ, on_the_bus(bus, EQ, m["content"], m["ts_recv"]))
    return state.prints("SPY")


def test_the_slope_is_taken_over_the_window_served_beside_the_cumulative_delta():
    """Every print the cumulative delta sums, its window served beside it, and none other.

    docs/derived_register.md: the least-squares slope of that running sum over the window. SPY's
    111 prints with a size and a trade time (09:00 to 09:01 CT) give one slope, per second, at
    the last message and two minutes on: no clock window of its own leaves prints out.
    """
    prints = _tape(_MSGS)
    points = l1.iter_signed_cum_points(prints, None)
    assert len(points) == 111
    xs = np.array([t for t, _cum in points])
    ys = np.array([cum for _t, cum in points])
    expected = float(np.polyfit(xs - xs[0], ys, 1)[0])
    now = _MSGS[-1]["ts_recv"]
    for at in (now, now + 120.0):
        flow = OrderFlowEngine().compute(FlowInput(newest_book=None, tape_prints=prints), now=at)
        assert flow["cum_delta_proxy"] == ys[-1] == -261.0
        assert flow["cum_delta_slope"] is not None
        assert math.isclose(flow["cum_delta_slope"], expected, rel_tol=1e-9), at
        assert flow["cum_delta_slope_text"] == "-4.538"


def test_the_slope_is_not_known_when_nothing_was_signed_or_every_print_has_one_time():
    """INDUCED on SPY's messages: their bids and asks taken out, then two prints at one time.

    With no quote in force no print is signed: the cumulative delta is "-" and so is its slope.
    Two prints traded at one millisecond have no slope (a line through one instant).
    """
    unquoted = [
        {
            **m,
            "content": {
                k: v for k, v in m["content"].items() if k not in ("BID_PRICE", "ASK_PRICE")
            },
        }
        for m in _MSGS
    ]
    flow = OrderFlowEngine().compute(
        FlowInput(newest_book=None, tape_prints=_tape(unquoted)), now=_MSGS[-1]["ts_recv"]
    )
    assert (flow["cum_delta_proxy"], flow["cum_delta_slope"]) == (None, None)
    assert flow["cum_delta_slope_text"] is None
    prints = _tape(_MSGS)
    one_time = [p._replace(TRADE_TIME_MILLIS=prints[0].TRADE_TIME_MILLIS) for p in prints]
    assert l1.compute_cum_delta_proxy(one_time) == -261.0
    assert compute_cum_delta_slope(one_time) is None
