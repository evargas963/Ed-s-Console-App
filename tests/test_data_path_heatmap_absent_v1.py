"""The gamma heatmap, Schwab to the screen: a cell with no value is served as None, drawn "-".

Nothing says why (AGENTS.md rule 5).

Real data: NFLX's chain as production's complete_chain_captures held it (tests/real_chains.py
NFLX): strikes no contract is listed at in a column have no value; on 2027-12-17 and 2028-01-21,
8 contracts with open interest Schwab sent with a volatility of -999 and a gamma, and their cells
carry the GEX of the gamma Schwab sent (operator 2026-11-29: "we don't limit because of another
issue").
"""

from __future__ import annotations

from option_contract import read_chain
from tests.gamma_render_helper import drawn
from tests.real_chains import NFLX


def test_the_page_draws_every_cell_with_no_value_as_a_dash(tmp_path):
    """Schwab's chain published by the levels producer, served by the heatmap, drawn by the page.

    Every cell with no value draws "-": the strikes no contract is listed at. A cell whose
    contracts Schwab sent with a volatility of -999 and a gamma carries that gamma's GEX. Nothing
    says why a value is missing.
    """
    surface, text = drawn(NFLX.ticker, read_chain(NFLX.chain), NFLX.spot, NFLX.now, tmp_path)
    exps = [e["expiry"] for e in surface["expirations"]]
    listed = {(float(c["strikePrice"]), c["expirationDate"][:10]) for c in NFLX.chain}
    no_volatility = {
        (float(c["strikePrice"]), c["expirationDate"][:10])
        for c in NFLX.chain
        if c["openInterest"] > 0 and c["volatility"] == -999.0 and c["gamma"] != -999.0
    }
    gex = {(r["strikePrice"], exps[j]): v for r in surface["cells"] for j, v in enumerate(r["gex"])}
    assert len(no_volatility) == 8 and set(gex) - listed
    assert all(gex[cell] is not None for cell in no_volatility)
    assert all(gex[cell] is None for cell in set(gex) - listed)
    assert {text[cell] for cell, v in gex.items() if v is None} == {"-"}
    assert "absent_reasons" not in surface and not any("absent" in r for r in surface["cells"])
