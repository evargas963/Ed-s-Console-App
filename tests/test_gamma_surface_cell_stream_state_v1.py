"""The heatmap says which cells Schwab's stream backs now.

Question 2: the screen shows it correctly. Each leg live (the feed delivers it), stale (it
streamed, the feed is not delivering it), pending (the daemon holds it, no update yet) or
unavailable (the daemon does not stream it), each cell's state from its legs, and the header's
chip counting the cells drawn.

End to end through the real code: the daemon's status (live_market_plane.record_feed_heartbeat),
its pushed option messages applied by the console (streaming._ingest_pushed), its price row,
the levels producer (server._publish_levels) and the heatmap route's answer at a time
(push.surface.gamma_surface_payload).
Real data: CRWD's 2026-10-16 chain captured 2026-10-07 10:38:40 ET (tests/real_chains.py, one
expiration), valued at its capture; that day's sessions as Schwab's /markets sent them
(tests/conftest.py). STAND-INS (named): each streamed value of a CRWD contract, and the daemon's
status holding them.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
import live_market_plane as lmp
import server
from option_contract import read_chain
from push import surface as push_surface
from state import level_store
from state.level_store import GammaSurface
from stream_spine import verbatim_msg
from tests.feed_live_helper import daemon_status, forget_streamed, pushed, repriced
from tests.real_chains import CRWD, MRVL
from time_et import ET

_SPOT = CRWD.spot
_CONTRACTS = read_chain(CRWD.chain)
TK = server.ticker_storage_key("CRWD")
_AT = CRWD.now  # RTH, at the capture
_CLOSED = datetime(2026, 10, 7, 22, 0, tzinfo=ET)  # after Schwab's 20:00 post-market end
#: $SPX's 2026-10-16 contracts of both roots at three strikes, captured 2026-09-28
_SPX_FIXTURE = "real_spx_chain_contracts_2026_09_28.json"
CALLS = [c.symbol for c in _CONTRACTS if c.side == "CALL"]
PUTS = [c.symbol for c in _CONTRACTS if c.side == "PUT"]


@pytest.fixture(autouse=True)
def _clean():
    ofls.clear_all_live_state()
    yield
    ofls.clear_all_live_state()
    lmp._by_ticker.pop(TK, None)
    with level_store._lock:
        level_store._levels.pop(TK, None)


def _published_surface(tk: str) -> GammaSurface:
    """The heatmap's surface `tk`'s levels were published with."""
    published = level_store.published_levels(tk)
    assert published is not None and published.gamma_surface is not None, tk
    return published.gamma_surface


def _publish(held, ticked, *, at=_AT, socket_open=True):
    """Return the route's coverage of every strike, and the published surface.

    The daemon holding `held` on LEVELONE_OPTIONS, Schwab having sent a GAMMA for each of
    `ticked` a second before `at`, CRWD's chain published at `at`; the route's coverage of every
    strike, and the published surface.
    """
    lmp.record_feed_heartbeat(
        daemon_status(
            at.timestamp(),
            schwab_socket_open=socket_open,
            held={"LEVELONE_EQUITIES": [TK], "LEVELONE_OPTIONS": list(held)},
        )
    )
    lmp.record_from_level_one_equity(
        TK,
        {"LAST_PRICE": _SPOT, "TRADE_TIME_MILLIS": int(at.timestamp() * 1000)},
        received_ts=at.timestamp(),
    )
    for sym in ticked:
        pushed(
            f"optquote.{sym}",
            verbatim_msg(
                symbol=sym,
                content={"key": sym, "GAMMA": 0.05},
                src="schwab_options_l1",
                ts_recv=at.timestamp() - 1,
            ),
        )
    server._publish_levels(
        TK, _CONTRACTS, at.timestamp() - 10.0, chain_spot=(_SPOT, at.timestamp()), now=at
    )
    body = push_surface.gamma_surface_payload(TK, "all", None, 0, None, None, at, requested=False)
    assert "view" in body, body
    return body["view"]["coverage"], _published_surface(TK)


def _legs(surface, sym):
    return [
        col[side]
        for cell in surface["cells"]
        for col, pair in zip(cell["stream"], cell["contracts"])
        for side in ("call", "put")
        if col and sym in pair[side]
    ]


def test_a_contract_the_feed_delivers_is_live_with_its_own_age():
    sym = CALLS[0]
    cov, surface = _publish([sym], [sym])
    legs = _legs(surface, sym)
    assert legs and all(
        leg["state"] == "live" and leg["ts_recv"] == _AT.timestamp() - 1 for leg in legs
    )
    assert cov["partial"] == 1 and cov["live"] == 0  # its put is not streamed: the cell is partial


def test_every_cell_streaming_reads_all_streaming_and_one_cell_short_never_does():
    """ALL STREAMING only when every cell drawn is live.

    One cell short (its put held, no update)
    is the share rounded down, never 100%, and the cell says pending.
    """
    every = CALLS + PUTS
    cov, _ = _publish(every, every)
    assert (cov["state"], cov["label"], cov["live"], cov["cells"]) == (
        push_surface.COVERAGE_LIVE,
        "ALL STREAMING",
        len(CALLS),
        len(CALLS),
    )
    ofls.clear_all_live_state()
    forget_streamed()
    cov, surface = _publish(every, every[:-1])
    assert _legs(surface, every[-1])[0]["state"] == "pending"
    assert cov["live"] == len(CALLS) - 1 and cov["partial"] == 1
    assert cov["label"] == f"{100 * (len(CALLS) - 1) // len(CALLS)}% STREAMING" != "100% STREAMING"


def test_one_live_cell_of_many_reads_under_one_percent_never_zero():
    one = [CALLS[0], PUTS[0]]
    cov, _ = _publish(one, one)
    assert cov["live"] == 1 and cov["cells"] == len(CALLS) > 100
    assert cov["label"] == "<1% STREAMING"


def test_a_contract_that_streamed_reads_stale_while_schwabs_socket_is_closed():
    """Closed (22:00 ET), Schwab's socket closed: the chain's gamma prices the cell.

    The close values are the chain as Schwab sent it: no streamed value prices over it, and its
    legs say they are not streaming now.
    """
    sym = CALLS[0]
    cov, surface = _publish([sym], [sym], at=_CLOSED, socket_open=False)
    assert [leg["state"] for leg in _legs(surface, sym)] == ["stale"]
    published = level_store.published_levels(TK)
    assert published is not None, TK
    assert repriced(published) == []
    assert cov["stale"] == 1 and cov["live"] == 0


def test_a_contract_the_daemon_does_not_stream_is_not_streaming():
    cov, surface = _publish([], [])
    assert all(leg["state"] == "unavailable" for sym in CALLS for leg in _legs(surface, sym))
    assert cov["unavailable"] == cov["cells"] == len(CALLS) and cov["label"] == "0% STREAMING"


def test_a_strike_an_expiry_does_not_list_has_no_stream_state():
    """MRVL's 20 expiries do not all list the same strikes (its half-dollar strikes, for one).

    A cell with no contract has nothing to stream: it carries no state, so the page draws no
    "not streaming" mark on it (production 2026-11-10: every such cell was outlined), and its
    column's state is its listed contracts' alone.
    """
    tk = server.ticker_storage_key("MRVL")
    try:
        server._publish_levels(
            tk,
            read_chain(MRVL.chain),
            MRVL.now.timestamp() - 10.0,
            chain_spot=(MRVL.spot, MRVL.now.timestamp()),
            now=MRVL.now,
        )
        surface = _published_surface(tk)
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
    stamped = [
        (bool(pair["call"] or pair["put"]), col)
        for cell in surface["cells"]
        for col, pair in zip(cell["stream"], cell["contracts"], strict=True)
    ]
    unlisted = [col for listed, col in stamped if not listed]
    assert len(unlisted) > 100 and all(col is None for col in unlisted)
    assert all(
        col is not None and col["state"] == "unavailable" for listed, col in stamped if listed
    )
    assert set(surface["stream_by_expiry"].values()) == {"unavailable"}


def test_a_cell_whose_side_two_contracts_share_names_both_and_is_live_only_with_both():
    """$SPX's AM-settled monthly and SPXW's PM contract share each 2026-10-16 strike.

    Real contracts (tests/fixtures/real_spx_chain_contracts_2026_09_28.json), read at the CRWD
    capture's instant, a regular session the /markets answers held cover (INDUCED: the chain was
    captured on 2026-09-28 after its close). Each side of the 7685 cell names both contracts.
    With SPXW's call streamed and SPX's not, the call side reads partial, never live: the cell
    kept one contract per side, the last met, and could read live while the other was not
    streamed.
    """
    fx = json.loads((Path(__file__).parent / "fixtures" / _SPX_FIXTURE).read_text(encoding="utf-8"))
    contracts = read_chain(fx["contracts"])
    tk = server.ticker_storage_key(fx["ticker"])
    spxw = next(
        c.symbol
        for c in contracts
        if c.symbol is not None and c.symbol.startswith("SPXW") and c.side == "CALL"
    )
    lmp.record_feed_heartbeat(
        daemon_status(
            _AT.timestamp(),
            schwab_socket_open=True,
            held={"LEVELONE_EQUITIES": [tk], "LEVELONE_OPTIONS": [spxw]},
        )
    )
    pushed(
        f"optquote.{spxw}",
        verbatim_msg(
            symbol=spxw,
            content={"key": spxw, "GAMMA": 0.05},
            src="schwab_options_l1",
            ts_recv=_AT.timestamp() - 1,
        ),
    )
    try:
        server._publish_levels(
            tk, contracts, _AT.timestamp() - 10.0, chain_spot=(fx["spot"], _AT.timestamp()), now=_AT
        )
        surface = _published_surface(tk)
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
        server._gamma_surface_seq.pop(tk, None)
    j = [e["expiry"] for e in surface["expirations"]].index("2026-10-16")
    cell = next(r for r in surface["cells"] if r["strike"] == 7685.0)
    calls = sorted(
        c.symbol
        for c in contracts
        if c.symbol is not None and c.strike == 7685.0 and c.side == "CALL"
    )
    assert calls == ["SPX   261016C07685000", "SPXW  261016C07685000"]
    assert sorted(cell["contracts"][j]["call"]) == calls
    stream = cell["stream"][j]
    assert stream is not None and "call" in stream, cell
    call = stream["call"]
    assert (sorted(call["symbols"]), call["state"]) == (calls, "partial")
    assert call["ts_recv"] == _AT.timestamp() - 1
    assert stream["state"] == "partial"
