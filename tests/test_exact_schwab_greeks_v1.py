"""Every chain enters the app with Schwab's exact Greeks.

Operator, 2026-10-01: "you must use what schwab gives us... no rounding, use the exact data that
schwab gives us everywhere".

Schwab's option chain sends gamma, delta, theta, vega, rho and volatility rounded (Schwab: the
rounding cannot be changed); its quotes endpoint sends the same contract's unrounded. The capture
daemon's chain sweep, the one place a chain enters, never keeps the chain's Greeks: each contract
takes its quote's, so the heatmap, the levels and the per-strike rows read them unchanged.

Real data (tests/fixtures/real_spy_2026_11_20_chain_and_quotes.json): SPY's 2026-11-20 contracts
from the capture daemon's full-chain capture of 2026-09-30 15:31:57 ET, and Schwab's quotes for
every one of them as answered at 2026-10-01 04:52 ET, served by Schwab's host as a local server
(tests/schwab_rest_standin.py) to the real sweep and client.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Set as AbstractSet
from datetime import date, datetime

import pytest

import server
import time_et
from calc.terrain_engine import compute_terrain
from feed.chain_sweep import ChainSweep
from numeric_contract import schwab_number
from option_contract import GREEK_FIELDS, OptionContract, read_chain
from stream_spine import CaptureWriter
from tests.real_chains import greeks_of
from tests.schwab_rest_standin import SPY, SPY_QUOTES, LocalSchwab, delivered

_SPOT = float(SPY["spot"])
_CAPTURED = datetime.fromtimestamp(SPY["capture_ts_utc"], time_et.ET)
_QUOTED = {s: e["quote"] for s, e in SPY_QUOTES.items()}
_CALL_875 = "SPY   261120C00875000"
_SWEEP_AT = datetime(
    2026, 8, 28, 9, 5, tzinfo=time_et.ET
).timestamp()  # before the expiry, no capture window


@pytest.fixture
def fetched(tmp_path):
    """SPY's chain as the sweep delivers it, read; `withheld` symbols get no quote back."""

    def run(withheld: AbstractSet[str] = frozenset()) -> list[OptionContract]:
        schwab = LocalSchwab()
        schwab.withheld = set(withheld)
        published: list = []
        sweep = ChainSweep(
            tmp_path / "ed_console.db",
            ["SPY"],
            lambda t, m: published.append((t, m)),
            clock=lambda: _SWEEP_AT,
            failures=CaptureWriter(tmp_path / "stream_capture.db"),
            streamed=lambda _symbol: None,
        )
        client = schwab.client(tmp_path)
        try:
            assert sweep.rotation(lambda: client, ["SPY"], threading.Event()) == {"SPY"}
        finally:
            schwab.close()
        return list(delivered(published, "SPY").values())

    return run


def _column(records: list[OptionContract]) -> dict:
    """Return the heatmap's 2026-11-20 column as the levels producer projects it.

    {strike: (cell's gex, its contracts)}.
    """
    snap = compute_terrain("SPY", records, _SPOT, now=_CAPTURED, sessions=time_et.sessions())
    surface = server.project_gamma_surface(records, snap.exposure_books)
    days = [time_et.expiration_day(e["expirationDate"]) for e in surface["expirations"]]
    j = days.index(date(2026, 11, 20))
    by_k = {}
    for ct in records:
        by_k.setdefault(ct.strikePrice, []).append(ct)
    return {
        row["strikePrice"]: (row["gex"][j], by_k[row["strikePrice"]]) for row in surface["cells"]
    }


def test_the_875_call_cell_is_its_exact_quote_gamma_times_open_interest(fetched):
    """The measured defect: the chain sends this call's gamma as 0.0.

    So its cell read $0 with 23,235 contracts open. The cell is now Schwab's quote gamma x OI x
    100 x spot^2 x 1%, exactly (its put has no open interest).
    """
    chain_ct = next(c for c in SPY["chain"] if c["symbol"] == _CALL_875)
    assert chain_ct["gamma"] == 0.0 and chain_ct["openInterest"] == 23235  # what the chain sends
    gamma = _QUOTED[_CALL_875]["gamma"]
    assert gamma == 0.00037225  # what the quote sends
    cells = _column(fetched())
    gex, contracts = cells[875.0]
    put = next(c for c in contracts if c.putCall == "PUT")
    assert put.openInterest == 0
    assert gex == gamma * 23235 * 100.0 * _SPOT * _SPOT * 0.01


def test_every_contract_carries_its_quotes_greeks_as_sent_and_none_of_the_chains(fetched):
    contracts = fetched()
    assert len(contracts) == len(SPY["chain"]) == 442
    for ct in contracts:
        held = greeks_of(ct)
        for f in GREEK_FIELDS:
            assert held[f] == schwab_number(_QUOTED[ct.symbol][f]), (ct.symbol, f)
    rounded = {
        (c["symbol"], f)
        for c in SPY["chain"]
        for f in GREEK_FIELDS
        if c[f] != _QUOTED[c["symbol"]][f]
    }
    assert len(rounded) > 1000, "the chain's rounding is what this replaces"


def test_no_cell_with_open_interest_and_greeks_reads_zero_unless_its_exact_gamma_nets_to_zero(
    fetched,
):
    """Across the whole column: on the chain's rounded gamma, cells with open interest read $0.

    On the quotes' gamma, a cell reads 0 only where its contracts' exact gamma x OI is 0.
    """

    def zero_cells(contracts):
        cells = _column(contracts)
        oi = {
            k: sum(c.openInterest for c in cts)  # every contract sent its OI
            for k, (_g, cts) in cells.items()
        }
        return cells, {k for k, (g, _cts) in cells.items() if oi[k] > 0 and g == 0}

    _cells, rounded_zero = zero_cells(read_chain(json.loads(json.dumps(SPY["chain"]))))
    assert len(rounded_zero) >= 40, len(rounded_zero)  # the defect, on the chain's values
    cells, exact_zero = zero_cells(fetched())
    for k in exact_zero:
        assert all(c.GAMMA * c.openInterest == 0 for c in cells[k][1]), k
    assert len(exact_zero) < len(rounded_zero)
    with_oi = [k for k, (_g, cts) in cells.items() if any(c.openInterest > 0 for c in cts)]
    assert all(cells[k][0] is not None for k in with_oi), (
        "every cell with open interest has its GEX"
    )


def test_a_contract_whose_quote_did_not_come_back_keeps_the_volume_chains_sent(fetched):
    """The 875 call's quote withheld: its volume is the totalVolume /chains sent, a 0 as 0.

    AGENTS.md rule 2 (a reported 0 is 0) and Standard of care 6 (what Schwab sent is never
    overwritten): the chain is delivered, and stored, with its record as Schwab sent it.
    """
    (sent,) = [ct["totalVolume"] for ct in SPY["chain"] if ct["symbol"] == _CALL_875]
    assert sent == 0
    contracts = fetched(withheld={_CALL_875})
    call = next(c for c in contracts if c.symbol == _CALL_875)
    assert call.TOTAL_VOLUME == 0


def test_a_contract_whose_quote_did_not_come_back_has_no_greek_never_the_chains(fetched):
    """The 875 call's quote withheld: its Greeks are absent and its cell has no GEX.

    Never the chain's rounded 0.0.
    """
    contracts = fetched(withheld={_CALL_875})
    call = next(c for c in contracts if c.symbol == _CALL_875)
    assert all(greeks_of(call)[f] is None for f in GREEK_FIELDS)
    assert _column(contracts)[875.0][0] is None
