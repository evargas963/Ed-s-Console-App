"""A strike's net GEX in one expiry reads the same on every screen that shows it.

Four screens show it: the Confluence matrix's row (push.confluence, the snapshot's books merged
for the expiry), the heatmap's cell (server.project_gamma_surface, the same books merged by
expiry its own way), Strike Detail beside the chain (push.chain, the heatmap's column carried)
and the strike panel's rows of that expiry (push.strikes). The matrix and the heatmap each
compute it; this is the guard that they agree, as each screen says it (the one formatter,
numeric_contract.dollars_text). The matrix's files are read here, never changed.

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
from state import level_store
from tests.real_chains import quoted

SPY = quoted("spy")
#: every strike, every column: the heatmap's and the strike panel's whole window
EVERY = {"scope": "all", "centre": None, "shift": 0, "cols": None, "expiry": None}


def test_a_strikes_net_gex_in_an_expiry_reads_the_same_on_every_screen():
    tk = server.ticker_storage_key(SPY.ticker)
    at = SPY.now.timestamp()
    shown: list[tuple[str, float, tuple[str | None, ...]]] = []
    try:
        server._publish_levels(
            tk, read_chain(SPY.chain), at, chain_spot=(SPY.spot, at), now=SPY.now
        )
        surface = push_surface.gamma_surface(tk, at, EVERY, requested=True)
        columns = [c["expiry"] for c in surface["expirations"]]
        for expiry in columns[:2]:
            j = columns.index(expiry)
            heat = {cell["strike"]: cell["text"]["gex"][j] for cell in surface["cells"]}
            ladder = push_chain.chain(tk, at, {"expiry": expiry})["ladder"]
            detail = {row["strike"]: row["net_gex_text"] for row in ladder}
            rows = push_strikes.strikes(tk, at, {**EVERY, "expiry": expiry})["today"]
            panel = {row["strike"]: row["text"] for row in rows}
            matrix = push_confluence.confluence_payload(tk, expiry, SPY.now)
            shown += [
                (
                    expiry,
                    row["strike"],
                    (
                        row["net_gex_text"],
                        heat[row["strike"]],
                        detail[row["strike"]],
                        panel[row["strike"]],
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
