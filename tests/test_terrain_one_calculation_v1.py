"""compute_terrain computes each value once, and nothing no one reads, with the same values.

Real data: SPY's whole chain of 2026-11-09 (12,904 contracts, production's newest complete
capture, valued at its capture time) and the real CRWD, TSLA and MRVL chains of 2026-10-07
(tests/real_chains.py), each valued at its own capture.

Calls are counted with Python's own monitoring (sys.monitoring), the code itself untouched.
"""

from __future__ import annotations

import gzip
import json
import math
from datetime import datetime
from pathlib import Path

import server
import time_et
from calc import math_exposure_core, terrain_engine
from calc.terrain_engine import compute_terrain
from option_contract import OptionContract, read_chain
from state import level_store
from tests.call_count import calls
from tests.real_chains import CRWD, MRVL, TSLA
from tests.terrain_digest import canonical, real_terrains
from time_et import ET, expiration_day

_FX = Path(__file__).parent / "fixtures"
_SPY = json.loads((_FX / "real_spy_full_chain_2026_11_09.json").read_text(encoding="utf-8"))

#: the fields deleted with their producers, read by no code and shown on no screen
#: (zero_dte_gamma_share_pct, rr_25d, vanna_agg, call_wall_range, put_wall_range)
DELETED = frozenset(
    {"rr_25d", "zero_dte_gamma_share_pct", "vanna_agg", "call_wall_range", "put_wall_range"}
)

#: every field of each real chain's terrain, books, profile and per-strike rows included, as
#: compute_terrain produced it on Windows when the record was written, written out by
#: tests/terrain_digest.canonical
_RECORD = gzip.decompress((_FX / "real_terrains_2026_11_09.json.gz").read_bytes())
BEFORE = json.loads(_RECORD)["terrains"]

#: the one field read another way since the record was written (test_every_value_is_what_it_was)
ATM_IV = "atm_iv_pct_by_expiry"
#: added since too: the two strikes each expiry's ATM IV is read at; these chains were stored
#: without their quotes, so none is read, asserted on its own
ATM_STRIKES = "atm_strikes_by_expiry"
#: the one field added since the record was written: the instant each chain was valued at
#: (compute_terrain's `now`), at which the matrix prices its gamma if here; asserted on its own
VALUED_AT = "valued_at"
#: added since too: which contracts the same-day levels' curve could not price (proved on a
#: chain that leaves some out in tests/test_data_path_same_day_levels_v1.py); these chains' curves
#: price every contract, so it is None, asserted on its own
SAME_DAY_LEFT_OUT = "same_day_left_out"
#: each real chain's valuation instant, as real_terrains values it
VALUED = {c.ticker: c.now for c in (CRWD, TSLA, MRVL)} | {
    "SPY": datetime.fromtimestamp(_SPY["capture_ts_utc"], ET)
}
#: the words of the regime, the headline and the flip's note as the record holds them, and as
#: they are said since every name is the industry's and the levels are named Greek first
#: (operator 2026-11-22): the words alone, never which one is said
WORDS = (
    ("LONG_GAMMA_CHOP", "POSITIVE_GAMMA"),
    ("SHORT_GAMMA_TREND", "NEGATIVE_GAMMA"),
    ("Dealer gamma is", "Net GEX is"),
    ("The gamma flip is placed", "Gamma Flip is placed"),
)

#: a number may differ from what it was only in the last digits of a double: Python's math and
#: numpy's exp and log, on one platform and another, round their last bit their own way. On
#: Windows the largest difference measured, every field of every chain, is 0
REL_TOL, ABS_TOL = 1e-9, 1e-6


def _same(was, now, path: str) -> None:
    """Assert `now` is `was`: every key, order, None and text the same, every number within tol."""
    if isinstance(was, list) and len(was) == 2 and was[0] == "f" and isinstance(was[1], str):
        assert isinstance(now, list) and now[0] == "f", (path, was, now)
        x, y = float(was[1]), float(now[1])
        assert (math.isnan(x) and math.isnan(y)) or math.isclose(
            x, y, rel_tol=REL_TOL, abs_tol=ABS_TOL
        ), (path, x, y)
        return
    if isinstance(was, list) and isinstance(now, list):
        assert len(was) == len(now), (path, len(was), len(now))
        for i, (a, b) in enumerate(zip(was, now, strict=True)):
            _same(a, b, f"{path}/{i}")
        return
    assert was == now, (path, was, now)


#: the snapshot's own fields named since the record was written: the price the levels were
#: computed at and the exposure books they were priced from (docs/derived_fields.csv), and each
#: expiry's day count, Schwab's daysToExpiration by name (Ed, message 95)
RENAMED = {"spot": "computed_spot", "books": "exposure_books", "expiry_dte": "daysToExpiration"}


def _own_keys(record: list, rename: dict[str, str]) -> list:
    """Return a written-out terrain with its own fields' keys renamed, each value as written."""
    return [[d, rename.get(key, key), value] for d, key, value in record]


def _per_strike_keys(record: list, rename: dict[str, str], drop: set[str]) -> list:
    """Return a written-out terrain with its per-strike rows' keys renamed and some dropped."""
    return [
        [
            d,
            key,
            [[dd, rename.get(k, k), v] for dd, k, v in value if k not in drop]
            if key == "per_strike"
            else value,
        ]
        for d, key, value in record
    ]


def _as_sent(record: list, sent: dict[str, str]) -> list:
    """Return a written-out terrain with each expiry's day as Schwab's expirationDate for it.

    The record keyed and listed each expiry by its day (YYYY-MM-DD), every such text in it an
    expiry's (books, the by-expiry maps, expiries, expiry_dte, same_day_repriced_from); each is
    now Schwab's expirationDate as sent (operator, message 102), `sent` the chain's own, by day.
    """
    return [_day_as_sent(v, sent) for v in record]


def _day_as_sent(v: object, sent: dict[str, str]) -> object:
    """Return one written-out value with each day in it as `sent`'s instant for that day."""
    if isinstance(v, str):
        return sent.get(v, v)
    if isinstance(v, list):
        return [_day_as_sent(x, sent) for x in v]
    return v


def _sent_by_day(chain: list[OptionContract]) -> dict[str, str]:
    """Return each expirationDate Schwab sent in `chain`, by its ET day; one instant per day."""
    days = {
        c.expirationDate: expiration_day(c.expirationDate).isoformat()
        for c in chain
        if c.expirationDate
    }
    assert len(set(days.values())) == len(days), "one instant per day"
    return {day: sent for sent, day in days.items()}


def _as_said_now(record: list) -> list:
    """Return a written-out terrain with its regime's, headline's and flip note's words as now."""
    out = []
    for d, key, value in record:
        if key in ("regime", "headline", "flip_note") and isinstance(value, str):
            for old, new in WORDS:
                value = value.replace(old, new)
        out.append([d, key, value])
    return out


#: the fields defined anew since the record was written: net delta and net DEX are the signed sum
#: of Schwab's deltas (operator 2026-11-22), proved on the raw chain in
#: tests/test_one_faucet_units_v1.py; here their keys and places are what they were
DEX_KEYS = frozenset({"net_delta", "net_dex_dollars", "dex"})


def _dex_unread(v):
    """Return a written-out value with every DEX_KEYS field's value set aside, its key kept."""
    if isinstance(v, list) and len(v) == 3 and v[0] == "d":
        redefined = isinstance(v[1], str) and v[1] in DEX_KEYS
        return ["d", v[1], "redefined" if redefined else _dex_unread(v[2])]
    if isinstance(v, list):
        return [_dex_unread(x) for x in v]
    return v


#: added since the record was written: each strike's count of its contracts and of those settled
#: (a settled contract holds no vanna), and each book's count of settled contracts; asserted on
#: their own in test_every_value_is_what_it_was
COUNTS = ("contract_count", "settled")
#: added since too: each book's count of its contracts net GEX at spot prices, and the sentence
#: saying which it leaves out (its strikes' own counts, gex_left_out); proved on a chain that
#: leaves some out in tests/test_net_gex_every_contract_v1.py, asserted on their own here
GEX_COUNTS = ("gex_priced",)
NET_GEX_LEFT_OUT = "net_gex_left_out"
#: added since too: each leg's count of its contracts with open interest that carry each term,
#: which bucket_metric reads beside the unreported counts (a sum is "-" only when none does);
#: these chains send every term, so each is every contract with open interest above 0,
#: asserted on their own
PRICED = (
    ("call_gamma_priced", "put_gamma_priced"),
    ("call_delta_priced", "put_delta_priced"),
    ("call_oi_mult_priced", "put_oi_mult_priced"),
    ("call_vanna_priced", "put_vanna_priced"),
)
#: added since too: the contracts with time left vanna's and charm's sums cannot price, and those
#: the GEX and DEX sums cannot, counted at each strike (its bucket's and its charm map's) and over
#: each book's rows; asserted on their own against the raw chain
LEFT_OUT = (
    "vanna_left_out",
    "vanna_left_out_oi",
    "vanna_not_known",
    "left_out_count",
    "left_out_oi",
    "not_known",
    "charm_left_out",
    "gamma_left_out",
    "gamma_left_out_oi",
    "delta_left_out",
    "delta_left_out_oi",
    "gex_left_out",
    "dex_left_out",
)
_SET_ASIDE = COUNTS + GEX_COUNTS + tuple(f for pair in PRICED for f in pair) + LEFT_OUT
#: deleted since the record was written, read by no code: the gamma curve's samples (`profile`;
#: the levels read from it are compared here as they were) and each book's diagnostics' count of
#: its contracts, of those missing a Greek, and its note (ExposureDiagnostics); the counts it
#: keeps are compared as they were; and each expiry's one volatility a strike, the call's and the
#: put's blended (`iv_by_expiry`): the matrix reads each side's as Schwab sent it (operator,
#: message 116), so no code reads the blend and it went with its producer
DELETED_SINCE = frozenset({"profile", "contracts_total", "greeks_missing", "note", "iv_by_expiry"})


def _deleted_unread(v):
    """Return a written-out value with every DELETED_SINCE field taken out."""
    if isinstance(v, list) and v and all(isinstance(e, list) and e[:1] == ["d"] for e in v):
        gone = [isinstance(k, str) and k in DELETED_SINCE for _d, k, _x in v]  # a key: a list
        return [[d, k, _deleted_unread(x)] for (d, k, x), g in zip(v, gone, strict=True) if not g]
    if isinstance(v, list):
        return [_deleted_unread(x) for x in v]
    return v


def _counts_unread(v):
    """Return a written-out value with every COUNTS, GEX_COUNTS and PRICED field taken out."""
    if isinstance(v, list) and v and all(isinstance(e, list) and e[:1] == ["d"] for e in v):
        return [[d, k, _counts_unread(x)] for d, k, x in v if k not in _SET_ASIDE]
    if isinstance(v, list):
        return [_counts_unread(x) for x in v]
    return v


def _field(record: list, key: str) -> list:
    """Return one field of a written-out terrain: its value as written."""
    return next(value for _d, k, value in record if k == key)


def test_every_value_is_what_it_was():
    """Every field is what it was when the record was written, on every chain.

    Every key, order, absent value (None stays None: no value is invented, none turned into 0)
    and text exactly; every number within a double's last digits (REL_TOL, ABS_TOL). The record
    was written while the whole book's GEX rows were keyed `all`, beside the fixed `near` and
    `far` DTE buckets the one expiry choice deleted; the whole book's rows are now `gex`, and each
    expiry's own (`strike_rows_by_expiry`, new) are proved in
    tests/test_strikes_follow_the_expiry_v1.py; the snapshot's `spot` and `books` are named
    `computed_spot` and `exposure_books` since (RENAMED), each value as it was. It
    was written, too, while each expiry's ATM IV was its strike nearest the price's; it is read
    where the two sides of the forward meet now, which takes the contracts' quotes, and these
    chains were stored without them (ATM_IV: its expiries and their order are what they were;
    its values are proved on real chains kept with their quotes in
    tests/test_terrain_engine_v1.py), so the two strikes it is read at (ATM_STRIKES, new) are
    none. Net delta and net DEX are the signed sum of Schwab's deltas
    since 2026-11-22 (DEX_KEYS: their places are what they were; their values are proved on the
    raw chain in tests/test_one_faucet_units_v1.py), and nothing else moved with them. The
    instant each chain was valued at (VALUED_AT, new) is the `now` it was computed at, and the
    same-day curve's contracts left out (SAME_DAY_LEFT_OUT, new) are none. Each strike's count of
    its contracts and of those settled, and each book's settled count (COUNTS, new), are every
    contract with a strike and a side, none settled at the chain's own capture. Net GEX at
    spot prices every contract with open interest, a multiplier and a gamma (GEX_COUNTS, new),
    and its books leave none out, so its sentence (NET_GEX_LEFT_OUT, new) is None. Each leg's count
    of its contracts with open interest carrying its gamma, delta and multiplier (PRICED, new) is
    every contract with open interest above 0. The contracts vanna's and charm's sums cannot
    price (LEFT_OUT, new) are the raw chain's with open interest and nothing to price them by,
    and those sent without open interest. The gamma curve's samples and three of each book's
    diagnostics, read by no code, are deleted (DELETED_SINCE).
    """
    terrains = real_terrains()
    assert sorted(terrains) == sorted(BEFORE)
    chains = {c.ticker: read_chain(c.chain) for c in (CRWD, TSLA, MRVL)}
    chains["SPY"] = read_chain(_SPY["chain"])
    for tk, snap in terrains.items():
        buckets = [b for book, _diag in snap.exposure_books.values() for b in book.values()]
        sided = [c for c in chains[tk] if c.strikePrice is not None and c.putCall is not None]
        assert sum(b["contract_count"] for b in buckets) == len(sided), tk
        assert sum(b["settled"] for b in buckets) == snap.per_strike["settled"] == 0, tk
        diags = [diag for _book, diag in snap.exposure_books.values()]
        priced = [c for c in sided if None not in (c.openInterest, c.multiplier, c.GAMMA)]
        assert sum(d.gex_priced for d in diags) == len(priced), tk
        assert [
            terrain_engine.gex_left_out(b.values()) for b, _d in snap.exposure_books.values()
        ] == [(0, 0.0, 0)] * len(diags), tk
        held = [c for c in sided if c.openInterest]
        for call, put in PRICED[:3]:
            assert sum(b[call] + b[put] for b in buckets) == len(held), (tk, call)
        # with open interest and no volatility, rate, dividend yield or multiplier to price them
        unpriced = [
            c
            for c in held
            if None in (c.VOLATILITY, c.interestRate, c.dividendYield, c.multiplier)
            or (c.VOLATILITY is not None and c.VOLATILITY <= 0)
        ]
        no_oi = sum(c.openInterest is None for c in sided)
        oi = sum(c.openInterest for c in unpriced if c.openInterest is not None)
        left = (len(unpriced), oi, no_oi)
        assert snap.per_strike["vanna_left_out"] == snap.per_strike["charm_left_out"] == left, tk
        # with open interest and no gamma, or no delta, or no multiplier to scale either by
        for key, greek_of in (
            ("gex_left_out", lambda c: c.GAMMA),
            ("dex_left_out", lambda c: c.DELTA),
        ):
            out = [c for c in held if None in (greek_of(c), c.multiplier)]
            sent_oi = sum(c.openInterest for c in out if c.openInterest is not None)
            assert snap.per_strike[key] == (len(out), sent_oi, no_oi), (tk, key)
        was = _as_sent(_own_keys(BEFORE[tk], RENAMED), _sent_by_day(chains[tk]))
        was = _as_said_now(_per_strike_keys(was, {"all": "gex"}, {"near", "far"}))
        was = _deleted_unread(_dex_unread(was))
        now = _dex_unread(_per_strike_keys(canonical(snap), {}, {"strike_rows_by_expiry", "charm"}))
        now = _counts_unread(now)
        assert _field(now, VALUED_AT) == VALUED[tk], tk
        assert _field(now, SAME_DAY_LEFT_OUT) is None, tk
        assert _field(now, NET_GEX_LEFT_OUT) is None, tk
        read_at = _field(now, ATM_STRIKES)
        assert [e[1] for e in read_at] == [e[1] for e in _field(now, ATM_IV)], tk
        assert {e[2] for e in read_at} == {None}, tk
        added = (VALUED_AT, SAME_DAY_LEFT_OUT, NET_GEX_LEFT_OUT, ATM_STRIKES)
        now = [e for e in now if e[1] not in added]
        _same([e for e in was if e[1] != ATM_IV], [e for e in now if e[1] != ATM_IV], tk)
        assert [e[1] for e in _field(was, ATM_IV)] == [e[1] for e in _field(now, ATM_IV)], tk
        # the whole book's charm rows (new) are its charm map's nets, the map the record holds:
        # every strike, one whose net is not known with None
        nets = {k: b["net_charm"] for k, b in snap.charm_by_strike.items()}
        assert snap.per_strike["charm"] == sorted(nets.items()), tk


def test_each_value_is_computed_once_and_nothing_unread_is_computed():
    """SPY's whole chain: one time to expiry per expiry, one ATM IV map, no unread value.

    Each contract's time to expiry was computed again for every contract (19,623 times for 35
    expiries), the expiries' ATM implied vols twice, and a same-day book merged for a share no
    code read. Now the time to expiry is computed once per expiry and settlement in each place
    that prices (the books, the gamma profile and the charm map), the ATM map once, and the five
    unread values (DELETED) are gone from the terrain.
    """
    chain = read_chain(_SPY["chain"])
    expiries = {(c.expirationDate, c.settlementType) for c in chain}
    now = datetime.fromtimestamp(_SPY["capture_ts_utc"], ET)
    snap: terrain_engine.TerrainSnapshot | None = None
    held = time_et.sessions()

    def run():
        nonlocal snap
        snap = compute_terrain("SPY", chain, _SPY["spot"], now=now, sessions=held)

    counts = calls(
        {
            "time_to_expiry_years": time_et.time_to_expiry_years.__code__,
            "atm_by_expiry": terrain_engine.atm_by_expiry.__code__,
            "merge_exposure_books": math_exposure_core.merge_exposure_books.__code__,
        },
        run,
    )
    assert snap is not None, "the counted run computed the terrain"
    assert counts["time_to_expiry_years"] <= 4 * len(expiries), counts
    assert counts["atm_by_expiry"] == 1, counts
    # the full book, the front expiry's, the same-day levels' own, and once for each listed expiry
    # that Schwab sent under more than one days to expiry (its book merged once, expiry_book; an
    # expiry of one book is that book)
    dated = {c.expirationDate for c in chain if c.expirationDate is not None}
    several = [e for e in dated if sum(1 for x, _dte in snap.exposure_books if x == e) > 1]
    assert counts["merge_exposure_books"] == 3 + len(several), counts
    assert not DELETED & set(snap.to_dict()), "no unread value served"


def test_the_program_calculates_the_levels_in_their_own_process_with_the_same_values():
    """The levels' producer calculates a chain's levels in the levels' process: no call here.

    CRWD's real chain published by the program's producer (server._publish_levels) at its
    capture: compute_terrain is called by no thread of this process (counted with
    sys.monitoring), and the levels published are, field for field, those calculated here.
    """
    chain = read_chain(CRWD.chain)
    at = CRWD.now.timestamp()
    served: list[terrain_engine.TerrainSnapshot | None] = []
    try:
        made = calls(
            {"compute_terrain": compute_terrain.__code__},
            lambda: served.append(
                server._publish_levels(
                    CRWD.ticker, chain, at, chain_spot=(CRWD.spot, at), now=CRWD.now
                )
            ),
        )
    finally:
        with level_store._lock:
            level_store._levels.pop(CRWD.ticker, None)
    assert made == {"compute_terrain": 0}
    here = compute_terrain(CRWD.ticker, chain, CRWD.spot, now=CRWD.now, sessions=time_et.sessions())
    assert canonical(served[0]) == canonical(here)
