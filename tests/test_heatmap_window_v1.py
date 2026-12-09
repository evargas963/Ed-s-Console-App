"""The heatmap the server serves is the one the page draws.

Question 2: the screen shows it correctly. The strike rows of the scope around the price (or the
panned centre), the columns the page fits, the row at the price and each measure's colour scale.

Through the real code: the daemon's status and price row as the console holds them, the levels
producer (server._publish_levels), the heatmap's and the per-strike panels' answers at a time
(push.surface.gamma_surface_payload, terrain_strikes_payload, strike_bar_payload). Real data: three
SPY chain captures, one expiry each (10-14, 10-15, 11-20), published as one chain (no single capture
spans three expiries), valued on the captures' day (2026-10-01 12:00 ET). STAND-IN (named): the
live price, the 10-15 capture's spot.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path

import pytest

import live_market_plane as lmp
import server
from calc.terrain_engine import SCOPE_ROWS, strike_window
from option_contract import read_chain
from push import strike_bars as push_strike_bars
from push import strike_rows
from push import strikes as push_strikes
from push import surface as push_surface
from push.strike_bars import BarKey, StrikeBarPanel
from push.strikes import StrikesPanel
from push.surface import SurfacePanel
from state import level_store
from tests.feed_live_helper import daemon_status
from tests.shared_helpers import expiration_of
from time_et import ET

_FX = Path(__file__).resolve().parent / "fixtures"
_CHAIN = [
    c
    for f, key in (
        ("real_spy_2026_10_14_chain_oi_zero.json", "contracts"),
        ("real_spy_2026_10_15_chain_oi_zero.json", "contracts"),
        ("real_spy_2026_11_20_chain_and_quotes.json", "chain"),
    )
    for c in json.loads((_FX / f).read_text(encoding="utf-8"))[key]
]
#: the three captures' expiries, as Schwab's expirationDate their contracts carry
_E14, _E15, _E20 = (expiration_of(_CHAIN, d) for d in ("2026-10-14", "2026-10-15", "2026-11-20"))
_SPOT = 764.92  # stand-in: the 10-15 capture's spot
TK = "SPY"
_AT = datetime(2026, 10, 1, 12, 0, tzinfo=ET)  # the captures' day, before every expiry


def _price(spot):
    """Return the daemon's status at _AT (Schwab's socket open, SPY held) and SPY's price row.

    The price row is None with no price.
    """
    lmp.record_feed_heartbeat(
        daemon_status(
            _AT.timestamp(), schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [TK]}
        )
    )
    lmp._by_ticker.pop(TK, None)
    if spot is not None:
        lmp.record_from_level_one_equity(
            TK,
            {"LAST_PRICE": spot, "TRADE_TIME_MILLIS": int(_AT.timestamp() * 1000)},
            received_ts=_AT.timestamp(),
        )


@pytest.fixture(autouse=True)
def _published():
    with level_store._lock:  # this test's chain, never one an earlier test left
        level_store._levels.pop(TK, None)
    _price(_SPOT)
    assert (
        server._publish_levels(
            TK, read_chain(_CHAIN), _AT.timestamp(), chain_spot=(_SPOT, _AT.timestamp()), now=_AT
        )
        is not None
    )
    yield
    with level_store._lock:
        level_store._levels.pop(TK, None)
    lmp._by_ticker.pop(TK, None)


def _heat(
    at: datetime = _AT,
    *,
    scope: str = "auto",
    centre: float | None = None,
    shift: int = 0,
    cols: int | None = None,
    expiry: str | None = None,
) -> SurfacePanel:
    """Return the heatmap's answer at `at`, a surface: the levels are published."""
    body = push_surface.gamma_surface_payload(
        TK, scope, centre, shift, cols, expiry, at, requested=False
    )
    assert "cells" in body, body
    return body


def _strikes(scope: str, expiry: str | None = None) -> StrikesPanel:
    """Return the per-strike panels' answer at the captures' day, centred on the price.

    At `expiry` chosen (None: All Expirations), one the chain lists.
    """
    body = push_strikes.terrain_strikes_payload(TK, scope, None, 0, expiry, _AT.timestamp())
    assert "today" in body, body
    return body


def _every_strike():
    return _heat(scope="all")["strikes"]


def test_each_scope_serves_its_rows_around_the_price_and_all_serves_every_strike():
    every = _every_strike()
    at_price = min(every, key=lambda k: abs(k - _SPOT))
    for scope, n in SCOPE_ROWS.items():
        d = _heat(scope=scope)
        assert len(d["cells"]) == n and d["strikes"] == [c["strikePrice"] for c in d["cells"]]
        assert d["view"]["centre"] == at_price
        assert [c["strikePrice"] for c in d["cells"] if c["at_spot"]] == [at_price]
        i = d["strikes"].index(at_price)
        assert i == (n - 1) // 2  # the price row in the middle
    assert len(_heat(scope="all")["cells"]) == len(every) > SCOPE_ROWS["wider"]


def test_a_pan_moves_the_rows_and_stops_at_the_ends_of_the_chain():
    every = _every_strike()
    d = _heat(shift=3)
    centre = _heat()["view"]["centre"]
    assert centre is not None, "the window is around the price"
    assert d["view"]["centre"] == every[every.index(centre) + 3]
    top = _heat(centre=every[0])
    assert top["strikes"] == every[: SCOPE_ROWS["auto"]] and top["view"]["centre"] == every[0]
    bottom = _heat(centre=every[-1], shift=50)
    assert (
        bottom["strikes"] == every[-SCOPE_ROWS["auto"] :] and bottom["view"]["centre"] == every[-1]
    )


def test_strike_window_with_no_strikes_has_no_rows():
    assert strike_window([], 100.0, "auto") == (0, -1, None)


def test_columns_are_the_ones_the_page_fits_or_the_one_selected():
    expiries = [_E14, _E15, _E20]
    assert [e["expirationDate"] for e in _heat(scope="all")["expirations"]] == expiries
    assert [e["expirationDate"] for e in _heat(cols=2)["expirations"]] == expiries[:2]
    wider = _heat(cols=1, scope="wider")
    assert [e["expirationDate"] for e in wider["expirations"]] == expiries[:2]
    one = _heat(expiry=_E20)
    assert [e["expirationDate"] for e in one["expirations"]] == [_E20]
    assert all(len(c["gex"]) == 1 for c in one["cells"]) and one["view"]["missing_expiry"] is None
    # INDUCED: an expirationDate the chain does not list, in the form Schwab sends one
    gone = _heat(expiry="2026-12-18T21:00:00.000+00:00")
    assert gone["expirations"] == []
    assert gone["view"]["missing_expiry"] == "2026-12-18T21:00:00.000+00:00"
    assert [e["front"] for e in _heat(scope="all")["expirations"]] == [True, False, False]


def test_the_view_serves_each_measures_colour_scale_of_the_cells_drawn():
    d = _heat(cols=2)
    for m in ("gex", "dex"):
        drawn = [abs(v) for c in d["cells"] for v in c[m] if v is not None]
        assert drawn and d["view"]["max_abs"][m] == max(drawn)


def test_a_new_publication_serves_the_new_number():
    """The number moves: a publication with a changed value serves that value.

    As a new publication (surface_seq), so the page redraws it.
    """
    first = _heat(scope="all")
    target = next(c for c in _CHAIN if c["expirationDate"] == _E20 and c["openInterest"] > 0)
    k = float(target["strikePrice"])

    def oi(d):
        col = [e["expirationDate"] for e in d["expirations"]].index(_E20)
        return next(c for c in d["cells"] if c["strikePrice"] == k)["oi"][col]["total"]

    chain = copy.deepcopy(_CHAIN)
    next(c for c in chain if c["symbol"] == target["symbol"])["openInterest"] += 1000
    server._publish_levels(
        TK, read_chain(chain), _AT.timestamp() + 1, chain_spot=(_SPOT, _AT.timestamp()), now=_AT
    )
    now = _heat(scope="all")
    assert oi(now) == oi(first) + 1000
    assert now["surface_seq"] == first["surface_seq"] + 1


def test_with_no_live_price_the_window_says_it_is_not_around_the_price():
    """No price and no pan: the rows are the middle of the chain, served with the reason.

    No row is marked as the price, on the heatmap and on every per-strike panel.
    """
    _price(None)
    d = _heat()
    assert d["view"]["note"] == strike_rows.WINDOW_NO_PRICE and not any(
        c["at_spot"] for c in d["cells"]
    )
    strikes = _strikes("auto")
    assert {v["note"] for v in (strikes["view"], strikes["measures"]["dex"]["view"])} == {
        strike_rows.WINDOW_NO_PRICE
    }
    every = _every_strike()
    panned = _heat(centre=every[3])  # the operator's pan: no reason needed
    assert panned["view"]["note"] is None and panned["view"]["centre"] == every[3]


def test_expired_columns_are_drawn_labelled_and_never_counted():
    """On 2026-10-15 the 10-14 column has expired.

    Auto draws the unexpired columns, Wider and All
    draw it labelled, and its cells are not counted in the coverage; alone, its chip says
    EXPIRED.
    """
    later = datetime(2026, 10, 15, 12, 0, tzinfo=ET)
    auto = _heat(later, cols=3)
    assert [e["expirationDate"] for e in auto["expirations"]] == [_E15, _E20]
    every = _heat(later, scope="all")
    assert [(e["expirationDate"], e["expired"], e["front"]) for e in every["expirations"]] == [
        (_E14, True, False),
        (_E15, False, True),
        (_E20, False, False),
    ]
    only = _heat(later, expiry=_E14)  # the expired column alone
    assert only["view"]["coverage"]["streamable"] == 0
    assert (only["view"]["coverage"]["state"], only["view"]["coverage"]["label"]) == (
        push_surface.COVERAGE_EXPIRED,
        "EXPIRED",
    )


def test_every_per_strike_panel_is_served_its_window_and_scale():
    """Each per-strike list is the scope's rows around the price or the pan, scaled to its max.

    GEX by strike (today, at All Expirations and at one expiry chosen), the chart's DEX and OI,
    the migration's scale with the prior day, vanna and charm: each list is the scope's rows
    around the price or the pan, with the largest |value| drawn as its scale.
    """

    def lists(body):
        return {
            "gex": body["today"],
            **{m: body["measures"][m]["rows"] for m in ("dex", "oi")},
        }

    for expiry in (None, _E20):
        body = _strikes("auto", expiry)
        every = lists(_strikes("all", expiry))
        assert every["gex"] and every["dex"] and every["oi"]
        for name, rows in lists(body).items():
            view = body["measures"][name]["view"] if name in body["measures"] else body["view"]
            assert len(rows) == min(SCOPE_ROWS["auto"], len(every[name])), name
            assert all(r in every[name] for r in rows), name  # rows of the list, as published
            known = [abs(r["value"]) for r in rows if r["value"] is not None]
            assert view["max_abs"] == (max(known) if known else None), name
            assert view["note"] is None or not rows, name
        # no prior day is stored here: the migration's scale is today's
        assert body["view"]["max_abs_with_prior"] == body["view"]["max_abs"] is not None
    # one expiry's rows are its own: fewer strikes than every expiry's together
    assert len(_strikes("all", _E20)["today"]) <= len(_strikes("all")["today"])
    for key in push_strike_bars.STRIKE_BAR_METHODS:  # vanna, charm

        def bars(
            scope: str, centre: float | None = None, shift: int = 0, key: BarKey = key
        ) -> StrikeBarPanel:
            body = push_strike_bars.strike_bar_payload(
                TK, key, scope, centre, shift, None, _AT.timestamp()
            )
            assert "rows" in body, body
            return body

        d = bars("auto")
        rows = [r["strikePrice"] for r in d["rows"]]
        assert [r for r in d["rows"] if r["marks"]]  # around the price: its row in the window
        centre = d["view"]["centre"]
        assert centre is not None, key
        panned = bars("auto", centre=centre, shift=2)
        every = [r["strikePrice"] for r in bars("all")["rows"]]
        assert panned["view"]["centre"] == every[every.index(centre) + 2]
        assert [r["strikePrice"] for r in panned["rows"]] != rows and len(panned["rows"]) == len(
            rows
        )
