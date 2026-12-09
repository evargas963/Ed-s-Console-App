"""A strike whose open interest Schwab did not report never shows its 0.0 accumulator.

It never shows it as a computed exposure; a strike whose open interest Schwab reported as 0
shows 0 (operator ruling 2026-09-27, take what Schwab sends -- superseding the 2026-09-14 rule
that showed a reported 0 as absent); a genuinely netted zero shows 0.
"""

from __future__ import annotations

import copy

import server
import time_et
from calc.math_exposure_core import compute_exposures_by_strike, exposure_books
from calc.terrain_engine import per_strike_rows
from option_contract import read_chain
from push import strike_bars as push_strike_bars
from push.asked import PanelAsk
from server import project_gamma_surface
from state import level_store
from tests.real_chains import CRWD


def _ct(
    strike: float,
    side: str,
    oi,
    *,
    gamma=0.04,
    delta=0.5,
    iv=20.0,
    dte=9,
    exp="2026-10-16T20:00:00.000+00:00",
    vol=0,
):
    # honest-absence regression needs fully controlled OI/gamma
    # per leg to prove exact zero-vs-absent boundaries; no real capture can guarantee that.
    return {
        "strikePrice": strike,
        "putCall": side,
        "openInterest": oi,
        "multiplier": 100,
        "delta": delta if side == "CALL" else -abs(delta),
        "gamma": gamma,
        "volatility": iv,
        "totalVolume": vol,
        "bidSize": 1,
        "askSize": 1,
        "daysToExpiration": dte,
        "expirationDate": exp,
        "symbol": f"TEST  260918{'C' if side == 'CALL' else 'P'}{int(strike * 1000):08d}",
    }


SPOT = 100.0


# ------------------------------------------- 1. reported 0 is 0; unreported is absent ----


def test_real_chain_reported_zero_oi_shows_zero_and_unreported_shows_absent():
    """Real CRWD chain (tests/real_chains.py), valued at its capture.

    Stand-in: open interest removed from every contract at one strike, as Schwab never omitted
    it in the captures.
    """
    chain = copy.deepcopy(CRWD.chain)
    ois = {}
    for c in chain:
        ois.setdefault(c["strikePrice"], []).append(c["openInterest"])
    zero_k = next(k for k, v in ois.items() if all(o == 0 for o in v))
    gone_k = next(k for k, v in ois.items() if k != zero_k)
    for c in chain:
        if c["strikePrice"] == gone_k:
            del c["openInterest"]
    records = read_chain(chain)
    held = time_et.sessions()
    surface = project_gamma_surface(
        records, exposure_books(records, spot=CRWD.spot, now=CRWD.now, sessions=held)
    )
    cell = {r["strikePrice"]: r for r in surface["cells"]}
    assert all(v == 0 for v in cell[zero_k]["gex"] if v is not None) and cell[zero_k]["gex"] != [
        None
    ]
    assert cell[gone_k]["gex"] == [None]
    exposures, _ = compute_exposures_by_strike(records, spot=CRWD.spot, now=CRWD.now, sessions=held)
    assert exposures[zero_k]["net_gex_1pct"] == 0 and exposures[gone_k]["oi_unreported"] > 0
    rows = {r[0]: r[1] for r in per_strike_rows(exposures)}
    assert rows[zero_k] == 0 and rows[gone_k] is None


def test_vanna_by_strike_route_omits_unreported_oi_strikes():
    """A chain with no open interest reported: each strike's vanna is omitted, never a 0.

    Every strike stands with no value, so it has no bar and its text says so ('-'), as a GEX row
    does (operator 2026-11-24: a strike is never left out); no strike shows the 0.0 accumulator.
    """
    chain = copy.deepcopy(CRWD.chain)
    for c in chain:
        del c["openInterest"]
    tk = server.ticker_storage_key("ZZTESTNOOI")
    server._publish_levels(
        tk,
        read_chain(chain),
        CRWD.now.timestamp(),
        chain_spot=(CRWD.spot, CRWD.now.timestamp()),
        now=CRWD.now,
    )
    try:
        asked: PanelAsk = {"scope": "auto", "centre": None, "shift": 0, "expirationDate": None}
        body = push_strike_bars.strike_bars("vanna", tk, CRWD.now.timestamp(), asked)
        assert "rows" in body, body
        rows = body["rows"]
        assert rows and all(r["value"] is None and r["text"] is None for r in rows), rows
        # no value anywhere: no bar to scale, and nothing drawn as a 0
        assert body["view"]["max_abs"] is None and body["reason"] is None
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)


# ---------------------------------------------------------- 2. a genuine zero still renders ----


def test_real_oi_that_nets_to_exactly_zero_terrain_row_is_zero_not_dropped():
    chain = [
        _ct(100.0, "CALL", 500, gamma=0.04, delta=0.5),
        _ct(100.0, "PUT", 500, gamma=0.04, delta=-0.5),
    ]
    exposures, _diag = compute_exposures_by_strike(
        read_chain(chain), spot=SPOT, now=CRWD.now, sessions=time_et.sessions()
    )
    rows = per_strike_rows(exposures)
    assert len(rows) == 1 and rows[0][0] == 100.0 and rows[0][1] == 0.0
