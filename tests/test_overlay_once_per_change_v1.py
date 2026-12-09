"""A contract is overlaid with its newest values once per new value, never once per build.

calc.math_exposure_core.overlay_contract gives a contract its newest streamed or /quotes values.
The levels keep what each priced contract was overlaid from (PublishedLevels.overlaid_from): a
reprice overlays again only a contract whose streamed record is new since, and the chain screens
only one newer than the pricing, once (state.overlay_store); a build in which nothing is new
overlays none and serves the same.

Real data: TSLA's complete chain (tests/fixtures/real_tsla_complete_chain_strike_range_all.json),
published at the chain tests' instant with two of its contracts streamed, then streamed again at
11:00 ET on 2026-10-07 (INDUCED: their messages, the stream's bid a few cents from the chain's), as
test_chain_api_v1's quote streamed after the last pricing.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest

import live_market_plane as lmp
import option_contract
import server as srv
from app.options.order_flow import state as ofls
from push import chain as push_chain
from push import confluence as push_confluence
from push.asked import PanelAsk
from state import level_store
from stream_spine import verbatim_msg
from tests.call_count import calls
from tests.feed_live_helper import daemon_status, pushed
from tests.shared_helpers import decimals
from tests.test_chain_api_v1 import _AT, _OPEN, _TSLA_CONTRACTS, _TSLA_EXPIRY, _hold
from tests.test_rest_quotes_reach_the_levels_v1 import _BEGUN as _RQ_BEGUN
from tests.test_rest_quotes_reach_the_levels_v1 import TK as _RQ_TK
from tests.test_rest_quotes_reach_the_levels_v1 import _daemon as _rq_daemon
from tests.test_rest_quotes_reach_the_levels_v1 import _put_chain as _rq_put_chain
from time_et import ET

#: one call for each contract overlaid from its streamed record (overlay_contract)
OVERLAID = {"overlaid": option_contract.streamed_contract.__code__}
#: the two contracts the stream holds
LIVE = _TSLA_CONTRACTS[:2]


@pytest.fixture(autouse=True)
def _clean():
    ofls.clear_all_live_state()
    yield
    ofls.clear_all_live_state()


def _stream(contract: dict, bid: float) -> None:
    """Stream a new bid of `contract` at _OPEN, as the daemon puts it on the bus."""
    sym = contract["symbol"]
    pushed(
        f"optquote.{sym}",
        verbatim_msg(
            key=sym,
            content={"key": sym, "BID_PRICE": bid},
            src="schwab_options_l1",
            ts_recv=_OPEN.timestamp(),
        ),
    )


def test_a_contract_is_overlaid_once_per_new_value_never_once_per_build():
    """Each build and each reprice overlays only the contracts streamed since, and shows them.

    The chain screens overlay the two contracts streamed after the pricing once, then none on a
    build with nothing new; one new message overlays that contract alone. A reprice overlays
    each contract whose record is new since the last pricing, and the build after it none.
    """
    streamed = [
        (
            c["symbol"],
            {"BID_PRICE": c["bid"], "ASK_PRICE": c["ask"], "TOTAL_VOLUME": 1},
            _AT.timestamp(),
        )
        for c in LIVE
    ]
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0, streamed)
    held = {"LEVELONE_EQUITIES": ["TSLA"], "LEVELONE_OPTIONS": [c["symbol"] for c in LIVE]}
    lmp.record_feed_heartbeat(
        daemon_status(_OPEN.timestamp(), schwab_socket_open=True, held_symbols=held)
    )
    for c in LIVE:
        _stream(c, c["bid"] + 0.07)
    built: dict[str, push_chain.ChainPanel | push_chain.NoChain] = {}

    def build(name: str):
        def run():
            built[name] = push_chain.chain(
                "TSLA", _OPEN.timestamp(), {"expirationDate": _TSLA_EXPIRY}
            )

        return run

    def bids(name: str) -> list[str | None]:
        panel = built[name]
        assert "ladder" in panel, "the chain panel answered with its ladder"
        legs = [leg for row in panel["ladder"] for leg in (row["call"], row["put"]) if leg]
        return [
            next(g["BID_PRICE_text"] for g in legs if g.get("symbol") == c["symbol"]) for c in LIVE
        ]

    def reprice() -> None:
        srv._publish_levels("TSLA", now=_OPEN)

    assert calls(OVERLAID, build("first"))["overlaid"] == 2
    assert bids("first") == [decimals(c["bid"] + 0.07, 2) for c in LIVE]
    assert calls(OVERLAID, build("again"))["overlaid"] == 0, "a build with nothing new overlays"
    assert built["again"] == built["first"]
    _stream(LIVE[0], LIVE[0]["bid"] + 0.09)
    assert calls(OVERLAID, build("after"))["overlaid"] == 1
    assert bids("after") == [decimals(LIVE[0]["bid"] + 0.09, 2), decimals(LIVE[1]["bid"] + 0.07, 2)]
    assert calls(OVERLAID, reprice)["overlaid"] == 2, "both are new since the last pricing"
    assert calls(OVERLAID, build("repriced"))["overlaid"] == 0, "both are as priced"
    assert bids("repriced") == bids("after")
    _stream(LIVE[1], LIVE[1]["bid"] + 0.11)
    assert calls(OVERLAID, reprice)["overlaid"] == 1, "one record is new since the reprice"
    assert calls(OVERLAID, build("last"))["overlaid"] == 0
    assert bids("last") == [decimals(LIVE[0]["bid"] + 0.09, 2), decimals(LIVE[1]["bid"] + 0.11, 2)]


class _Walked(list):
    """A priced chain that counts each time it is walked whole."""

    walks = 0

    def __iter__(self):
        self.walks += 1
        return super().__iter__()


def test_the_chain_panel_finds_its_expiry_without_walking_the_whole_chain_each_build():
    """The levels group their priced chain by expiry once; each build reads its expiry's.

    Before, every build walked every contract of the ticker's chain to find one expiry's
    (measured 0.66 ms a build on SPY's 12,904 contracts, at the stream's pace). The panel served
    is the same either way.
    """
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    held = level_store.published_levels("TSLA")
    assert held is not None, "the chain published"
    walked = _Walked(held.priced_chain)
    level_store.publish("TSLA", replace(held, priced_chain=walked))
    asked: PanelAsk = {"expirationDate": _TSLA_EXPIRY}
    first = push_chain.chain("TSLA", _OPEN.timestamp(), asked)
    after_first = walked.walks
    again = push_chain.chain("TSLA", _OPEN.timestamp(), asked)
    assert walked.walks == after_first, "a build walked the whole chain again"
    assert again == first


def test_the_matrix_finds_its_expiry_without_walking_either_whole_chain_each_build():
    """The matrix reads its expiry's contracts, as sent and as priced, from the levels' grouping.

    SPY's 2026-11-20 chain (tests/test_rest_quotes_reach_the_levels_v1's capture) published as
    the program publishes it; the matrix of its one expiry built twice. Before, each build walked
    the whole chain and the whole priced chain; the matrix served is the same either way.
    """
    _rq_daemon(_RQ_BEGUN)
    _rq_put_chain()
    held = level_store.published_levels(_RQ_TK)
    assert held is not None, "the chain published"
    sent, priced = _Walked(held.sent_chain), _Walked(held.priced_chain)
    level_store.publish(_RQ_TK, replace(held, sent_chain=sent, priced_chain=priced))
    expiry = next(iter({c.expirationDate for c in held.sent_chain}))
    now = datetime.fromtimestamp(_RQ_BEGUN, ET)
    first = push_confluence.confluence_payload(_RQ_TK, expiry, now)
    assert "rows" in first, first
    walked = (sent.walks, priced.walks)
    again = push_confluence.confluence_payload(_RQ_TK, expiry, now)
    assert (sent.walks, priced.walks) == walked, "a build walked a whole chain again"
    assert again == first
