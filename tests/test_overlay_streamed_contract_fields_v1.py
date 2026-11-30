"""overlay_streamed_contract_fields (math_exposure_core.py).

A contract Schwab streams takes its volume from the stream once the stream sends it (AGENTS.md
rule 3: the pushed field is its one producer); until then the chain's stands, a value Schwab sent
never replaced by none (operator's order, message 452). Its Greeks and
volatility are the stream's once the stream holds all six (one set, as the chain sweep takes
them), else the chain's. Open interest is the chain's for every contract (the stream does not send
it for every contract it streams). A contract the stream does not hold keeps the chain's. Pure
function: no network, no cache, no clock.
"""

from __future__ import annotations

from calc.math_exposure_core import overlay_streamed_contract_fields
from option_contract import NO_TOP, Received, Streamed, StreamedGreeks, read_contract


def _streamed(**sent: float | None) -> Streamed:
    """Return one streamed contract: each named Greek, volatility or volume as sent."""
    return Streamed(NO_TOP, StreamedGreeks(**{n: Received(v, 1.0) for n, v in sent.items()}))


def _contract(symbol, **fields):
    # overlay_streamed_contract_fields is pure dict-merge
    # mechanics (which fields land where, mutation, which source a field comes from) with no
    # exposure math of its own -- compute_exposures_by_strike's own correctness is proven on real
    # chains elsewhere (test_gamma_surface_projection_v1.py). A synthetic contract with
    # deterministic field values makes the merge assertions exact and readable.
    base = {
        "symbol": symbol,
        "strikePrice": 580.0,
        "putCall": "CALL",
        "gamma": 0.01,
        "delta": 0.40,
        "openInterest": 100,
        "totalVolume": 7,
    }
    base.update(fields)
    return read_contract(base)


def test_empty_contracts_returns_empty():
    out = overlay_streamed_contract_fields([], {"X": _streamed(total_volume=1)}, {"X"}, {})
    assert out == []


def test_no_streamed_contract_passes_contracts_through_unchanged_object_identity():
    contracts = [_contract("A"), _contract("B")]
    out = overlay_streamed_contract_fields(contracts, {}, set(), {})
    assert out == contracts
    assert out[0] is contracts[0], "no overlay applies -- must be the SAME object, not a copy"
    assert out[1] is contracts[1]


def test_a_contract_the_stream_does_not_hold_is_untouched():
    contracts = [_contract("A"), _contract("B")]
    out = overlay_streamed_contract_fields(contracts, {"C": _streamed(total_volume=9)}, {"C"}, {})
    assert out[0] is contracts[0]
    assert out[1] is contracts[1]
    assert len(out) == 2  # the contract the chain does not list adds no record


def test_a_full_set_of_streamed_greeks_is_the_contracts_and_open_interest_stays_the_chains():
    contracts = [_contract("A", gamma=0.01, delta=0.40, volatility=30.0, openInterest=100)]
    # the stream's open interest is never kept (state.push_level_one): the record has none
    streamed = {
        "A": _streamed(
            gamma=0.05,
            delta=0.55,
            theta=-0.2,
            vega=0.3,
            rho=0.02,
            volatility=41.5,
            total_volume=900,
        )
    }
    out = overlay_streamed_contract_fields(contracts, streamed, {"A"}, {})
    assert out[0] is not contracts[0]
    assert (out[0].gamma, out[0].delta, out[0].theta, out[0].vega, out[0].rho) == (
        0.05,
        0.55,
        -0.2,
        0.3,
        0.02,
    )
    assert out[0].volatility == 41.5 and out[0].volume == 900
    assert out[0].open_interest == 100, "open interest is the chain's"


def test_a_streamed_greek_sent_as_no_value_leaves_that_greek_the_chains():
    """Schwab's -999 is no value (rule 2, read as None), for that field alone.

    The Greek the stream sent no value for stays the chain's; every other Greek the stream sent
    is the stream's (operator 2026-11-29: "we don't limit because of another issue").
    """
    contracts = [_contract("A", gamma=0.01, delta=0.40, volatility=30.0)]
    streamed = {
        "A": _streamed(
            gamma=None, delta=0.55, theta=-0.2, vega=0.3, rho=0.02, volatility=41.5, total_volume=5
        )
    }
    out = overlay_streamed_contract_fields(contracts, streamed, {"A"}, {})
    assert (out[0].gamma, out[0].delta, out[0].volatility, out[0].volume) == (0.01, 0.55, 41.5, 5)


def test_volume_and_each_greek_are_the_streams_and_open_interest_is_not():
    contracts = [_contract("A", gamma=0.01, delta=0.40, openInterest=100, totalVolume=7)]
    streamed = {"A": _streamed(gamma=0.05, delta=0.55, total_volume=900)}
    out = overlay_streamed_contract_fields(contracts, streamed, {"A"}, {})
    assert out[0] is not contracts[0]
    assert out[0].volume == 900
    assert out[0].open_interest == 100, "open interest is the chain's"
    assert out[0].gamma == 0.05
    assert out[0].delta == 0.55
    assert out[0].strike == 580.0, "fields not in the overlay are preserved"


def test_the_input_contract_is_never_mutated():
    original = _contract("A", totalVolume=7)
    contracts = [original]
    out = overlay_streamed_contract_fields(contracts, {"A": _streamed(total_volume=900)}, {"A"}, {})
    assert contracts[0] is original, "the caller's list must still hold its own record"
    assert original.volume == 7, "the caller's original record must be untouched"
    assert out[0].volume == 900
    assert out[0] is not original


def test_only_the_streamed_symbol_is_copied_others_stay_the_original_object():
    contracts = [_contract("A"), _contract("B")]
    out = overlay_streamed_contract_fields(contracts, {"A": _streamed(total_volume=250)}, {"A"}, {})
    assert out[0].volume == 250
    assert out[0] is not contracts[0]
    assert out[1] is contracts[1], "an unmatched contract must never be copied either"


def test_a_streamed_contract_keeps_the_chains_volume_until_the_stream_sends_one():
    """The chain's volume stands for a contract Schwab streams until the stream sends its own.

    Before the stream has sent any record of it, and while its record holds no volume, the
    chain's is the screen's, never none; once the stream sends one, the stream's is (the cell
    stamp says whether it is live).
    """
    contracts = [_contract("A", openInterest=100, totalVolume=7)]
    out = overlay_streamed_contract_fields(contracts, {}, {"A"}, {})
    assert out[0] is contracts[0]
    assert (out[0].open_interest, out[0].volume) == (100, 7)
    quiet = {"A": _streamed(gamma=0.05)}
    assert overlay_streamed_contract_fields(contracts, quiet, {"A"}, {})[0].volume == 7
    older = {"A": _streamed(total_volume=4)}
    out = overlay_streamed_contract_fields(contracts, older, {"A"}, {})
    assert (out[0].open_interest, out[0].volume) == (100, 4)


def test_a_zero_volume_the_stream_sent_is_zero():
    contracts = [_contract("A", totalVolume=7)]
    out = overlay_streamed_contract_fields(contracts, {"A": _streamed(total_volume=0)}, {"A"}, {})
    assert out[0].volume == 0


def test_a_contract_with_no_symbol_field_is_untouched_never_raises():
    # exercising the missing-'symbol'-key edge case needs a
    # contract that specifically lacks it -- a real captured chain's own contracts always
    # carry one, so this fail-closed shape cannot be sourced from tests/fixtures/.
    contracts = [read_contract({"strikePrice": 580.0, "putCall": "CALL"})]
    out = overlay_streamed_contract_fields(contracts, {"A": _streamed(total_volume=5)}, {"A"}, {})
    assert len(out) == 1
    assert out[0] is contracts[0]
