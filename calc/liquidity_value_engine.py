"""Liquidity & Value Playbook Engine.

Deterministic institutional intraday zone mapper. Works for any ticker.
The price levels (prior day, overnight, opening range, VWAP, value area) are computed once per
bar input into the materialized PriceLevelSnapshot (build_price_level_snapshot); the zones
(build_zone_snapshot, before the open and after it) are built from that snapshot.

It reads Schwab's bars (normalized, bars_from_candles), Schwab's daily candle for the prior
session's high, low and close, and Schwab's /markets sessions for every window.
"""

from __future__ import annotations

import hashlib
import math
import struct
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import islice, pairwise
from typing import Any, NamedTuple, TypedDict

from calc.liquidity_models import (
    PlaybookConfig,
    SnapshotOutput,
    SnapshotSummary,
    SnapshotType,
    VolumeProfile,
    Zone,
    ZoneType,
    volume_profile,
)
from calc.micro_structure import Candle
from calc.terrain_read import LEVEL_ABOVE, LEVEL_BELOW, level_side
from numeric_contract import float_positive_or_none
from time_et import ET, Session, et_date

#: one bar as the level functions take it (bars_from_candles): its start as an ET time, and the
#: bar writer's Candle
type Bar = tuple[datetime, Candle]
#: one cluster of levels: (zone_low, zone_high, source_tags, [(price, tag), ...])
type Cluster = tuple[float, float, list[str], list[tuple[float, str]]]
#: one point of the session VWAP series: (bar_epoch_sec, vwap)
type VwapPoint = tuple[float, float]

#: the opening range: the first this many minutes from the regular open
OPENING_RANGE_MINUTES: int = 15

#: where the prior day's high, low and close come from: Schwab sends them on its daily candle
DAILY_CANDLE_BASIS = "Schwab's daily candle (/pricehistory, frequencyType daily), as sent"


def _regular(sessions: Mapping[str, Session], d: date) -> tuple[datetime, datetime] | None:
    """`d`'s regular session (open, close) as Schwab's /markets sent it.

    `sessions` is the program's held answers by ET date (time_et.sessions). None: no regular
    session that day, or Schwab's answer for it is not held.
    """
    s = sessions.get(d.isoformat())
    if s is None or not s.regular_hours:
        return None
    return s.regular_hours[0][0], s.regular_hours[-1][1]


def _in_rth(sessions: Mapping[str, Session], dt: datetime) -> bool:
    regular = _regular(sessions, dt.date())
    return regular is not None and regular[0] <= dt < regular[1]


#: each price level's name, spelled out and as the chart's short tag -- the one home for both.
#: POC and value area come from the estimated profile (each 1-minute bar's volume spread evenly
#: over its range, not trades at a price): their names say so.
LEVEL_NAMES = {
    "TODAY_VAH": ("Value area high (est. from 1-min bars)", "VAH est"),
    "TODAY_VAL": ("Value area low (est. from 1-min bars)", "VAL est"),
    "TODAY_POC": ("Point of control (est. from 1-min bars)", "POC est"),
    "PDH": ("Prior day high", "PDH"),
    "PDL": ("Prior day low", "PDL"),
    "PDC": ("Prior day close", "PDC"),
    "PD_POC": ("Prior day POC (est. from 1-min bars)", "Prior POC est"),
    "PD_VAH": ("Prior day VAH (est. from 1-min bars)", "Prior VAH est"),
    "PD_VAL": ("Prior day VAL (est. from 1-min bars)", "Prior VAL est"),
    "ORB_HIGH": (f"Opening range ({OPENING_RANGE_MINUTES} min) high", "ORH"),
    "ORB_LOW": (f"Opening range ({OPENING_RANGE_MINUTES} min) low", "ORL"),
    "ORB_MID": (f"Opening range ({OPENING_RANGE_MINUTES} min) midpoint", "ORM"),
    "OVERNIGHT_HIGH": ("Extended-hours high", "Ext high"),
    "OVERNIGHT_LOW": ("Extended-hours low", "Ext low"),
    "VWAP": ("VWAP", "VWAP"),
}

#: each level family's name as the screen says it when the family has no levels or is estimated,
#: in the words its levels' names use (LEVEL_NAMES)
FAMILY_NAMES = {
    "price_levels": "Reference levels",
    "prior_day": "Prior day levels",
    "prior_value_area": "Prior day POC and value area",
    "opening_range": f"Opening range ({OPENING_RANGE_MINUTES} min)",
    "extended_hours": "Extended-hours high and low",
    "vwap": "VWAP",
    "value_area": "Point of control and value area",
    "expected_move": "Expected move",
}


def bars_from_candles(candles: list[Candle]) -> list[Bar]:
    """Return the bars every level function takes: the bar writer's Candles, each with its ET time.

    Each field is already checked once as Schwab sent it, where it came in (server._schwab_bar).
    """
    return [(datetime.fromtimestamp(c.bar_start_ts, tz=ET), c) for c in candles]


# ─────────────────────────────────────────────────────────────────────────────
# PREVIOUS DAY / OVERNIGHT
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PriorDayLevels:
    """The prior session's levels: its daily candle's high, low and close as Schwab sent them.

    Its POC and value area are its volume profile's, estimated from its RTH 1-minute bars
    (`rth_bars` of them); None where those bars make no profile.
    """

    prior_date: date
    rth_bars: int
    pdh: float
    pdl: float
    pdc: float
    profile: VolumeProfile | None


@dataclass(frozen=True)
class OvernightRange:
    """The highest high and lowest low of the overnight window's bars (OVERNIGHT_HIGH and _LOW)."""

    overnight_high: float
    overnight_low: float


@dataclass(frozen=True)
class OpeningRange:
    """The highest high and lowest low of the opening minutes' bars, and their midpoint.

    The levels ORB_HIGH, ORB_LOW and ORB_MID.
    """

    orb_high: float
    orb_low: float
    orb_mid: float


def prior_session(
    daily: list[Candle], session_date: date, sessions: Mapping[str, Session]
) -> Candle | None:
    """Return THE prior session's daily candle: the previous-day levels' and the overnight's.

    The newest of Schwab's daily candles (the bar writer's, state.bar_store) dated before
    `session_date`: Schwab sends a daily candle for each session that traded, so a weekend, a
    holiday or a closure has none. None: no such candle held (not received), or a regular session
    in Schwab's /markets answers (`sessions`) after its date and before `session_date`, whose
    candle is then the one not held: never an older session's candle labelled the prior one.
    """
    before = [c for c in daily if et_date(c.bar_start_ts) < session_date]
    newest = max(before, key=lambda c: c.bar_start_ts, default=None)
    if newest is None:
        return None
    since, day = et_date(newest.bar_start_ts).isoformat(), session_date.isoformat()
    missed = any(since < d < day and s.regular_hours for d, s in sessions.items())
    return None if missed else newest


def levels_start(
    daily: list[Candle], session_date: date, sessions: Mapping[str, Session]
) -> datetime:
    """Return when the oldest bar the levels of `session_date` read can begin.

    The prior session's (prior_session) regular open as Schwab's /markets sent it: its RTH bars,
    the overnight window after its close and the session's own bars all begin there or later.
    With no prior session, or its hours not held, the levels read only the session date's bars:
    its 00:00 ET.
    """
    prior = prior_session(daily, session_date, sessions)
    regular = None if prior is None else _regular(sessions, et_date(prior.bar_start_ts))
    if regular is not None:
        return regular[0]
    return datetime(session_date.year, session_date.month, session_date.day, tzinfo=ET)


def get_previous_day_levels(
    bars_norm: list[Bar],
    prior: Candle,
    *,
    sessions: Mapping[str, Session],
) -> PriorDayLevels:
    """Return the prior session's levels.

    Its high, low and close as Schwab sent them on its daily candle (`prior`, prior_session),
    and its POC, VAH and VAL estimated from its RTH 1-minute bars (Schwab sends no volume
    profile), with the count of those bars.
    """
    prior_date = et_date(prior.bar_start_ts)
    prev_bars = [c for at, c in bars_norm if at.date() == prior_date and _in_rth(sessions, at)]
    return PriorDayLevels(
        prior_date=prior_date,
        rth_bars=len(prev_bars),
        pdh=prior.HIGH_PRICE,
        pdl=prior.LOW_PRICE,
        pdc=prior.CLOSE_PRICE,
        profile=volume_profile(prev_bars),
    )


def get_overnight_levels(
    bars_norm: list[Bar],
    session_date: date,
    prev_session: date | None,
    *,
    sessions: Mapping[str, Session],
) -> OvernightRange | None:
    """Overnight range over normalized bars (bars_from_candles).

    The continuous interval from the prior session's (`prev_session`, prior_session's candle
    date) regular close to this session's regular open, as Schwab's /markets sent them -- a
    weekend's or holiday's bars included. With no prior session the interval has no start, so
    only this session's pre-open bars are used. No bars in the window, or a session's hours not
    held: None.
    """
    today = _regular(sessions, session_date)
    prev = None if prev_session is None else _regular(sessions, prev_session)
    if today is None or (prev_session is not None and prev is None):
        return None
    session_open_dt = today[0]
    prev_close_dt = None if prev is None else prev[1]

    overnight: list[Candle] = []
    for dt, c in bars_norm:
        if dt >= session_open_dt:
            continue
        if prev_close_dt is not None:
            if dt >= prev_close_dt:
                overnight.append(c)
        elif dt.date() == session_date:
            overnight.append(c)

    if not overnight:
        return None
    return OvernightRange(
        overnight_high=max(c.HIGH_PRICE for c in overnight),
        overnight_low=min(c.LOW_PRICE for c in overnight),
    )


# ─────────────────────────────────────────────────────────────────────────────
# OPENING RANGE
# ─────────────────────────────────────────────────────────────────────────────


def compute_opening_range(
    bars_norm: list[Bar],
    session_date: date,
    *,
    sessions: Mapping[str, Session],
) -> OpeningRange | None:
    """Return the range of the first OPENING_RANGE_MINUTES from the date's regular open (Schwab).

    From normalized bars (bars_from_candles). None when the date has no regular session, when
    Schwab's /markets answer for it is not held (the open is unknown), when no bar falls in it,
    or while its minutes have not passed (no bar from its end on is held): the range so far is
    not the opening range.
    """
    regular = _regular(sessions, session_date)
    span = timedelta(minutes=OPENING_RANGE_MINUTES)
    if regular is None or not any(at >= regular[0] + span for at, _c in bars_norm):
        return None
    orb_bars = [c for at, c in bars_norm if regular[0] <= at < regular[0] + span]
    if not orb_bars:
        return None
    high, low = max(c.HIGH_PRICE for c in orb_bars), min(c.LOW_PRICE for c in orb_bars)
    return OpeningRange(orb_high=high, orb_low=low, orb_mid=(high + low) / 2.0)


# ─────────────────────────────────────────────────────────────────────────────
# VWAP
# ─────────────────────────────────────────────────────────────────────────────


def compute_session_vwap_series(
    bars_norm: list[Bar],
    session_date: date,
    *,
    sessions: Mapping[str, Session],
) -> list[VwapPoint]:
    """Return the running session VWAP after each RTH bar.

    From normalized bars (bars_from_candles). Returns [(bar_epoch_sec, vwap), ...], the standard
    cumulative VWAP_t = Σ(tp·v)/Σv.

    The one VWAP accumulation: the served VWAP level is its last point; the chart's polyline is
    this list carried to the browser.
    """
    rth_bars = _filter_rth_bars(bars_norm, session_date, sessions)
    cum_tpv = cum_vol = 0.0
    series: list[VwapPoint] = []
    for at, c in rth_bars:
        vol = c.VOLUME  # a 0-volume minute adds nothing and keeps its VWAP point
        if vol is None:
            continue
        tp = (c.HIGH_PRICE + c.LOW_PRICE + c.CLOSE_PRICE) / 3.0
        cum_tpv += tp * vol
        cum_vol += vol
        if cum_vol <= 0:
            continue
        series.append((at.timestamp(), cum_tpv / cum_vol))
    return series


def count_session_rth_positive_volume_bars(
    bars_norm: list[Bar], session_date: date, *, sessions: Mapping[str, Session]
) -> int:
    """INPUT RTH bars with positive volume on session_date — independent of the VWAP series."""
    return sum(
        1
        for _at, c in _filter_rth_bars(bars_norm, session_date, sessions)
        if c.VOLUME is not None and c.VOLUME > 0
    )


def _filter_rth_bars(
    bars_norm: list[Bar], session_date: date, sessions: Mapping[str, Session]
) -> list[Bar]:
    return [b for b in bars_norm if b[0].date() == session_date and _in_rth(sessions, b[0])]


# ─────────────────────────────────────────────────────────────────────────────
# VOLUME PROFILE (POC, VAH, VAL)
# ─────────────────────────────────────────────────────────────────────────────


def compute_volume_profile_levels(
    bars_norm: list[Bar],
    session_date: date,
    *,
    sessions: Mapping[str, Session],
) -> VolumeProfile | None:
    """Return the current day's volume profile with its POC, VAH, VAL.

    From normalized bars (bars_from_candles). RTH only, no lookahead.
    """
    return volume_profile([c for _at, c in _filter_rth_bars(bars_norm, session_date, sessions)])


# ─────────────────────────────────────────────────────────────────────────────
# ZONE CLUSTERING
# ─────────────────────────────────────────────────────────────────────────────


def cluster_price_levels_into_zones(
    levels: list[tuple[float, str]],
    config: PlaybookConfig,
) -> list[Cluster]:
    """Cluster nearby levels into zones.

    Returns list of (zone_low, zone_high, source_tags, source_pairs). source_pairs =
    [(price, tag), ...] for correct source_levels (actual level values).

    Adjacent levels merge while the gap is within config.clustering_threshold_pct of the lower one.
    """
    if not levels:
        return []
    prices = sorted(set(p for p, _ in levels))

    tag_map: dict[float, list[str]] = defaultdict(list)
    for p, tag in levels:
        tag_map[p].append(tag)

    max_width = float_positive_or_none(config.max_zone_width)

    def _flush_current(cur: list[float]) -> None:
        lo, hi = min(cur), max(cur)
        tags: list[str] = []
        source_pairs: list[tuple[float, str]] = []
        for p in cur:
            for t in tag_map[p]:  # every price clustered came with its tags
                tags.append(t)
                source_pairs.append((p, t))
        clusters.append((lo, hi, list(dict.fromkeys(tags)), source_pairs))

    clusters: list[Cluster] = []
    current = [prices[0]]
    for i in range(1, len(prices)):
        cand = current + [prices[i]]
        cand_lo, cand_hi = min(cand), max(cand)
        within_thresh = prices[i] - current[-1] <= current[-1] * config.clustering_threshold_pct
        would_exceed = max_width is not None and (cand_hi - cand_lo) > max_width

        if within_thresh and not would_exceed:
            current.append(prices[i])
        else:
            _flush_current(current)
            current = [prices[i]]
    _flush_current(current)
    return clusters


# ─────────────────────────────────────────────────────────────────────────────
# SNAPSHOT BUILDERS
# ─────────────────────────────────────────────────────────────────────────────


#: every level the zones cluster, at every hour (the option levels follow them); one the snapshot
#: does not hold yet (the session's own before its open) is left out
ZONE_LEVELS = (
    "PDH",
    "PD_VAH",
    "PD_POC",
    "ORB_HIGH",
    "ORB_MID",
    "ORB_LOW",
    "TODAY_VAH",
    "VWAP",
    "TODAY_POC",
    "TODAY_VAL",
    "PD_VAL",
    "PDL",
    "PDC",
    "OVERNIGHT_HIGH",
    "OVERNIGHT_LOW",
)


def _held_levels(
    canonical: PriceLevelSnapshot, level_ids: tuple[str, ...]
) -> list[tuple[float, str]]:
    """(price, id) of each of `level_ids` the snapshot holds, in order; one not held is left out.

    Absent stays absent: never replaced by spot, zero or a neighbouring level.
    """
    return [(price, lid) for lid in level_ids if (price := canonical.price(lid)) is not None]


def _zone(cluster: Cluster, zone_type: ZoneType, notes: str) -> Zone:
    """Return the zone of one cluster (cluster_price_levels_into_zones)."""
    lo, hi, tags, source_pairs = cluster
    return Zone(
        zone_type=zone_type,
        zone_low=lo,
        zone_high=hi,
        source_levels=[{"id": t, "source_price": p} for p, t in source_pairs],
        confluence_score=len(tags),
        interpretation_notes=notes,
    )


def value_area_relation(
    val: float | None, vah: float | None, prior_val: float | None, prior_vah: float | None
) -> str | None:
    """Return where today's value area (`val` to `vah`) sits against the prior day's.

    The Market Profile comparison of the two areas themselves, with no tolerance: higher (wholly
    above), lower (wholly below), inside, outside, overlapping_higher or overlapping_lower (both
    edges moved that way), unchanged (the same edges). None, unknown, without all four edges.
    """
    if val is None or vah is None or prior_val is None or prior_vah is None:
        return None
    if (val, vah) == (prior_val, prior_vah):
        return "unchanged"
    if val > prior_vah:
        return "higher"
    if vah < prior_val:
        return "lower"
    if val >= prior_val and vah <= prior_vah:
        return "inside"
    if val <= prior_val and vah >= prior_vah:
        return "outside"
    return "overlapping_higher" if vah > prior_vah else "overlapping_lower"


def vwap_against_value(vwap: float | None, val: float | None, vah: float | None) -> str | None:
    """Return where VWAP sits against today's value area: above it, inside it or below it.

    None, unknown, without the VWAP or an edge.
    """
    if vwap is None or val is None or vah is None:
        return None
    return "above_value" if vwap > vah else "below_value" if vwap < val else "inside_value"


#: the terrain levels the zones are fused with, by id (terrain_engine.OPTION_LEVELS): the one list
ZONE_OPTION_LEVELS = (
    "call_wall",
    "put_wall",
    "call_delta_wall",
    "put_delta_wall",
    "absolute_gamma_strike",
    "lvp",
    "hvp",
    "max_pain",
    "gamma_flip",
)


def _classify_live_cluster(lo: float, hi: float, price: float | None) -> tuple[ZoneType, str]:
    """Type a live zone by its side of the live price: above it resistance, below it support.

    The definition: support is a level under the market, resistance one over it (Osler 2000,
    docs/SOURCES.md osler-2000). The price inside the zone (an edge included): neither.
    With no live price the side is not known (SIDE_UNKNOWN, "-"); no level's name decides it.
    """
    if price is None:
        return ZoneType.SIDE_UNKNOWN, "No live price: the side of the price is not known"
    if level_side(lo, price) == LEVEL_ABOVE:  # the one side rule (calc.terrain_read)
        return ZoneType.RESISTANCE_LIQUIDITY, "Above the price"
    if level_side(hi, price) == LEVEL_BELOW:
        return ZoneType.SUPPORT_LIQUIDITY, "Below the price"
    return ZoneType.PIVOT_VALUE, "The price is inside it"


def build_zone_snapshot(
    ticker: str,
    config: PlaybookConfig,
    *,
    canonical: PriceLevelSnapshot,
    now: datetime,
    extra_levels: list[tuple[float, str]],
    price: float | None,
    sessions: Mapping[str, Session],
) -> SnapshotOutput:
    """Build the session's zones at `now` from the one price-level snapshot (``canonical``).

    The zones' one builder, at every hour: every level of ZONE_LEVELS the snapshot holds, with
    the option levels (``extra_levels``) fused in; no level helper runs here, and a level the
    snapshot does not hold is left out, never replaced by spot, zero or a neighbour. The value
    summary is built from the session's regular open (Schwab's /markets); before it, or while its
    hours are not held, there is none. Each zone is typed by its side of the live ``price``
    (_classify_live_cluster).
    """
    levels = _held_levels(canonical, ZONE_LEVELS) + [
        (float(pair[0]), str(pair[1])) for pair in extra_levels
    ]
    regular = _regular(sessions, canonical.session_date)
    if regular is None or now < regular[0]:
        kind, summary = SnapshotType.PREMARKET, None
    else:
        val, vah = canonical.price("TODAY_VAL"), canonical.price("TODAY_VAH")
        kind, summary = (
            SnapshotType.LIVE,
            SnapshotSummary(
                value_state=value_area_relation(
                    val, vah, canonical.price("PD_VAL"), canonical.price("PD_VAH")
                ),
                vwap_relation=vwap_against_value(canonical.price("VWAP"), val, vah),
            ),
        )
    zones = [
        _zone(cluster, *_classify_live_cluster(cluster[0], cluster[1], price))
        for cluster in cluster_price_levels_into_zones(levels, config)
    ]
    return SnapshotOutput(ticker=ticker, snapshot_type=kind, zones=zones, summary=summary)


# ─────────────────────────────────────────────────────────────────────────────
# The canonical materialized PriceLevelSnapshot
# ─────────────────────────────────────────────────────────────────────────────
# THE INVARIANT: exactly ONE authoritative computation and
# ONE materialized result per (ticker, level_id, semantic_scope) and bar input. Every
# API, UI, decision path, model feature, persistence write and report consumes THAT
# result unchanged. A new bar input may invoke the producer once; endpoints
# and consumers may not independently invoke or reconstruct the computation.
# The same helpers run over DIFFERENT bar inputs are a second materialization, not a
# second formula, so the MATERIALIZATION is what is single.

#: level_id -> (family, semantic_scope, evidence_tier). The registry: an id
#: in this table has exactly one canonical producer and one materialized value per
#: bar input. A checkpoint-scoped or otherwise differently-windowed metric must NOT
#: reuse these ids — it carries its own explicit scope suffix.
PHASE2A_LEVEL_IDS: dict[str, tuple[str, str, str]] = {
    "PDH": ("prior_day", "prior_rth_session", "price_fact"),
    "PDL": ("prior_day", "prior_rth_session", "price_fact"),
    "PDC": ("prior_day", "prior_rth_session", "price_fact"),
    "PD_POC": ("prior_day", "prior_rth_session", "derived_certified"),
    "PD_VAH": ("prior_day", "prior_rth_session", "derived_certified"),
    "PD_VAL": ("prior_day", "prior_rth_session", "derived_certified"),
    "OVERNIGHT_HIGH": ("extended_hours", "overnight_window", "price_fact"),
    "OVERNIGHT_LOW": ("extended_hours", "overnight_window", "price_fact"),
    "ORB_HIGH": ("opening_range", "session_rth", "price_fact"),
    "ORB_LOW": ("opening_range", "session_rth", "price_fact"),
    "ORB_MID": ("opening_range", "session_rth", "price_fact"),
    "VWAP": ("vwap", "session_rth", "derived_certified"),
    "TODAY_POC": ("value_area", "session_rth", "derived_certified"),
    "TODAY_VAH": ("value_area", "session_rth", "derived_certified"),
    "TODAY_VAL": ("value_area", "session_rth", "derived_certified"),
}

#: This module's own name, read rather than spelled: the provenance stamp of each level.
_PRODUCER_NS: str = __name__


#: semantic_scope -> the trading-session character the levels panel
#: publishes as provenance.session_scope (RTH vs full/extended session). The two are
#: different questions: `semantic_scope` identifies WHICH measurement this is,
#: `session_scope` says which hours it was measured over.
_SESSION_SCOPE_OF: dict[str, str] = {
    "prior_rth_session": "RTH",
    "session_rth": "RTH",
    "overnight_window": "extended",
}


class LevelProvenance(TypedDict):
    """Where a price level comes from: its producer, and the hours and window it is read over."""

    producer: str
    session_scope: str
    semantic_scope: str
    window: str
    vendor_basis: str


class PriceLevelFields(TypedDict):
    """A price level as the levels panel carries it (PriceLevelValue.to_contract_dict).

    `side` is None here: the panel reads it against the live price.
    """

    id: str
    key_level_price: float
    family: str
    label: str
    short: str
    side: str | None
    evidence_tier: str
    semantic_scope: str
    provenance: LevelProvenance


class AbsentFamily(TypedDict):
    """A family with no levels, and why, as the levels panel lists it."""

    family: str
    reason: str
    #: the absence as the screen says it, whole: the family's name and why
    said: str


def absent_family(family: str, reason: str) -> AbsentFamily:
    """Return a family with no levels: its id, why, and the one phrase the screen shows."""
    said = f"{FAMILY_NAMES[family]} not shown: {reason}"
    return {"family": family, "reason": reason, "said": said}


class PriceLevelValue:
    """One materialized level: its value AND the identity that makes it comparable."""

    __slots__ = (
        "level_id",
        "price",
        "family",
        "semantic_scope",
        "evidence_tier",
        "producer",
        "window",
        "vendor_basis",
        "as_of_ts_utc",
    )

    def __init__(
        self,
        *,
        level_id: str,
        price: float,
        family: str,
        semantic_scope: str,
        evidence_tier: str,
        producer: str,
        window: str,
        vendor_basis: str,
        as_of_ts_utc: float | None,
    ) -> None:
        """Hold one level as its producer made it: its id, price, provenance and time."""
        self.level_id = level_id
        self.price = float(price)
        self.family = family
        self.semantic_scope = semantic_scope
        self.evidence_tier = evidence_tier
        self.producer = producer
        self.window = window
        self.vendor_basis = vendor_basis
        self.as_of_ts_utc = as_of_ts_utc

    @property
    def session_scope(self) -> str:
        """Return the session the level belongs to, by its semantic scope."""
        return _SESSION_SCOPE_OF[self.semantic_scope]

    def to_contract_dict(self) -> PriceLevelFields:
        """Return the level as a screen carries it, with its name and short name."""
        label, short = LEVEL_NAMES[self.level_id]
        return {
            "id": self.level_id,
            "key_level_price": self.price,
            "family": self.family,
            "label": label,
            "short": short,
            "side": None,
            "evidence_tier": self.evidence_tier,
            "semantic_scope": self.semantic_scope,
            "provenance": {
                "producer": self.producer,
                "session_scope": self.session_scope,
                "semantic_scope": self.semantic_scope,
                "window": self.window,
                "vendor_basis": self.vendor_basis,
            },
        }


class PriceLevelSnapshot:
    """The ONE materialized result for (ticker, session scope).

    state.price_level_store holds it with its input's fingerprint and builds again only when that
    changes.
    """

    __slots__ = (
        "session_date",
        "bar_source",
        "as_of_ts_utc",
        "levels",
        "vwap_series",
        "families_absent",
        "degraded",
        "bars_used",
        "volume_profile",
    )

    def __init__(
        self,
        *,
        session_date: date,
        bar_source: str,
        as_of_ts_utc: float | None,
        levels: dict[str, PriceLevelValue],
        families_absent: list[AbsentFamily],
        degraded: list[str],
        bars_used: int,
        vwap_series: list[VwapPoint],
        volume_profile: VolumeProfile | None,
    ) -> None:
        """Hold one session's materialized levels, VWAP series, volume profile and absences."""
        self.session_date = session_date
        self.bar_source = bar_source
        self.as_of_ts_utc = as_of_ts_utc
        self.levels = levels  # level_id -> PriceLevelValue
        self.vwap_series = vwap_series  # [(epoch_sec, vwap)]
        self.families_absent = families_absent
        self.degraded = degraded
        self.bars_used = bars_used
        self.volume_profile = volume_profile  # the session's profile the value area is read from

    def price(self, level_id: str) -> float | None:
        """Return the canonical value, or None.

        Absence is absence — never spot, zero or a sibling.
        """
        lv = self.levels.get(level_id)
        return None if lv is None else lv.price


class PostedLevel(TypedDict):
    """A PriceLevelValue as the Recorder keeps it (posted_snapshot): each of its slots.

    A level kept before its price took `session_level_price` holds it as `price`, read as written
    (_kept_level).
    """

    level_id: str
    session_level_price: float
    family: str
    semantic_scope: str
    evidence_tier: str
    producer: str
    window: str
    vendor_basis: str
    as_of_ts_utc: float | None


class PostedProfile(TypedDict):
    """A VolumeProfile as the Recorder keeps it: each bin (price, volume), in price order.

    A profile kept before its bar count took VolumeProfile's name holds it as `bars`, read as
    written (_bars_read).
    """

    bins: list[tuple[float, float]]
    poc: float
    vah: float
    val: float
    bars_read: int
    bars_without_volume: int


class PostedSnapshot(TypedDict):
    """A PriceLevelSnapshot as the Recorder keeps it (posted_snapshot), every slot as JSON holds it.

    The session as its ISO date, the levels in their order, each VWAP point (epoch_sec, vwap).
    """

    session_date: str
    bar_source: str
    as_of_ts_utc: float | None
    levels: list[PostedLevel]
    vwap_series: list[tuple[float, float]]
    families_absent: list[AbsentFamily]
    degraded: list[str]
    bars_used: int
    volume_profile: PostedProfile | None


def _posted_profile(vp: VolumeProfile | None) -> PostedProfile | None:
    """Return a snapshot's volume profile as the Recorder keeps it; None without one."""
    if vp is None:
        return None
    return {
        "bins": list(vp.bins),
        "poc": vp.poc,
        "vah": vp.vah,
        "val": vp.val,
        "bars_read": vp.bars_read,
        "bars_without_volume": vp.bars_without_volume,
    }


def _kept_level(level: PostedLevel) -> PriceLevelValue:
    """Return a kept level as built, its price by the name it was kept with.

    One kept before its price took `session_level_price` holds PriceLevelValue's slots as named.
    """
    kept: Mapping[str, Any] = level
    if "session_level_price" not in kept:
        return PriceLevelValue(**kept)
    return PriceLevelValue(
        level_id=level["level_id"],
        price=level["session_level_price"],
        family=level["family"],
        semantic_scope=level["semantic_scope"],
        evidence_tier=level["evidence_tier"],
        producer=level["producer"],
        window=level["window"],
        vendor_basis=level["vendor_basis"],
        as_of_ts_utc=level["as_of_ts_utc"],
    )


def _bars_read(vp: PostedProfile) -> int:
    """Return a kept profile's bar count by the name it was kept with (`bars` before bars_read)."""
    kept: Mapping[str, Any] = vp
    return kept["bars_read"] if "bars_read" in kept else kept["bars"]


def posted_snapshot(snap: PriceLevelSnapshot) -> PostedSnapshot:
    """Return `snap` as the Recorder keeps it: every slot, each number with every digit."""
    return {
        "session_date": snap.session_date.isoformat(),
        "bar_source": snap.bar_source,
        "as_of_ts_utc": snap.as_of_ts_utc,
        "levels": [
            {
                "level_id": v.level_id,
                "session_level_price": v.price,
                "family": v.family,
                "semantic_scope": v.semantic_scope,
                "evidence_tier": v.evidence_tier,
                "producer": v.producer,
                "window": v.window,
                "vendor_basis": v.vendor_basis,
                "as_of_ts_utc": v.as_of_ts_utc,
            }
            for v in snap.levels.values()
        ],
        "vwap_series": list(snap.vwap_series),
        "families_absent": list(snap.families_absent),
        "degraded": list(snap.degraded),
        "bars_used": snap.bars_used,
        "volume_profile": _posted_profile(snap.volume_profile),
    }


def snapshot_from_posted(posted: PostedSnapshot) -> PriceLevelSnapshot:
    """Return the snapshot posted_snapshot kept, read back from JSON, each slot as it was built.

    JSON holds a pair as a list, so each VWAP point and each profile bin is made a pair again.
    """
    vp = posted["volume_profile"]
    return PriceLevelSnapshot(
        session_date=date.fromisoformat(posted["session_date"]),
        bar_source=posted["bar_source"],
        as_of_ts_utc=posted["as_of_ts_utc"],
        levels={v["level_id"]: _kept_level(v) for v in posted["levels"]},
        vwap_series=[(t, v) for t, v in posted["vwap_series"]],
        families_absent=list(posted["families_absent"]),
        degraded=list(posted["degraded"]),
        bars_used=posted["bars_used"],
        volume_profile=None
        if vp is None
        else VolumeProfile(
            bins=tuple((p, v) for p, v in vp["bins"]),
            poc=vp["poc"],
            vah=vp["vah"],
            val=vp["val"],
            bars_read=_bars_read(vp),
            bars_without_volume=vp["bars_without_volume"],
        ),
    )


# A reported volume and a missing one are different inputs (a reported 0 is 0). They are
# packed with different layouts so the digest cannot treat an absent volume as zero.
_BAR_PRESENT = struct.Struct("<ddddddB")
_BAR_ABSENT = struct.Struct("<dddddB")


def snapshot_input_fingerprint(
    ticker: str,
    session_date: date,
    candles: list[Candle],
    bar_source: str,
    prior: Candle | None,
    sessions: Mapping[str, Session],
) -> tuple[str, str, str, int, str]:
    """Identity of the INPUT. Same fingerprint ⇒ same result object.

    Bar identity, not wall-clock: re-asking with the same input must return the very
    result already materialized, or "one result per input" is prose.

    A cache key shorter than its input is a claim of equality that cannot always hold.
    Every bar enters a stable digest, so no interior edit can survive it, and the digest
    is fixed-width so the key stays cheap to compare.

    It reads the bar store's Candles as held. The bars are packed and hashed in one update:
    once a hash object has taken an update of 2 KiB or more, CPython releases the GIL on every
    later update, and a bar at a time then waits out another thread's switch interval per bar.
    """
    present, absent = _BAR_PRESENT.pack, _BAR_ABSENT.pack
    packed = bytearray()
    for c in candles:
        o, h, lo, cl = c.OPEN_PRICE, c.HIGH_PRICE, c.LOW_PRICE, c.CLOSE_PRICE
        if c.VOLUME is None:
            packed += absent(c.bar_start_ts, o, h, lo, cl, 0)
        else:
            packed += present(c.bar_start_ts, o, h, lo, cl, c.VOLUME, 1)
    h = hashlib.blake2b(digest_size=16)
    h.update(f"{ticker}\x1f{session_date.isoformat()}\x1f{bar_source}\x1f{len(candles)}".encode())
    h.update(repr(prior).encode())  # the prior session's Schwab daily candle (a dataclass), or None
    # the regular hours Schwab's /markets sent, every held day's (the build reads this session's
    # and the prior one's): an answer that arrives later is a new input
    h.update(repr(sorted((day, s.regular_hours) for day, s in sessions.items())).encode())
    h.update(packed)
    return (ticker, session_date.isoformat(), bar_source, len(candles), h.hexdigest())


class _Family(NamedTuple):
    """One family's level prices, (level id, price), as its producer found them.

    Each is served with the family's producer, window and vendor basis.
    """

    prices: tuple[tuple[str, float], ...]
    producer: str
    window: str
    vendor_basis: str


class _Absent(NamedTuple):
    """A family with no levels, and why."""

    family: str
    reason: str


def _level_values(
    families: list[_Family | _Absent], as_of: float | None
) -> dict[str, PriceLevelValue]:
    """Return each family's (level id, price) as a served level, in order.

    Every price is a finite number: Schwab's daily candle's, checked where it came in
    (server._schwab_bar), or computed from bars checked there.
    """
    levels: dict[str, PriceLevelValue] = {}
    for f in families:
        if isinstance(f, _Absent):
            continue
        for level_id, price in f.prices:
            family, scope, tier = PHASE2A_LEVEL_IDS[level_id]
            levels[level_id] = PriceLevelValue(
                level_id=level_id,
                price=price,
                family=family,
                semantic_scope=scope,
                evidence_tier=tier,
                producer=f.producer,
                window=f.window,
                vendor_basis=f.vendor_basis,
                as_of_ts_utc=as_of,
            )
    return levels


def _prior_day_part(
    bars_norm: list[Bar],
    prior: Candle | None,
    sessions: Mapping[str, Session],
    basis: str,
) -> tuple[list[_Family | _Absent], date | None, list[str]]:
    """Return the prior session's levels, its date and what is degraded in them.

    The date is None with no prior candle held; degraded, a prior session whose RTH bars do not
    cover its regular window as Schwab's /markets sent it (a bar for each of its minutes), so its
    POC and value area are from a partial tape. A prior session
    whose RTH bars make no volume profile has its value area declared absent
    (`prior_value_area`), with why.
    """
    if prior is None:
        return [_Absent("prior_day", "no Schwab daily candle held for a prior session")], None, []
    eng = get_previous_day_levels(bars_norm, prior, sessions=sessions)
    day, p = eng.prior_date, eng.profile
    producer = f"{_PRODUCER_NS}.get_previous_day_levels"
    window = f"{day.isoformat()} RTH (most recent prior RTH session)"
    value_area: _Family | _Absent = (
        _Absent(
            "prior_value_area",
            f"no RTH bars of the prior session {day} in available bars"
            if eng.rth_bars == 0
            else f"no RTH volume in the prior session {day}'s bars for its volume profile",
        )
        if p is None
        else _Family(
            (("PD_POC", p.poc), ("PD_VAH", p.vah), ("PD_VAL", p.val)), producer, window, basis
        )
    )
    families: list[_Family | _Absent] = [
        _Family(
            (("PDH", eng.pdh), ("PDL", eng.pdl), ("PDC", eng.pdc)),
            producer,
            window,
            DAILY_CANDLE_BASIS,
        ),
        value_area,
    ]
    regular = _regular(sessions, day)
    if regular is None:  # no RTH bar is known: its value area is declared absent, none estimated
        return families, day, []
    minutes = int((regular[1] - regular[0]).total_seconds() // 60)
    if eng.rth_bars >= minutes:
        return families, day, []
    degraded = (
        f"{FAMILY_NAMES['prior_value_area']} estimated from a partial tape: the prior session "
        f"{day} holds only {eng.rth_bars} RTH bars of its {minutes} regular-session minutes "
        "(Schwab's /markets)"
    )
    return families, day, [degraded]


def _opening_range_part(
    bars_norm: list[Bar],
    session_date: date,
    sessions: Mapping[str, Session],
    basis: str,
) -> _Family | _Absent:
    """Return the session's opening range."""
    orb = compute_opening_range(bars_norm, session_date, sessions=sessions)
    if orb is None:
        return _Absent(
            "opening_range",
            "no bar in the opening minutes, those minutes not yet passed, or no open known",
        )
    return _Family(
        (("ORB_HIGH", orb.orb_high), ("ORB_LOW", orb.orb_low), ("ORB_MID", orb.orb_mid)),
        f"{_PRODUCER_NS}.compute_opening_range",
        f"{session_date.isoformat()} first {OPENING_RANGE_MINUTES}m RTH",
        basis,
    )


def _overnight_part(
    bars_norm: list[Bar],
    session_date: date,
    prior_date: date | None,
    sessions: Mapping[str, Session],
    basis: str,
) -> _Family | _Absent:
    """Return the extended-hours range before the session."""
    overnight = get_overnight_levels(bars_norm, session_date, prior_date, sessions=sessions)
    if overnight is None:
        return _Absent("extended_hours", "no extended-hours bars in the bars held")
    return _Family(
        (
            ("OVERNIGHT_HIGH", overnight.overnight_high),
            ("OVERNIGHT_LOW", overnight.overnight_low),
        ),
        f"{_PRODUCER_NS}.get_overnight_levels",
        (
            f"{session_date.isoformat()} before the RTH open (no prior session)"
            if prior_date is None
            else f"{prior_date.isoformat()} RTH close -> {session_date.isoformat()} RTH open"
        ),
        basis,
    )


def _vwap_part(
    bars_norm: list[Bar],
    session_date: date,
    sessions: Mapping[str, Session],
    *,
    window: str,
    basis: str,
) -> tuple[_Family | _Absent, list[VwapPoint]]:
    """Return the session VWAP and its series (one accumulation for both).

    The series has a point from the first RTH bar with volume above 0 (no volume is negative,
    server._schwab_bar), so an empty one means no RTH volume.
    """
    vwap_series = compute_session_vwap_series(bars_norm, session_date, sessions=sessions)
    if not vwap_series:
        return _Absent("vwap", "no RTH volume for session VWAP in available bars"), vwap_series
    # the curve's last point IS the served level
    return _Family(
        (("VWAP", vwap_series[-1][1]),),
        f"{_PRODUCER_NS}.compute_session_vwap_series",
        window,
        basis,
    ), vwap_series


def _partial_today(
    bars_norm: list[Bar], session_date: date, sessions: Mapping[str, Session]
) -> list[str]:
    """Return the session's VWAP and value area disclosed as read from a partial tape, if they are.

    A partial tape: fewer of the session's RTH bars held than the minutes from its regular open
    (Schwab's /markets) to the newest of them, so a minute between has no bar.
    """
    rth = _filter_rth_bars(bars_norm, session_date, sessions)
    regular = _regular(sessions, session_date)
    if not rth or regular is None:
        return []
    minutes = int((max(at for at, _c in rth) - regular[0]).total_seconds() // 60) + 1
    if len(rth) >= minutes:
        return []
    return [
        f"{FAMILY_NAMES['vwap']}, {FAMILY_NAMES['value_area'].lower()} estimated from a partial "
        f"tape: the session {session_date} holds only {len(rth)} RTH bars of the {minutes} minutes "
        "from its open to its newest bar (Schwab's /markets)"
    ]


def _value_area_part(
    bars_norm: list[Bar],
    session_date: date,
    sessions: Mapping[str, Session],
    *,
    window: str,
    basis: str,
) -> tuple[_Family | _Absent, VolumeProfile | None]:
    """Return the session's value area, and its volume profile (None: none materialized).

    Bars with volume make no profile when none has a range to spread it over (high under low).
    """
    profile = compute_volume_profile_levels(bars_norm, session_date, sessions=sessions)
    if profile is None:
        rth_volume_bars = count_session_rth_positive_volume_bars(
            bars_norm, session_date, sessions=sessions
        )
        return _Absent(
            "value_area",
            "no RTH volume for the volume profile in available bars"
            if rth_volume_bars == 0
            else "RTH volume bars present but the volume profile did not materialize",
        ), None
    return _Family(
        (("TODAY_POC", profile.poc), ("TODAY_VAH", profile.vah), ("TODAY_VAL", profile.val)),
        f"{_PRODUCER_NS}.compute_volume_profile_levels",
        window,
        basis,
    ), profile


def build_price_level_snapshot(
    session_date: date,
    bars_norm: list[Bar],
    *,
    prior: Candle | None,
    bar_source: str,
    sessions: Mapping[str, Session],
) -> PriceLevelSnapshot:
    """Build the levels: THE level producer.

    From normalized bars (bars_from_candles), the prior session's Schwab daily candle
    (`prior`, prior_session; None when none is held) and Schwab's /markets answers by ET date
    (`sessions`, time_et.sessions). The only production caller of the canonical helpers.

    Absent input stays absent: a family with no bars in its window is declared in
    `families_absent` and its ids are simply not present. Nothing substitutes spot,
    zero, or a neighbouring level. A prior session whose RTH bars do not cover its regular window
    (Schwab's /markets), and a session whose RTH bars so far miss a minute, are disclosed in
    `degraded`, never filled.
    """
    as_of: float | None = max((at.timestamp() for at, _c in bars_norm), default=None)
    basis = f"1-minute bars ({bar_source})"
    families, prior_date, degraded = _prior_day_part(bars_norm, prior, sessions, basis)
    vwap_series: list[VwapPoint] = []
    profile: VolumeProfile | None = None
    if not bars_norm:
        families += [
            _Absent(fam, f"no bars available (source {bar_source})")
            for fam in ("vwap", "opening_range", "extended_hours", "value_area")
        ]
    else:
        window = f"{session_date.isoformat()} RTH (canonical snapshot over {bar_source})"
        vwap, vwap_series = _vwap_part(
            bars_norm, session_date, sessions, window=window, basis=basis
        )
        value_area, profile = _value_area_part(
            bars_norm, session_date, sessions, window=window, basis=basis
        )
        families += [
            vwap,
            _opening_range_part(bars_norm, session_date, sessions, basis),
            _overnight_part(bars_norm, session_date, prior_date, sessions, basis),
            value_area,
        ]
        degraded += _partial_today(bars_norm, session_date, sessions)
    return PriceLevelSnapshot(
        session_date=session_date,
        bar_source=bar_source,
        as_of_ts_utc=as_of,
        levels=_level_values(families, as_of),
        vwap_series=vwap_series,
        families_absent=[
            absent_family(f.family, f.reason) for f in families if isinstance(f, _Absent)
        ],
        degraded=degraded,
        bars_used=len(bars_norm),
        volume_profile=profile,
    )


# ─────────────────────────────────────────────────────────────────────────────
# HOLD RATES (Osler 2000, Federal Reserve Bank of New York Economic Policy Review 6(2))
# ─────────────────────────────────────────────────────────────────────────────

#: the levels fixed for a whole session, measured from when each is known: the prior day's and
#: the overnight levels from the open, the opening range's once it is complete. VWAP and the
#: day's own value area move during the session and are not measured.
HOLD_LEVELS = (
    "PDH",
    "PDL",
    "PDC",
    "PD_POC",
    "PD_VAH",
    "PD_VAL",
    "OVERNIGHT_HIGH",
    "OVERNIGHT_LOW",
    "ORB_HIGH",
    "ORB_LOW",
    "ORB_MID",
)
_AFTER_OPENING_RANGE = frozenset({"ORB_HIGH", "ORB_LOW", "ORB_MID"})
#: minutes after a touch at which the close is read: Osler's 15, and her 30 as the check
HOLD_MINUTES = (15, 30)
#: the most recent completed sessions measured, a count of ours: Chung & Bellotti 2021 measure
#: the levels' decay in minutes, and Osler 2000 found firms' levels held their power five days
HOLD_WINDOW_SESSIONS = 60
#: below this many touches the rate is not shown: its 95% interval is wider than +-10 points
HOLD_MIN_TOUCHES = 100
#: random levels per session for the baseline, evenly spaced over open +- the month's largest
#: open-to-high or open-to-low move (Osler's draw, as a grid so it reads no random generator)
HOLD_BASELINE_LEVELS = 100
_WILSON_Z = 1.959963984540054  # the two-sided 95% normal quantile


@dataclass(frozen=True)
class HoldCount:
    """Touches and holds of one level type at one horizon, and of the baseline's random levels.

    The baseline is counted over the same sessions as the level (the sessions it existed).
    """

    touches: int
    holds: int
    baseline_touches: int
    baseline_holds: int

    def rates(self) -> HoldRates | None:
        """Return its bounce frequencies; None under HOLD_MIN_TOUCHES hits or no random level hit.

        No frequency is shown on so few.
        """
        if self.touches < HOLD_MIN_TOUCHES or self.baseline_touches == 0:
            return None
        rate, baseline = self.holds / self.touches, self.baseline_holds / self.baseline_touches
        low, high = wilson_interval(self.holds, self.touches)
        return HoldRates(rate, baseline, (rate - baseline) * 100, low, high)


class HoldRates(NamedTuple):
    """A hold count's bounce frequencies (HoldCount.rates).

    The level's and the random levels', the level's less the random levels' in percentage
    points, and the level's 95% Wilson interval.
    """

    hold_rate: float
    baseline_rate: float
    excess_points: float
    wilson_low: float
    wilson_high: float


@dataclass(frozen=True)
class HoldCounts:
    """Each fixed level type's counts at each horizon, and how many sessions they were counted in.

    `sessions_counted`: the completed sessions with regular-hours bars counted, the newest
    HOLD_WINDOW_SESSIONS at most, fewer when fewer are held.
    """

    sessions_counted: int
    counts_by_level: dict[str, dict[int, HoldCount]]


def touches(
    rth: list[Bar], levels: list[float], start: datetime
) -> dict[float, list[tuple[datetime, int]]]:
    """Each level's touches in one session's regular-hours bars, oldest first.

    Each touch as its bar's time and the side it came from (1 above, -1 below). A touch: a bar
    from `start` on whose range reaches the level while the bar before it closed strictly on one
    side (the side it came from). One touch per approach: after a touch, the next counts only
    once a bar's whole range has been off the level (a bar touching it before `start` also waits
    for that). `levels` ascending, each once: a bar reads only the levels its range holds
    (measured 2026-12-29: each of a session's 100 random levels read at every bar, for each
    horizon, was 18% of a start's work, about 8.5 s).
    """
    found: dict[float, list[tuple[datetime, int]]] = {level: [] for level in levels}
    waits: dict[float, int] = {}  # a level, and the bar that last reached it and left it waiting
    for i, ((_before, prev), (at, bar)) in enumerate(pairwise(rth)):
        came_from = prev.CLOSE_PRICE
        reached = levels[bisect_left(levels, bar.LOW_PRICE) : bisect_right(levels, bar.HIGH_PRICE)]
        for level in reached:
            if at < start or waits.get(level) == i - 1:
                waits[level] = i
                continue
            side = (came_from > level) - (came_from < level)
            if side == 0:
                continue
            waits[level] = i
            found[level].append((at, side))
    return found


def touches_held(
    touched: list[tuple[datetime, int]],
    level: float,
    by_time: Mapping[datetime, Candle],
    minutes: int,
) -> tuple[int, int]:
    """(touches, holds) of a level's touches (touches) at one horizon, `by_time` the session's bars.

    A hold: the close of the bar `minutes` later is strictly on the side it came from. A touch
    with no bar that many minutes later in the session is not counted.
    """
    counted = holds = 0
    for at, side in touched:
        later = by_time.get(at + timedelta(minutes=minutes))
        if later is None:
            continue
        counted += 1
        holds += (later.CLOSE_PRICE - level) * side > 0
    return counted, holds


def touch_outcomes(rth: list[Bar], level: float, start: datetime, minutes: int) -> tuple[int, int]:
    """(touches, holds) of `level` in one session's regular-hours bars, oldest first.

    Its touches from `start` on (touches), each counted at `minutes` (touches_held).
    """
    return touches_held(touches(rth, [level], start)[level], level, dict(rth), minutes)


@dataclass(frozen=True)
class HoldDay:
    """One counted session and all its counts read beside its bars (day_hold_counts).

    `regular_window`: its regular open and close. `levels_from`: the oldest bar its levels read
    (levels_start); its bars are those from there to its close. `prior_candle`: the prior
    session's daily candle (prior_session). `month_swing`: the largest open-to-high or
    open-to-low move of a counted session of its month, the random levels' range.
    `sessions_read`: Schwab's /markets answers of the dates of its bars.
    """

    hold_date: date
    regular_window: tuple[datetime, datetime]
    levels_from: datetime
    prior_candle: Candle | None
    month_swing: float
    sessions_read: dict[str, Session]


def hold_days(
    bars_norm: list[Bar], daily: list[Candle], now: datetime, sessions: Mapping[str, Session]
) -> list[HoldDay]:
    """Return each session counted at `now`, oldest first: the sessions whose close is past.

    The newest HOLD_WINDOW_SESSIONS such sessions with regular-hours bars, fewer when fewer are
    held. `bars_norm` are oldest first.
    """
    days = _closed_sessions(bars_norm, now, sessions)
    moves: dict[tuple[int, int], list[float]] = {}
    for d, (_hours, rth) in days.items():
        o = rth[0][1].OPEN_PRICE
        moves.setdefault((d.year, d.month), []).append(
            max(
                max(c.HIGH_PRICE for _at, c in rth) - o,
                o - min(c.LOW_PRICE for _at, c in rth),
            )
        )
    found: list[HoldDay] = []
    for d, (hours, _rth) in days.items():
        start = levels_start(daily, d, sessions)
        first, last = start.date().isoformat(), d.isoformat()
        found.append(
            HoldDay(
                d,
                hours,
                start,
                prior_session(daily, d, sessions),
                max(moves[(d.year, d.month)]),
                {day: s for day, s in sessions.items() if first <= day <= last},
            )
        )
    return found


def day_bars(bars_norm: list[Bar], day: HoldDay) -> list[Bar]:
    """Return the bars `day`'s counts read, of `bars_norm` oldest first: its start to its close."""
    lo, hi = (
        bisect_left(bars_norm, t, key=lambda b: b[0])
        for t in (day.levels_from, day.regular_window[1])
    )
    return bars_norm[lo:hi]


def day_hold_counts(day: HoldDay, bars: list[Bar]) -> HoldCounts:
    """Count one session's touches and holds of each level type, from its own bars (day_bars).

    The session's levels are the one level producer's (build_price_level_snapshot) over those
    bars, with Schwab's daily candle of the session before. The baseline: HOLD_BASELINE_LEVELS
    levels evenly spaced over the session's open +- `day.month_swing`, by the same rules from the
    level's own start: the open, or the opening range's end for its levels (Osler 2000: random
    levels "hold" more than half the time, so a rate means something only beside them).
    """
    hours = day.regular_window
    rth = bars[bisect_left(bars, hours[0], key=lambda b: b[0]) :]
    snap = build_price_level_snapshot(
        day.hold_date, bars, prior=day.prior_candle, bar_source="", sessions=day.sessions_read
    )
    o = rth[0][1].OPEN_PRICE
    grid = [
        o + day.month_swing * (2 * k + 1 - HOLD_BASELINE_LEVELS) / HOLD_BASELINE_LEVELS
        for k in range(HOLD_BASELINE_LEVELS)
    ]
    after_range = hours[0] + timedelta(minutes=OPENING_RANGE_MINUTES)
    opened = {lid: after_range if lid in _AFTER_OPENING_RANGE else hours[0] for lid in HOLD_LEVELS}
    found = {lid: {m: HoldCount(0, 0, 0, 0) for m in HOLD_MINUTES} for lid in HOLD_LEVELS}
    prices = {lid: price for lid in HOLD_LEVELS if (price := snap.price(lid)) is not None}
    by_time = dict(rth)
    # each start's levels read through the session once, each touch then counted at each horizon
    touched = {
        start: touches(
            rth, sorted({*grid, *(p for lid, p in prices.items() if opened[lid] == start)}), start
        )
        for start in (hours[0], after_range)
    }
    for m in HOLD_MINUTES:
        base: dict[datetime, tuple[int, int]] = {}
        for start, of in touched.items():
            outcomes = [touches_held(of[g], g, by_time, m) for g in grid]
            base[start] = (sum(t for t, _h in outcomes), sum(h for _t, h in outcomes))
        for lid, price in prices.items():
            start = opened[lid]
            found[lid][m] = HoldCount(
                *touches_held(touched[start][price], price, by_time, m), *base[start]
            )
    return HoldCounts(1, found)


def sum_hold_counts(days: Iterable[HoldCounts]) -> HoldCounts:
    """Return the sessions' counts added up, and how many sessions they are."""
    sessions_counted = 0
    found = {lid: {m: [0, 0, 0, 0] for m in HOLD_MINUTES} for lid in HOLD_LEVELS}
    for counted in days:
        sessions_counted += counted.sessions_counted
        for lid, by in counted.counts_by_level.items():
            for m, c in by.items():
                row = found[lid][m]
                row[0] += c.touches
                row[1] += c.holds
                row[2] += c.baseline_touches
                row[3] += c.baseline_holds
    levels = {lid: {m: HoldCount(*found[lid][m]) for m in HOLD_MINUTES} for lid in HOLD_LEVELS}
    return HoldCounts(sessions_counted, levels)


def hold_counts(
    bars_norm: list[Bar],
    daily: list[Candle],
    now: datetime,
    *,
    sessions: Mapping[str, Session],
) -> HoldCounts:
    """Count each level type's touches and holds over the sessions whose close is past at `now`.

    The sessions hold_days counts, each counted from its own bars (day_hold_counts), and how
    many they were (HoldCounts.sessions_counted).
    """
    ordered = sorted(bars_norm, key=lambda b: b[0])
    return sum_hold_counts(
        day_hold_counts(day, day_bars(ordered, day))
        for day in hold_days(ordered, daily, now, sessions)
    )


def hold_input(
    candles: list[Candle], daily: list[Candle], now: datetime, sessions: Mapping[str, Session]
) -> tuple[list[Candle], list[Candle], dict[str, Session]]:
    """Return the hold counts' whole input at `now`, and nothing they do not read.

    Their bars (hold_window), Schwab's daily candles dated before the newest counted session
    (each session reads the candle of the one before it) and its /markets answers to that
    session's date. A candle of a later date, the open session's own included, and an answer for
    a later date are read by no count. `candles` and `daily` are oldest first.
    """
    window = hold_window(candles, daily, now, sessions)
    if not window:
        return [], [], {}
    newest = et_date(window[-1].bar_start_ts)
    midnight = datetime(newest.year, newest.month, newest.day, tzinfo=ET).timestamp()
    before = daily[: bisect_left(daily, midnight, key=lambda c: c.bar_start_ts)]
    last = newest.isoformat()
    return window, before, {day: s for day, s in sessions.items() if day <= last}


#: why today's regular session has not begun (regular_open)
NO_HOURS = "Schwab's market hours for today are not held"
NO_REGULAR_SESSION = "no regular session today"
NOT_OPENED = "the regular session has not opened"


def regular_open(sessions: Mapping[str, Session], now: datetime) -> tuple[datetime, datetime] | str:
    """Return the regular session of `now`'s ET date, (open, close), once it has opened.

    As Schwab's /markets sent it. Else why there is none yet: the day's answer not held
    (NO_HOURS), a day with no regular session (NO_REGULAR_SESSION), or before its open
    (NOT_OPENED).
    """
    day = et_date(now)
    if day.isoformat() not in sessions:
        return NO_HOURS
    hours = _regular(sessions, day)
    if hours is None:
        return NO_REGULAR_SESSION
    return NOT_OPENED if now < hours[0] else hours


def visits(
    candles: list[Candle], strikes: list[float], now: datetime, sessions: Mapping[str, Session]
) -> dict[float, tuple[int, int]] | str:
    """Return each strike's (touches, holds) in the regular session of `now`'s ET date so far.

    By the hold rates' own rule (touch_outcomes, at HOLD_MINUTES' first horizon, 15) over that
    session's regular-hours bars from its open; a touch counts once its 15 minutes have passed.
    Before that session has begun, why (regular_open). `candles` are oldest first, as the bar
    store holds them: the session's are found by their time and only they are read as bars.
    """
    hours = regular_open(sessions, now)
    if isinstance(hours, str):
        return hours
    lo, hi = (bisect_left(candles, t.timestamp(), key=lambda c: c.bar_start_ts) for t in hours)
    rth = bars_from_candles(candles[lo:hi])
    return {s: touch_outcomes(rth, s, hours[0], HOLD_MINUTES[0]) for s in strikes}


def hold_window(
    candles: list[Candle], daily: list[Candle], now: datetime, sessions: Mapping[str, Session]
) -> list[Candle]:
    """Return the Candles the hold counts read at `now`: their whole input and nothing else.

    The newest HOLD_WINDOW_SESSIONS sessions closed at `now` with a regular-hours bar held (the
    sessions _closed_sessions counts), from the oldest one's level start (levels_start: the
    oldest bar its levels read) to the newest one's close. A bar before that, or of a session
    still open, is read by no count. `candles` are oldest first, as the bar store holds them.
    """

    def first_at(t: datetime) -> int:
        return bisect_left(candles, t.timestamp(), key=lambda c: c.bar_start_ts)

    def bar_held(hours: tuple[datetime, datetime]) -> bool:
        i = first_at(hours[0])
        return i < len(candles) and candles[i].bar_start_ts < hours[1].timestamp()

    newest_first = (date.fromisoformat(day) for day in sorted(sessions, reverse=True))
    counted = list(
        islice(
            (
                (d, r)
                for d in newest_first
                if (r := _regular(sessions, d)) is not None and r[1] <= now and bar_held(r)
            ),
            HOLD_WINDOW_SESSIONS,
        )
    )
    if not counted:
        return []
    oldest, (_hours, newest_close) = counted[-1][0], counted[0][1]
    return candles[first_at(levels_start(daily, oldest, sessions)) : first_at(newest_close)]


def _closed_sessions(
    bars_norm: list[Bar], now: datetime, sessions: Mapping[str, Session]
) -> dict[date, tuple[tuple[datetime, datetime], list[Bar]]]:
    """Return the newest HOLD_WINDOW_SESSIONS sessions closed at `now`: hours and regular bars.

    `bars_norm` are oldest first.
    """
    rth_by_day: dict[date, list[Bar]] = {}
    for b in bars_norm:
        if _in_rth(sessions, b[0]):
            rth_by_day.setdefault(b[0].date(), []).append(b)
    closed = {d: r for d in rth_by_day if (r := _regular(sessions, d)) is not None and r[1] <= now}
    return {d: (closed[d], rth_by_day[d]) for d in sorted(closed)[-HOLD_WINDOW_SESSIONS:]}


def wilson_interval(holds: int, touches: int) -> tuple[float, float]:
    """Return the Wilson score 95% interval of holds / touches (Brown, Cai & DasGupta 2001)."""
    p = holds / touches
    z2 = _WILSON_Z * _WILSON_Z
    centre = (p + z2 / (2 * touches)) / (1 + z2 / touches)
    half = (
        _WILSON_Z
        * math.sqrt(p * (1 - p) / touches + z2 / (4 * touches * touches))
        / (1 + z2 / touches)
    )
    return centre - half, centre + half
