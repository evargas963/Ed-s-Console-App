"""Institutional consistency: dollar GEX pickers and aggregates."""

from calc.math_exposure_core import (
    Bucket,
    bucket_metric_abs,
    compute_exposures_by_strike,
    exposures_have_dollar_gex,
    net_gex_dollars_at_strike,
    pick_absolute_gamma_strike,
    pick_delta_wall_strikes,
    pick_gamma_wall_strikes,
    pick_key_delta_strike,
    pick_volatility_point_strikes,
)
from calc.terrain_engine import (
    OPTION_LEVELS,
    SAME_DAY_LEVELS,
    TERRAIN_SCHEMA_VERSION,
    compute_terrain,
    price_relations,
)
from option_contract import read_chain
from push import confluence as push_confluence
from tests.real_chains import SPY_0DTE
from time_et import sessions

_SPY = read_chain(SPY_0DTE.chain)


def _dollarized_exposures():
    # Real captured SPY 0DTE chain (tests/real_chains.py, 2026-10-07 12:32 ET), valued at its
    # capture — level invariants must hold on real data.
    exposures, _ = compute_exposures_by_strike(
        _SPY, spot=SPY_0DTE.spot, now=SPY_0DTE.now, sessions=sessions()
    )
    return exposures, SPY_0DTE.spot


def _book_with_no_price() -> dict[float, Bucket]:
    """Return SPY's captured 0DTE book priced with no price: its gammas and deltas, no dollars."""
    return compute_exposures_by_strike(_SPY, spot=None, now=SPY_0DTE.now, sessions=sessions())[0]


def test_exposures_are_dollarized():
    exposures, _ = _dollarized_exposures()
    assert exposures_have_dollar_gex(exposures)


def test_pin_fails_closed_without_dollarized_gex():
    """No dollarized book -> None; a raw-gamma fallback would silently change basis."""
    raw_only = _book_with_no_price()
    assert raw_only and not exposures_have_dollar_gex(raw_only)
    assert pick_absolute_gamma_strike(raw_only) is None


def test_a_book_priced_with_no_price_has_no_wall_and_no_pocket():
    """SPY's captured 0DTE chain priced with no price: a book with no dollars in it.

    Each wall and pocket is ranked by dollars, so with none each is "-", never a strike ranked
    by raw gamma or delta; a chain of no contracts is a book of no strike.
    """
    raw, diag = compute_exposures_by_strike(_SPY, spot=None, now=SPY_0DTE.now, sessions=sessions())
    assert raw and not exposures_have_dollar_gex(raw)
    assert pick_gamma_wall_strikes(raw) == ((None, None), (None, None))
    assert pick_delta_wall_strikes(raw) == ((None, None), (None, None))
    assert pick_volatility_point_strikes(raw) == (None, None)
    empty, none_used = compute_exposures_by_strike(
        [], spot=SPY_0DTE.spot, now=SPY_0DTE.now, sessions=sessions()
    )
    assert empty == {} and (none_used.contracts_used, none_used.gex_priced) == (0, 0)
    # the contracts whose open interest or multiplier Schwab did not send, each strike's own
    not_known = sum(
        b["call_oi_mult_unreported"] + b["put_oi_mult_unreported"] for b in raw.values()
    )
    assert diag.contracts_used + not_known == len(_SPY), "every contract counted"


def test_key_delta_strike_is_the_total_dex_argmax_on_real_chain():
    exposures, _ = _dollarized_exposures()
    strikes = sorted(exposures.keys())
    kds = pick_key_delta_strike(exposures)
    assert kds is not None

    # Independent recompute: no other strike may carry more total |DEX$|.
    def total_dex(s):
        b = exposures[s]
        c = bucket_metric_abs(b, "call_dex_dollars")
        p = bucket_metric_abs(b, "put_dex_dollars")
        return -1.0 if c is None or p is None else c + p

    best = max(strikes, key=total_dex)
    assert kds == round(best, 2)


def test_key_delta_strike_fails_closed_without_dollarization():
    # A book with no DEX$ (priced with no price) must return None, never a raw-unit rank.
    exposures = _book_with_no_price()
    assert exposures and all(b["call_dex_dollars"] is None for b in exposures.values())
    assert pick_key_delta_strike(exposures) is None


def test_volatility_points_are_signed_extremes_on_real_chain():
    exposures, _ = _dollarized_exposures()
    strikes = sorted(exposures.keys())
    hvp, lvp = pick_volatility_point_strikes(exposures)
    signed = {s: net_gex_dollars_at_strike(exposures[s]) for s in strikes}
    signed = {s: v for s, v in signed.items() if v is not None}
    negatives = {s: v for s, v in signed.items() if v < 0}
    positives = {s: v for s, v in signed.items() if v > 0}
    if negatives:
        assert hvp == round(min(negatives, key=negatives.__getitem__), 2)
    else:
        assert hvp is None
    if positives:
        assert lvp == round(max(positives, key=positives.__getitem__), 2)
    else:
        assert lvp is None
    # The real SPY chain has positive pockets — LVP must exist there.
    assert lvp is not None


def test_terrain_snapshot_v2_carries_net_gex_and_new_levels():
    """Real seam: compute_terrain (the terrain panel's producer) on the real SPY chain.

    It must serve net_gex_at_spot and the new levels agreeing with their pickers — the UI
    renders these fields directly.
    """
    held = sessions()
    snap = compute_terrain("SPY", _SPY, SPY_0DTE.spot, now=SPY_0DTE.now, sessions=held)
    d = {
        **snap.to_dict(),
        **price_relations(snap.to_dict(), SPY_0DTE.spot).to_dict(),
    }  # as the terrain panel sends it
    # v3 (RC-292): gamma_pin* renamed absolute_gamma_*; + pin_candidate(+blockers). v4: the five
    # values no code read deleted (rr_25d, zero_dte_gamma_share_pct, vanna_agg, the wall ranges).
    # The v2 fields this test locks are all still carried.
    # v5: net_gex_peak deleted (it always equalled hvp or lvp). v6: the pin read on open interest,
    # its four gate inputs deleted. v7: the flip's chain-coverage confidence deleted.
    assert TERRAIN_SCHEMA_VERSION == 7 and d["schema_version"] == 7
    assert "confidence" not in d
    for fld in (
        "net_gex_at_spot",
        "key_delta_strike",
        "hvp",
        "lvp",
        "absolute_gamma_strike",
        "pin_candidate",
    ):
        assert fld in d, fld + " missing from terrain payload"
    assert "gamma_pin" not in d, "the retired gamma_pin key returned to the terrain payload"
    assert d["net_gex_at_spot"] is not None, "the chain must price (valued at its capture)"
    exposures, _ = compute_exposures_by_strike(
        _SPY, spot=SPY_0DTE.spot, now=SPY_0DTE.now, sessions=held
    )
    assert d["key_delta_strike"] == pick_key_delta_strike(exposures)
    assert (d["hvp"], d["lvp"]) == pick_volatility_point_strikes(exposures)


def test_the_net_gamma_peaks_are_served_under_names_that_say_what_they_are():
    """Each list that names a level calls the two by what they hold, in the one list's order."""
    for levels in (SAME_DAY_LEVELS, OPTION_LEVELS):
        named = dict(levels)
        assert (named["hvp"], named["lvp"]) == ("Gamma Net Negative", "Gamma Net Positive")
    # one list names the levels: the same-day levels are its own entries, in its order
    assert [level for level in OPTION_LEVELS if level in SAME_DAY_LEVELS] == list(SAME_DAY_LEVELS)
    assert {key for key, _label in OPTION_LEVELS} - {key for key, _label in SAME_DAY_LEVELS} == {
        "max_pain",
        "pin_candidate",
    }
    # the matrix marks only the key levels, under their names in the one list
    assert (
        tuple(
            level
            for level in OPTION_LEVELS
            if level[1] in {"Gamma Flip", "Gamma Call", "Gamma Put", "Gamma Total", "OI Pin"}
        )
        == push_confluence.KEY_OPTION_LEVELS
    )
    assert (
        tuple(level for level in SAME_DAY_LEVELS if level in push_confluence.KEY_OPTION_LEVELS)
        == push_confluence.KEY_SAME_DAY_LEVELS
    )
    assert push_confluence.KEY_SESSION_LEVELS == ("VWAP", "PDC")


def test_volatility_points_one_sided_chain_returns_none_side():
    """A book with no strike net negative has no negative pocket; its positive is the largest.

    INDUCED: SPY's captured 0DTE book kept to its strikes whose net GEX$ is above 0.
    """
    exposures, _ = _dollarized_exposures()
    net = {s: net_gex_dollars_at_strike(b) for s, b in exposures.items()}
    positive = {s: v for s, v in net.items() if v is not None and v > 0}
    hvp, lvp = pick_volatility_point_strikes({s: exposures[s] for s in positive})
    assert hvp is None  # no negative pocket anywhere
    assert lvp == round(max(positive, key=positive.__getitem__), 2)  # most positive, signed
