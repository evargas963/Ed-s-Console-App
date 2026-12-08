"""A chain's contracts given their newest values, as the pricing gives a chain it has not priced.

math_exposure_core.py: overlay_sources, overlay_contract and overlay_newest.

A contract Schwab streams takes its volume from the stream once the stream sends it (AGENTS.md
rule 3: the pushed field is its one producer); until then the chain's stands, a value Schwab sent
never replaced by none (operator's order, message 452). Its Greeks and
volatility are the stream's once the stream holds all six (one set, as the chain sweep takes
them), else the chain's. Open interest is the chain's for every contract (the stream does not send
it for every contract it streams). A contract the stream does not hold keeps the chain's. Pure
functions: no network, no cache, no clock.
"""

from __future__ import annotations

from calc.math_exposure_core import overlay_newest, overlay_sources
from option_contract import (
    NO_TOP,
    OptionContract,
    QuoteValues,
    Received,
    Streamed,
    StreamedGreeks,
    read_contract,
)


def _overlaid(
    contracts: list[OptionContract],
    streamed: dict[str, Streamed],
    held: set[str],
    quoted: dict[str, tuple[float, QuoteValues]],
) -> list[OptionContract]:
    """Return `contracts` with their newest values, as the pricing gives a chain it has not priced.

    server._price_chain_values: each listed contract's source, then every contract overlaid from
    it, none made before.
    """
    sources = overlay_sources([c.symbol for c in contracts if c.symbol], streamed, held, quoted)
    return overlay_newest(contracts, sources, contracts, {})


def _streamed(**sent: float | None) -> Streamed:
    """Return one streamed contract: each Greek, volatility or volume, by Schwab's name, as sent."""
    return Streamed(NO_TOP, StreamedGreeks(**{n: Received(v, 1.0) for n, v in sent.items()}))


def _contract(symbol, **fields):
    # the overlay is pure dict-merge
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
    """No contract makes no record, whatever the stream holds."""
    out = _overlaid([], {"X": _streamed(TOTAL_VOLUME=1)}, {"X"}, {})
    assert out == []


def test_no_streamed_contract_passes_contracts_through_unchanged_object_identity():
    """With nothing streamed or quoted, each contract comes back as the same record."""
    contracts = [_contract("A"), _contract("B")]
    out = _overlaid(contracts, {}, set(), {})
    assert out == contracts
    assert out[0] is contracts[0], "no overlay applies -- must be the SAME object, not a copy"
    assert out[1] is contracts[1]


def test_a_contract_the_stream_does_not_hold_is_untouched():
    """A contract the stream does not hold keeps the chain's record; another's adds none."""
    contracts = [_contract("A"), _contract("B")]
    out = _overlaid(contracts, {"C": _streamed(TOTAL_VOLUME=9)}, {"C"}, {})
    assert out[0] is contracts[0]
    assert out[1] is contracts[1]
    assert len(out) == 2  # the contract the chain does not list adds no record


def test_a_full_set_of_streamed_greeks_is_the_contracts_and_open_interest_stays_the_chains():
    """Every Greek, the volatility and the volume the stream sent are the contract's; OI is not."""
    contracts = [_contract("A", gamma=0.01, delta=0.40, volatility=30.0, openInterest=100)]
    # the stream's open interest is never kept (state.push_level_one): the record has none
    streamed = {
        "A": _streamed(
            GAMMA=0.05,
            DELTA=0.55,
            THETA=-0.2,
            VEGA=0.3,
            RHO=0.02,
            VOLATILITY=41.5,
            TOTAL_VOLUME=900,
        )
    }
    out = _overlaid(contracts, streamed, {"A"}, {})
    assert out[0] is not contracts[0]
    got = out[0]
    assert (
        got.contract_gamma,
        got.contract_delta,
        got.contract_theta,
        got.contract_vega,
        got.contract_rho,
    ) == (
        0.05,
        0.55,
        -0.2,
        0.3,
        0.02,
    )
    assert out[0].contract_volatility == 41.5 and out[0].contract_volume == 900
    assert out[0].openInterest == 100, "open interest is the chain's"


def test_a_streamed_greek_sent_as_no_value_leaves_that_greek_the_chains():
    """Schwab's -999 is no value (rule 2, read as None), for that field alone.

    The Greek the stream sent no value for stays the chain's; every other Greek the stream sent
    is the stream's (operator 2026-11-29: "we don't limit because of another issue").
    """
    contracts = [_contract("A", gamma=0.01, delta=0.40, volatility=30.0)]
    streamed = {
        "A": _streamed(
            GAMMA=None, DELTA=0.55, THETA=-0.2, VEGA=0.3, RHO=0.02, VOLATILITY=41.5, TOTAL_VOLUME=5
        )
    }
    out = _overlaid(contracts, streamed, {"A"}, {})
    assert (
        out[0].contract_gamma,
        out[0].contract_delta,
        out[0].contract_volatility,
        out[0].contract_volume,
    ) == (0.01, 0.55, 41.5, 5)


def test_volume_and_each_greek_are_the_streams_and_open_interest_is_not():
    """The streamed volume and Greeks replace the chain's; open interest and the strike stay."""
    contracts = [_contract("A", gamma=0.01, delta=0.40, openInterest=100, totalVolume=7)]
    streamed = {"A": _streamed(GAMMA=0.05, DELTA=0.55, TOTAL_VOLUME=900)}
    out = _overlaid(contracts, streamed, {"A"}, {})
    assert out[0] is not contracts[0]
    assert out[0].contract_volume == 900
    assert out[0].openInterest == 100, "open interest is the chain's"
    assert out[0].contract_gamma == 0.05
    assert out[0].contract_delta == 0.55
    assert out[0].strikePrice == 580.0, "fields not in the overlay are preserved"


def test_the_input_contract_is_never_mutated():
    """The overlay makes a new record; the caller's list and record are left as they were."""
    original = _contract("A", totalVolume=7)
    contracts = [original]
    out = _overlaid(contracts, {"A": _streamed(TOTAL_VOLUME=900)}, {"A"}, {})
    assert contracts[0] is original, "the caller's list must still hold its own record"
    assert original.contract_volume == 7, "the caller's original record must be untouched"
    assert out[0].contract_volume == 900
    assert out[0] is not original


def test_only_the_streamed_symbol_is_copied_others_stay_the_original_object():
    """Only the streamed contract gets a new record; every other stays the chain's own."""
    contracts = [_contract("A"), _contract("B")]
    out = _overlaid(contracts, {"A": _streamed(TOTAL_VOLUME=250)}, {"A"}, {})
    assert out[0].contract_volume == 250
    assert out[0] is not contracts[0]
    assert out[1] is contracts[1], "an unmatched contract must never be copied either"


def test_a_streamed_contract_keeps_the_chains_volume_until_the_stream_sends_one():
    """The chain's volume stands for a contract Schwab streams until the stream sends its own.

    Before the stream has sent any record of it, and while its record holds no volume, the
    chain's is the screen's, never none; once the stream sends one, the stream's is (the cell
    stamp says whether it is live).
    """
    contracts = [_contract("A", openInterest=100, totalVolume=7)]
    out = _overlaid(contracts, {}, {"A"}, {})
    assert out[0] is contracts[0]
    assert (out[0].openInterest, out[0].contract_volume) == (100, 7)
    quiet = {"A": _streamed(GAMMA=0.05)}
    assert _overlaid(contracts, quiet, {"A"}, {})[0].contract_volume == 7
    older = {"A": _streamed(TOTAL_VOLUME=4)}
    out = _overlaid(contracts, older, {"A"}, {})
    assert (out[0].openInterest, out[0].contract_volume) == (100, 4)


def test_a_contract_made_from_the_same_record_comes_back_as_made():
    """A reprice keeps a contract whose source is the record it was priced from, as priced.

    One whose record is new since is overlaid again from it (server._price_chain_values).
    """
    contracts = [_contract("A"), _contract("B")]
    first = {"A": _streamed(TOTAL_VOLUME=900), "B": _streamed(TOTAL_VOLUME=40)}
    sources = overlay_sources(["A", "B"], first, {"A", "B"}, {})
    made = overlay_newest(contracts, sources, contracts, {})
    newer = overlay_sources(["A", "B"], {**first, "B": _streamed(TOTAL_VOLUME=41)}, {"A", "B"}, {})
    again = overlay_newest(contracts, newer, made, sources)
    assert again[0] is made[0], "the same record: kept as made"
    assert again[1] is not made[1]
    assert (again[0].contract_volume, again[1].contract_volume) == (900, 41)


def test_a_zero_volume_the_stream_sent_is_zero():
    """A volume of 0 the stream sent is 0, never the chain's (rule 2: a reported 0 is 0)."""
    contracts = [_contract("A", totalVolume=7)]
    out = _overlaid(contracts, {"A": _streamed(TOTAL_VOLUME=0)}, {"A"}, {})
    assert out[0].contract_volume == 0


def test_a_contract_with_no_symbol_field_is_untouched_never_raises():
    """A contract with no symbol has no source: it comes back as the same record."""
    # exercising the missing-'symbol'-key edge case needs a
    # contract that specifically lacks it -- a real captured chain's own contracts always
    # carry one, so this fail-closed shape cannot be sourced from tests/fixtures/.
    contracts = [read_contract({"strikePrice": 580.0, "putCall": "CALL"})]
    out = _overlaid(contracts, {"A": _streamed(TOTAL_VOLUME=5)}, {"A"}, {})
    assert len(out) == 1
    assert out[0] is contracts[0]
