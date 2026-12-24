"""The day's option trades move the dealers' position, and the matrix's readings with it.

Schwab's openInterest does not move during the day, so the matrix adds each contract's trades of
the day (operator, messages 282 and 2026-12-24: "we need the volume for OI, for options"). Real
data: SPY's whole same-day chain of 2026-10-07 (tests/real_chains.py) and SPY's recorded option
messages of 2026-11-23 (tests/fixtures/real_spy_option_stream_two_strikes_2026_11_23.json). An
exposure is a sum over contracts held, so the trades of as many contracts as are open must add
exactly the open interest's own exposure, which other code computes.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import server
from app.options.order_flow import state as live_state
from calc.dealer_position import (
    Valuation,
    charm_change,
    gamma_at_spot_change,
    moved_rows,
    position_changes,
    vanna_change,
)
from calc.math_exposure_core import book_net_gex, compute_exposures_by_strike
from calc.math_levels import compute_charm_by_strike, expiry_gamma
from calc.obligations import expiry_unwind
from calc.option_window import EST_BOUGHT, EST_SOLD
from option_contract import OptionContract, read_chain
from push import confluence as push_confluence
from state import level_store
from stream_spine import MessageBus
from tests.feed_live_helper import (
    apply_record,
    levels_of,
    on_the_bus,
    publish_capture,
    replay_options,
)
from tests.real_chains import SPY_0DTE, spy_0dte_book, symbol_of
from tests.shared_helpers import expiration_of, fixture_json
from time_et import ET, sessions

FX = fixture_json("real_spy_option_stream_two_strikes_2026_11_23.json")
DAY = "2026-11-23"
NOW = datetime(2026, 11, 23, 10, 10, tzinfo=ET)


def _as_many_as_open(contracts: list[OptionContract]) -> dict[str, float]:
    """INDUCED: trades that add to each contract as many as are open."""
    return {symbol_of(c): float(c.openInterest) for c in contracts if c.openInterest}


def test_trades_of_the_open_interest_add_the_open_interests_own_exposures():
    contracts, spot = spy_0dte_book()
    at = Valuation(spot, SPY_0DTE.now, sessions(), "EQO")
    changes = _as_many_as_open(contracts)
    assert len(changes) > 20, "not vacuous"
    book, diagnostics = compute_exposures_by_strike(
        contracts, spot=spot, now=at.valued_at, sessions=at.sessions
    )
    net = book_net_gex(book, diagnostics)
    assert net is not None and net != 0
    assert gamma_at_spot_change(contracts, changes, spot) == pytest.approx(net, rel=1e-9)
    vanna = vanna_change(contracts, changes, at)
    charm = charm_change(contracts, changes, at)
    charms = compute_charm_by_strike(contracts, spot, now=at.valued_at, sessions=at.sessions)
    assert any(vanna.values()) and any(charm.values())
    assert len(vanna) > 10 and len(charm) > 10, "not vacuous"
    for strike, added in vanna.items():
        own_vanna = book[strike]["net_vanna"]
        assert own_vanna is not None
        assert added == pytest.approx(own_vanna * spot, rel=1e-9)
    for strike, added in charm.items():
        own_charm = charms[strike]["net_charm"]
        assert own_charm is not None
        assert added == pytest.approx(own_charm, rel=1e-9)
    alone, _ = expiry_gamma(
        contracts, at.valued_at, sessions=at.sessions, product=at.option_product
    )
    twice, _ = expiry_gamma(
        contracts,
        at.valued_at,
        sessions=at.sessions,
        product=at.option_product,
        moved=moved_rows(contracts, changes, at),
    )
    assert twice == pytest.approx({k: 2.0 * v for k, v in alone.items()}, rel=1e-9)
    unwind = expiry_unwind(contracts, spot, {})
    assert expiry_unwind(contracts, spot, changes) == pytest.approx(
        {k: None if v is None else 2.0 * v for k, v in unwind.items()}, rel=1e-9
    )


def test_customers_buying_takes_from_the_dealers_calls_and_adds_to_their_short_puts():
    """The recorded trades: bought less sold, measured and estimated, on the dealers' side."""
    held = replay_options(FX["messages"]).traded_today(FX["symbols"], DAY)
    chain = [c for c in read_chain(FX["chain_rows"]) if c.symbol in held]
    got = position_changes(chain, held)
    assert len(got) == 4, "every recorded contract traded one side more than the other"
    for c in chain:
        totals = held[symbol_of(c)].window_totals
        bought = totals[0] - totals[1] + totals[EST_BOUGHT] - totals[EST_SOLD]
        assert got[symbol_of(c)] == pytest.approx(-bought if c.putCall == "CALL" else bought)
    assert position_changes(chain, {}) == {}, "no trade held: the open interest stands"


def test_the_matrix_moves_with_the_days_trades():
    """The same chain and price, served before and after the day's option messages arrive.

    The matrix read the open interest alone before this change: its dealer numbers were the same
    whatever traded.
    """
    spot = next(
        m["content"]["UNDERLYING_PRICE"]
        for m in reversed(FX["messages"])
        if "UNDERLYING_PRICE" in m["content"]
    )
    live_state.clear_all_live_state()
    bus = MessageBus()
    live_state.bind_bus(bus.current)
    try:
        publish_capture("SPY", FX["chain_rows"], FX["chain_capture_ts_utc"], spot, DAY, NOW)
        published = levels_of("SPY")
        expiry = expiration_of(FX["chain_rows"], DAY)
        at = Valuation(spot, NOW, sessions(), "EQO")

        def gammas() -> dict[float, float | None]:
            chain = published.priced_by_expiry[expiry]
            held = live_state.traded_today([symbol_of(c) for c in chain], DAY)
            changes = position_changes(chain, held)
            matrix, _notes = push_confluence._matrix(
                "SPY", published, (changes, at), expiry, NOW, None
            )
            return {k: r.gamma_here for k, r in matrix.readings.items()}

        before = gammas()
        for m in FX["messages"]:
            record = on_the_bus(bus, "LEVELONE_OPTIONS", m["content"], m["ts_recv"], m["timestamp"])
            apply_record(live_state._LIVE_STATE, "LEVELONE_OPTIONS", record)
        after = gammas()
    finally:
        live_state.clear_all_live_state()
        with level_store._lock:
            level_store._levels.pop("SPY", None)
    assert None not in before.values() and None not in after.values()
    assert before[721.0] != after[721.0] and before[722.0] != after[722.0]


def test_the_dealers_side_of_gamma_turns_when_the_trades_outweigh_the_open_interest():
    """INDUCED: trades three times the open interest, against it: the regime's sign turns."""
    contracts, spot = spy_0dte_book()
    chain = [dict(row) for row in SPY_0DTE.chain]
    try:
        publish_capture(
            "SPY",
            chain,
            SPY_0DTE.now.timestamp(),
            spot,
            SPY_0DTE.now.date().isoformat(),
            SPY_0DTE.now + timedelta(seconds=1),
        )
        published = levels_of("SPY")
    finally:
        with level_store._lock:
            level_store._levels.pop("SPY", None)
    side = push_confluence._dealers_short_gamma(published, contracts, {})
    against = {k: -3.0 * v for k, v in _as_many_as_open(contracts).items()}
    assert side is not None
    assert push_confluence._dealers_short_gamma(published, contracts, against) is (not side)


def test_the_matrix_is_sent_again_with_each_price():
    assert "confluence" in server.PRICED_PANELS
