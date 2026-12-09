"""RC-UI-1 — proof that the Options/Gamma strike×expiry surface is a PROJECTION, not a producer.

It is a projection of the one canonical exposure faucet
(math_exposure_core.compute_exposures_by_strike), not a second GEX producer. Covers the
operator's required invariants A/B/C/D/F/G/H on a REAL vendor chain (MRVL's capture of
2026-10-07 10:31 ET, tests/real_chains.py: native ISO ``expirationDate`` stamps, zero-OI rows),
so the projection is proven on the field shapes production actually feeds it
(flatten_chain_contracts passes Schwab rows through verbatim). D/E colour+format are proven at
the frontend formatter (heatmap view module).

Two expiries: MRVL's first two, 2026-10-09 and 2026-10-16, from the one capture, valued at its
capture instant (`now`, an input: every computation below prices at the same instant, so each
identity is exact).
"""

import server
from calc.math_exposure_core import (
    bucket_metric,
    compute_exposures_by_strike,
    exposure_books,
    merge_exposure_books,
    strike_oi_legs,
    strike_volume_legs,
)
from option_contract import OptionContract, read_chain
from push import strikes as push_strikes
from push import surface as push_surface
from push.asked import PanelAsk
from server import project_gamma_surface, ticker_storage_key
from state import level_store
from state.level_store import ProjectedSurface
from tests.real_chains import MRVL
from time_et import sessions

NOW = MRVL.now
SPOT = MRVL.spot


def _exp_key(ct: dict) -> str:
    """Return the projection's own column key rule: Schwab's expirationDate as sent."""
    return ct["expirationDate"]


def _heaviest(rows: list[dict]) -> dict:
    """Return the row with the largest open interest Schwab sent.

    A row it sent none for is not ranked (missing is not zero).
    """
    return max(
        (ct for ct in rows if ct.get("openInterest") is not None), key=lambda ct: ct["openInterest"]
    )


E1, E2 = sorted({_exp_key(ct) for ct in MRVL.chain})[:2]  # 2026-10-09, 2026-10-16


def _raw_chain() -> list[dict]:
    """Return the two expiries' contracts as the sweep delivers them.

    An induced condition changes one of these, then reads it.
    """
    return [dict(ct) for ct in MRVL.chain if _exp_key(ct) in (E1, E2)]


def _raw_slice(exp: str) -> list[dict]:
    return [ct for ct in _raw_chain() if _exp_key(ct) == exp]


def _chain() -> list[OptionContract]:
    return read_chain(_raw_chain())


def _slice(chain: list[OptionContract], exp: str) -> list[OptionContract]:
    return [ct for ct in chain if ct.expirationDate == exp]


def _known(value: float | None) -> float:
    """Return a value these sums read, said known (the chain's contracts here are all priced)."""
    assert value is not None
    return value


def _surface(chain: list[OptionContract], spot: float) -> ProjectedSurface:
    """Return the grid as _publish_levels builds it: shaped from the chain's exposure_books."""
    return project_gamma_surface(
        chain, exposure_books(chain, spot=spot, now=NOW, sessions=sessions())
    )


def _column(surface, expiry) -> dict:
    """Return the expiry's cells by strike, one for each row the surface holds."""
    (col,) = [i for i, e in enumerate(surface["expirations"]) if e["expirationDate"] == expiry]
    return {r["strikePrice"]: r["gex"][col] for r in surface["cells"]}


def _cell(surface, strike, expiry):
    return _column(surface, expiry)[strike]


def test_a_column_whose_contracts_disagree_on_their_days_has_none():
    """INDUCED: one of MRVL's 2026-10-09 contracts sent a day more to expiration than the rest.

    The column's DTE is the one the levels read (calc.terrain_engine.expiry_days): not known
    where its contracts disagree, never the first contract's; the other column's is as sent.
    """
    raw = _raw_chain()
    sent = {ct["daysToExpiration"] for ct in raw if _exp_key(ct) == E1}
    assert len(sent) == 1, "as captured, one count for the expiry"
    first_e1 = next(i for i, ct in enumerate(raw) if _exp_key(ct) == E1)
    raw[first_e1] = dict(raw[first_e1], daysToExpiration=next(iter(sent)) + 1)
    surface = _surface(read_chain(raw), SPOT)
    dte = {e["expirationDate"]: e["daysToExpiration"] for e in surface["expirations"]}
    assert dte[E1] is None
    assert dte[E2] == next(ct["daysToExpiration"] for ct in raw if _exp_key(ct) == E2)


def test_fixture_preconditions_are_real_two_expiry_input():
    """Two distinct native expirations with OI-bearing rows on both."""
    chain = _chain()
    assert (E1, E2) == ("2026-10-09T20:00:00.000+00:00", "2026-10-16T20:00:00.000+00:00")
    # open interest Schwab sent, above 0 (a row with none sent is not counted: missing is not zero)
    assert sum(1 for ct in _slice(chain, E1) if ct.openInterest is not None and ct.openInterest > 0)
    assert sum(1 for ct in _slice(chain, E2) if ct.openInterest is not None and ct.openInterest > 0)
    # the native stamp is the ISO form production feeds the projection, not a bare date
    assert "T" in str(chain[0].expirationDate)


# A. EXACT CELL EQUALITY — a surface cell equals the canonical faucet on that expiry's slice.
def test_cell_equals_canonical_faucet_per_expiry_slice():
    chain = _chain()
    surface = _surface(chain, SPOT)
    assert {e["expirationDate"] for e in surface["expirations"]} == {E1, E2}
    checked = 0
    for exp in (E1, E2):
        exposures_e, _ = compute_exposures_by_strike(
            _slice(chain, exp), spot=SPOT, now=NOW, sessions=sessions()
        )
        assert exposures_e, f"the real {exp} slice must yield OI-bearing strikes"
        for k, bucket in exposures_e.items():
            # every listed strike's cell is the book's own value, unrounded: 0 where its
            # contracts have open interest 0, None only where a term Schwab did not send is
            # missing (bucket_metric, the one reader)
            assert _cell(surface, float(k), exp) == bucket_metric(bucket, "net_gex_1pct")
            checked += 1
    assert checked > 20  # a real book, not a handful of strikes


# B. ADDITIVITY / RECONCILIATION — per-expiry cells sum to the canonical full-book value.
def test_per_expiry_sum_reconciles_to_full_book():
    chain = _chain()
    held = sessions()
    full, _ = compute_exposures_by_strike(chain, spot=SPOT, now=NOW, sessions=held)
    surface = _surface(chain, SPOT)
    per = {
        exp: compute_exposures_by_strike(_slice(chain, exp), spot=SPOT, now=NOW, sessions=held)[0]
        for exp in (E1, E2)
    }
    for k, bucket in full.items():
        # exact math additivity on the unrounded faucet output (the real proof)
        per_sum = sum(
            _known(per[exp][float(k)]["net_gex_1pct"]) for exp in (E1, E2) if float(k) in per[exp]
        )
        assert abs(per_sum - _known(bucket["net_gex_1pct"])) < 1e-6
        # the unrounded cells reconcile to the full book's known net
        cells = [_cell(surface, float(k), E1), _cell(surface, float(k), E2)]
        net = bucket_metric(bucket, "net_gex_1pct")
        if net is not None:
            assert abs(sum(v for v in cells if v is not None) - net) < 1e-6


# C. EXPIRY ISOLATION — changing the E2 slice must not alter any E1 cell (shared spot is the
#    only link). The mutation is a REAL subset: every other E2 row removed.
def test_expiry_isolation():
    chain = _chain()
    base = _surface(chain, SPOT)
    kept_e2 = _slice(chain, E2)[::2]
    after = _surface(_slice(chain, E1) + kept_e2, SPOT)
    e1 = {k: v for k, v in _column(base, E1).items() if v is not None}
    assert e1
    for k, v in e1.items():
        assert _cell(after, k, E1) == v
    # the mutation was material to E2 (otherwise isolation would be proven vacuously): a cell
    # changed, or a strike's row left with the rows removed
    assert _column(base, E2) != _column(after, E2)


# F. INPUT-PROJECTION COVERAGE — every OI-bearing expiry/strike IN THE SUPPLIED CHAIN is projected.
def test_input_projection_coverage():
    chain = _chain()
    surface = _surface(chain, SPOT)
    assert {e["expirationDate"] for e in surface["expirations"]} == {E1, E2}
    expected_strikes = set()
    for exp in (E1, E2):
        expected_strikes |= {
            float(k)
            for k in compute_exposures_by_strike(
                _slice(chain, exp), spot=SPOT, now=NOW, sessions=sessions()
            )[0]
        }
    assert set(surface["strikes"]) == expected_strikes
    # native DTE carried onto the column header, not inferred
    native_dte = {
        exp: next(
            int(ct.daysToExpiration) for ct in _slice(chain, exp) if ct.daysToExpiration is not None
        )
        for exp in (E1, E2)
    }
    assert {
        e["expirationDate"]: e["daysToExpiration"] for e in surface["expirations"]
    } == native_dte
    assert surface["no_expiry"] == 0
    # every contract is given a column: its symbol is on a cell of it
    placed = [s for row in surface["cells"] for legs in row["contracts"] for s in legs["call"]]
    placed += [s for row in surface["cells"] for legs in row["contracts"] for s in legs["put"]]
    symbols = [ct.symbol for ct in chain if ct.symbol is not None]
    assert len(symbols) == len(chain), "every contract Schwab sent names its symbol"
    assert sorted(placed) == sorted(symbols), "each once, on its own cell"


# G. MALFORMED / MISSING EXPIRY — excluded and counted, never reassigned to a column. The malformed
#    rows are REAL rows with their native expirationDate broken (the only field under test).
def test_malformed_expiry_excluded_not_reassigned():
    clean_chain = _chain()
    probe = _heaviest(_raw_slice(E1))  # the heaviest real row
    chain = clean_chain + read_chain(
        [dict(probe, expirationDate=None), dict(probe, expirationDate="bad")]
    )
    surface = _surface(chain, SPOT)
    assert surface["no_expiry"] == 2
    assert {e["expirationDate"] for e in surface["expirations"]} == {E1, E2}
    # the malformed OI must not have inflated the legitimate cells at that strike
    clean = _surface(clean_chain, SPOT)
    k = float(probe["strikePrice"])
    assert _cell(surface, k, E1) == _cell(clean, k, E1)
    assert _cell(surface, k, E2) == _cell(clean, k, E2)
    # the heatmap's answer says the two it leaves out, and nothing for the clean chain
    said = {}
    for name, contracts in (("malformed", chain), ("clean", clean_chain)):
        tk, at = ticker_storage_key("MRVL"), NOW.timestamp()
        server._publish_levels(tk, contracts, at, chain_spot=(SPOT, at), now=NOW)
        try:
            body = push_surface.gamma_surface_payload(
                tk, "all", None, 0, None, None, NOW, requested=False
            )
        finally:
            with level_store._lock:
                level_store._levels.pop(tk, None)
        assert "left_out_said" in body, body
        said[name] = body["left_out_said"]
    assert said == {
        "malformed": (
            "Leaves out 2 contracts Schwab sent with no expiry date: no column holds them."
        ),
        "clean": None,
    }


# H. SPX / SPXW — canonical underlying->option-chain identity is unchanged; no UI translation.
def test_spx_identity_unchanged():
    assert ticker_storage_key("SPX") == "$SPX"
    assert ticker_storage_key("$SPX") == "$SPX"
    # an SPXW-rooted contract projects without any symbol rewriting: a REAL vendor row re-rooted
    # to an SPXW symbol and strike, which is the only thing this identity check reads.
    probe = _heaviest(_raw_slice(E1))
    spxw = read_chain([dict(probe, symbol="SPXW  261009C07690000", strikePrice=7690)])
    surface = _surface(spxw, 7690.0)
    assert surface["expirations"] and surface["strikes"] == [7690.0]


# J. LIVE-HEATMAP CONTRACT IDENTITY (state-authority review, 2026-09-12) — every cell must carry
#    the vendor OSI symbol(s) that produced it, verbatim. Never invented: read straight off the
#    same real contract rows compute_exposures_by_strike already aggregates for this cell.
def test_cell_carries_the_real_vendor_symbols_for_its_strike_and_expiry():
    chain = _chain()
    surface = _surface(chain, SPOT)
    col1 = [i for i, e in enumerate(surface["expirations"]) if e["expirationDate"] == E1][0]
    row = [r for r in surface["cells"] if r["strikePrice"] == 280.0][0]
    assert row["contracts"][col1] == {
        "call": ["MRVL  261009C00280000"],
        "put": ["MRVL  261009P00280000"],
    }


def test_a_side_with_no_real_contract_names_none_not_a_fabricated_symbol():
    """The ABSENT-side case, from ONE real row re-struck at a strike no other row uses.

    No other row in the chain uses the strike, so only ITS OWN presence/absence is under test.
    # a single real CALL row, re-struck to an otherwise-unused
    # strike so no PUT row exists there -- the minimal input this identity check needs.
    """
    chain = _raw_chain()
    probe = dict(_heaviest(_raw_slice(E1)))
    lonely_strike = max(ct["strikePrice"] for ct in chain) + 1000.0
    probe["strikePrice"] = lonely_strike
    probe["symbol"] = "MRVL  261009C" + str(int(lonely_strike * 1000)).zfill(8)
    probe["putCall"] = "CALL"
    surface = _surface(read_chain([probe]), SPOT)
    row = [r for r in surface["cells"] if r["strikePrice"] == lonely_strike][0]
    assert row["contracts"][0]["call"] == [probe["symbol"]]
    assert row["contracts"][0]["put"] == []


def test_negative_control_a_missing_symbol_field_names_none_not_a_stale_or_wrong_value():
    """A contract missing its own `symbol` field is named by no symbol.

    It must never silently borrow a strike-mate's symbol or fall back to a stale cached value:
    its side names none.
    """
    probe = _heaviest(_raw_slice(E1))
    no_symbol = dict(probe)
    no_symbol.pop("symbol", None)
    surface = _surface(read_chain([no_symbol]), SPOT)
    k = float(probe["strikePrice"])
    row = [r for r in surface["cells"] if r["strikePrice"] == k][0]
    side = "call" if probe["putCall"] == "CALL" else "put"
    assert row["contracts"][0][side] == []


# K. DEX/VANNA/OI/VOLUME — each cell field equals the SAME canonical faucet bucket test_A
# anchors net_gex_1pct against.
def _cells_and_buckets():
    """Yield each heatmap row of E1's and E2's strikes, its expiry's column, and its bucket.

    The bucket is the canonical faucet's (compute_exposures_by_strike) for that expiry's slice.
    """
    chain = _chain()
    surface = _surface(chain, SPOT)
    for exp in (E1, E2):
        exposures_e, _ = compute_exposures_by_strike(
            _slice(chain, exp), spot=SPOT, now=NOW, sessions=sessions()
        )
        col = [i for i, e in enumerate(surface["expirations"]) if e["expirationDate"] == exp][0]
        for k, bucket in exposures_e.items():
            row = [r for r in surface["cells"] if r["strikePrice"] == float(k)][0]
            yield row, col, bucket


def test_dex_cell_equals_the_same_canonical_faucet_net_dex_dollars():
    checked = 0
    for row, col, bucket in _cells_and_buckets():
        assert row["dex"][col] == bucket_metric(bucket, "net_dex_dollars")  # unrounded
        checked += 1
    assert checked > 20


def test_vanna_cell_equals_call_vanna_minus_put_vanna_the_same_dealer_convention_as_net_gex():
    checked = nonzero = 0
    for row, col, bucket in _cells_and_buckets():
        if bucket_metric(bucket, "net_vanna") is None:  # a leg's vanna input not sent
            assert row["vanna"][col] is None
            continue
        expected = _known(bucket["call_vanna"]) - _known(bucket["put_vanna"])
        assert row["vanna"][col] == bucket_metric(bucket, "net_vanna")  # same instant: exact
        assert abs(_known(row["vanna"][col]) - expected) < 1e-9
        checked += 1
        nonzero += expected != 0
    assert checked > 20
    assert nonzero > 10, "vanna must be real values, not zero against zero"


def test_oi_and_volume_cells_equal_the_same_canonical_faucets_call_and_put_totals():
    checked = 0
    for row, col, bucket in _cells_and_buckets():
        # the cell carries the one readers' answers: Schwab's values as sent, 0 a real zero
        for key, legs in (
            ("oi", strike_oi_legs(bucket)),
            ("strike_volume", strike_volume_legs(bucket)),
        ):
            if legs is None:  # no count Schwab sent: the cell is unknown
                assert row[key][col] is None
                continue
            assert row[key][col] == {
                "call": round(legs[0]),
                "put": round(legs[1]),
                "total": round(legs[0] + legs[1]),
            }
        checked += 1
    assert checked > 20


def test_a_strike_absent_from_one_expirys_own_slice_reports_null_there_not_zero():
    """A strike in E2's real book with no contract in E1's slice reports None in the E1 column.

    None for dex/vanna/oi/volume in the E1 column -- never a silent 0.0, which would read as
    "genuinely zero dealer DEX/vanna/OI/volume at this strike", a real, different fact.
    """
    chain = _chain()
    surface = _surface(chain, SPOT)
    e1_col = [i for i, e in enumerate(surface["expirations"]) if e["expirationDate"] == E1][0]
    e1_strikes = {ct.strikePrice for ct in _slice(chain, E1)}
    e2_only_strikes = [k for k in surface["strikes"] if k not in e1_strikes]
    assert e2_only_strikes, (
        "the two real expiries must not share every strike, or this proves nothing"
    )
    row = [r for r in surface["cells"] if r["strikePrice"] == e2_only_strikes[0]][0]
    assert row["gex"][e1_col] is None
    assert row["dex"][e1_col] is None
    assert row["vanna"][e1_col] is None
    assert row["oi"][e1_col] is None
    assert row["strike_volume"][e1_col] is None


# ---- the exposure books every view is shaped from merge back to the one full book ----


def test_per_expiry_exposures_additively_merge_to_the_full_recompute():
    """The identity the heatmap, per-strike rows and levels rely on.

    Partitioning the two-expiry chain by expiry and merging the per-expiry exposures must
    reproduce compute_exposures_by_strike's own single-call result over the WHOLE chain, strike
    for strike, field for field, at the same valuation instant.
    """
    chain = _chain()
    held = sessions()
    full, _diag = compute_exposures_by_strike(chain, spot=SPOT, now=NOW, sessions=held)
    by_expiry = exposure_books(chain, spot=SPOT, now=NOW, sessions=held)
    assert {exp for exp, _dte in by_expiry} == {E1, E2}
    merged, merged_diag = merge_exposure_books(by_expiry.values())
    assert (merged_diag.contracts_used, merged_diag.gex_priced) == (
        _diag.contracts_used,
        _diag.gex_priced,
    )
    assert set(merged.keys()) == set(full.keys())
    for strike, bucket in full.items():
        assert merged[strike] == bucket, (
            f"merged per-expiry exposures at strike {strike} must equal the full single-call "
            f"recompute exactly: {merged[strike]} != {bucket}"
        )


def test_the_chart_draws_the_heatmaps_own_dex_and_oi_per_strike():
    """Operator 2026-09-29: the Delta / DEX and Open Interest Chart views were blank.

    The chart's DEX and OI profiles (the strikes panel's `measures`, from the terrain
    publication) are the heatmap's own cells summed across expiries -- one computation, two
    views.
    """
    chain = _chain()
    snap = server._publish_levels(
        "MRVL", chain, NOW.timestamp(), chain_spot=(SPOT, NOW.timestamp()), now=NOW
    )
    assert snap is not None, "the levels priced"
    surface = project_gamma_surface(chain, snap.exposure_books)
    try:
        window: PanelAsk = {"scope": "all", "centre": None, "shift": 0, "expirationDate": None}
        answer = push_strikes.strikes("MRVL", NOW.timestamp(), window)
        assert "measures" in answer, answer
        measures = answer["measures"]
    finally:
        with level_store._lock:
            level_store._levels.pop("MRVL", None)
    assert measures["dex"]["rows"] and measures["oi"]["rows"]
    cols = len(surface["expirations"])
    for m, cell_value in (("dex", lambda c: c), ("oi", lambda c: c["total"])):
        for served in measures[m]["rows"]:
            strike, value = served["strikePrice"], _known(served["value"])
            row = [r for r in surface["cells"] if r["strikePrice"] == strike][0]
            cells = [cell_value(c) for c in row[m] if c is not None and cell_value(c) is not None]
            assert cells and abs(sum(cells) - value) <= 0.5 * cols + 0.1, (m, strike, value, cells)
