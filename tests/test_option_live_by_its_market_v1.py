"""An option contract is live only while its own option market is open (docs/DATA_FLOW.md D5).

Schwab's /markets answer for the half day of 2026-11-27 (tests/fixtures/real_schwab_markets_
2026_10_07.json) closes the stock options (EQO) at 13:00 ET and the index options (IND) at
13:15. A contract's market is its chain's ticker's (time_et.option_close_product): CRWD's
options are stock options; SPY's are on the exchanges' 4:15 p.m. list, so they follow IND's
close. Real chains: CRWD's and SPY's captured 2026-10-07 (tests/real_chains.py), published as the
program publishes a chain. INDUCED: the daemon's heartbeat holding each contract on
LEVELONE_OPTIONS at each instant.
"""

from __future__ import annotations

import json
from datetime import datetime

import live_market_plane as lmp
import time_et
from state import level_store
from tests.feed_live_helper import daemon_status, mark_feed_down, publish_capture
from tests.real_chains import CRWD, SPY_0DTE
from tests.shared_helpers import fixture_json
from time_et import ET

_HALF_DAY = json.loads(
    fixture_json("real_schwab_markets_2026_10_07.json")["answers"]["2026-11-27"]["body"]
)


def _forget(tk: str) -> None:
    with level_store._lock:
        level_store._levels.pop(tk, None)
    mark_feed_down()


def _state(symbol: str, hh: int, mm: int) -> tuple[str, str | None]:
    """Return the contract's state by the one live rule at hh:mm ET on 2026-11-27, it streamed."""
    now = datetime(2026, 11, 27, hh, mm, tzinfo=ET).timestamp()
    lmp.record_feed_heartbeat(
        daemon_status(now, schwab_socket_open=True, held_symbols={"LEVELONE_OPTIONS": [symbol]})
    )
    return lmp.live_state(symbol, "LEVELONE_OPTIONS", now)


def test_a_stock_option_is_not_live_after_its_own_market_closes_on_a_half_day():
    time_et.record_markets(_HALF_DAY)
    outside = (lmp.NOT_LIVE, "outside Schwab's option market hours")
    for held, closes in ((CRWD, (13, 0)), (SPY_0DTE, (13, 15))):
        tk, at = held.ticker, held.now
        try:
            publish_capture(tk, held.chain, at.timestamp(), held.spot, at.date().isoformat(), at)
            symbol = held.chain[0]["symbol"]
            assert level_store.listing_ticker(symbol) == tk
            hh, mm = closes
            assert _state(symbol, 12, 55) == (lmp.LIVE, None), tk
            before = (hh, mm - 1) if mm else (hh - 1, 59)
            assert _state(symbol, *before) == (lmp.LIVE, None), (tk, before)
            assert _state(symbol, hh, mm) == outside, (tk, closes)
            assert _state(symbol, hh, mm + 5) == outside, (tk, closes)
        finally:
            _forget(tk)


def test_a_stock_option_is_live_in_its_own_post_market_as_schwab_sent_it():
    """Schwab's answer of 2026-11-02 (tests/fixtures/real_schwab_markets_2026_11_02.json).

    It sends the stock options a postMarket 16:00 to 16:15 ET: a CRWD contract is live in it and
    not after it.
    """
    time_et.record_markets(fixture_json("real_schwab_markets_2026_11_02.json")["body"])
    tk, at = CRWD.ticker, CRWD.now
    try:
        publish_capture(tk, CRWD.chain, at.timestamp(), CRWD.spot, at.date().isoformat(), at)
        symbol = CRWD.chain[0]["symbol"]
        when = {
            (16, 5): (lmp.LIVE, None),
            (16, 15): (lmp.NOT_LIVE, "outside Schwab's option market hours"),
        }
        for (hh, mm), state in when.items():
            now = datetime(2026, 11, 2, hh, mm, tzinfo=ET).timestamp()
            lmp.record_feed_heartbeat(
                daemon_status(
                    now, schwab_socket_open=True, held_symbols={"LEVELONE_OPTIONS": [symbol]}
                )
            )
            assert lmp.live_state(symbol, "LEVELONE_OPTIONS", now) == state, (hh, mm)
    finally:
        _forget(tk)


def test_a_contract_no_held_chain_lists_says_so():
    """A contract the console holds no chain for has no known market: it is not called live."""
    time_et.record_markets(_HALF_DAY)
    assert _state("ZZZZ  261127C00100000", 12, 0) == (
        lmp.NOT_LIVE,
        "no chain held lists this contract",
    )
