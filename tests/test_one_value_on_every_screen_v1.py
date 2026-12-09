"""A derived value shown on more than one screen reads the same on each: the one producer's.

The guard for a second producer: each derived value two or more screens show, read as each
screen says it, on captured data. A strike's net GEX in one expiry, on four screens: the
Confluence matrix's row (push.confluence), the heatmap's cell (server.project_gamma_surface),
Strike Detail beside the chain (push.chain, the heatmap's column carried) and the strike panel's
rows of that expiry (push.strikes). Each reads the expiry's one book
(calc.terrain_engine.expiry_book); this holds them to it, as each screen says it (the one
formatter, numeric_contract.dollars_text).

The option levels: Key Levels, the matrix's tags and the strike panel's marks.

Real data: SPY's whole chain of 2026-11-12 with its quotes (tests/real_chains.quoted), published
at its capture; every strike the matrix shows, of its front expiry and of the next.
"""

from __future__ import annotations

import server
from option_contract import read_chain
from push import chain as push_chain
from push import confluence as push_confluence
from push import strikes as push_strikes
from push import surface as push_surface
from push import terrain as push_terrain
from push.asked import PanelAsk
from state import level_store
from tests.real_chains import quoted

SPY = quoted("spy")
#: every strike, every column: the heatmap's and the strike panel's whole window
EVERY: PanelAsk = {
    "scope": "all",
    "centre": None,
    "shift": 0,
    "cols": None,
    "expirationDate": None,
}


def test_a_strikes_net_gex_in_an_expiry_reads_the_same_on_every_screen():
    tk = server.ticker_storage_key(SPY.ticker)
    at = SPY.now.timestamp()
    shown: list[tuple[str, float, tuple[str | None, ...]]] = []
    try:
        server._publish_levels(
            tk, read_chain(SPY.chain), at, chain_spot=(SPY.spot, at), now=SPY.now
        )
        surface = push_surface.gamma_surface(tk, at, EVERY, requested=True)
        assert "cells" in surface, surface
        columns = [c["expirationDate"] for c in surface["expirations"]]
        for expiry in columns[:2]:
            j = columns.index(expiry)
            heat = {cell["strikePrice"]: cell["text"]["gex"][j] for cell in surface["cells"]}
            ladder = push_chain.chain(tk, at, {"expirationDate": expiry})["ladder"]
            detail = {row["strikePrice"]: row["net_gex_text"] for row in ladder}
            strikes = push_strikes.strikes(tk, at, {**EVERY, "expirationDate": expiry})
            assert "today" in strikes, strikes
            panel = {row["strikePrice"]: row["text"] for row in strikes["today"]}
            matrix = push_confluence.confluence_payload(tk, expiry, SPY.now)
            assert "rows" in matrix, matrix
            shown += [
                (
                    expiry,
                    row["strikePrice"],
                    (
                        row["net_gex_text"],
                        heat[row["strikePrice"]],
                        detail[row["strikePrice"]],
                        panel[row["strikePrice"]],
                    ),
                )
                for row in matrix["rows"]
            ]
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
        server._gamma_surface_seq.pop(tk, None)
    assert len({e for e, _k, _t in shown}) == 2 and len(shown) > 20, shown
    differ = [(e, k, texts) for e, k, texts in shown if len(set(texts)) != 1]
    assert differ == [], differ[:5]


def test_each_option_level_is_at_one_price_on_every_screen_that_marks_it():
    """Each key option level reads the same on Key Levels, the matrix and the strike panel.

    Key Levels serves the published snapshot (push.terrain); the matrix tags each of its key
    option levels (push.confluence.KEY_OPTION_LEVELS) at the price it reads from the snapshot;
    the strike panel marks the walls on their rows (push.strikes). Real data: SPY's whole chain
    of 2026-11-12 with its quotes, published at its capture, the matrix on All Expirations.
    """
    tk = server.ticker_storage_key(SPY.ticker)
    at = SPY.now.timestamp()
    try:
        server._publish_levels(
            tk, read_chain(SPY.chain), at, chain_spot=(SPY.spot, at), now=SPY.now
        )
        levels = push_terrain.terrain(tk, at)
        matrix = push_confluence.confluence_payload(tk, None, SPY.now)
        panel = push_strikes.strikes(tk, at, EVERY)
        assert "rows" in matrix and "today" in panel, (matrix, panel)
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
        server._gamma_surface_seq.pop(tk, None)
    shown = [lv for row in matrix["rows"] for lv in row["tags"]]
    shown += matrix["levels_above"] + matrix["levels_below"]
    named = [(name, levels[key]) for key, name in push_confluence.KEY_OPTION_LEVELS]
    names = {name for name, _price in named}  # the whole book's; the 0DTE copies are their own
    tagged = {lv["abbrev"]: lv["key_level_price"] for lv in shown if lv["abbrev"] in names}
    assert [name for name, price in named if price is not None], named
    assert {name: price for name, price in named if price is not None} == tagged
    marked = {m["kind"]: row["strikePrice"] for row in panel["today"] for m in row["marks"]}
    assert (marked.get("call"), marked.get("put")) == (levels["call_wall"], levels["put_wall"])
