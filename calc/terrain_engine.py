"""Terrain pipeline — levels only, no model stack.

This module is pure: it takes contracts + spot and returns a payload. Fetching and
scheduling live in the caller, so this stays trivially testable.
"""

from __future__ import annotations

import bisect
import math
import statistics
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple, TypedDict

from calc.confluence_composite import iv_by_strike
from calc.math_exposure_core import (
    Bucket,
    ExposureDiagnostics,
    book_net_gex,
    bucket_metric,
    contracts_text,
    exposure_books,
    exposures_have_dollar_gex,
    merge_exposure_books,
    net_gex_dollars_at_strike,
    pick_absolute_gamma_strike,
    pick_delta_wall_strikes,
    pick_gamma_wall_strikes,
    pick_key_delta_strike,
    pick_volatility_point_strikes,
    put_call_oi_ratio,
    put_call_volume_ratio,
    schwab_iv_to_sigma,
    schwab_percent,
    strike_total_oi,
    strike_total_volume,
)
from calc.math_levels import (
    CharmBucket,
    charm_map,
    charm_terms,
    compute_charm_by_strike,
    compute_gamma_profile,
    compute_gamma_support_levels,
    compute_max_pain,
    contract_inputs,
    gamma_at_price,
    gamma_flip_from_profile,
    pick_charm_wall_strikes,
    repriced_to_close,
    unpriced_note,
)
from calc.terrain_read import (
    LEVEL_ABOVE,
    LEVEL_AT,
    LEVEL_BELOW,
    build_terrain_read,
    level_side,
    price_side,
)
from numeric_contract import (
    count_text,
    dollars_text,
    dte_text,
    fixed_text,
    price_text,
)
from option_contract import OptionContract
from time_et import (
    SETTLEMENT_AM,
    Session,
    et_date,
    expiration_day,
    option_close_product,
    settles_at,
    time_to_expiry_years,
)

#: Payload schema version — bump on any field change so the UI can fail closed.
TERRAIN_SCHEMA_VERSION = 7

#: an exposure book's key: (expiry, days to expiry)
type ExpiryKey = tuple[str | None, float | None]
#: one (expiry, days to expiry) group's book with its diagnostics, as exposure_books holds it
type Book = tuple[dict[float, Bucket], ExposureDiagnostics]


class StrikeValue(NamedTuple):
    """One strike's value on a per-strike bar (net DEX $, open interest, net vanna or charm).

    A value not known is None.
    """

    strikePrice: float
    value: float | None


class StrikeRow(NamedTuple):
    """A GEX-by-strike row: its value is the strike's net GEX $; a value not known is None."""

    strikePrice: float
    value: float | None
    strike_volume: float | None


class MigrationRow(NamedTuple):
    """A strike's net GEX today against the prior session's; a value not known is None.

    net_gex_change is today's less the prior's (not Schwab's change, an underlying's net change).
    """

    strikePrice: float
    value: float | None
    prior: float | None
    net_gex_change: float | None


class MeasureRows(TypedDict):
    """The full book's DEX, OI and net vanna rows, one per known strike."""

    dex: list[StrikeValue]
    oi: list[StrikeValue]
    vanna: list[StrikeValue]


class LeftOut(NamedTuple):
    """The contracts a book's GEX, DEX, vanna or charm sums leave out (_strike_rows).

    `left_out_count`: those with open interest above 0 that cannot be priced from what Schwab
    sent, holding `left_out_oi`; `not_known`: those whose open interest Schwab did not send.
    Vanna's and charm's are of the contracts with time left. A strike's own counts carry the same
    names (calc.math_levels.CharmBucket).
    """

    left_out_count: int
    left_out_oi: float
    not_known: int


class StrikeRows(MeasureRows):
    """One book's per-strike rows: its GEX rows beside its DEX, OI, net vanna and net charm rows.

    `settled`: the book's settled contracts, which vanna's and charm's sums leave out; with
    those, each sum leaves out the contracts it cannot price (`gex_left_out`, `dex_left_out`,
    `vanna_left_out`, `charm_left_out`).
    """

    gex: list[StrikeRow]
    charm: list[StrikeValue]
    settled: int
    gex_left_out: LeftOut
    dex_left_out: LeftOut
    vanna_left_out: LeftOut
    charm_left_out: LeftOut


class PerStrikeView(StrikeRows):
    """per_strike_view's rows: the whole book's, and each listed expiry's own."""

    strike_rows_by_expiry: dict[str, StrikeRows]


#: where the busiest strikes sit against the walls (PositioningMigration's busiest_vs_walls): all
#: above the call wall, all below the put wall, all between the two, or on both sides of the put
#: wall, of the call wall, or of both (_busiest_vs_walls)
ABOVE_CALL_WALL, BELOW_PUT_WALL, INSIDE_WALLS = "ABOVE_CALL_WALL", "BELOW_PUT_WALL", "INSIDE_WALLS"
ACROSS_PUT_WALL, ACROSS_CALL_WALL, ACROSS_WALLS = (
    "ACROSS_PUT_WALL",
    "ACROSS_CALL_WALL",
    "ACROSS_WALLS",
)


class PositioningMigration(TypedDict):
    """positioning_migration's answer for one book: the whole book's, or one expiry's."""

    rows: list[MigrationRow]
    compared: bool
    grew: list[float]
    shrank: list[float]
    busiest: list[float]
    busiest_vs_walls: str | None
    volume_total: float | None


class TerrainFields(TypedDict):
    """A snapshot as the terrain panel carries it (TerrainSnapshot.to_dict).

    Each field a reader of the panel takes, as the snapshot holds it, then each number as the
    screen shows it.
    """

    ticker: str
    schema_version: int
    regime: str
    headline: str
    headline_source: str
    gamma_flip: float | None
    call_wall: float | None
    put_wall: float | None
    absolute_gamma_strike: float | None
    pin_candidate: float | None
    max_pain: float | None
    max_pain_dte: float | None
    call_charm_wall: float | None
    put_charm_wall: float | None
    key_delta_strike: float | None
    hvp: float | None
    lvp: float | None
    net_gex_at_spot: float | None
    net_gex_left_out: str | None
    gsf: float | None
    grc: float | None
    same_day: dict[str, float | None]
    call_delta_wall: float | None
    put_delta_wall: float | None
    contracts_used: int
    strikes_used: int
    dollarized: bool
    flip_note: str | None
    error: str
    pcr_by_expiry: dict[str, float | None]
    atm_iv_pct_by_expiry: dict[str, float | None]
    pcr_all: float | None
    expiries: list[str]
    computed_ts_utc: float | None
    net_gex_at_spot_text: str | None
    contracts_used_text: str | None
    call_wall_text: str | None
    put_wall_text: str | None
    gamma_flip_text: str | None
    max_pain_text: str | None
    #: max pain's name with the day count of the one expiry it is computed on: Max Pain (3DTE),
    #: or its name alone when Schwab sent no day count
    max_pain_dte_text: str
    absolute_gamma_strike_text: str | None
    pin_candidate_text: str | None
    gsf_text: str | None
    grc_text: str | None
    hvp_text: str | None
    lvp_text: str | None
    key_delta_strike_text: str | None
    call_delta_wall_text: str | None
    put_delta_wall_text: str | None
    call_charm_wall_text: str | None
    put_charm_wall_text: str | None
    same_day_text: dict[str, str | None]


def _no_same_day_levels() -> dict[str, float | None]:
    """Return every same-day level (SAME_DAY_LEVELS) as not known."""
    return {name: None for name, _label in SAME_DAY_LEVELS}


@dataclass(frozen=True)
class TerrainSnapshot:
    """Everything the terrain tab renders, computed from one chain."""

    ticker: str
    #: the price the levels were computed at
    computed_spot: float | None
    schema_version: int = TERRAIN_SCHEMA_VERSION

    # regime
    regime: str = "UNAVAILABLE"
    headline: str = ""
    #: the headline's sources, shown on hover
    headline_source: str = ""

    # levels: every level in this dataclass is the whole book's (the multi-expiry chain); one
    # expiry's rows are per_strike's by_expiry
    gamma_flip: float | None = None
    call_wall: float | None = None
    put_wall: float | None = None
    #: Max TOTAL gamma — |call GEX$| + |put GEX$| — over the full
    #: book: the gross size, with no sign, so it says nothing about which way hedging goes.
    absolute_gamma_strike: float | None = None
    #: The highest open interest strike near the price (pin_by_open_interest): of an expiry
    #: settling at today's close, the strike with the most open interest within one expected move
    #: of the price, with its distance in expected moves (z = ln(price/strike) / (sigma *
    #: sqrt(T))), in strike widths, and the minutes to the close. None when nothing expires at
    #: today's close or no strike is that near.
    pin_candidate: float | None = None
    pin_expected_moves: float | None = None
    pin_strike_widths: float | None = None
    pin_minutes_to_close: float | None = None
    #: Max pain is defined PER EXPIRY (standard: the settlement price minimising intrinsic
    #: payout on ONE expiry's open interest): the FRONT expiry only, and max_pain_dte says
    #: which.
    max_pain: float | None = None
    max_pain_dte: float | None = None
    call_charm_wall: float | None = None
    put_charm_wall: float | None = None
    key_delta_strike: float | None = None
    hvp: float | None = None  # most NEGATIVE net GEX$ strike (amplification pocket)
    lvp: float | None = None  # most POSITIVE net GEX$ strike (damping pocket)

    #: Net GEX$ per 1% move AT SPOT — the regime's own number (regime = its sign).
    #: Disambiguates walls that share a strike.
    net_gex_at_spot: float | None = None
    #: which contracts net GEX at spot leaves out (net_gex_left_out, said beside it); None when
    #: it sums every contract, or it is absent
    net_gex_left_out: str | None = None

    #: Gamma Support Floor / Gamma Resistance Ceiling — computed from the SAME
    #: materialized profile as the flip. GSF = highest level
    #: below spot where the positive-gamma cushion has decayed to half its at-spot value
    #: (support ends BEFORE the flip's zero-crossing); GRC = the upside mirror, often
    #: at/beyond the call wall (resistance strengthens before it exhausts). None when not
    #: found, and when the curve at the price is not above 0.5% of its largest size
    #: (calc.math_levels.GSF_EPS_FRAC), whatever the regime (no fabricated price).
    gsf: float | None = None
    grc: float | None = None

    #: The levels on a 0DTE basis (same_day_levels), every one of SAME_DAY_LEVELS; each is None
    #: while not known, an unavailable snapshot's all of them
    same_day: dict[str, float | None] = field(default_factory=_no_same_day_levels)
    #: the expiry the same-day levels were re-priced from to today's close (a model, said on
    #: hover); None when they are today's own expiry as held, or absent
    same_day_repriced_from: str | None = None
    #: which contracts the same-day levels' gamma curve could not price (unpriced_note, said on
    #: hover); None when it priced every one, or they are absent
    same_day_left_out: str | None = None

    #: Delta walls owned by THIS producer — same wide chain, one book.
    call_delta_wall: float | None = None
    put_delta_wall: float | None = None

    # provenance — never render a level without knowing where it came from
    contracts_used: int = 0
    strikes_used: int = 0
    dollarized: bool = False
    #: the note shown beside the gamma flip (flip_note), None for none
    flip_note: str | None = None
    error: str = ""

    #: The LIVE per-strike map the walls were picked from; the per-strike panel reads it, at
    #: no additional vendor cost — the chain is already in hand. Kept OUT of to_dict() for the
    #: same reason as `profile`: too heavy for every poll; the strikes endpoint reads it directly.
    #: per_strike_view's rows (the whole book's gex, dex, oi, vanna and charm, and each expiry's);
    #: with no book priced, each is empty.
    per_strike: PerStrikeView = field(
        default_factory=lambda: per_strike_view({}, {}, {}, {}), repr=False
    )
    #: The exposure_books every number above was priced from ({(expiry, dte): (book, diag)}):
    #: the gamma-surface grid is shaped from them, so levels, per-strike rows and heatmap
    #: cells come from one pricing pass.
    exposure_books: dict[ExpiryKey, Book] = field(default_factory=dict[ExpiryKey, Book], repr=False)
    #: {strike: charm bucket} from compute_charm_by_strike -- the charm walls above and the
    #: charm-by-strike panel read the same map.
    charm_by_strike: dict[float, CharmBucket] = field(
        default_factory=dict[float, CharmBucket], repr=False
    )
    #: {expiry: {strike: charm bucket}} from the same function, one call per expiry.
    #: The confluence matrix reads the expiry it shows and does not call the function again.
    charm_by_expiry: dict[str | None, dict[float, CharmBucket]] = field(
        default_factory=dict[str | None, dict[float, CharmBucket]], repr=False
    )
    #: {expiry: {strike: vol points}} from iv_by_strike, one call per expiry.
    #: The confluence matrix reads the expiry it shows and does not call the blend again.
    iv_by_expiry: dict[str | None, dict[float, float | None]] = field(
        default_factory=dict[str | None, dict[float, float | None]], repr=False
    )
    #: the valuation instant every time to expiry in it was taken at (compute_terrain's `now`):
    #: a reader pricing more of the same chain prices it at that instant. None: nothing priced.
    valued_at: datetime | None = None
    #: {expiry: put OI / call OI} for each listed expiry: put/call OI (positions held)
    pcr_by_expiry: dict[str, float | None] = field(default_factory=dict[str, float | None])
    #: each expiry's ATM implied vol, percent (atm_by_expiry); None when a leg has no IV
    atm_iv_pct_by_expiry: dict[str, float | None] = field(default_factory=dict[str, float | None])
    #: the two listed strikes each expiry's ATM implied vol is read at (atm_by_expiry); the
    #: confluence matrix reads its at-the-money change there and picks no pair of its own
    atm_strikes_by_expiry: dict[str, tuple[float, float] | None] = field(
        default_factory=dict[str, tuple[float, float] | None], repr=False
    )
    #: {expiry: put volume / call volume} (today's trading)
    pcr_volume_by_expiry: dict[str, float | None] = field(default_factory=dict[str, float | None])
    #: the same two ratios over the whole book (every expiry)
    pcr_all: float | None = None
    pcr_volume_all: float | None = None
    #: every expiry the chain lists, ascending
    expiries: list[str] = field(default_factory=list[str])
    #: {expiry: Schwab's daysToExpiration as sent with this chain}
    daysToExpiration: dict[str, float | None] = field(default_factory=dict[str, float | None])
    #: Wall-clock the chain behind per_strike was fetched — every consumer must be able to render
    #: an age on its face rather than implying "now".
    computed_ts_utc: float | None = None

    def level(self, name: str) -> float | None:
        """Return the option level `name`'s price (OPTION_LEVELS); None where it is not known."""
        price: float | None = getattr(self, name)
        return price

    def put_call_texts(self, expiry: str | None) -> tuple[str | None, str | None]:
        """Return the put/call open interest and volume ratios as the screen shows them.

        Of `expiry`, or of every expiry with None; an expiry the snapshot holds no ratio for has
        none.
        """
        if expiry is None:
            return fixed_text(self.pcr_all, 2), fixed_text(self.pcr_volume_all, 2)
        return (
            fixed_text(self.pcr_by_expiry.get(expiry), 2),
            fixed_text(self.pcr_volume_by_expiry.get(expiry), 2),
        )

    def to_dict(self) -> TerrainFields:
        """Return the per-poll payload.

        The snapshot's fields, then the net gamma at spot, the contracts used and each option
        level's price (and each on the 0DTE basis) as the screen shows them. Not the heavy maps
        (profile, per_strike, exposure_books, charm_by_strike, charm_by_expiry, iv_by_expiry),
        which the server reads off the snapshot, nor the fields no reader of the payload takes:
        the pin's distances and the expiry the same-day levels were re-priced from (the notes say
        them), each expiry's days, and the volume ratios as numbers (the terrain panel serves the
        asked expiry's ratios as text: put_call_texts). Nor the price they were computed at
        (`computed_spot`): the price on every screen is the price row's alone (one producer).
        """
        return {
            "ticker": self.ticker,
            "schema_version": self.schema_version,
            "regime": self.regime,
            "headline": self.headline,
            "headline_source": self.headline_source,
            "gamma_flip": self.gamma_flip,
            "call_wall": self.call_wall,
            "put_wall": self.put_wall,
            "absolute_gamma_strike": self.absolute_gamma_strike,
            "pin_candidate": self.pin_candidate,
            "max_pain": self.max_pain,
            "max_pain_dte": self.max_pain_dte,
            "call_charm_wall": self.call_charm_wall,
            "put_charm_wall": self.put_charm_wall,
            "key_delta_strike": self.key_delta_strike,
            "hvp": self.hvp,
            "lvp": self.lvp,
            "net_gex_at_spot": self.net_gex_at_spot,
            "net_gex_left_out": self.net_gex_left_out,
            "gsf": self.gsf,
            "grc": self.grc,
            "same_day": dict(self.same_day),
            "call_delta_wall": self.call_delta_wall,
            "put_delta_wall": self.put_delta_wall,
            "contracts_used": self.contracts_used,
            "strikes_used": self.strikes_used,
            "dollarized": self.dollarized,
            "flip_note": self.flip_note,
            "error": self.error,
            "pcr_by_expiry": dict(self.pcr_by_expiry),
            "atm_iv_pct_by_expiry": dict(self.atm_iv_pct_by_expiry),
            "pcr_all": self.pcr_all,
            "expiries": list(self.expiries),
            "computed_ts_utc": self.computed_ts_utc,
            "net_gex_at_spot_text": dollars_text(self.net_gex_at_spot),
            "contracts_used_text": count_text(self.contracts_used),
            "call_wall_text": price_text(self.call_wall),
            "put_wall_text": price_text(self.put_wall),
            "gamma_flip_text": price_text(self.gamma_flip),
            "max_pain_text": price_text(self.max_pain),
            "max_pain_dte_text": _max_pain_label(self.max_pain_dte),
            "absolute_gamma_strike_text": price_text(self.absolute_gamma_strike),
            "pin_candidate_text": price_text(self.pin_candidate),
            "gsf_text": price_text(self.gsf),
            "grc_text": price_text(self.grc),
            "hvp_text": price_text(self.hvp),
            "lvp_text": price_text(self.lvp),
            "key_delta_strike_text": price_text(self.key_delta_strike),
            "call_delta_wall_text": price_text(self.call_delta_wall),
            "put_delta_wall_text": price_text(self.put_delta_wall),
            "call_charm_wall_text": price_text(self.call_charm_wall),
            "put_charm_wall_text": price_text(self.put_charm_wall),
            "same_day_text": {name: price_text(v) for name, v in self.same_day.items()},
        }


def _unavailable(ticker: str, spot: float | None, reason: str) -> TerrainSnapshot:
    read = build_terrain_read(spot=spot)
    return TerrainSnapshot(
        ticker=ticker,
        computed_spot=spot,
        regime=read.regime,
        headline=read.headline,
        headline_source=read.headline_source,
        error=reason,
    )


def side_total(values: list[float | None]) -> float | None:
    """Return a total of strikes.

    Unknown with a strike not known or no strike at all, never the sum of the rest.
    """
    known = [v for v in values if v is not None]
    return sum(known) if values and len(known) == len(values) else None


def per_strike_rows(exposures: dict[float, Bucket]) -> list[StrikeRow]:
    """Each strike's StrikeRow: its net GEX $ (1% move) and session volume.

    THE one producer of GEX-by-strike rows (live panel AND the prior-day ghost).

    The finished numbers are handed over as-is, never reassembled into synthetic
    contracts and recomputed.

    No fallbacks:
      * the bar is net GEX$ from a DOLLARIZED book, exact (a strike whose contracts have open
        interest 0 is a $0 bar). A strike whose GEX is not known (bucket_metric) keeps its row
        with None, so a total of its side is unknown too; a book built without spot has no rows.
      * volume is strike_total_volume, the one reader: Schwab's volumes as sent (0 is a real
        zero); None ("-") when a contract at the strike did not report it, never a partial sum.
    """
    if not exposures or not exposures_have_dollar_gex(exposures):
        return []
    rows: list[StrikeRow] = []
    for k, b in exposures.items():
        rows.append(StrikeRow(k, net_gex_dollars_at_strike(b), strike_total_volume(b)))
    rows.sort(key=lambda r: r.strikePrice)
    return rows


#: the levels compared day over day (level_moves), in the order the page lists them
LEVELS_COMPARED = ("call_wall", "put_wall", "gamma_flip")


@dataclass(frozen=True)
class LevelMove:
    """One level today against the prior day's.

    strike_change = today_strike - prior_strike, None without both.
    """

    id: str
    prior_strike: float | None
    today_strike: float | None
    strike_change: float | None


def level_moves(today: TerrainSnapshot | None, prior: TerrainSnapshot | None) -> list[LevelMove]:
    """Return the call wall, put wall and gamma flip today against the prior day's own.

    Both days' levels are the one producer's (compute_terrain); none is held without that day.
    """
    moves: list[LevelMove] = []
    for name in LEVELS_COMPARED:
        was = None if prior is None else getattr(prior, name)
        now = None if today is None else getattr(today, name)
        moved = None if was is None or now is None else now - was
        moves.append(LevelMove(id=name, prior_strike=was, today_strike=now, strike_change=moved))
    return moves


#: the largest total gamma strike last known in each column of Key Levels: the whole book's and the
#: same-day book's
type TotalGammaStrikes = tuple[float | None, float | None]
#: the columns, as the screen names them
TOTAL_GAMMA_COLUMNS = ("Regular", "0DTE")


@dataclass(frozen=True)
class TotalGammaChange:
    """The largest total gamma strike of one book, as it was and as it is."""

    book: str
    absolute_gamma_strike_before: float
    absolute_gamma_strike_after: float


@dataclass(frozen=True)
class TotalGammaMove:
    """The books one publication moved the largest total gamma strike in, and its levels' time."""

    changes: tuple[TotalGammaChange, ...]
    levels_ts_utc: float


@dataclass(frozen=True)
class TotalGammaRecord:
    """Each column's largest total gamma strike last known, and the newest move (None: none yet)."""

    known: TotalGammaStrikes = (None, None)
    move: TotalGammaMove | None = None


def total_gamma_strikes(snap: TerrainSnapshot) -> TotalGammaStrikes:
    """Return the largest total gamma strike of the whole book and of the same-day book."""
    return snap.absolute_gamma_strike, snap.same_day["absolute_gamma_strike"]


def total_gamma_record(
    last: TotalGammaRecord | None, snap: TerrainSnapshot, at: float
) -> TotalGammaRecord:
    """Return the record after the levels `snap`, published at `at`, from the one before them.

    `last` is the record of the levels published before (None: none were since the program
    started). A column moves when its strike is known now and differs from the one known last; a
    strike not known now keeps the one known last, so a strike gone for a while and back where it
    was is no move, and the first one known is none (nothing was known before it). With no column
    moved the newest move stands.
    """
    was = TotalGammaRecord() if last is None else last
    now = total_gamma_strikes(snap)
    known = tuple(n if n is not None else w for w, n in zip(was.known, now, strict=True))
    changes = tuple(
        TotalGammaChange(book, w, n)
        for book, w, n in zip(TOTAL_GAMMA_COLUMNS, was.known, now, strict=True)
        if w is not None and n is not None and n != w
    )
    move = TotalGammaMove(changes, at) if changes else was.move
    return TotalGammaRecord((known[0], known[1]), move)


def positioning_migration(
    today: list[StrikeRow],
    prior: list[StrikeRow],
    call_wall: float | None,
    put_wall: float | None,
) -> PositioningMigration:
    """Return day-over-day positioning of one book (the whole book's, or one expiry's).

    It is built from that book's GEX-by-strike rows today and in the prior capture.

    rows: each strike's MigrationRow (None where either day has no value); grew / shrank: the
    two strikes that gained / lost the most GEX; busiest: the two strikes with the most volume
    and where they sit against the walls, none while a strike's volume is not known (it may be
    the most: the fact is not known, so it is left out, AGENTS.md rule 5); volume_total: the
    book's session volume (side_total).
    """
    prior_gex = {r.strikePrice: r.value for r in prior}
    rows: list[MigrationRow] = []
    for r in today:
        gy = prior_gex.get(r.strikePrice)
        change = r.value - gy if r.value is not None and gy is not None else None
        rows.append(MigrationRow(r.strikePrice, r.value, gy, change))
    # each strike with a known change, largest gain first
    changes = sorted(
        ((r.strikePrice, r.net_gex_change) for r in rows if r.net_gex_change is not None),
        key=lambda kc: kc[1],
        reverse=True,
    )
    grew = [k for k, c in changes if c > 0][:2]
    shrank = [k for k, c in changes if c < 0][-2:]
    vols = [(r.strikePrice, r.strike_volume) for r in today if r.strike_volume]
    busiest = (
        []
        if any(r.strike_volume is None for r in today)
        else sorted(k for k, _v in sorted(vols, key=lambda kv: kv[1], reverse=True)[:2])
    )
    return {
        "rows": rows,
        "compared": bool(changes),
        "grew": grew,
        "shrank": shrank,
        "busiest": busiest,
        "busiest_vs_walls": _busiest_vs_walls(busiest, call_wall, put_wall),
        "volume_total": side_total([r[2] for r in today]),
    }


def _busiest_vs_walls(
    busiest: list[float], call_wall: float | None, put_wall: float | None
) -> str | None:
    """Return where the busiest strikes sit against the walls; None when that is not known.

    Not known: no busiest strike, or a wall the place depends on not known. A strike on a wall
    is inside it; the busiest strikes on both sides of a wall are across it.
    """
    if not busiest:
        return None
    lo, hi = min(busiest), max(busiest)
    if call_wall is not None and lo > call_wall:
        return ABOVE_CALL_WALL
    if put_wall is not None and hi < put_wall:
        return BELOW_PUT_WALL
    across_put = put_wall is not None and lo < put_wall <= hi
    across_call = call_wall is not None and lo <= call_wall < hi
    if across_put and across_call:
        return ACROSS_WALLS
    if across_put and (call_wall is None or hi <= call_wall):
        return ACROSS_PUT_WALL
    if across_call and (put_wall is None or put_wall <= lo):
        return ACROSS_CALL_WALL
    if call_wall is not None and put_wall is not None and put_wall <= lo and hi <= call_wall:
        return INSIDE_WALLS
    return None


def nearest_position(ascending: list[float], spot: float) -> int:
    """Return where the strike nearest `spot` stands in `ascending` (the lower one on a tie).

    The one rule of nearness, for a caller that holds its strikes in order. -1 with no strike.
    """
    i = bisect.bisect_left(ascending, spot)
    if i == len(ascending) or (i > 0 and spot - ascending[i - 1] <= ascending[i] - spot):
        i -= 1
    return i


def nearest_strike(strikes: Iterable[float], spot: float | None) -> float | None:
    """Return the listed strike nearest `spot` (the lower one on a tie).

    It is the row every panel marks as spot. None without a spot or a strike.
    """
    ks = sorted(float(k) for k in strikes)
    if spot is None or not ks:
        return None
    return ks[nearest_position(ks, float(spot))]


#: The strikes a panel shows per scope: Auto and Wider a count centred on the price, All every one.
SCOPES = ("auto", "wider", "all")
SCOPE_ROWS = {"auto": 11, "wider": 23}


def strike_window(
    strikes: Iterable[float], centre: float | None, scope: str, shift: int = 0
) -> tuple[int, int, float | None]:
    """Return the rows a per-strike panel shows, for every panel and the heatmap alike.

    They are (first index, last index, the centre strike) into `strikes` (ascending).
    `scope`'s count of strikes centred on the listed strike nearest `centre` (the operator's
    panned strike, else the price) moved `shift` rows (a drag), held inside the list; every
    strike for "all"; the middle of the list when there is no centre (no price). (0, -1, None)
    for no strikes.
    """
    ks = [float(k) for k in strikes]
    if not ks:
        return 0, -1, None
    n = None if scope == "all" else SCOPE_ROWS[scope]
    k = nearest_strike(ks, centre)
    c = ks.index(k) if k is not None else len(ks) // 2
    c = min(len(ks) - 1, max(0, c + int(shift)))
    if n is None or n >= len(ks):
        return 0, len(ks) - 1, ks[c]
    lo = min(max(0, c - (n - 1) // 2), len(ks) - n)
    return lo, lo + n - 1, ks[c]


class LadderRow[L](TypedDict):
    """One row of the chain ladder: a strike, and the call and put listed at it (chain_ladder).

    `L` is a listed contract as the caller shows it; `strikePrice` is Schwab's, under its name.
    """

    strikePrice: float
    first: bool
    at_spot: bool
    call: L | None
    put: L | None
    call_itm: bool | None
    put_itm: bool | None


def chain_ladder[L](
    contracts: list[OptionContract], spot: float | None, shown: list[L]
) -> tuple[list[LadderRow[L]], int]:
    """Return one expiry's chain as the ladder draws it, and how many contracts it could not place.

    A contract it cannot place has no strike, or a putCall other than CALL/PUT. Strikes high to
    low; per strike one row per listed
    contract index (a second contract at one strike and side gets its own row), each contract as
    `shown` (option_contract.chain_row, in the order of `contracts`); `call_itm` / `put_itm`
    Schwab's own: its money intrinsic value positive (Schwab Streamer API, LEVELONE_OPTIONS field
    11), None when Schwab sent none; `spot` marks the first row of the strike nearest spot.
    """
    by_k: dict[float, dict[str, list[tuple[OptionContract, L]]]] = {}
    unplaced = 0
    for c, row in zip(contracts, shown, strict=True):
        if c.strikePrice is None or c.putCall is None:
            unplaced += 1
            continue
        by_k.setdefault(c.strikePrice, {"call": [], "put": []})[c.putCall.lower()].append((c, row))
    spot_k = nearest_strike(by_k, spot)

    def leg(legs: list[tuple[OptionContract, L]], i: int) -> L | None:
        return legs[i][1] if i < len(legs) else None

    def itm(legs: list[tuple[OptionContract, L]], i: int) -> bool | None:
        value = legs[i][0].MONEY_INTRINSIC_VALUE if i < len(legs) else None
        return None if value is None else value > 0

    rows: list[LadderRow[L]] = []
    for k in sorted(by_k, reverse=True):
        g = by_k[k]
        rows.extend(
            {
                "strikePrice": k,
                "first": i == 0,
                "at_spot": i == 0 and k == spot_k,
                "call": leg(g["call"], i),
                "put": leg(g["put"], i),
                "call_itm": itm(g["call"], i),
                "put_itm": itm(g["put"], i),
            }
            for i in range(max(len(g["call"]), len(g["put"])))
        )
    return rows, unplaced


class AtmRead(NamedTuple):
    """An expiry's at-the-money implied vol, a fraction, and the two listed strikes read for it."""

    atm_iv: float
    strike_below: float
    strike_above: float


def atm_by_expiry(contracts: list[OptionContract], spot: float) -> dict[str | None, AtmRead | None]:
    """Return each expiry date's ATM implied vol and where it is read, over all its contracts.

    Schwab sends one volatility for a strike, and a strike below the forward price and one above
    it differ by a step the size of the interest to the expiry (docs/derived_register.md). The
    value is the mean volatility of the two listed strikes that step lies between
    (_read_at_the_step), one from each side of it, with those two strikes. A strike's legs are
    its first call and its first put. None for an expiry Schwab sent no rate or no days for
    (interestRate, a percent; daysToExpiration).
    """
    strikes: dict[str | None, dict[float, dict[str, OptionContract]]] = {}
    # each expiry's interest to it as a share of the price, by each contract that carries both
    interest: dict[str | None, set[float]] = {}
    for c in contracts:
        legs = strikes.setdefault(c.expirationDate, {})
        if c.strikePrice is None or c.putCall is None:
            continue
        legs.setdefault(c.strikePrice, {}).setdefault(c.putCall, c)
        if c.interestRate is not None and c.daysToExpiration is not None:
            interest.setdefault(c.expirationDate, set()).add(
                schwab_percent(c.interestRate) * c.daysToExpiration / _DAYS_PER_YEAR
            )
    out: dict[str | None, AtmRead | None] = {}
    # a contract with no expiry date keeps its own key (None), last
    for k, legs in sorted(strikes.items(), key=lambda kv: (kv[0] is None, kv[0])):
        # one chain sends one rate and one count of days for an expiry: the least were there two
        out[k] = _read_at_the_step(legs, float(spot), min(interest[k])) if k in interest else None
    return out


def _read_at_the_step(
    legs: Mapping[float, Mapping[str, OptionContract]], spot: float, interest: float
) -> AtmRead | None:
    """Return the mean volatility of the two listed strikes the volatility's step lies between.

    The step sits at the forward, between two readings of it: the one the expiry's own options
    imply (the listed strike where the call's and the put's mid prices are nearest, the forward
    at or above it when the call is the dearer and below it when the put is: Cboe's VIX
    methodology, docs/SOURCES.md) and the price plus the interest to the expiry (`interest`, a
    share of `spot`). Of the pairs of neighbouring strikes from one below the lower of those two
    to one above the higher, the step is the pair across which the volatility rises the most,
    when it rises there by more than across the pair on each side of it. With no such pair, or
    no interest (the expiry's own day: the step is the interest's), the value is the implied
    forward's own pair's. A strike's volatility is the mean of its call's and its put's, both or
    none: one side's IV never stands in for the mean. None when no strike has both legs quoted,
    or the implied forward's own pair lacks a strike or a volatility: the next pair's never
    stands in for it.
    """
    listed = sorted(legs)
    # by a strike's place in `listed`: its call's mid price less its put's, and its volatility
    gaps: dict[int, float] = {}
    sigmas: dict[int, float] = {}
    for n, strike in enumerate(listed):
        mids = _call_and_put(legs[strike], _mid)
        vols = _call_and_put(legs[strike], lambda c: schwab_iv_to_sigma(c.VOLATILITY))
        if mids is not None:
            gaps[n] = mids[0] - mids[1]
        if vols is not None:
            sigmas[n] = (vols[0] + vols[1]) / 2.0
    if not gaps:
        return None
    nearest = min(gaps, key=lambda n: (abs(gaps[n]), n))
    implied = nearest if gaps[nearest] >= 0.0 else nearest - 1
    by_interest = bisect.bisect_right(listed, spot * (1.0 + interest)) - 1
    # each pair of neighbouring strikes' rise in volatility, by its lower strike's place
    rises = {low: sigmas[low + 1] - sigmas[low] for low in sigmas if low + 1 in sigmas}
    if implied not in rises:
        return None
    searched = range(min(implied, by_interest) - 1, max(implied, by_interest) + 2)
    # the largest rise, the pair nearest the implied forward's own on a tie
    step = max(
        (low for low in searched if interest > 0.0 and low in rises),
        default=implied,
        key=lambda low: (rises[low], -abs(low - implied)),
    )
    stands_out = (
        step - 1 in rises
        and step + 1 in rises
        and rises[step] > max(0.0, rises[step - 1], rises[step + 1])
    )
    read = step if stands_out else implied
    return AtmRead((sigmas[read] + sigmas[read + 1]) / 2.0, listed[read], listed[read + 1])


def _call_and_put(
    legs: Mapping[str, OptionContract], read: Callable[[OptionContract], float | None]
) -> tuple[float, float] | None:
    """Return a strike's call's and its put's value by `read`, or None unless both have one."""
    if "CALL" not in legs or "PUT" not in legs:
        return None
    call, put = read(legs["CALL"]), read(legs["PUT"])
    return None if call is None or put is None else (call, put)


def _mid(c: OptionContract) -> float | None:
    """Return a contract's mid price, or None without a bid and an ask above 0.

    The price of an option in Cboe's VIX methodology is the midpoint of its bid and its ask,
    and only an option with a non-zero bid is counted (docs/SOURCES.md); an ask of 0 is no ask.
    """
    if c.BID_PRICE is None or c.ASK_PRICE is None or c.BID_PRICE <= 0.0 or c.ASK_PRICE <= 0.0:
        return None
    return (c.BID_PRICE + c.ASK_PRICE) / 2.0


def _per_strike_measure_rows(exposures: dict[float, Bucket]) -> MeasureRows:
    """Return each strike's net DEX $, open interest and net vanna, as StrikeValue rows.

    Every strike of the book, by the heatmap cell's own readers (net_dex_dollars of a dollarized
    book; strike_total_oi; net_vanna, +call/-put as compute_exposures_by_strike computed it).
    Open interest keeps every digit; the screen rounds the count. A strike whose value is unknown
    keeps its row with None, as a GEX row does, so no strike is left out without a word; a book
    built without spot (not dollarized) has no DEX rows, as it has no GEX rows.
    """
    dex: list[StrikeValue] = []
    oi: list[StrikeValue] = []
    vanna: list[StrikeValue] = []
    dollarized = bool(exposures) and exposures_have_dollar_gex(exposures)
    for k, b in exposures.items():
        if dollarized:
            dex.append(StrikeValue(k, bucket_metric(b, "net_dex_dollars")))
        oi.append(StrikeValue(k, strike_total_oi(b)))
        vanna.append(StrikeValue(k, bucket_metric(b, "net_vanna")))
    for rows in (dex, oi, vanna):
        rows.sort(key=lambda r: r.strikePrice)
    return {"dex": dex, "oi": oi, "vanna": vanna}


def _strike_rows(exposures: dict[float, Bucket], charm: dict[float, CharmBucket]) -> StrikeRows:
    """Return one book's GEX rows (per_strike_rows), DEX, OI and vanna rows, and charm rows.

    A charm row is each strike of the book, ascending, with its net charm exposure of `charm`
    (charm_map's map of the same contracts, the largest charm strikes' own, which keeps every
    strike); a strike whose net charm is not known keeps its row with None, a strike whose every
    contract has settled (no time left) as vanna's does, and so does one the map does not hold (a
    book priced with no price has no charm map). The book's settled contracts are counted from its
    buckets, the same contracts charm's map was priced from; the contracts the GEX, DEX, vanna
    and charm sums cannot price, from the strikes' own counts.
    """
    buckets, charms = exposures.values(), charm.values()
    return {
        "gex": per_strike_rows(exposures),
        **_per_strike_measure_rows(exposures),
        "charm": [
            StrikeValue(k, None if (held := charm.get(k)) is None else held["net_charm"])
            for k in sorted(exposures)
        ],
        "settled": sum(b["settled"] for b in buckets),
        "gex_left_out": gex_left_out(buckets),
        "dex_left_out": dex_left_out(buckets),
        "vanna_left_out": vanna_left_out(buckets),
        "charm_left_out": charm_left_out(charms),
    }


def gex_left_out(buckets: Collection[Bucket]) -> LeftOut:
    """Return the contracts the GEX sums of `buckets` leave out.

    Those with open interest above 0 and no gamma term from what Schwab sent, with their open
    interest, and those whose open interest Schwab did not send: the one count net GEX at spot
    (net_gex_left_out), the strike rows, the heatmap and the matrix say.
    """
    return LeftOut(
        sum(b["gamma_left_out"] for b in buckets),
        sum(b["gamma_left_out_oi"] for b in buckets),
        sum(b["oi_unreported"] for b in buckets),
    )


def net_gex_left_out(left: LeftOut) -> str | None:
    """Return the sentence saying which contracts net GEX at spot leaves out; None when none.

    The book's GEX left out (gex_left_out): those with open interest whose gamma cannot be
    priced from what Schwab sent, with their open interest, and those whose open interest Schwab
    did not send (the shared rules' Standard of care 7: anything left out is counted and shown).
    """
    parts: list[str] = []
    if left.left_out_count:
        parts.append(
            f"{contracts_text(left.left_out_count)} with open interest whose gamma cannot be priced"
            f" from what Schwab sent (open interest {count_text(left.left_out_oi)})"
        )
    if left.not_known:
        parts.append(f"{contracts_text(left.not_known)} whose open interest Schwab did not send")
    return f"Net GEX at spot leaves out {' and '.join(parts)}." if parts else None


def dex_left_out(buckets: Collection[Bucket]) -> LeftOut:
    """Return the contracts the DEX sums of `buckets` leave out (the strike rows, the heatmap).

    Those with open interest above 0 and no delta term from what Schwab sent, with their open
    interest, and those whose open interest Schwab did not send.
    """
    return LeftOut(
        sum(b["delta_left_out"] for b in buckets),
        sum(b["delta_left_out_oi"] for b in buckets),
        sum(b["oi_unreported"] for b in buckets),
    )


def vanna_left_out(buckets: Collection[Bucket]) -> LeftOut:
    """Return the contracts with time left the vanna sums of `buckets` leave out.

    Those with open interest above 0 and no vanna priced from what Schwab sent, with their open
    interest, and those whose open interest Schwab did not send (the strike rows, the matrix).
    """
    return LeftOut(
        sum(b["vanna_left_out"] for b in buckets),
        sum(b["vanna_left_out_oi"] for b in buckets),
        sum(b["vanna_not_known"] for b in buckets),
    )


def charm_left_out(charms: Collection[CharmBucket]) -> LeftOut:
    """Return the contracts with time left the charm sums of `charms` leave out.

    Those with open interest that cannot be priced from what Schwab sent, with their open
    interest, and those whose open interest Schwab did not send (each strike's own counts,
    calc.math_levels.CharmBucket; the strike rows, the matrix).
    """
    return LeftOut(
        sum(c["left_out_count"] for c in charms),
        sum(c["left_out_oi"] for c in charms),
        sum(c["not_known"] for c in charms),
    )


def expiry_book(books: dict[ExpiryKey, Book], expiry: str) -> dict[float, Bucket]:
    """Return one expiry's exposure book: each strike's bucket over that expiry's contracts.

    The one producer of an expiry's book, which the strike rows' `by_expiry`, the gamma heatmap's
    column and the Confluence matrix read: its books in `books` (exposure_books, one per
    daysToExpiration Schwab sent its contracts under, an AM- and a PM-settled series of one date
    apart) merged (merge_exposure_books); an expiry with no book has no strike.
    """
    dated = [book for (e, _dte), book in books.items() if e == expiry]
    return dated[0][0] if len(dated) == 1 else merge_exposure_books(dated)[0]


def per_strike_view(
    books: dict[ExpiryKey, Book],
    exposures: dict[float, Bucket],
    charm_by_expiry: dict[str | None, dict[float, CharmBucket]],
    charm_by_strike: dict[float, CharmBucket],
) -> PerStrikeView:
    """Return the per-strike rows of the whole book and of each listed expiry, from one pricing.

    The whole book is `exposures`, the merge of the chain's exposure_books `books`, with its charm
    map `charm_by_strike` (the merge of `charm_by_expiry`); an expiry's rows are its own book
    (expiry_book) and its own charm map. A contract with no expiry date is in the whole book only:
    it belongs to no expiry a page can choose.
    """
    listed = sorted({expiry for expiry, _dte in books if expiry is not None})
    return {
        **_strike_rows(exposures, charm_by_strike),
        "strike_rows_by_expiry": {
            expiry: _strike_rows(expiry_book(books, expiry), charm_by_expiry[expiry])
            for expiry in listed
        },
    }


#: a wall's geometry against the price (wall_geometry_state)
WALL_CONTAINS, WALL_BREACHED = "contains", "breached"


def wall_geometry_state(spot: float | None, wall: float | None, side: str) -> str | None:
    """Tell whether this wall is in the configuration its support/resistance label claims.

    By level_side: WALL_CONTAINS = a call wall above the price / a put wall below it, the only
    geometry in which dealer-hedging containment language is true; WALL_BREACHED = the price at
    or through the wall (a wall at the price contains nothing). None when the wall or the price
    is unknown.
    """
    where = level_side(wall, spot)
    if where is None:
        return None
    if side == "call":
        return WALL_CONTAINS if where == LEVEL_ABOVE else WALL_BREACHED
    if side == "put":
        return WALL_CONTAINS if where == LEVEL_BELOW else WALL_BREACHED
    raise ValueError(f"side must be 'call' or 'put', got {side!r}")


class RelationFields(TypedDict):
    """A price's relations to the published levels as the terrain panel carries them."""

    call_wall_state: str | None
    put_wall_state: str | None
    call_wall_lean: str | None
    put_wall_lean: str | None
    flip_relation: str | None
    flip_relation_text: str | None


@dataclass(frozen=True)
class PriceRelations:
    """Every relation of a price to the published levels, as the routes serve it beside them.

    The price's side of the flip is served with its words (FLIP_RELATION_TEXT).
    """

    call_wall_state: str | None
    put_wall_state: str | None
    call_wall_lean: str | None
    put_wall_lean: str | None
    flip_relation: str | None
    flip_relation_text: str | None

    def to_dict(self) -> RelationFields:
        """Return the relations as the terrain panel carries them."""
        return {
            "call_wall_state": self.call_wall_state,
            "put_wall_state": self.put_wall_state,
            "call_wall_lean": self.call_wall_lean,
            "put_wall_lean": self.put_wall_lean,
            "flip_relation": self.flip_relation,
            "flip_relation_text": self.flip_relation_text,
        }


def price_relations(terrain: TerrainFields, price: float | None) -> PriceRelations:
    """Return every relation of `price` to the published levels (`terrain`, a snapshot's to_dict).

    Each wall's state and label and the price's side of the flip. The levels are the
    publication's; the price is the one given, the live price on every panel. A level's
    distance from the price is served with the level (the levels panel).
    """
    call, put, flip = terrain["call_wall"], terrain["put_wall"], terrain["gamma_flip"]
    of_flip = price_side(flip, price)
    return PriceRelations(
        call_wall_state=wall_geometry_state(price, call, "call"),
        put_wall_state=wall_geometry_state(price, put, "put"),
        call_wall_lean=wall_lean(call, price, "call"),
        put_wall_lean=wall_lean(put, price, "put"),
        flip_relation=of_flip,
        flip_relation_text=FLIP_RELATION_TEXT[of_flip],
    )


def wall_lean(wall: float | None, price: float | None, side: str) -> str | None:
    """Return the wall's label on the chart at `price`: "BREACHED — spot above", "at" or "below".

    Only a breached wall (wall_geometry_state) has one, saying where the price is; a containing
    wall has none (its side of the price is its state), nor does an unknown wall or price.
    """
    where = price_side(wall, price)
    if wall_geometry_state(price, wall, side) == WALL_BREACHED and where is not None:
        return f"BREACHED — spot {where.lower()}"
    return None


#: How far from the price a strike may be to be the pin strike, in expected moves: within one
#: (|z| <= 1, the distance measure of Avellaneda & Lipkin 2003's pinning model, docs/SOURCES.md
#: avellaneda-lipkin-2003; the cut at one is ours).
PIN_MAX_EXPECTED_MOVES = 1.0
#: days and minutes in a year of ACT/365 (time_et.YEAR_SECONDS / 60)
_DAYS_PER_YEAR = 365.0
_MINUTES_PER_YEAR = _DAYS_PER_YEAR * 24.0 * 60.0


@dataclass(frozen=True)
class PinStrike:
    """The pin strike and how far it is: in expected moves, in strike widths, in minutes left."""

    pin_candidate: float
    pin_expected_moves: float
    pin_strike_widths: float | None  # None: the expiry lists no other strike
    pin_minutes_to_close: float


def pin_by_open_interest(
    contracts: list[OptionContract],
    spot: float,
    *,
    now: datetime,
    sessions: Mapping[str, Session],
    product: str,
) -> PinStrike | None:
    """Return the strike with the most open interest near the price, of an expiry closing today.

    The pinning studies' measure (docs/SOURCES.md: Ni, Pearson & Poteshman 2005; Golez &
    Jackwerth 2012; Avellaneda & Lipkin 2003), from Schwab's chain alone and no dealer sign:
    of today's expiry settled at today's close (an AM-settled one, Schwab's settlementType "A",
    is out), each strike's open interest (calls plus puts, as Schwab sent it) and its distance
    from the price in expected moves, z = ln(price/strike) / (sigma * sqrt(T)), sigma the strike's
    implied volatility (the mean of its contracts' volatilities as sent, each one Schwab sent one
    for: a leg sent none adds nothing, as every sum takes the contracts that carry the value) and
    T the time to today's close. The strike with the most open interest with
    |z| <= PIN_MAX_EXPECTED_MOVES; on equal open interest, the nearer. Its distance is also given
    in strike widths (the gap to its nearest listed neighbour) and its minutes to the close. None
    when no expiry settles at today's close, the close has passed, or no strike with known open
    interest and volatility is that near. It says nothing about where the price will close.
    """
    today = et_date(now)
    t_close = time_to_expiry_years(today.isoformat(), now, sessions=sessions, product=product)
    if not t_close or spot <= 0:
        return None
    listed: set[float] = set()
    oi: dict[float, float] = {}
    sigmas: dict[float, list[float]] = {}
    unknown: set[float] = set()  # a strike with a contract whose open interest is not known
    for c in contracts:
        if (
            c.expirationDate is None
            or expiration_day(c.expirationDate) != today
            or c.settlementType == SETTLEMENT_AM
            or c.strikePrice is None
        ):
            continue
        listed.add(c.strikePrice)
        if c.openInterest is None:
            unknown.add(c.strikePrice)
            continue
        oi[c.strikePrice] = oi.get(c.strikePrice, 0.0) + c.openInterest
        sigma = schwab_iv_to_sigma(c.VOLATILITY)
        if sigma is not None and sigma > 0:
            sigmas.setdefault(c.strikePrice, []).append(sigma)
    near: list[tuple[float, float, float, float]] = []  # (open interest, -|z|, strike, z)
    for k, k_oi in oi.items():
        if k in unknown or k not in sigmas or k <= 0:
            continue  # a strike whose open interest or volatility is not known is not ranked
        z = math.log(spot / k) / (statistics.fmean(sigmas[k]) * math.sqrt(t_close))
        if abs(z) <= PIN_MAX_EXPECTED_MOVES:
            near.append((k_oi, -abs(z), k, z))
    if not near:
        return None
    _oi, _neg_z, strike, z = max(near)
    width = min((abs(strike - k) for k in listed if k != strike), default=None)
    return PinStrike(
        pin_candidate=strike,
        pin_expected_moves=z,
        pin_strike_widths=None if width is None else (spot - strike) / width,
        pin_minutes_to_close=t_close * _MINUTES_PER_YEAR,
    )


#: The terrain's price levels and the name each is shown under, in the order they are listed: the
#: operator's pattern (AGENTS.md rule 17), the Greek or OI first, then the side or the kind of
#: level: Gamma Call is the strike of the largest call gamma, Gamma Total of the largest call plus
#: put gamma, Gamma Net Positive of the most positive net GEX, OI Pin of the largest open interest
#: near the price.
OPTION_LEVELS = (
    ("call_wall", "Gamma Call"),
    ("put_wall", "Gamma Put"),
    ("gamma_flip", "Gamma Flip"),
    ("max_pain", "Max Pain"),
    ("absolute_gamma_strike", "Gamma Total"),
    ("pin_candidate", "OI Pin"),
    ("gsf", "GSF"),
    ("grc", "GRC"),
    ("hvp", "Gamma Net Negative"),
    ("lvp", "Gamma Net Positive"),
    ("key_delta_strike", "Delta Total"),
    ("call_delta_wall", "Delta Call"),
    ("put_delta_wall", "Delta Put"),
    ("call_charm_wall", "Charm Call"),
    ("put_charm_wall", "Charm Put"),
)


def _max_pain_label(days: float | None) -> str:
    """Return max pain's name (OPTION_LEVELS) with its expiry's day count, as a screen shows it."""
    name, count = dict(OPTION_LEVELS)["max_pain"], dte_text(days)
    return name if count is None else f"{name} ({count})"


#: the gamma flip's name in the one list (OPTION_LEVELS), as every sentence about it says it
_FLIP = dict(OPTION_LEVELS)["gamma_flip"]
#: the flip's note (flip_note): the flip is placed by a modelled curve, the regime is Schwab's
#: gamma, and at the chain's price the two disagree on the sign
FLIP_CURVE_DISAGREES = (
    f"{_FLIP} is placed by a modelled curve that disagrees with Schwab's gamma at today's price."
)
#: where the price sits against the gamma flip (price_side), as the Desk's agreement strip says
#: it; no words where it is not known
FLIP_RELATION_TEXT: dict[str | None, str | None] = {
    LEVEL_ABOVE: f"Above {_FLIP}",
    LEVEL_AT: f"At {_FLIP}",
    LEVEL_BELOW: f"Below {_FLIP}",
    None: None,
}
#: where the price sits against the gamma flip (price_side), as a sentence says it (flip_sentence)
_FLIP_SIDE_WORD: dict[str | None, str | None] = {
    LEVEL_ABOVE: "above",
    LEVEL_AT: "at",
    LEVEL_BELOW: "below",
    None: None,
}


def flip_sentence(terrain: TerrainFields, price: float | None) -> str | None:
    """Return the sentence saying `price`'s side of the published gamma flip; None when unknown.

    The side is price_relations' at that price, the one producer every panel draws.
    """
    side = _FLIP_SIDE_WORD[price_relations(terrain, price).flip_relation]
    if side is None:
        return None
    return f"The price is {side} the {_FLIP} ({price_text(terrain['gamma_flip'])})."


def flip_note(gamma_at_spot: float | None, curve_at_spot: float | None) -> str | None:
    """Return the note shown beside the gamma flip, or None when there is nothing to say.

    FLIP_CURVE_DISAGREES when Schwab's gamma (`gamma_at_spot`) and the flip's curve
    (`curve_at_spot`) are both known at the chain's price and their signs differ; None when they
    agree, one is unknown, or one is exactly 0, which has no sign to differ by.
    """
    differ = (
        gamma_at_spot is not None
        and curve_at_spot is not None
        and gamma_at_spot != 0
        and curve_at_spot != 0
        and (gamma_at_spot > 0) != (curve_at_spot > 0)
    )
    return FLIP_CURVE_DISAGREES if differ else None


#: The levels a same-day clock can move: all but the two read on the whole book alone.
SAME_DAY_LEVELS = tuple(
    level for level in OPTION_LEVELS if level[0] not in ("max_pain", "pin_candidate")
)


class SameDayLevels(TypedDict):
    """The levels on a 0DTE basis as the snapshot holds them (same_day_levels).

    The levels, every one of SAME_DAY_LEVELS; the expiry they were re-priced from; and which
    contracts their gamma curve could not price.
    """

    same_day: dict[str, float | None]
    same_day_repriced_from: str | None
    same_day_left_out: str | None


def same_day_levels(
    expiry_rows: dict[str | None, list[OptionContract]],
    spot: float,
    *,
    now: datetime,
    sessions: Mapping[str, Session],
    product: str,
    books: dict[ExpiryKey, Book],
    charm_by_expiry: dict[str | None, dict[float, CharmBucket]],
) -> SameDayLevels:
    """Return the whole book's levels on a 0DTE basis, read on the nearest listed expiry alone.

    With the expiry re-priced from (a model, said on hover; None when read as held, or none) and
    which contracts their gamma curve could not price (unpriced_note; None: none, or no levels).

    Every ticker, one function, the same producers as the whole book, over the book's contracts
    by expiry day (`expiry_rows`). An expiry listed today is read as the book holds it: its
    exposure books (`books`, from Schwab's gamma and delta as sent), its gamma profile and its
    charm map (`charm_by_expiry`). With none listed today Schwab sends no Greek at today's
    close, so the next listed expiry is priced as if it expired at today's option close
    (calc.math_levels.repriced_to_close) and read the same way. Absent when the chain lists no
    expiry from today on. A later expiry's are absent too when `now` is past
    today's close (a chain is valued at that close, time_et.valuation_instant, so they stand
    there) or no option window is held for today.
    """
    blank: SameDayLevels = {
        "same_day": _no_same_day_levels(),
        "same_day_repriced_from": None,
        "same_day_left_out": None,
    }
    today = et_date(now)
    front = min(
        (e for e in expiry_rows if e is not None and expiration_day(e) >= today), default=None
    )
    if front is None:
        return blank
    rows = expiry_rows[front]
    listed_today = expiration_day(front) == today
    repriced_from = None if listed_today else front
    if listed_today:
        front_books = (b for (e, _d), b in books.items() if e == front)
        parsed, unpriced = contract_inputs(rows, now, sessions=sessions, product=product)
        charm = charm_by_expiry[front]
    else:
        t_close = time_to_expiry_years(today.isoformat(), now, sessions=sessions, product=product)
        if not t_close:
            return blank
        rows, parsed, unpriced = repriced_to_close(rows, spot, t_close)
        front_books = exposure_books(
            rows, spot=spot, now=now, sessions=sessions, product=product
        ).values()
        charm = compute_charm_by_strike(
            rows, spot, now=now, sessions=sessions, t_years=t_close, product=product
        )
    exposures, _diag = merge_exposure_books(front_books)
    (call_wall, _), (put_wall, _) = pick_gamma_wall_strikes(exposures)
    abs_gamma = pick_absolute_gamma_strike(exposures)
    hvp, lvp = pick_volatility_point_strikes(exposures)
    profile = compute_gamma_profile(parsed, spot)
    flip = gamma_flip_from_profile(profile, spot)
    support = compute_gamma_support_levels(profile, spot)
    call_charm, put_charm = pick_charm_wall_strikes(charm)
    (call_delta_wall, _), (put_delta_wall, _) = pick_delta_wall_strikes(exposures)
    levels: dict[str, float | None] = {
        "call_wall": call_wall,
        "put_wall": put_wall,
        "gamma_flip": flip,
        "absolute_gamma_strike": abs_gamma,
        "gsf": support["gsf"],
        "grc": support["grc"],
        "hvp": hvp,
        "lvp": lvp,
        "key_delta_strike": pick_key_delta_strike(exposures),
        "call_delta_wall": call_delta_wall,
        "put_delta_wall": put_delta_wall,
        "call_charm_wall": call_charm,
        "put_charm_wall": put_charm,
    }
    return {
        "same_day": levels,
        "same_day_repriced_from": repriced_from,
        "same_day_left_out": unpriced_note(unpriced),
    }


def compute_terrain(
    ticker: str,
    contracts: list[OptionContract] | None,
    spot: float | None,
    *,
    now: datetime,
    sessions: Mapping[str, Session],
) -> TerrainSnapshot:
    """Full terrain for one ticker, the ONE terrain engine; never invents a level.

    Fed the whole multi-expiry chain (dealers hedge the whole delta book, not the 0DTE slice); the
    regime is the sign of net GEX at the price (build_terrain_read). `now`: the valuation
    instant for every time-to-expiry, read once by the caller's entry point (the live reprice: its
    own; a replay of a stored chain: the snapshot's). `sessions`: Schwab's /markets answers by ET
    date, the settlement of each expiry.
    """
    if not contracts:
        return _unavailable(ticker, spot, "no option chain")
    if spot is None or spot <= 0:
        return _unavailable(ticker, spot, "no spot price")

    # ONE valuation instant for every book below, on this ticker's option close
    product = option_close_product(ticker)
    # One pricing pass: exposures per (expiry, DTE) group; every book below is a merge of them.
    books = exposure_books(contracts, spot=spot, now=now, sessions=sessions, product=product)
    exposures, diag = merge_exposure_books(books.values())
    if not exposures:
        return _unavailable(ticker, spot, "chain produced no exposures")
    pin = pin_by_open_interest(contracts, spot, now=now, sessions=sessions, product=product)
    # ONE gamma at spot: Schwab's gamma as sent, summed over the book (the walls' own gamma)
    gamma_at_spot = book_net_gex(exposures, diag)
    flip = _flip_fields(contracts, spot, gamma_at_spot, now, sessions, product)
    expiry_rows = _expiry_rows(contracts)
    by_expiry = _by_expiry(expiry_rows, spot, now, sessions, product)
    read = build_terrain_read(spot=spot, gamma_at_spot=gamma_at_spot)
    same_day = same_day_levels(
        expiry_rows,
        spot,
        now=now,
        sessions=sessions,
        product=product,
        books=books,
        charm_by_expiry=by_expiry["charm_by_expiry"],
    )
    atm = {e: r for e, r in atm_by_expiry(contracts, spot).items() if e is not None}

    return TerrainSnapshot(
        ticker=ticker,
        computed_spot=float(spot),
        valued_at=now,
        regime=read.regime,
        headline=read.headline,
        headline_source=read.headline_source,
        **flip,
        net_gex_at_spot=gamma_at_spot,
        net_gex_left_out=net_gex_left_out(gex_left_out(exposures.values())),
        **_walls(exposures),
        pcr_all=put_call_oi_ratio(exposures.values()),
        pcr_volume_all=put_call_volume_ratio(exposures.values()),
        pin_candidate=None if pin is None else pin.pin_candidate,
        pin_expected_moves=None if pin is None else pin.pin_expected_moves,
        pin_strike_widths=None if pin is None else pin.pin_strike_widths,
        pin_minutes_to_close=None if pin is None else pin.pin_minutes_to_close,
        **same_day,
        **_front_max_pain(books),
        contracts_used=diag.contracts_used,
        strikes_used=len(exposures),
        dollarized=exposures_have_dollar_gex(exposures),
        # the LIVE per-strike map, computed from THIS chain; session volume is carried alongside.
        per_strike=per_strike_view(
            books, exposures, by_expiry["charm_by_expiry"], by_expiry["charm_by_strike"]
        ),
        exposure_books=books,
        **by_expiry,
        **_expiry_fields(books),
        atm_iv_pct_by_expiry={e: None if r is None else r.atm_iv * 100.0 for e, r in atm.items()},
        atm_strikes_by_expiry={
            e: None if r is None else (r.strike_below, r.strike_above) for e, r in atm.items()
        },
    )


class _ByExpiry(TypedDict):
    """Each expiry's charm and implied vol by strike, and the whole book's charm and its walls."""

    charm_by_expiry: dict[str | None, dict[float, CharmBucket]]
    charm_by_strike: dict[float, CharmBucket]
    call_charm_wall: float | None
    put_charm_wall: float | None
    iv_by_expiry: dict[str | None, dict[float, float | None]]


def _by_expiry(
    expiry_rows: dict[str | None, list[OptionContract]],
    spot: float,
    now: datetime,
    sessions: Mapping[str, Session],
    product: str,
) -> _ByExpiry:
    """Return each expiry's charm and IV by strike, and the whole book's charm and its walls.

    Every contract's charm is priced once (charm_terms); each expiry's map and the whole book's
    are charm_map of their own contracts' terms.
    """
    terms = charm_terms(
        [c for rows in expiry_rows.values() for c in rows],
        float(spot),
        now=now,
        sessions=sessions,
        product=product,
    )
    charm_by_expiry: dict[str | None, dict[float, CharmBucket]] = {}
    start = 0
    for exp, rows in expiry_rows.items():  # the terms are in the expiries' order
        charm_by_expiry[exp] = charm_map(terms[start : start + len(rows)])
        start += len(rows)
    charm_by_strike = charm_map(terms)
    call_charm_wall, put_charm_wall = pick_charm_wall_strikes(charm_by_strike)
    return {
        "charm_by_expiry": charm_by_expiry,
        "charm_by_strike": charm_by_strike,
        "call_charm_wall": call_charm_wall,
        "put_charm_wall": put_charm_wall,
        "iv_by_expiry": {exp: iv_by_strike(rows) for exp, rows in expiry_rows.items()},
    }


class _Walls(TypedDict):
    """The book's walls and pockets, each a strike (None: none found)."""

    call_wall: float | None
    put_wall: float | None
    absolute_gamma_strike: float | None
    key_delta_strike: float | None
    hvp: float | None
    lvp: float | None
    call_delta_wall: float | None
    put_delta_wall: float | None


def _walls(exposures: dict[float, Bucket]) -> _Walls:
    """Return the book's gamma and delta walls, its pockets and its largest-gamma strike."""
    (call_wall, _cw_str), (put_wall, _pw_str) = pick_gamma_wall_strikes(exposures)
    hvp, lvp = pick_volatility_point_strikes(exposures)
    # the SSOT producer owns the delta walls too — same wide
    # chain, same exposures, one book. OI/vanna walls stay unowned and therefore BLANK on
    # every operator surface until this producer computes them.
    (call_delta_wall, _cdw_str), (put_delta_wall, _pdw_str) = pick_delta_wall_strikes(exposures)
    return {
        "call_wall": call_wall,
        "put_wall": put_wall,
        # max TOTAL gamma — the absolute-gamma concentration, full book.
        "absolute_gamma_strike": pick_absolute_gamma_strike(exposures),
        "key_delta_strike": pick_key_delta_strike(exposures),
        "hvp": hvp,
        "lvp": lvp,
        "call_delta_wall": call_delta_wall,
        "put_delta_wall": put_delta_wall,
    }


class _Flip(TypedDict):
    """The gamma flip, its note, and the support and resistance levels."""

    gamma_flip: float | None
    gsf: float | None
    grc: float | None
    flip_note: str | None


def _flip_fields(
    contracts: list[OptionContract],
    spot: float,
    gamma_at_spot: float | None,
    now: datetime,
    sessions: Mapping[str, Session],
    product: str,
) -> _Flip:
    """Return the flip's fields, from one gamma profile at `now`.

    The model curve places the flip only (Schwab sends gamma at its own price, never at other
    prices): where it crosses zero over the strikes the chain lists, nearest the price, else
    None; where the curve's sign at spot disagrees with Schwab's (`gamma_at_spot`), the flip's
    note says so, and it says which contracts the curve could not price (unpriced_note).
    """
    parsed, unpriced = contract_inputs(contracts, now, sessions=sessions, product=product)
    profile = compute_gamma_profile(parsed, spot)
    # GSF/GRC from the SAME materialized profile — no second materialization.
    gsl = compute_gamma_support_levels(profile, spot)
    notes = [
        note
        for note in (
            flip_note(gamma_at_spot, gamma_at_price(profile, spot)),
            unpriced_note(unpriced),
        )
        if note is not None
    ]
    return {
        "gamma_flip": gamma_flip_from_profile(profile, spot),
        "gsf": gsl["gsf"],
        "grc": gsl["grc"],
        "flip_note": " ".join(notes) if notes else None,
    }


class _MaxPain(TypedDict):
    """Max pain on the front expiry, and that expiry's DTE."""

    max_pain: float | None
    max_pain_dte: float | None


def _front_max_pain(books: dict[ExpiryKey, Book]) -> _MaxPain:
    """Return max pain on the FRONT expiry only, with that expiry's DTE (None: no DTE known)."""
    front_dte = min((d for (_e, d) in books if d is not None), default=None)
    max_pain = None
    if front_dte is not None:
        front, _ = merge_exposure_books(
            b for (_e, d), b in books.items() if d is not None and d <= front_dte
        )
        max_pain = compute_max_pain(front)
    return {"max_pain": max_pain, "max_pain_dte": front_dte}


def front_expiry(
    contracts: Iterable[OptionContract],
    at: datetime,
    *,
    sessions: Mapping[str, Session],
    product: str,
) -> str | None:
    """Return the front expiry at `at`: the nearest one with a contract not settled then.

    The industry's front contract. A contract settles at time_et.settles_at (Schwab's /markets
    close of its option market `product` for its date, or its open for an AM-settled one), the
    instant its time to expiry runs out; one whose settlement is not known has not settled. An
    expiry is judged once per expiration and settlement type it lists. None when every expiry
    listed has settled, or none is listed.
    """

    def trading(expiration: str, settlement: str | None) -> bool:
        ends = settles_at(
            expiration, at, sessions=sessions, settlement_type=settlement, product=product
        )
        return ends is None or ends > at

    listed = {
        (c.expirationDate, c.settlementType) for c in contracts if c.expirationDate is not None
    }
    return min((x for x, s in listed if trading(x, s)), default=None)


def _expiry_rows(contracts: list[OptionContract]) -> dict[str | None, list[OptionContract]]:
    """Return the contracts by expiry; no readable date keeps its row under None (side unknown)."""
    expiry_rows: dict[str | None, list[OptionContract]] = {}
    for c in contracts:
        expiry_rows.setdefault(c.expirationDate, []).append(c)
    return expiry_rows


class _ExpiryFields(TypedDict):
    """Each dated expiry's put/call ratios and DTE, and the expiries listed."""

    pcr_by_expiry: dict[str, float | None]
    pcr_volume_by_expiry: dict[str, float | None]
    expiries: list[str]
    daysToExpiration: dict[str, float | None]


def expiry_days(books: Iterable[ExpiryKey]) -> dict[str, float | None]:
    """Return each dated expiry's DTE: Schwab's daysToExpiration for its contracts.

    Read from the exposure books' keys (each an expiry and the count its contracts were sent);
    None for an expiry whose contracts were not all sent the same one.
    """
    dtes: dict[str, set[float | None]] = {}
    for e, d in books:
        if e is not None:
            dtes.setdefault(e, set()).add(d)
    return {e: next(iter(d)) if len(d) == 1 else None for e, d in dtes.items()}


def _expiry_fields(books: dict[ExpiryKey, Book]) -> _ExpiryFields:
    """Return each dated expiry's own, over every book of that date.

    A contract with no expiry date is in the book only. An expiry's DTE is expiry_days'.
    """
    buckets: dict[str, list[Bucket]] = {}
    for (e, _d), (book, _diag) in books.items():
        if e is not None:
            buckets.setdefault(e, []).extend(book.values())
    return {
        "pcr_by_expiry": {e: put_call_oi_ratio(buckets[e]) for e in sorted(buckets)},
        "pcr_volume_by_expiry": {e: put_call_volume_ratio(b) for e, b in buckets.items()},
        "expiries": sorted(buckets),
        "daysToExpiration": expiry_days(books),
    }
