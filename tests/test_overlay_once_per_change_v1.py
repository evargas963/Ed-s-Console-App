"""The chain screens overlay a contract's newest values once per change, never once per build.

calc.math_exposure_core.overlay_streamed_contract_fields gives each contract its newest streamed
or /quotes values; state.overlay_store holds what each reader last overlaid from, so a build in
which no contract, streamed record or /quotes answer is new overlays none and serves the same.

Real data: TSLA's complete chain (tests/fixtures/real_tsla_complete_chain_strike_range_all.json),
priced at the chain tests' instant, then one of its contracts live on the stream at 11:00 ET on
2026-10-07 (INDUCED: its messages, the stream's bid a few cents from the chain's), as
test_chain_api_v1's quote streamed after the last pricing.
"""

from __future__ import annotations

import pytest

import live_market_plane as lmp
from app.options.order_flow import state as ofls
from calc import math_exposure_core
from push import chain as push_chain
from state import level_store
from stream_spine import verbatim_msg
from tests.call_count import calls
from tests.feed_live_helper import daemon_status, pushed
from tests.test_chain_api_v1 import _AT, _OPEN, _TSLA_CONTRACTS, _TSLA_EXPIRY, _hold

OVERLAY = {"overlay": math_exposure_core.overlay_streamed_contract_fields.__code__}


@pytest.fixture(autouse=True)
def _clean():
    ofls.clear_all_live_state()
    yield
    ofls.clear_all_live_state()
    with level_store._lock:
        level_store._levels.pop("TSLA", None)
        lmp._by_ticker.pop("TSLA", None)
        lmp._fields_by_ticker.pop("TSLA", None)


def _stream(contract: dict, bid: float) -> None:
    sym = contract["symbol"]
    pushed(
        f"optquote.{sym}",
        verbatim_msg(
            symbol=sym,
            content={"key": sym, "BID_PRICE": bid},
            src="schwab_options_l1",
            ts_recv=_OPEN.timestamp(),
        ),
    )


def test_a_build_with_no_new_value_overlays_no_contract_and_serves_the_same():
    """The second build of the chain panel, with no message between, overlays nothing.

    A new message for the live contract overlays it again on the next build, and the panel shows
    its new bid.
    """
    live = _TSLA_CONTRACTS[0]
    sym = live["symbol"]
    first = {"BID_PRICE": live["bid"], "ASK_PRICE": live["ask"], "TOTAL_VOLUME": 1}
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0, [(sym, first, _AT.timestamp())])
    held = {"LEVELONE_EQUITIES": ["TSLA"], "LEVELONE_OPTIONS": [sym]}
    lmp.record_feed_heartbeat(daemon_status(_OPEN.timestamp(), schwab_socket_open=True, held=held))
    _stream(live, live["bid"] + 0.07)
    built: dict[str, dict] = {}

    def build(name: str):
        def run():
            built[name] = push_chain.chain("TSLA", _OPEN.timestamp(), {"expiry": _TSLA_EXPIRY})

        return run

    def bid_shown(name: str) -> str | None:
        legs = (leg for row in built[name]["ladder"] for leg in (row["call"], row["put"]) if leg)
        return next(leg["bid_text"] for leg in legs if leg["symbol"] == sym)

    assert calls(OVERLAY, build("first"))["overlay"] == 1
    assert bid_shown("first") == f"{live['bid'] + 0.07:.2f}"
    assert calls(OVERLAY, build("again"))["overlay"] == 0, "a build with nothing new overlays"
    assert built["again"] == built["first"]
    _stream(live, live["bid"] + 0.09)
    assert calls(OVERLAY, build("after"))["overlay"] == 1
    assert bid_shown("after") == f"{live['bid'] + 0.09:.2f}"
