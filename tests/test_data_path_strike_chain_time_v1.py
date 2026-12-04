"""Schwab -> the GEX-by-strike badge. The chain's time stands beside the chain's age."""

from __future__ import annotations

import server as srv
from option_contract import read_chain
from push import strikes as push_strikes
from state import level_store
from tests.real_chains import CRWD, sent_at_moved


def test_the_strike_panel_carries_the_chain_time():
    """The per-strike rows' time is the newest Schwab value in them.

    That is the chain they were built from when nothing was pushed since. The badge shows that
    instant beside the age. CRWD's real chain, published by the one producer (_publish_levels).
    STAND-IN: delivered at 1790380799.830, its Schwab times moved so the newest is that instant.
    """
    tk = "ZZSTRIKETIME"
    fetched = 1790380799.830
    chain = read_chain(sent_at_moved(CRWD.chain, fetched))
    try:
        srv._publish_levels(tk, chain, fetched, chain_spot=(CRWD.spot, fetched), now=CRWD.now)
        body = push_strikes.terrain_strikes_payload(tk, "auto", None, 0, None, fetched + 21)
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
    assert body["levels_age_text"] == "21s"
    assert body["levels_time_ct"] == "Fri 09/25 06:59 PM CT"
    # 2026-09-25 has no /markets answer held: the rows' verdict is NOT LIVE
    assert (body["levels_state"], body["levels_stale_reason"]) == (
        "NOT LIVE",
        "the market session is unknown",
    )
