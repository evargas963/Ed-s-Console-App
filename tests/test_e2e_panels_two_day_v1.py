"""The browser tests' panels of a ticker's real two days are the server's own answers.

Real data, read-only from production on 2026-11-12, for AMZN (10:39:18 ET, the Gamma tests') and
SPY (10:30:41 ET, the Trade Desk's): the ticker's last complete capture of 2026-11-11 (the close)
and its complete capture of that instant, every expiry and every row as stored, each with the
chain's spot; its LEVELONE_EQUITIES message the daemon received last before that capture; and
Schwab's /markets answers for the two days. The two captures are stored by the daemon's writer,
read back by the server's reader (last_capture_per_day) and published by the one producer as a
start does, with the quote as the live price: the levels LIVE, a heatmap of every expiry, the
day-over-day migration and the level moves against the prior day's close.

The Trade Desk's panels of the same instant come from the ticker's book messages of the 60 s
before it, its CHART_EQUITY bars of the day and Schwab's newest /pricehistory answers
(tests/fixtures/real_<ticker>_desk_rows_2026_11_12.json.gz), each through the console's own
intake: the book, the liquidity zones and the session's price levels.

INDUCED: the levels, the zones and the price levels read again LATER on with nothing renewed, so
the last values stand marked (the levels STALE, the price not live).
"""

from __future__ import annotations

import gzip
import json
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
import live_market_plane as lmp
import server
import time_et
from db import StoredCross, last_capture_per_day
from feed.chain_sweep import funds_sent
from live_price_rows import price_row
from push import bars as push_bars
from push import book as push_book
from push import chain as push_chain
from push import confluence as push_confluence
from push import desk as push_desk
from push import levels as push_levels
from push import liquidity as push_liquidity
from push import strikes as push_strikes
from push import surface as push_surface
from push import tape as push_tape
from push import terrain as push_terrain
from push.asked import PanelAsk
from push.verdict import LevelsVerdict
from state import bar_store, cross_store, level_store, price_level_store
from stream_spine import book_msg
from tests.capture_store import store_captures
from tests.feed_live_helper import (
    ROUND_SEC,
    daemon_status,
    forget_streamed,
    mark_feed_down,
    pushed,
)
from tests.shared_helpers import decimals, expiration_of, fixture_json
from tests.test_order_flow_book_payload_v1 import _same

_FX = Path(__file__).resolve().parent / "fixtures"
_E2E = Path(__file__).resolve().parent / "e2e" / "fixtures"
#: Schwab's /quotes answer for AMZD, AMZU and AMZZ, quote and fundamental, as sent 2026-12-27
AMZN_FUNDS = "real_leveraged_fund_quotes_added_2026_12_27.json"
#: Schwab's /markets answers for the two days, as stored
_MARKETS = [
    json.loads((_FX / f"real_schwab_markets_{day}.json").read_text(encoding="utf-8"))["body"]
    for day in ("2026_11_11", "2026_11_12")
]
#: the window a page asks: Auto, following the price, at All Expirations
AUTO: PanelAsk = {"scope": "auto", "centre": None, "shift": 0, "expirationDate": None}
#: INDUCED: an expirationDate Schwab lists in no chain of those days (a Saturday), in its form
MISSING_EXPIRY = "2026-11-14T21:00:00.000+00:00"
#: its day as the program writes it (time_et.expiration_text)
MISSING_EXPIRY_TEXT = "11/14/2026"


def sent(row: dict) -> str:
    """Return the stored row's expiry as the expirationDate Schwab sent its contracts."""
    return expiration_of(row["contracts"], row["expiry"])


#: a ticker the program holds nothing for
HELD_NONE = "ZZNONE"
#: the timeframes the browser tests' charts draw (the Gamma chart opens at 1 minute, the desk and
#: the liquidity map at 5; the tests switch to 15), each with the bars a chart asks for at it
#: (static/js/ed-tv-chart.js BARS_LIMIT), and the flow card's ask (ed-trade-desk-map.js FLOW_BARS)
CHART_TFS = {"1": 1200, "5": 3000, "15": 6000}
#: the desk's own two: its queue is asked at the chart's timeframe
DESK_TFS = ("5", "15")
FLOW_BARS: PanelAsk = {"tf": "1", "limit": 60}
#: a chart span shorter than the desk's 15-minute window: the newest hour of 1-minute bars
NEWEST_HOUR = 60
#: how long after the capture the levels' panels are read again with nothing renewed (INDUCED):
#: past two of the daemon's chain rounds, so the levels read STALE, and past the heartbeat's
#: longest age, so the price is not live
LATER = timedelta(minutes=10)
#: the levels' verdict and the price-level snapshot's time and age, as a panel serves them
VERDICT = tuple(LevelsVerdict.__annotations__)
STAMP = tuple(push_levels.SnapshotStamp.__annotations__)


@dataclass(frozen=True)
class RealSet:
    """One ticker's captured two days, quote and desk rows, and the browser tests' file of them."""

    ticker: str
    captures: list
    quote: dict
    #: the book messages, the day's bars and the price-history answers, each row as stored
    desk: dict
    panels: Path

    @property
    def venues(self) -> list[str]:
        """The books Schwab streamed for the ticker, the desk's default first."""
        return sorted({row["service"] for row in self.desk["book"]})


def _load(name: str) -> RealSet:
    def gz(part: str) -> dict:
        return json.loads(
            gzip.decompress((_FX / f"real_{name}_{part}_2026_11_12.json.gz").read_bytes())
        )

    two_days = gz("two_day_captures")
    return RealSet(
        server.ticker_storage_key(two_days["ticker"]),
        two_days["captures"],
        json.loads((_FX / f"real_{name}_quote_2026_11_12.json").read_text(encoding="utf-8")),
        gz("desk_rows"),
        _E2E / f"panels_{name}_two_day.json",
    )


AMZN = _load("amzn")
SPY = _load("spy")
SETS = pytest.mark.parametrize("real", [AMZN, SPY], ids=lambda real: real.ticker)


def _clear(tk: str) -> None:
    with level_store._lock:
        level_store._levels.pop(tk, None)
    server._gamma_surface_seq.pop(tk, None)
    with bar_store._lock:
        bar_store._bars.pop(tk, None)
        for key in [k for k in bar_store._series if k[0] == tk]:
            del bar_store._series[key]
    for key in [k for k in price_level_store._MATERIALIZED_SNAPSHOTS if k[0] == tk]:
        del price_level_store._MATERIALIZED_SNAPSHOTS[key]
    lmp._by_ticker.pop(tk, None)
    mark_feed_down()
    ofls.clear_all_live_state()
    forget_streamed()  # the bus's records, which the stream state reads: only this build's
    with cross_store._lock:
        cross_store._crosses.pop(tk, None)


def _changed(was: Mapping[str, object], again: Mapping[str, object]) -> dict[str, object]:
    """Return the keys a panel read again answers differently, each with its new value.

    The two readings carry the same keys.
    """
    assert was.keys() == again.keys()
    return {key: value for key, value in again.items() if was[key] != value}


def build_e2e_panels(real: RealSet, folder: Path) -> dict:
    """Return the panels of the ticker's real two days as the page's socket sends them.

    `folder` holds the database the two captures are stored in. At the newer capture's instant:
    the strikes in the Auto and Wider windows, the levels (terrain), the heatmap (surface, Auto,
    every column and expiry; and asked for an expiry the chain does not list), the front and
    the second expiry's chains, and the Trade Desk's book of each venue and liquidity zones,
    and at each of its timeframes the bars, the price levels and the attention queue
    (the day's level crosses held as a start loads them). INDUCED: what the levels (terrain), the
    liquidity zones and the 1-minute price levels read differently LATER on with no chain, bar,
    trade or heartbeat since (`later`: the keys that changed, each with its new value); and the
    strikes of the newer day's chain alone with every volume 0 (`strikes_first_day`).
    Regenerate the browser tests' files with write_e2e_panels.
    """
    tk = real.ticker
    db = folder / "ed_console.db"
    store_captures(db, tk, real.captures)
    captures = last_capture_per_day(db, tk, 2)
    # one instant for every reader, the newer capture's once complete: its stored time is when it
    # began, and Schwab timed values in it up to 34 s later (a datetime keeps microseconds)
    done = max(c.sent_at for c in captures[0].capture_contracts if c.sent_at is not None)
    now = datetime.fromtimestamp(max(captures[0].chain_began_ts, done), time_et.ET)
    at = now.timestamp()
    later = now + LATER
    held = time_et.HELD.sessions
    time_et.HELD.sessions = {}  # the two days' own answers, whatever else a test run holds
    _clear(tk)
    try:
        for answer in _MARKETS:
            time_et.record_markets(answer)
        lmp.record_from_level_one_equity(
            tk, real.quote["content"], received_ts=real.quote["ts_recv"]
        )
        lmp.record_feed_heartbeat(
            daemon_status(
                at,
                schwab_socket_open=True,
                held_symbols={"LEVELONE_EQUITIES": [tk], **{venue: [tk] for venue in real.venues}},
                chain_round_sec=ROUND_SEC,
            )
        )
        # INDUCED: Schwab's /quotes answer of 2026-12-27 for AMZN's three leveraged funds, held as
        # this day's (the two days' captures hold no fund): AMZN's funds are then a trade worked
        # out, and SPY's ten are funds Schwab has not sent, named, its model run without them
        ofls.push_funds(*funds_sent(fixture_json(AMZN_FUNDS)), at)
        for row in real.desk["book"]:
            pushed(
                f"book.{tk}",
                book_msg(
                    key=tk,
                    service=row["service"],
                    content=row["content"],
                    src=row["src"],
                    ts_recv=row["ts_recv"],
                ),
            )
        # the bar writer's own entry: Schwab's price histories, then the day's streamed bars
        server._write_streamed_bars(
            [
                (
                    f"pricehistory.{tk}.{row['history_series']}",
                    {
                        "src": row["src"],
                        "ticker": tk,
                        "history_series": row["history_series"],
                        "ts_recv": row["ts_recv"],
                        "pricehistory": row["pricehistory"],
                    },
                )
                for row in real.desk["pricehistory"]
            ]
            + [(f"bar1m.{row['key']}", row) for row in real.desk["bars"]],
            now,
        )
        # the day's level crosses as recorded, oldest first, as cross_store.load holds them: each
        # row as get_recent_crosses reads it
        stored = {f.name for f in fields(StoredCross)}
        with cross_store._lock:
            cross_store._crosses[tk] = [
                StoredCross(**{k: v for k, v in r.items() if k in stored})
                for r in real.desk["crosses"]
            ]
        server._publish_levels(tk, captures=captures, now=now)
        terrain = push_terrain.terrain(tk, at)
        server._count_holds([tk], now)  # the levels loop's count, which the panels read
        liquidity = push_liquidity.liquidity_snapshot(tk, now)
        # the levels at each chart's timeframe (Right Now and the maps ask 1 minute)
        levels = {tf: push_levels.levels_payload(tk, tf, now) for tf in CHART_TFS}
        panels = json.loads(
            json.dumps(
                {
                    "strikes": push_strikes.strikes(tk, at, AUTO),
                    "strikes_wider": push_strikes.strikes(tk, at, {**AUTO, "scope": "wider"}),
                    # the strikes at the chain's second expiry chosen, and at one it does not list
                    "strikes_second_expiry": push_strikes.strikes(
                        tk, at, {**AUTO, "expirationDate": sent(real.captures[1]["rows"][1])}
                    ),
                    "strikes_missing_expiry": push_strikes.strikes(
                        tk, at, {**AUTO, "expirationDate": MISSING_EXPIRY}
                    ),
                    # a ticker the program holds nothing for: its rows' and its levels' words for
                    # none (push.strikes none_said, push.levels NO_LEVELS)
                    "strikes_none": push_strikes.strikes(HELD_NONE, at, AUTO),
                    "levels_none": push_levels.levels_payload(HELD_NONE, "1", now),
                    "terrain": terrain,
                    # Key Levels' terrain for each of the chain's first two expiries: the keys
                    # that read differently from every expiry's (its put/call ratios, their expiry)
                    "terrain_expiry": {
                        e: _changed(terrain, push_terrain.terrain(tk, at, e))
                        for e in (sent(row) for row in real.captures[1]["rows"][:2])
                    },
                    # the price row the page's socket carries at that instant: the one producer of
                    # the price on every screen, which the browser tests push
                    "price_row": price_row(tk, at),
                    "surface": push_surface.gamma_surface(
                        tk, at, {**AUTO, "cols": None, "expirationDate": None}, requested=False
                    ),
                    "surface_missing_expiry": push_surface.gamma_surface(
                        tk,
                        at,
                        {**AUTO, "cols": None, "expirationDate": MISSING_EXPIRY},
                        requested=False,
                    ),
                    # filtered to the chain's second expiry
                    "surface_second_expiry": push_surface.gamma_surface(
                        tk,
                        at,
                        {
                            **AUTO,
                            "cols": None,
                            "expirationDate": sent(real.captures[1]["rows"][1]),
                        },
                        requested=False,
                    ),
                    # the All window, every strike, for the Gamma tests' ticker (AMZN's 88 strikes
                    # by 24 expiries; SPY's is 491 by 34, 3.5 MB)
                    **(
                        {
                            "surface_all": push_surface.gamma_surface(
                                tk,
                                at,
                                {**AUTO, "scope": "all", "cols": None, "expirationDate": None},
                                requested=False,
                            )
                        }
                        if real is AMZN
                        else {}
                    ),
                    # the Confluence matrix at the front expiry (that day's own) and at the chain's
                    # second
                    "confluence": push_confluence.confluence(
                        tk, now, {"expirationDate": None, "centre": None}
                    ),
                    "confluence_second_expiry": push_confluence.confluence(
                        tk,
                        now,
                        {"expirationDate": sent(real.captures[1]["rows"][1]), "centre": None},
                    ),
                    "chain": push_chain.chain(tk, at, {"expirationDate": None}),
                    # the Chain tests' expiry switch: the chain's second expiry
                    "chain_second_expiry": push_chain.chain(
                        tk, at, {"expirationDate": sent(real.captures[1]["rows"][1])}
                    ),
                    # an expiry the ticker does not list: the chain screens' words for none
                    "chain_missing_expiry": push_chain.chain(
                        tk, at, {"expirationDate": MISSING_EXPIRY}
                    ),
                    "book": {
                        venue: push_book.book(tk, at, {"venue": venue}) for venue in real.venues
                    },
                    "liquidity": liquidity,
                    "levels": levels,
                    # INDUCED: what each of the three reads differently LATER on with no chain,
                    # bar, trade or heartbeat since; every other key stands as it was
                    "later": {
                        "terrain": _changed(terrain, push_terrain.terrain(tk, later.timestamp())),
                        "liquidity": _changed(
                            liquidity, push_liquidity.liquidity_snapshot(tk, later)
                        ),
                        "levels": _changed(levels["1"], push_levels.levels_payload(tk, "1", later)),
                    },
                    "desk": {
                        tf: push_desk.desk_events_payload(tk, tf, now, CHART_TFS[tf])
                        for tf in DESK_TFS
                    },
                    "bars": {
                        tf: push_bars.bars(tk, at, {"tf": tf, "limit": limit})
                        for tf, limit in CHART_TFS.items()
                    },
                    # the 15-minute desk with its chart spanning the newest hour of minutes: the
                    # queue's older markers have no bar
                    "desk_newest_hour": push_desk.desk_events_payload(tk, "15", now, NEWEST_HOUR),
                    "bars_newest_hour": push_bars.bars(tk, at, {"tf": "15", "limit": NEWEST_HOUR}),
                    "bars_flow": push_bars.bars(tk, at, FLOW_BARS),
                    # the option tape: the daemon streams none of these contracts, and says so
                    "tape": push_tape.tape(tk, at),
                }
            )
        )
        # INDUCED: the newer day's chain alone with every volume a reported 0, a ticker's first
        # day before its first option trade: no prior day to compare, and a session volume of 0
        with level_store._lock:
            level_store._levels.pop(tk, None)
        first = captures[0]
        no_trade = [replace(c, TOTAL_VOLUME=0.0) for c in first.capture_contracts]
        server._publish_levels(tk, captures=[replace(first, capture_contracts=no_trade)], now=now)
        panels["strikes_first_day"] = json.loads(json.dumps(push_strikes.strikes(tk, at, AUTO)))
        return panels
    finally:
        _clear(tk)
        ofls.push_funds([], {}, at)  # the funds held for this build alone: none for the next test
        time_et.HELD.sessions = held


def write_e2e_panels() -> None:
    """Regeneration utility (never called by a test), then Prettier, which sets a JSON's layout.

    python -c "import tests.conftest, tests.test_e2e_panels_two_day_v1 as t; t.write_e2e_panels()"
    npx prettier --write tests/e2e/fixtures/panels_amzn_two_day.json
    tests/e2e/fixtures/panels_spy_two_day.json
    """
    for real in (AMZN, SPY):
        with tempfile.TemporaryDirectory() as folder:
            real.panels.write_text(
                json.dumps(build_e2e_panels(real, Path(folder)), indent=2) + "\n",
                encoding="utf-8",
            )


@SETS
def test_the_browser_tests_two_day_panels_are_the_producers_own(real, tmp_path):
    panels = build_e2e_panels(real, tmp_path)
    # every key and value; a float to 1e-9 relative (a sum over 13,000 contracts differs in its
    # last digit between Windows, where the file is written, and Linux)
    assert _same(json.loads(real.panels.read_text(encoding="utf-8")), panels), (
        "the browser tests' file drifted from the server; regenerate with write_e2e_panels()"
    )
    # what the set is for: a live screen, several expiries, a prior day compared
    gamma = ("strikes", "strikes_wider", "terrain", "surface", "surface_missing_expiry", "chain")
    assert {panels[name]["levels_state"] for name in gamma} == {"LIVE"}
    # the put/call ratios as Key Levels asks them: every expiry's, and each expiry's own
    terrain = panels["terrain"]
    assert (terrain["expirationDate"], terrain["pcr_text"]) == (
        None,
        decimals(terrain["pcr_all"], 2),
    )
    for expiry, changed in panels["terrain_expiry"].items():
        assert changed["expirationDate"] == expiry
        assert changed["pcr_text"] == decimals(terrain["pcr_by_expiry"][expiry], 2)
    # two expiries, each its own contracts
    second = panels["chain_second_expiry"]
    assert second["available"] is True
    assert second["expirationDate"] != panels["chain"]["expirationDate"]
    assert second["ladder"][0]["call"]["symbol"] != panels["chain"]["ladder"][0]["call"]["symbol"]
    assert panels["surface_missing_expiry"]["view"]["missing_expiry"] == MISSING_EXPIRY
    # a ticker held nothing for: no row and no level, each with the program's words for why
    assert (panels["strikes_none"]["today"], panels["levels_none"]["levels"]) == ([], [])
    assert panels["strikes_none"]["none_said"]
    assert panels["levels_none"]["none_said"] == push_levels.NO_LEVELS
    # the first day before the first option trade: rows, nothing compared and why, the 0 said
    first = panels["strikes_first_day"]
    assert first["today"] and first["levels_state"] == "LIVE"
    assert (first["migration"]["compared"], first["migration"]["migration_note"]) == (
        False,
        push_strikes.NO_PRIOR_DAY,
    )
    assert first["migration"]["volume_total"] == 0
    assert first["migration"]["volume_zero_text"] == push_strikes.ZERO_VOLUME
    none = panels["chain_missing_expiry"]
    assert (none["ladder"], none["none_said"]) == (
        [],
        f"chain unavailable — the chain lists no contracts for {MISSING_EXPIRY_TEXT}",
    )
    assert len(panels["surface"]["expirations"]) == len(real.captures[1]["rows"])
    assert panels["strikes"]["migration"]["compared"] is True
    # the strikes follow the expiry chosen; one not listed is said, never another's rows
    chosen = sent(real.captures[1]["rows"][1])
    assert panels["strikes_second_expiry"]["expirationDate"] == chosen
    assert panels["strikes_second_expiry"]["migration"]["compared"] is True
    assert panels["strikes_missing_expiry"] == {
        **panels["strikes_missing_expiry"],
        "available": False,
        "reason": f"the chain lists no contracts for {MISSING_EXPIRY_TEXT}",
    }
    assert "today" not in panels["strikes_missing_expiry"]
    # the price the page draws is the price row's (one producer): Schwab's last trade the panels
    # were made with; no panel carries a copy
    assert panels["price_row"]["LAST_PRICE"] == real.quote["content"]["LAST_PRICE"]
    assert "spot" not in panels["terrain"]
    # the regime as the screen says it, served beside it (AMZN's net GEX at the price is positive
    # that morning, SPY's negative)
    terrain = panels["terrain"]
    assert terrain["regime"] == {"AMZN": "POSITIVE_GAMMA", "SPY": "NEGATIVE_GAMMA"}[real.ticker]
    assert (
        terrain["regime_text"]
        == {
            "POSITIVE_GAMMA": "Positive gamma",
            "NEGATIVE_GAMMA": "Negative gamma",
        }[terrain["regime"]]
    )
    # the desk: Schwab's books at the price, zones and session levels built from its bars
    assert {book["book_status"] for book in panels["book"].values()} == {"ok"}
    assert panels["liquidity"]["zones"]
    assert panels["liquidity"]["no_zones_text"] is None  # a list with a zone has no words for none
    assert all(levels["levels"] for levels in panels["levels"].values())
    # each level says whether the liquidity map draws it as a reference line: the prior day's six
    # and the overnight's two, at every timeframe; the session's own levels and the terrain's
    # carried beside them are not (the page holds no list of families)
    prior_day = {"PDH", "PDL", "PDC", "PD_POC", "PD_VAH", "PD_VAL"}
    overnight = {"OVERNIGHT_HIGH", "OVERNIGHT_LOW"}
    for levels in panels["levels"].values():
        drawn = {row["id"] for row in levels["levels"] if row["reference_line"]}
        assert drawn == prior_day | overnight
        assert {row["family"] for row in levels["levels"] if not row["reference_line"]} == {
            "vwap",
            "opening_range",
            "value_area",
            "gamma",
        }
    # the expected move (operator 2026-12-15) reads the stream's closes of the straddle, and these
    # two days hold no stream of options: not shown, and why, never the chain's closes instead
    straddle = {"AMZN": "the 11/13/2026 265", "SPY": "the 11/12/2026 760"}[real.ticker]
    for levels in panels["levels"].values():
        assert not any(r["family"] == "expected_move" for r in levels["levels"])
        assert {a["family"]: a["reason"] for a in levels["families_absent"]}["expected_move"] == (
            f"{straddle} call and put are not both streamed: their closes are not held"
        )
    assert all(bars["bars"] for bars in panels["bars"].values()) and panels["bars_flow"]["bars"]
    # the zones are made of the published levels and the session's price levels, so they are
    # served with both marks: the levels' verdict (the one the strikes panel serves at that
    # instant) and the price-level snapshot's time and age (the levels panel's own)
    liquidity, levels = panels["liquidity"], panels["levels"]["1"]
    assert {k: liquidity[k] for k in VERDICT} == {k: panels["strikes"][k] for k in VERDICT}
    assert {k: liquidity[k] for k in STAMP} == {k: levels[k] for k in STAMP}
    assert liquidity["snapshot_time_ct"] is not None and liquidity["snapshot_age_text"] is not None
    # INDUCED: read LATER on with no chain, bar, trade or heartbeat since, the last values stand
    # (every zone, hold rate, level and distance as it was) and only their marks change: the
    # levels STALE with their age and why (their time stands) and the snapshot older by as much.
    # Whether the price is live is the price row's alone, which the page draws: no panel carries
    # a copy of it
    later = panels["later"]
    stale = {k: later["liquidity"][k] for k in VERDICT if k != "levels_time_ct"}
    assert (stale["levels_state"], stale["levels_age_text"]) == ("STALE", "10m")
    assert stale["levels_stale_reason"].startswith("levels are 600s old")
    assert later["liquidity"] == {
        **stale,
        "snapshot_age_text": later["levels"]["snapshot_age_text"],
        "snapshot_said": later["levels"]["snapshot_said"],  # the time with its new age
    }
    assert later["liquidity"]["snapshot_age_text"] != liquidity["snapshot_age_text"]
    copies = {"spot", "spot_text", "spot_time_ct", "spot_not_live_text", "spot_source"}
    copies |= {"spot_as_of_ts_utc", "levels_mark", "levels_mark_reason"}
    for name in ("levels", "terrain", "confluence", "chain"):
        body = levels if name == "levels" else panels[name]
        assert not copies & body.keys(), (name, copies & body.keys())
    assert later["levels"] == later["liquidity"]
    assert later["terrain"] == stale
    # the queue's crosses are the day's recorded ones, inside the timeframe's window
    recorded = {f"x{row['cross_id']}" for row in real.desk["crosses"]}
    for queue in panels["desk"].values():
        crossed = {
            item["item_key"] for item in queue["items"] if item["item_source"] == "level_crosses"
        }
        assert crossed and crossed <= recorded
    # every marker of the full charts has a bar; the newest hour's chart leaves the older out
    assert {queue["markers_off_chart"] for queue in panels["desk"].values()} == {0}
    first = panels["bars_newest_hour"]["bars"][0]["t"]
    marked = [it for it in panels["desk_newest_hour"]["items"] if it.get("marker")]
    off = [it for it in marked if it["ts"] < first]
    assert panels["desk_newest_hour"]["markers_off_chart"] == len(off) > 0
