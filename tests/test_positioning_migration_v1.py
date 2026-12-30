"""The Trade Desk's positioning migration is computed once, on the server.

The producer is terrain_engine.positioning_migration, from two real days of Schwab's PCG chain
(tests/fixtures, captured 2026-09-24 and 2026-09-25), each valued at its capture. Expected values
are worked out here from the rows themselves (question 3: a calculation Schwab does not send,
against its definition).
"""

import json
import threading
from datetime import datetime
from pathlib import Path

import pytest

import server
import time_et
from calc.terrain_engine import PerStrikeView, compute_terrain, level_moves, positioning_migration
from calibration.complete_chain_capture import CAPTURE_BASIS
from db import last_capture_per_day
from numeric_contract import dollars_text
from option_contract import read_chain
from push import strikes as push_strikes
from push.asked import PanelAsk
from state import level_store
from tests.capture_store import store_capture
from tests.feed_live_helper import levels_of

#: the strikes panel's window as the page asks it: Auto, following the price
_AUTO: PanelAsk = {"scope": "auto", "centre": None, "shift": 0, "expirationDate": None}
_FX = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "real_pcg_two_day_chain.json").read_text(
        encoding="utf-8"
    )
)


@pytest.fixture
def two_days():
    rows = []
    for day in _FX["days"]:
        snap = compute_terrain(
            "PCG",
            read_chain(day["contracts"]),
            day["spot"],
            now=datetime.fromtimestamp(day["ts_utc"], time_et.ET),
            sessions=time_et.sessions(),
        )
        rows.append((snap.per_strike, snap))
    return rows


def test_the_migration_matches_the_two_days_rows(two_days):
    (prior, prior_snap), (today, snap) = two_days
    m = positioning_migration(today["gex"], prior["gex"], snap.call_wall, snap.put_wall)
    prior_gex = {r.strikePrice: r.value for r in prior["gex"]}
    changes = {
        r.strikePrice: r.value - prior_gex[r.strikePrice]
        for r in today["gex"]
        if r.value is not None and prior_gex.get(r.strikePrice) is not None
    }
    assert m["compared"] and len(changes) > 10
    assert {
        r.strikePrice: r.net_gex_change for r in m["rows"] if r.net_gex_change is not None
    } == pytest.approx(changes)
    assert (
        m["grew"]
        == [k for k, _ in sorted(changes.items(), key=lambda kv: -kv[1]) if changes[k] > 0][:2]
    )

    # the walls and the flip, each day's own, and the move between them: no drift word
    assert "drift" not in m
    moves = {
        v.id: (v.prior_strike, v.today_strike, v.strike_change)
        for v in level_moves(snap, prior_snap)
    }
    assert snap.call_wall is not None and prior_snap.call_wall is not None
    assert moves == {
        name: (
            getattr(prior_snap, name),
            getattr(snap, name),
            None
            if getattr(prior_snap, name) is None or getattr(snap, name) is None
            else getattr(snap, name) - getattr(prior_snap, name),
        )
        for name in ("call_wall", "put_wall", "gamma_flip")
    }


def test_a_level_that_did_not_move_is_said_unchanged(two_days):
    """INDUCED: PCG's second day held as its own prior: every known level is where it was.

    The sentence says each "unchanged", never "+0" (push.strikes.level_change_text).
    """
    (_prior, _), (_today, snap) = two_days
    said = push_strikes.level_moves_said(level_moves(snap, snap))
    known = [n for n in ("call_wall", "put_wall", "gamma_flip") if getattr(snap, n) is not None]
    assert known and said is not None and said.count("(unchanged)") == len(known), said
    assert "+0" not in said


def test_busiest_strikes_and_volume_total_come_from_schwabs_volume(two_days):
    (_prior, _), (today, snap) = two_days
    m = positioning_migration(today["gex"], [], snap.call_wall, snap.put_wall)
    vols = {r.strikePrice: r.strike_volume for r in today["gex"] if r.strike_volume}
    assert m["busiest"] == sorted(sorted(vols, key=lambda k: -vols[k])[:2])
    assert m["volume_total"] == sum(
        r.strike_volume for r in today["gex"] if r.strike_volume is not None
    )
    # no prior day: nothing is compared, and no level's move is known, so no sentence of them
    assert not m["compared"] and [v.strike_change for v in level_moves(snap, None)] == [None] * 3
    assert push_strikes.level_moves_said(level_moves(snap, None)) is None


def test_the_busiest_strikes_are_left_out_while_a_strikes_volume_is_not_known(two_days):
    """INDUCED: PCG's rows with one quiet strike's volume not known (a contract there sent none).

    That strike may have traded the most, so which strikes are busiest is not known: the fact is
    left out (AGENTS.md rule 5), never the busiest of the rest served as if it were.
    """
    (_prior, _), (today, snap) = two_days
    rows = today["gex"]
    quiet = next(r for r in rows if r.strike_volume == 0)
    unknown = [r._replace(strike_volume=None) if r is quiet else r for r in rows]
    assert positioning_migration(rows, [], snap.call_wall, snap.put_wall)["busiest"]
    m = positioning_migration(unknown, [], snap.call_wall, snap.put_wall)
    assert (m["busiest"], m["busiest_vs_walls"]) == ([], None)


def test_a_strike_whose_gex_did_not_move_is_said_unchanged_never_grown(two_days):
    """PCG's two real days: strikes whose net GEX is the same on both, a change of 0.

    A change of 0 has no direction, so it is "unchanged", never drawn as grown ("▲$0").
    """
    (prior, _), (today, snap) = two_days
    m = positioning_migration(today["gex"], prior["gex"], snap.call_wall, snap.put_wall)
    flat = [r for r in m["rows"] if r.net_gex_change == 0]
    assert flat, "PCG's two days hold strikes whose net GEX did not move"
    assert {push_strikes.migration_change_text(r.net_gex_change) for r in flat} == {"unchanged"}
    grew = next(r for r in m["rows"] if r.net_gex_change is not None and r.net_gex_change > 0)
    grew_text = push_strikes.migration_change_text(grew.net_gex_change)
    assert grew_text is not None and grew_text.startswith("▲$")


def test_where_the_busiest_strikes_sit_is_said_only_when_it_is_known(two_days):
    """The busiest strikes against the walls, on PCG's real rows; the walls are INDUCED around them.

    Above the call wall, below the put wall, inside both, and the two busiest strikes on both
    sides of a wall: across it. When a wall the place depends on is not known: not known (None),
    never "inside" by default.
    """
    (_prior, _), (today, _snap) = two_days
    rows = today["gex"]
    low, high = positioning_migration(rows, [], None, None)["busiest"]
    assert low < high, "the two busiest strikes differ: the straddle case would be vacuous"
    mid = (low + high) / 2

    def where(call: float | None, put: float | None) -> str | None:
        return positioning_migration(rows, [], call, put)["busiest_vs_walls"]

    assert where(low - 1, None) == "ABOVE_CALL_WALL"
    assert where(None, high + 1) == "BELOW_PUT_WALL"
    assert where(high, low) == "INSIDE_WALLS"
    assert where(high, None) is None, "the put wall not known"
    assert where(None, None) is None
    assert where(mid, low - 1) == "ACROSS_CALL_WALL", "one below the call wall, one above"
    assert where(high + 1, high) == "ACROSS_PUT_WALL", "one on the put wall, one below it"
    assert where(None, mid) == "ACROSS_PUT_WALL", "the call wall not needed to say so"
    assert where(mid + 0.01, mid - 0.01) == "ACROSS_WALLS", "one below both walls, one above"


def test_where_the_busiest_strikes_sit_is_served_in_the_screens_words(two_days):
    """The same INDUCED walls around PCG's real rows: each place is served as the screen says it.

    The page draws the served sentence, `busiest_vs_walls_text`, and picks no words itself: above
    the largest call gamma strike, below the largest put gamma strike, between the two, across one
    or both, and no sentence (None) where the place is not known, which the page leaves out.
    """
    (_prior, _), (today, _snap) = two_days
    rows = today["gex"]
    low, high = positioning_migration(rows, [], None, None)["busiest"]
    mid = (low + high) / 2

    def said(call: float | None, put: float | None) -> str | None:
        migration = positioning_migration(rows, [], call, put)
        return push_strikes._shown_migration(migration, None, "LIVE")["busiest_vs_walls_text"]

    assert said(low - 1, None) == "That is ABOVE Gamma Call."
    assert said(None, high + 1) == "That is BELOW Gamma Put."
    assert said(high, low) == "That is between Gamma Put and Gamma Call."
    assert said(high, None) is None
    assert said(mid, low - 1) == "That is across Gamma Call."
    assert said(high + 1, high) == "That is across Gamma Put."
    assert said(mid + 0.01, mid - 0.01) == "That is across Gamma Put and Gamma Call."


def _prior_gex(body: push_strikes.StrikesPanel) -> dict[float, float]:
    """Return the prior day's net GEX each drawn GEX row was compared with, by strike."""
    return {r["strikePrice"]: r["prior"] for r in body["today"] if r["prior"] is not None}


def _gex(per_strike: PerStrikeView) -> dict[float, float]:
    """Return a day's own net GEX by strike, from its per-strike rows."""
    return {r.strikePrice: r.value for r in per_strike["gex"] if r.value is not None}


def _strikes(at: datetime) -> push_strikes.StrikesPanel:
    """Return PCG's strikes panel at `at` (Auto), said to be answered with its rows."""
    body = push_strikes.strikes("PCG", at.timestamp(), _AUTO)
    assert "today" in body, body
    return body


def test_on_a_closed_market_the_prior_day_is_the_day_before_the_chains_own(two_days):
    """On a weekend the terrain holds the newest capture (Friday).

    The prior day was picked by the wall clock's date, so it was that same Friday capture: every
    change 0, served as `compared` (2026-09-27). It is the capture before the day of the chain the
    rows came from; and a new market day's first chain makes Friday's capture the prior day. Real
    PCG chains, stored as the daemon writes them in the console's database. STAND-IN (named):
    Monday's chain and its spot, Friday's capture's.

    Monday's levels wait for no stored capture: with the captures' reader held busy (INDUCED),
    they are published at once, the prior day not held yet and said; once the captures are read
    it is added (server._read_captures). At the start of 2026-12-30 12:43 CT each ticker's first
    levels waited for that read behind every other ticker's: 59 s to SPY's.
    """
    db = server.get_db().db_path
    for day in _FX["days"]:
        by_exp: dict = {}
        for c in day["contracts"]:
            by_exp.setdefault(c["expirationDate"][:10], []).append(c)
        for exp, cs in by_exp.items():
            store_capture(
                db,
                ticker="PCG",
                expiry=exp,
                contracts=cs,
                spot=day["spot"],
                chain_spot=day["spot"],
                completeness_basis=CAPTURE_BASIS,
                ts_utc=day["ts_utc"],
            )
    stored = last_capture_per_day(db, "PCG", 2)  # the startup load's one read
    newest = stored[0]
    try:
        # startup on a closed market (Sunday 2026-09-27): the levels producer prices the newest
        # capture (Friday) and, with it, the prior day's rows the route serves
        sunday = datetime(2026, 9, 27, 12, 0, tzinfo=time_et.ET)
        assert server._publish_levels("PCG", captures=stored, now=sunday) is not None
        body = _strikes(sunday)
        # a new market day's first chain (Monday 2026-09-28 10:00 ET), before that day's first
        # capture: the prior day is recomputed against the new day
        monday = datetime(2026, 9, 28, 10, 0, tzinfo=time_et.ET)
        read = threading.Event()
        server.capture_reads.submit(read.wait, 120)
        server._publish_levels(
            "PCG",
            newest.capture_contracts,
            monday.timestamp(),
            chain_spot=(newest.chain_spot, monday.timestamp()),
            now=monday,
        )
        first = levels_of("PCG")
        assert first.computed_ts_utc == monday.timestamp() and first.prior_day is None
        assert _strikes(monday)["migration"]["migration_note"] == push_strikes.NO_PRIOR_DAY
        read.set()
        server.capture_reads.submit(lambda: None).result(timeout=120)  # its queue is done
        prior = levels_of("PCG").prior_day
        assert prior is not None, "Monday's levels carry the prior day"
        monday_prior = prior.per_strike
        monday_body = _strikes(monday)
    finally:
        with level_store._lock:
            level_store._levels.pop("PCG", None)
    (thursday, _), (friday, _) = two_days  # the captures of 2026-09-24 and 2026-09-25
    # each drawn row compared with Thursday's net GEX at its strike
    today_rows = body["today"]
    drawn = {r["strikePrice"] for r in today_rows}
    thursday_drawn = {k: v for k, v in _gex(thursday).items() if k in drawn}
    assert _prior_gex(body) == pytest.approx(thursday_drawn)
    m = body["migration"]
    assert (
        m["compared"] and sum(1 for r in today_rows if r["net_gex_change"]) > 10
    )  # real changes, not self vs self
    # each change as the screen shows it, its direction and size in dollars, and a change of 0
    # said unchanged, as it has no direction
    for r in today_rows:
        c = r["net_gex_change"]
        if c is None:
            assert r["net_gex_change_text"] is None
        else:
            sized = "unchanged" if c == 0 else ("▲" if c > 0 else "▼") + dollars_text(abs(c))
            assert r["net_gex_change_text"] == sized
    # the migration panel's one scale: the largest |GEX| today or the prior day among the strikes
    # drawn (every today bar too, whether or not the prior day lists its strike)
    both = [abs(v) for r in today_rows for v in (r["value"], r["prior"]) if v is not None]
    assert body["view"]["max_abs_with_prior"] == max(both)
    assert _gex(monday_prior) == pytest.approx(_gex(friday))
    # Monday's own rows are priced (the chain came with its spot) and compared with Friday's
    monday_compared = [r for r in monday_body["today"] if r["net_gex_change"] is not None]
    assert monday_body["migration"]["compared"] and len(monday_compared) > 10
