"""The `levels` panel: the session's price levels and the terrain's levels, each from the price.

Read from State: the price-level snapshot (state.price_level_store), the published gamma levels
(state.level_store), the live price, and the streamed closes of the expected move's straddle
(the order-flow state). Each input absent is answered once, by its own branch.
"""

from __future__ import annotations

from datetime import datetime
from typing import TypedDict

from app.options.order_flow.state import streamed_values
from calc.expected_move import ExpectedMove, expected_move, straddle
from calc.liquidity_models import VolumeProfile
from calc.liquidity_value_engine import (
    LEVEL_NAMES,
    AbsentFamily,
    PriceLevelFields,
    PriceLevelSnapshot,
    absent_family,
)
from calc.terrain_engine import OPTION_LEVELS, SAME_DAY_LEVELS, TerrainSnapshot
from calc.terrain_read import from_spot_text, level_side
from numeric_contract import count_text, fixed_text, price_text
from push.bars import aggregate_vwap
from push.spot import resolve_spot
from push.verdict import LevelsVerdict, terrain_cache_get
from state.level_store import PublishedLevels
from state.price_level_store import canonical_price_level_snapshot
from time_et import age_text, ct_label, expiration_text, when_age

#: why a route serves no reference levels for a ticker
NO_PRICE_LEVELS_REASON = (
    "no reference levels published for this ticker for the market's session yet (they are "
    "built from its 1-minute bars on each new bar and at the console's start)"
)
#: the level types the zones chart draws as reference lines beside its zones: the prior day's
#: and the extended hours'. Each level says whether it is one (`reference_line`)
REFERENCE_LINE_FAMILIES = frozenset({"prior_day", "extended_hours"})


def same_day_note(snap: TerrainSnapshot) -> str | None:
    """Return the same-day levels' note, shown on hover: what they are when they are a model.

    With no expiry listed today, they are the next one re-priced to today's close
    (calc.terrain_engine.same_day_levels, calc.math_levels.repriced_to_close), and the note says
    so; then which contracts their gamma curve could not price (same_day_left_out). None when
    neither is to be said.
    """
    modeled = (
        None
        if snap.same_day_repriced_from is None
        else f"Modeled: the {expiration_text(snap.same_day_repriced_from)} expiry re-priced as if "
        "it expired at today's close (Black-Scholes on Schwab's volatility, rate and dividend "
        "yield per contract)."
    )
    notes = [note for note in (modeled, snap.same_day_left_out) if note is not None]
    return " ".join(notes) if notes else None


def pin_note(snap: TerrainSnapshot) -> str | None:
    """Return the highest open interest strike's note (hover): what it is and the price's distance.

    The distance in expected moves and in strike widths and the minutes to the close are
    calc.terrain_engine.pin_by_open_interest's; this only writes them. None without that strike.
    """
    z, widths = snap.pin_expected_moves, snap.pin_strike_widths
    if snap.pin_candidate is None or z is None or snap.pin_minutes_to_close is None:
        return None
    side = "at" if z == 0 else "above" if z > 0 else "below"
    distance = f"{fixed_text(abs(z), 2)} expected moves"
    if widths is not None:  # an expiry listing one strike has no strike width
        distance += f" ({fixed_text(abs(widths), 1)} strike widths)"
    return (
        f"Most open interest within one expected move, of the expiry settling at today's close. "
        f"Price {distance} {side} it; {fixed_text(snap.pin_minutes_to_close, 0)} minutes to the "
        "close."
    )


class LevelStamp(TypedDict):
    """A level's time as served: the label the page shows."""

    as_of_time_ct: str | None


class Placement(TypedDict):
    """A level against the live price: its distance (level minus price) and side, each in words.

    With the level's own price as the screen shows it, and whether the liquidity map draws it as
    a reference line.
    """

    distance: float | None
    side: str | None
    from_spot_text: str | None
    price_text: str | None
    reference_line: bool


class SessionLevelRow(PriceLevelFields, Placement):
    """One of the session's price levels on the ladder, with its own time."""

    staleness: LevelStamp


class CarriedProvenance(TypedDict):
    """Where a carried level comes from: the terrain's producer."""

    producer: str


class CarriedLevelRow(Placement):
    """One of the terrain's levels carried on the ladder beside the session's, at its own time."""

    id: str
    key_level_price: float
    family: str
    label: str
    short: str
    evidence_tier: str
    provenance: CarriedProvenance
    staleness: LevelStamp
    pin_note: str | None


class SameDayRow(TypedDict):
    """A level on the 0DTE basis (`key_level_price`) beside the whole book's of the same name.

    The whole book's is `whole_book_price`.
    """

    id: str
    label: str
    key_level_price: float | None
    same_day_note: str | None
    whole_book_price: float | None
    price_text: str | None
    whole_book_price_text: str | None
    staleness: LevelStamp


class ProfileFields(TypedDict):
    """The session's volume profile as the chart draws it: each bin [price, volume, in value]."""

    basis: str
    bars_read: int
    bars_without_volume: int
    bins: list[list[float | bool]]
    max_volume: float | None
    poc: float
    poc_text: str
    vah: float
    val: float


class PriorValueArea(TypedDict):
    """The prior session's value area the chart shades: its VAL and VAH, and its words."""

    pd_val: float
    pd_vah: float
    text: str


class SnapshotStamp(TypedDict):
    """The price-level snapshot's time and its age, each as the screen shows it (snapshot_stamp).

    `snapshot_said` is the two as one phrase (time_et.when_age), as a screen says them together.
    """

    snapshot_time_ct: str | None
    snapshot_age_text: str | None
    snapshot_said: str | None


#: the price-level snapshot's state, as the Desk's LEVELS pill marks it: published from every
#: input, published with an input degraded (`degraded` names it), or none published yet
SNAPSHOT_WHOLE, SNAPSHOT_DEGRADED, SNAPSHOT_NONE = "whole", "degraded", "none"


class SessionFields(SnapshotStamp):
    """The price-level snapshot's own fields in the panel, each None when none is published."""

    snapshot_state: str
    bar_source: str | None
    vwap_series: list[list[float]] | None
    vwap_text: str | None
    volume_profile: ProfileFields | None
    prior_value_area: PriorValueArea | None
    degraded: list[str] | None


class LevelsPanel(LevelsVerdict, SessionFields):
    """The `levels` panel: the session's price levels and the terrain's, each from the price.

    The price itself is not served: the page draws it, and whether it is live, from the price row
    (one producer).
    """

    ticker: str
    schema_version: int
    levels: list[SessionLevelRow | CarriedLevelRow]
    by_distance: list[str]
    #: the levels Right Now's Frame lists, nearest first (FRAME_LEVELS), and how many it leaves out
    frame: list[str]
    frame_left_out_said: str | None
    zero_dte: list[SameDayRow]
    #: the levels the Levels view lists under the 0DTE rows: every one not among them
    beside_zero_dte: list[SessionLevelRow | CarriedLevelRow]
    tf: str
    families_absent: list[AbsentFamily]
    #: each level family as the Desk chart's switch says what it holds (_families_said)
    families_said: dict[str, str | None]
    none_said: str | None
    walls_said: str | None
    vwap_said: str
    profile_note: str


#: what the screen says when no level can be shown nearest the price: none published, or none
#: ordered by its distance (no live price) (AGENTS.md rule 4)
NO_LEVELS, NO_PRICED_LEVELS = "No levels", "No priced levels"
#: Gamma Put and Gamma Call, in the order the context summary says them
WALLS = ("put_wall", "call_wall")
#: the levels a 0DTE row names (_same_day_rows serves every one, published or not)
SAME_DAY_IDS = frozenset(gid for gid, _label in SAME_DAY_LEVELS)
#: how many levels Right Now's Frame lists: the nearest the live price, then the next five
FRAME_LEVELS = 6


def _frame_left_out_said(by_distance: list[str]) -> str | None:
    """Return how many levels Right Now's Frame leaves out, farther away; None when none is.

    Nothing disappears silently (AGENTS.md, Standard of care 7): the rest are counted, and the
    Levels view lists every one.
    """
    left = len(by_distance) - FRAME_LEVELS
    if left <= 0:
        return None
    noun = "level" if left == 1 else "levels"
    return f"{count_text(left)} farther {noun} left out here: the Levels view lists every level"


#: the price-level snapshot's own fields with none published: each unknown
NO_SNAPSHOT: SessionFields = {
    "snapshot_time_ct": None,
    "snapshot_age_text": None,
    "snapshot_said": None,
    "snapshot_state": SNAPSHOT_NONE,
    "bar_source": None,
    "vwap_series": None,
    "vwap_text": None,
    "volume_profile": None,
    "prior_value_area": None,
    "degraded": None,
}


def _ct(as_of: float | None) -> str | None:
    """Return an instant as the screen shows it (time_et.ct_label); None when unknown."""
    if as_of is None:
        return None
    return ct_label(as_of)


def _age(as_of: float | None, served_ts: float) -> str | None:
    """Return an instant's age at `served_ts` as the screen shows it; None when unknown."""
    if as_of is None:
        return None
    return age_text(served_ts - as_of)


def _stamp(as_of: float | None) -> LevelStamp:
    """Return a level's time as served: the label the page shows."""
    return {"as_of_time_ct": _ct(as_of)}


def _placed(level: float, family: str, price: float | None) -> Placement:
    """Return a level against the live price; its distance and side unknown without a price."""
    distance = None if price is None else level - price
    side = level_side(level, price)
    return {
        "distance": distance,
        "side": side,
        "from_spot_text": from_spot_text(distance, side),
        "price_text": price_text(level),
        "reference_line": family in REFERENCE_LINE_FAMILIES,
    }


def _profile_note(vp: ProfileFields | None, absent: list[AbsentFamily]) -> str:
    """Return the chart foot's sentence for the volume profile, whole (AGENTS.md rule 4).

    Its basis, with the RTH bars that sent no volume and are not in it, nor in the session VWAP,
    which reads the same bars (calc.liquidity_value_engine.compute_session_vwap_series); or, with
    no profile, why none is drawn (the value area's reason); empty with neither.
    """
    if vp is not None:
        missing = vp["bars_without_volume"]
        left_out = (
            f" · {count_text(missing)} of {count_text(vp['bars_read'])} RTH bars sent no volume"
            " and are not in it or in VWAP"
        )
        return vp["basis"] + (left_out if missing else "")
    why = [a["reason"] for a in absent if a["family"] == "value_area"]
    return f"Volume profile (RTH) not drawn: {why[0]}" if why else ""


def _profile(vp: VolumeProfile | None) -> ProfileFields | None:
    """Return the session's volume profile the value area is read from; None without one."""
    if vp is None:
        return None
    return {
        "basis": "Estimated volume by price: each RTH 1-minute bar's volume spread evenly "
        "over its range (not trades observed at a price)",
        "bars_read": vp.bars_read,
        "bars_without_volume": vp.bars_without_volume,
        # [price, volume, inside the value area]
        "bins": [[p, v, vp.in_value_area(p)] for p, v in vp.bins],
        # the largest bin's volume: the profile's scale
        "max_volume": max((v for _p, v in vp.bins), default=None),
        "poc": vp.poc,
        # the POC's mark on the chart: TODAY_POC's short name and its price
        "poc_text": f"{LEVEL_NAMES['TODAY_POC'][1]} {price_text(vp.poc)}",
        "vah": vp.vah,
        "val": vp.val,
    }


def _prior_value_area(snap: PriceLevelSnapshot) -> PriorValueArea | None:
    """Return the prior session's value area the chart shades: its VAL and VAH, and its words.

    None when it is absent (families_absent names the `prior_day` or `prior_value_area` reason).
    """
    low, high = snap.price("PD_VAL"), snap.price("PD_VAH")
    if low is None or high is None:
        return None
    return {"pd_val": low, "pd_vah": high, "text": f"VA {price_text(low)} – {price_text(high)}"}


def _session_rows(snap: PriceLevelSnapshot, price: float | None) -> list[SessionLevelRow]:
    """Return the session's price levels, each with its own time and against the live price."""
    return [
        {
            **value.to_contract_dict(),
            "staleness": _stamp(value.as_of_ts_utc),
            **_placed(value.price, value.family, price),
        }
        for value in snap.levels.values()
    ]


def snapshot_stamp(snap: PriceLevelSnapshot, served_ts: float) -> SnapshotStamp:
    """Return the price-level snapshot's time and its age at `served_ts`, as the screen shows them.

    Served with every panel that serves the snapshot's levels (the `levels` panel, the liquidity
    zones), so a snapshot no new bar has renewed stands with its time and age (AGENTS rule 5).
    """
    as_of = snap.as_of_ts_utc
    return {
        "snapshot_time_ct": _ct(as_of),
        "snapshot_age_text": _age(as_of, served_ts),
        "snapshot_said": when_age(_ct(as_of), None if as_of is None else served_ts - as_of),
    }


def _snapshot(snap: PriceLevelSnapshot, tf: str, served_ts: float) -> SessionFields:
    """Return the price-level snapshot's own fields at `tf`."""
    return {
        **snapshot_stamp(snap, served_ts),
        "snapshot_state": SNAPSHOT_DEGRADED if snap.degraded else SNAPSHOT_WHOLE,
        "bar_source": snap.bar_source,
        # one point per chart bar of `tf`
        "vwap_series": aggregate_vwap(snap.vwap_series, tf),
        "vwap_text": price_text(snap.price("VWAP")),
        "volume_profile": _profile(snap.volume_profile),
        "prior_value_area": _prior_value_area(snap),
        "degraded": list(snap.degraded),
    }


def _carried_rows(published: PublishedLevels, price: float | None) -> list[CarriedLevelRow]:
    """Return the terrain's levels carried beside the session's, each with the terrain's own time.

    Against the live price; none for a level not known.
    """
    stamp = _stamp(published.levels_ts_utc)
    return [
        {
            "id": gid,
            "key_level_price": level,
            "family": "gamma",
            "label": label,
            "short": label,
            "evidence_tier": "DERIVED",
            "provenance": {"producer": "calc.terrain_engine.compute_terrain"},
            "staleness": stamp.copy(),
            "pin_note": pin_note(published.snap) if gid == "pin_candidate" else None,
            **_placed(level, "gamma", price),
        }
        for gid, label in OPTION_LEVELS
        if (level := published.snap.level(gid)) is not None
    ]


#: the expected move's two levels: id, name and the chart's short tag (calc.expected_move)
EXPECTED_MOVE_LEVELS = (
    ("EM_HIGH", "Expected move high", "EM high"),
    ("EM_LOW", "Expected move low", "EM low"),
)
#: why there is no expected move when an input of it is not held
NO_PRIOR_CLOSE = "no prior day close is held for this session"
NO_CHAIN = "no option chain is published for this ticker yet"
NOT_STREAMED = "{straddle} call and put are not both streamed: their closes are not held"


def _expected_move(
    snap: PriceLevelSnapshot | None, published: PublishedLevels | None
) -> tuple[ExpectedMove, float | None] | str:
    """Return the expected move around the session's prior close, with its time; or why not.

    The straddle is the published chain's (calc.expected_move.straddle); its call's and put's
    closes are the stream's (LEVELONE_OPTIONS CLOSE_PRICE, as the order-flow state holds it); the
    time is Schwab's on the newer of the two.
    """
    close = None if snap is None else snap.price("PDC")
    if snap is None or close is None:
        return NO_PRIOR_CLOSE
    if published is None:
        return NO_CHAIN
    at = straddle(published.chain_by_expiry, close, snap.session_date)
    if isinstance(at, str):
        return at
    sent = streamed_values(at.symbol)
    if not all(s in sent for s in at.symbol):
        return NOT_STREAMED.format(straddle=at.said)
    call, put = (sent[s].greeks_sent.CLOSE_PRICE for s in at.symbol)
    em = expected_move(at, call.sent_value, put.sent_value, close)
    times = [t for t in (call.schwab_ts, put.schwab_ts) if t is not None]
    return em if isinstance(em, str) else (em, max(times, default=None))


def _expected_move_rows(
    em: ExpectedMove, as_of: float | None, price: float | None
) -> list[CarriedLevelRow]:
    """Return the expected move's two levels, at the chain's time `as_of`, against the price."""
    stamp = _stamp(as_of)
    return [
        {
            "id": gid,
            "key_level_price": level,
            "family": "expected_move",
            "label": f"{label}, {em.said}",
            "short": short,
            "evidence_tier": "DERIVED",
            "provenance": {"producer": "calc.expected_move.expected_move"},
            "staleness": stamp.copy(),
            "pin_note": None,
            **_placed(level, "expected_move", price),
        }
        for (gid, label, short), level in zip(
            EXPECTED_MOVE_LEVELS, (em.expected_move_high, em.expected_move_low), strict=True
        )
    ]


def _same_day_rows(published: PublishedLevels | None) -> list[SameDayRow]:
    """Return the 0DTE rows; with no levels published, each level unknown.

    The nearest listed expiry's own levels, beside the whole book's level of the same name, at
    the terrain's own compute time: both as the screen shows them.
    """
    if published is None:
        return [
            {
                "id": gid,
                "label": label,
                "key_level_price": None,
                "same_day_note": None,
                "whole_book_price": None,
                "price_text": None,
                "whole_book_price_text": None,
                "staleness": _stamp(None),
            }
            for gid, label in SAME_DAY_LEVELS
        ]
    snap, stamp = published.snap, _stamp(published.levels_ts_utc)
    return [
        {
            "id": gid,
            "label": label,
            "key_level_price": snap.same_day[gid],
            "same_day_note": same_day_note(snap),
            "whole_book_price": snap.level(gid),
            "price_text": price_text(snap.same_day[gid]),
            "whole_book_price_text": price_text(snap.level(gid)),
            "staleness": stamp.copy(),
        }
        for gid, label in SAME_DAY_LEVELS
    ]


def _vwap_said(series: list[list[float]] | None) -> str:
    """Return the session's VWAP curve as the Levels view's foot says it: its points, or none."""
    return f"{len(series)} pts carried" if series else "not available"


def _range_said(snap: PriceLevelSnapshot | None, low_id: str, high_id: str) -> str | None:
    """Return two of the snapshot's levels as a range, low to high; None unless both are held."""
    low = None if snap is None else snap.price(low_id)
    high = None if snap is None else snap.price(high_id)
    if low is None or high is None:
        return None
    return f"{price_text(low)} – {price_text(high)}"


def _families_said(
    snap: PriceLevelSnapshot | None,
    session: SessionFields,
    levels: list[SessionLevelRow | CarriedLevelRow],
) -> dict[str, str | None]:
    """Return what each level family the Desk chart switches holds, as its switch says it.

    The volume profile its point of control; today's value area and the prior day's, the opening
    range and the extended hours each as their range, low to high; VWAP its price; the terrain's
    levels how many are carried; the expected move its range, low to high. None for a family the
    panel holds none of: the page draws "-" there and only there (AGENTS.md rule 5).
    """
    profile, prior = session["volume_profile"], session["prior_value_area"]
    value_area = _range_said(snap, "TODAY_VAL", "TODAY_VAH")
    gamma_levels = sum(r["family"] == "gamma" for r in levels)  # the terrain's, carried
    moved = sorted(r["key_level_price"] for r in levels if r["family"] == "expected_move")
    return {
        "volume_profile": None if profile is None else profile["poc_text"],
        "value_area": None if value_area is None else f"VA {value_area}",
        "vwap": session["vwap_text"],
        "gamma": f"{count_text(gamma_levels)} levels" if gamma_levels else None,
        "prior_day": None if prior is None else prior["text"],
        "opening_range": _range_said(snap, "ORB_LOW", "ORB_HIGH"),
        "extended_hours": _range_said(snap, "OVERNIGHT_LOW", "OVERNIGHT_HIGH"),
        "expected_move": f"{price_text(moved[0])} – {price_text(moved[-1])}" if moved else None,
    }


def _walls_said(levels: list[SessionLevelRow | CarriedLevelRow]) -> str | None:
    """Return where Gamma Put and Gamma Call sit from the price, as one sentence.

    Each by its name and its distance in words ("Gamma Put 2.92 above spot, Gamma Call 17.92
    above spot"). None unless both are placed against a live price: a sentence whose fact is not
    known is left out (AGENTS.md rule 5).
    """
    said = [
        f"{r['label']} {r['from_spot_text']}"
        for wall in WALLS
        for r in levels
        if r["id"] == wall and r["from_spot_text"] is not None
    ]
    return ", ".join(said) if len(said) == len(WALLS) else None


def levels_payload(tk: str, tf: str, now: datetime) -> LevelsPanel:
    """Return the levels panel at `now`: the published price-level snapshot for the session.

    The terrain's levels carried beside it, each with its distance from the live price and
    whether the liquidity map draws it as a reference line.
    """
    served_ts = now.timestamp()
    spot = resolve_spot(tk, now=served_ts)[0]  # each level's distance and side are from it
    snap = canonical_price_level_snapshot(tk, now)
    published, verdict = terrain_cache_get(tk, served_ts)
    levels: list[SessionLevelRow | CarriedLevelRow] = []
    families_absent: list[AbsentFamily] = []
    if snap is None:
        session = NO_SNAPSHOT
        families_absent.append(absent_family("price_levels", NO_PRICE_LEVELS_REASON))
    else:
        session = _snapshot(snap, tf, served_ts)
        levels += _session_rows(snap, spot)
        families_absent += snap.families_absent
    if published is not None:
        levels += _carried_rows(published, spot)
    em = _expected_move(snap, published)
    if isinstance(em, str):
        families_absent.append(absent_family("expected_move", em))
    else:
        levels += _expected_move_rows(*em, spot)
    # the ladder in price order (highest first), and the order by distance to spot
    levels.sort(key=lambda r: r["key_level_price"], reverse=True)
    # the order the chart draws them in: nearest Schwab's last price (spot, with its trade time)
    by_distance: list[str] = []
    if spot is not None:
        by_distance = [
            r["id"] for r in sorted(levels, key=lambda r: abs(r["key_level_price"] - spot))
        ]

    return {
        "ticker": tk,
        "schema_version": 1,
        "snapshot_time_ct": session["snapshot_time_ct"],
        "snapshot_age_text": session["snapshot_age_text"],
        "snapshot_said": session["snapshot_said"],
        "snapshot_state": session["snapshot_state"],
        # the gamma levels' verdict (terrain_staleness: LIVE, CLOSE, STALE, NOT LIVE)
        **verdict,
        "bar_source": session["bar_source"],
        "levels": levels,
        "by_distance": by_distance,
        "frame": by_distance[:FRAME_LEVELS],
        "frame_left_out_said": _frame_left_out_said(by_distance),
        "none_said": NO_LEVELS if not levels else NO_PRICED_LEVELS if not by_distance else None,
        "walls_said": _walls_said(levels),
        "zero_dte": _same_day_rows(published),
        "beside_zero_dte": [r for r in levels if r["id"] not in SAME_DAY_IDS],
        # The VWAP curve, CARRIED: the one VWAP of the session, which no page accumulates for
        # itself. [epoch_sec, vwap]
        "vwap_series": session["vwap_series"],
        # the session's VWAP as the VWAP family's switch shows it, and its curve as the foot does
        "vwap_text": session["vwap_text"],
        "vwap_said": _vwap_said(session["vwap_series"]),
        # the session's volume profile the value area is read from (absent: families_absent
        # names the value_area reason)
        "volume_profile": session["volume_profile"],
        "profile_note": _profile_note(session["volume_profile"], families_absent),
        # the prior session's value area, the chart's band and the prior-day switch's words
        "prior_value_area": session["prior_value_area"],
        "tf": tf,
        "families_absent": families_absent,
        # what each family the Desk chart switches holds, as its switch says it
        "families_said": _families_said(snap, session, levels),
        "degraded": session["degraded"],
    }
