"""Level crosses: found at the live price on each streamed equity quote, stored, read back.

Found by server._on_stream_tick, calc.terrain_read.crossed; stored by EdDB.record_level_crosses;
read back by get_recent_crosses.

Real data: SPY's 2026-10-22 close capture published at the price Schwab sent in it (764.04), then
SPY's LEVELONE_EQUITIES prints after it, in the order the daemon received them: 764.00 at
16:33:27 ET, 773.1269 at 16:39:03 and 764.27 at 18:00 (tests/real_chains.py).
"""

from __future__ import annotations

import asyncio
import gc
import json
import sqlite3
import threading
import warnings
from contextlib import closing
from dataclasses import asdict, fields, replace
from datetime import datetime
from pathlib import Path

import pytest

import live_market_plane as lmp
import live_price_rows
import server
import time_et
from app.market_data.schwab.streaming import capture
from app.options.order_flow import streaming as ofs
from calc.terrain_read import CROSSED_DOWN, CROSSED_UP, LEVEL_AT, crossed
from db import EdDB, LevelCrossEvent, StoredCross
from option_contract import read_chain
from push import confluence as push_confluence
from push import levels as push_levels
from push import strikes as push_strikes
from push import surface as push_surface
from push import terrain as push_terrain
from state import cross_store, level_store
from stream_spine import (
    CAPTURE_HELD,
    CAPTURE_REFUSED,
    CAPTURE_STORED,
    CaptureWriter,
    HealthRegistry,
    MessageBus,
    StoredFirst,
    cross_ids,
)
from tests.conftest import MARKETS_ANSWERS
from tests.feed_live_helper import (
    RTH_INSTANT,
    clock_from,
    daemon_status,
    levels_of,
    mark_feed_down,
    mark_feed_live,
    publish_capture,
    recorder,
    stored_crosses,
)
from tests.page_on_socket import pages
from tests.real_chains import (
    SPY_AFTER_HOURS_PRINT,
    SPY_CLOSE,
    SPY_FULL,
    SPY_PRINT_A_STRIKE_AWAY,
    SPY_PRINT_ON_A_STRIKE,
)
from tests.shared_helpers import decimals, expiration_of
from tests.test_data_path_capture_whole_v1 import _running, _until_counted
from tests.test_data_path_writer_failures_v1 import _as_before_the_changes
from time_et import ET, age_text, ct_label

#: SPY's 2026-10-22 expiry, as Schwab's expirationDate sent it in the close capture
OCT22 = expiration_of(SPY_CLOSE.chain, "2026-10-22")

ON_A_STRIKE = SPY_PRINT_ON_A_STRIKE["content"]["LAST_PRICE"]
STRIKE_AWAY = SPY_PRINT_A_STRIKE_AWAY["content"]["LAST_PRICE"]
AFTER_HOURS = SPY_AFTER_HOURS_PRINT["content"]["LAST_PRICE"]
#: the watched levels between 764.00 and 773.1269: the largest call gamma strike and the largest
#: total gamma strike, both 765 (the largest put gamma strike is at 764.00 itself). The close
#: capture holds only the 2026-10-22 expiry, settled at that close: no time left, so no gamma
#: curve and no flip (operator 2026-11-15: no floor of ours on the time left; a value not known
#: is "-")
BETWEEN = {"Gamma Call", "Gamma Total"}


def _cross(name: str = "Gamma Call", value: float | None = 765.0) -> LevelCrossEvent:
    """Return SPY's cross of the level `name` at `value`, up, at the print a strike away."""
    return LevelCrossEvent(
        ticker="SPY",
        ts_utc=SPY_PRINT_A_STRIKE_AWAY["ts_recv"],
        level_name=name,
        level_value=value,
        direction=CROSSED_UP,
        LAST_PRICE=STRIKE_AWAY,
    )


@pytest.fixture(autouse=True)
def _the_recorder():
    """Bind the daemon's Recorder as capture.run does: the console stores each cross through it."""
    recorder(server.get_db().db_path)
    yield
    ofs.bind_daemon(None)


def _publish_close(tk: str = "SPY", now: float | None = None) -> dict:
    """Publish SPY's 2026-10-22 close, and the daemon's heartbeat holding `tk` stamped `now`.

    `now` is the wall clock when not given.
    """
    held = SPY_CLOSE
    publish_capture(
        tk, held.chain, held.now.timestamp(), held.spot, held.now.date().isoformat(), held.now
    )
    mark_feed_live(tk, now=now)
    published = levels_of(tk).served()
    return {name: published[k] for k, name in server.CROSS_LEVELS}


def _stored(tk: str) -> list:
    return server.get_db().get_recent_crosses(tk, within_sec=cross_store.CROSSES_HELD_SEC)


def _print(msg: dict, tk: str = "SPY") -> list:
    """Take one SPY LEVELONE_EQUITIES message as the daemon received it into its plane.

    The quote's tick reaches the console, and the reprice it queues runs at the print's receive
    time, as the pricing job runs one at its own instant. Returns the crosses it stored (on the
    pricing thread).
    """
    lmp.record_from_level_one_equity(tk, msg["content"], received_ts=msg["ts_recv"])
    before = {c.cross_id for c in _stored(tk)}
    gate = threading.Event()
    server.chain_pricing.submit(gate.wait, 10)  # the queued reprice waits to be taken here
    try:
        server._on_stream_tick(tk)
        with server._chains_waiting_lock:
            job = server._chains_waiting.pop(tk, None)
    finally:
        gate.set()
    at = datetime.fromtimestamp(msg["ts_recv"], ET)
    if job is not None:
        server.chain_pricing.submit(server._price_chain, tk, *job, at).result()
    server.chain_pricing.submit(lambda: None).result()
    return [c for c in _stored(tk) if c.cross_id not in before]


def _forget(tk: str = "SPY") -> None:
    with level_store._lock:
        level_store._levels.pop(tk, None)
    with cross_store._lock:
        cross_store._crosses.pop(tk, None)
    server._last_tick_spot.pop(tk, None)
    lmp._by_ticker.pop(tk, None)
    lmp.record_feed_heartbeat(daemon_status(RTH_INSTANT, schwab_socket_open=True))
    mark_feed_down()


def _named(rows: list) -> dict:
    return {c.level_name: (c.direction, c.level_value, c.LAST_PRICE) for c in rows}


def test_each_cross_is_found_at_the_live_price_in_the_order_schwab_sent_the_prints():
    """The levels are the close capture's, published at 764.04.

    The 16:33 print (764.00), the ticker's first, is the price the next is checked from and
    crosses nothing; from it, the put wall (764) is left, not crossed.
    The 16:39 print (773.1269) crosses upward each level between the two prints; the 18:00
    print (764.27) crosses each of them back down, a reversal stored at once. No chain was
    published in between.
    """
    _forget()
    levels = _publish_close()
    try:
        at_strike = _print(SPY_PRINT_ON_A_STRIKE)
        up = _print(SPY_PRINT_A_STRIKE_AWAY)
        down = _print(SPY_AFTER_HOURS_PRINT)
        with cross_store._lock:
            held = list(cross_store._crosses["SPY"])
    finally:
        _forget()
    assert {
        n for n, v in levels.items() if v is not None and ON_A_STRIKE < v <= STRIKE_AWAY
    } == BETWEEN
    assert at_strike == []
    assert _named(up) == {n: (CROSSED_UP, levels[n], STRIKE_AWAY) for n in BETWEEN}
    assert _named(down) == {n: (CROSSED_DOWN, levels[n], AFTER_HOURS) for n in BETWEEN}
    # each stored cross is held for the live readers, newest last
    stored = up + down
    assert sorted(c.cross_id for c in held[-len(stored) :]) == sorted(c.cross_id for c in stored)


def test_only_the_four_watched_levels_are_crossed_each_under_its_listed_name():
    """A cross is recorded for the gamma flip, the two walls and the largest gamma strike alone.

    Operator 2026-11-13: "if we have all kinds of levels and we consider all levels important
    then no level is really important". On SPY's published close the price is run through every
    option level the program lists: the four watched ones are crossed under the name the one
    list gives them, and no other level (the net gamma peaks, max pain, the delta and charm
    walls, the key delta strike) names a cross. The levels are SPY's whole chain, every expiry,
    priced mid-session (2026-11-09 11:06 ET), where every level has a value.
    """
    _forget()
    levels = _publish_close()
    try:
        server._publish_levels(
            "SPY",
            read_chain(SPY_FULL.chain),
            SPY_FULL.now.timestamp(),
            chain_spot=(SPY_FULL.spot, SPY_FULL.now.timestamp()),
            now=SPY_FULL.now,
        )
        snap = levels_of("SPY").snap
    finally:
        _forget()
    named = dict(server.OPTION_LEVELS)
    watched = ("gamma_flip", "call_wall", "put_wall", "absolute_gamma_strike")
    assert set(levels) == {named[k] for k in watched} == {n for _k, n in server.CROSS_LEVELS}
    for key in watched:
        level, name = getattr(snap, key), named[key]
        assert level is not None, key
        assert (level, name, CROSSED_UP) in server._level_crosses_at(snap, level - 0.5, level + 0.5)
        assert (level, name, CROSSED_DOWN) in server._level_crosses_at(
            snap, level + 0.5, level - 0.5
        )
    for key in ("lvp", "hvp", "max_pain", "call_delta_wall", "put_delta_wall", "key_delta_strike"):
        level = getattr(snap, key)
        assert level is not None, key
        crossed_names = {
            n for _v, n, _s in server._level_crosses_at(snap, level - 0.01, level + 0.01)
        }
        assert crossed_names <= {named[k] for k in watched if getattr(snap, k) == level}, key


def test_a_level_crossed_again_is_stored_again():
    """Induced condition: the price returns to 764.00 and rises to 773.1269 a second time.

    The two real prints are sent again, at their own receive times. Every cross is stored as it
    happens: each level between them is crossed up, down and up again, three stored rows. The
    ticker ZZAGAIN carries SPY's chain and prints, so no other test's SPY rows count.
    """
    tk = "ZZAGAIN"
    _forget(tk)
    _publish_close(tk)
    try:
        _print(SPY_PRINT_ON_A_STRIKE, tk)
        first = _print(SPY_PRINT_A_STRIKE_AWAY, tk)
        back = _print(SPY_PRINT_ON_A_STRIKE, tk)
        again = _print(SPY_PRINT_A_STRIKE_AWAY, tk)
        with cross_store._lock:
            held = {c.cross_id for c in cross_store._crosses[tk]}
    finally:
        _forget(tk)
    assert set(_named(first)) == BETWEEN
    assert set(_named(back)) >= BETWEEN
    assert {c.direction for c in back} == {CROSSED_DOWN}
    assert _named(again) == _named(first)
    ids = [c.cross_id for c in first + back + again]
    assert len(set(ids)) == len(ids) and set(ids) <= held


def test_the_first_cross_of_a_ticker_whose_crosses_are_not_yet_read_is_held_once():
    """A ticker the console's start did not read (put on the watchlist after it) at its first cross.

    Its crosses are read at that cross (cross_store), from the database, which holds the price's
    crosses already (stored first): each cross is held once, as stored. The ticker ZZFIRST
    carries SPY's chain and prints.
    """
    tk = "ZZFIRST"
    _forget(tk)
    _publish_close(tk)
    try:
        _print(SPY_PRINT_ON_A_STRIKE, tk)
        up = _print(SPY_PRINT_A_STRIKE_AWAY, tk)
        with cross_store._lock:
            held = sorted(c.cross_id for c in cross_store._crosses[tk])
    finally:
        _forget(tk)
    assert set(_named(up)) == BETWEEN
    assert held == sorted(c.cross_id for c in _stored(tk)), "each stored cross, held once"


@pytest.mark.parametrize(
    ("tk", "refused"), [("ZZHELD", False), ("ZZREFUSED", True)], ids=["committed", "refused"]
)
def test_crosses_the_recorder_answers_after_the_wait_reach_the_screen_or_are_logged(
    tk, refused, caplog
):
    """A price's crosses the Recorder holds past the pricing thread's wait, then answers.

    INDUCED CONDITION: another connection holds the database's write lock past the wait
    (server.CROSS_WAIT_SEC), as a backup or a second writer would; for `refused` it also adds a
    trigger refusing the ticker's crosses before it lets go. The 16:39 print (773.1269) crosses
    Gamma Call and Gamma Total up from the 16:33 print: the Recorder holds the price's crosses,
    and the console logs them and holds none. Once the lock is released the Recorder answers,
    and the daemon's next beat (restamp_off_the_loop, on the pricing thread) takes the answer:
    committed, the crosses are held for the live readers (cross_store, the desk's one reader),
    each once, with the cross_id the Recorder stored; refused, none is stored or held. Each is
    logged. Without that beat committed crosses stayed off the screen until a restart read the
    database. The tickers carry SPY's chain and prints, so no other test's SPY rows count.
    """
    db = server.get_db().db_path
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    daemon.writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.05)
    _forget(tk)
    levels = _publish_close(tk)
    found = server._level_crosses_at(levels_of(tk).snap, ON_A_STRIKE, STRIKE_AWAY)
    cross_store.load([tk])  # as the console's start loads the watchlist's
    ofs.bind_daemon(daemon)  # as capture.run binds it

    def console(writer: CaptureWriter) -> tuple[list, list]:
        _print(SPY_PRINT_ON_A_STRIKE, tk)
        with closing(sqlite3.connect(db)) as other:
            other.execute("BEGIN EXCLUSIVE")
            _print(SPY_PRINT_A_STRIKE_AWAY, tk)  # the pricing thread's wait ends: held
            server.restamp_off_the_loop()  # a beat while the Recorder still holds them
            server.chain_pricing.submit(int).result(10)
            while_held = cross_store.merged_since(tk, 0.0)
            if refused:
                other.execute(
                    f"CREATE TRIGGER refuse_{tk} BEFORE INSERT ON level_crosses "
                    f"WHEN NEW.ticker = '{tk}' BEGIN SELECT RAISE(ABORT, 'refused'); END"
                )
            other.commit()
        _until_counted(writer, "failures" if refused else "rows_written")
        server.restamp_off_the_loop()  # the daemon's next beat
        server.chain_pricing.submit(int).result(10)
        return while_held, cross_store.merged_since(tk, 0.0)

    try:
        while_held, shown = asyncio.run(_running(daemon.writer, console))
        with cross_store._lock:
            held = sorted(cross_store._crosses[tk], key=lambda c: c.cross_id)
    finally:
        _forget(tk)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(f"DROP TRIGGER IF EXISTS refuse_{tk}")
    stored = sorted(_stored(tk), key=lambda c: c.cross_id)
    assert {n for _v, n, _s in found} == BETWEEN
    assert while_held == [], "held by the Recorder: none on the screen yet"
    if refused:
        assert stored == held == shown == [], "refused: none stored, none held"
    else:
        assert len(stored) == len(BETWEEN) and held == stored, "each committed cross, held once"
        assert {
            (n, e.cross.direction, e.cross.level_value) for e in shown for n in e.level_names
        } == {(n, CROSSED_UP, levels[n]) for n in BETWEEN}
    said = f"level crosses of {tk} at {STRIKE_AWAY}"
    answer = "refused" if refused else "stored"
    assert [r.getMessage() for r in caplog.records if said in r.getMessage()] == [
        f"{said} not committed by the Recorder in {server.CROSS_WAIT_SEC:g} s: kept until it "
        f"answers, shown once it commits them: {found}",
        f"{said} {answer} by the Recorder after their wait: {found}",
    ]


def test_a_price_whose_crosses_the_recorder_raises_on_is_logged_with_its_error(caplog):
    """The pricing thread's job for a price's crosses never ends on an error unseen.

    INDUCED CONDITIONS: the Recorder's thread is not running (before its start, or after its
    stop), so it writes the crosses at once on a connection of its own, and another connection
    holds the database's write lock: the store raises the database's refusal on the pricing
    thread. The job's error is logged with its traceback. The ticker ZZRAISES carries SPY's chain
    and prints.
    """
    tk = "ZZRAISES"
    db = server.get_db().db_path
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    daemon.writer = CaptureWriter(db, timeout_sec=0.05)
    _forget(tk)
    _publish_close(tk)
    ofs.bind_daemon(daemon)  # as capture.run binds it
    try:
        _print(SPY_PRINT_ON_A_STRIKE, tk)
        with closing(sqlite3.connect(db)) as other:
            other.execute("BEGIN EXCLUSIVE")
            _print(SPY_PRINT_A_STRIKE_AWAY, tk)
            other.commit()
    finally:
        _forget(tk)
    failed = [r for r in caplog.records if r.name == server.log.name and r.exc_info]
    assert [(r.getMessage(), r.exc_info[0]) for r in failed] == [
        ("a job of the pricing thread failed: database is locked", sqlite3.OperationalError)
    ]


@pytest.mark.parametrize(
    ("tk", "recorder_runs"),
    [("ZZNOREC", False), ("ZZREFUSE", True)],
    ids=["no Recorder runs", "refused in its wait"],
)
def test_crosses_no_recorder_stores_are_logged_and_none_held(tk, recorder_runs, caplog):
    """A price's crosses with no Recorder to store them, or refused by it within the wait.

    INDUCED CONDITIONS: the daemon not bound (the console before the daemon's start), or a
    trigger refusing the ticker's crosses, as a full or damaged database refuses a write. Each is
    logged with the crosses, and none is held: a cross is held only once it is stored. The
    tickers carry SPY's chain and prints.
    """
    db = server.get_db().db_path
    _forget(tk)
    _publish_close(tk)
    if recorder_runs:
        CaptureWriter(db)  # the database as the Recorder makes it at its start
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                f"CREATE TRIGGER refuse_{tk} BEFORE INSERT ON level_crosses "
                f"WHEN NEW.ticker = '{tk}' BEGIN SELECT RAISE(ABORT, 'refused'); END"
            )
    else:
        ofs.bind_daemon(None)
    try:
        _print(SPY_PRINT_ON_A_STRIKE, tk)
        _print(SPY_PRINT_A_STRIKE_AWAY, tk)
        held = cross_store.merged_since(tk, 0.0)
    finally:
        _forget(tk)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(f"DROP TRIGGER IF EXISTS refuse_{tk}")
    said = f"level crosses of {tk} at {STRIKE_AWAY} not stored"
    why = f" ({CAPTURE_REFUSED}): " if recorder_runs else ": no Recorder runs"
    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith(said)]
    assert [m.startswith(said + why) for m in logged] == [True]
    assert (held, _stored(tk)) == ([], [])


def test_a_price_that_reaches_a_level_crosses_it_and_one_that_leaves_it_does_not():
    """The call wall 765 and the put wall 764 of the close capture, between the three prints."""
    assert crossed(765.0, ON_A_STRIKE, STRIKE_AWAY) == CROSSED_UP
    assert crossed(765.0, STRIKE_AWAY, AFTER_HOURS) == CROSSED_DOWN
    assert crossed(764.0, ON_A_STRIKE, STRIKE_AWAY) is None  # it was at the wall, then left it
    assert (
        crossed(764.0, None, ON_A_STRIKE) is None
        and crossed(None, ON_A_STRIKE, STRIKE_AWAY) is None
    )


def test_the_levels_side_of_a_print_on_a_level_is_at():
    """The levels at the 16:33 print (764.00): the put wall 764 is AT the price, exactly."""
    _forget()
    _publish_close()
    lmp.record_from_level_one_equity(
        "SPY", SPY_PRINT_ON_A_STRIKE["content"], received_ts=SPY_PRINT_ON_A_STRIKE["ts_recv"]
    )
    try:
        body = push_levels.levels_payload("SPY", "1", SPY_CLOSE.now)
    finally:
        _forget()
    put = next(r for r in body["levels"] if r["id"] == "put_wall")
    assert (put["key_level_price"], put["distance"], put["side"]) == (ON_A_STRIKE, 0.0, LEVEL_AT)


def test_relations_from_a_stopped_price_stand_marked_not_live_with_its_time_and_age():
    """The 16:39 print (773.1269) is past the call wall.

    While the feed delivers it, the wall's state and each level's distance are live. When the
    daemon's connection ends, they stand, and the price they are from is marked not live, with
    the print's trade time and its age (AGENTS rule 5), by the price row alone (one producer,
    which the page draws beside them): no panel carries a copy of the price or its mark. Judged
    from the print's receipt on, in that After-Hours session.
    """
    msg = SPY_PRINT_A_STRIKE_AWAY
    clock = clock_from(msg["ts_recv"])
    _forget()
    _publish_close(now=clock())
    lmp.record_from_level_one_equity("SPY", msg["content"], received_ts=msg["ts_recv"])
    traded = live_price_rows.price_row("SPY", clock())["TRADE_TIME_MILLIS"]
    assert traded is not None, "the print carries its trade time"
    trade_ts = traded / 1000
    try:
        live = push_terrain.terrain("SPY", clock())
        live_row = live_price_rows.price_row("SPY", clock())
        mark_feed_down()
        at = clock()
        down = push_terrain.terrain("SPY", at)
        down_row = live_price_rows.price_row("SPY", at)
        levels = push_levels.levels_payload("SPY", "1", datetime.fromtimestamp(at, ET))
        # the matrix of the 2026-10-22 expiry, read that evening (the 18:00 print's instant)
        matrix = push_confluence.confluence_payload(
            "SPY", OCT22, datetime.fromtimestamp(SPY_AFTER_HOURS_PRINT["ts_recv"], ET)
        )
    finally:
        _forget()
    assert live["levels_state"] == down["levels_state"] == "CLOSE"  # the levels' own verdict
    # the price's mark is the price row's: live while the feed delivers it, then not live with
    # the print's trade time and its age at that moment
    assert live_row["feed_live"] is True and down_row["feed_live"] is False
    assert down_row["LAST_PRICE"] == live_row["LAST_PRICE"] == STRIKE_AWAY
    assert down_row["TRADE_TIME_MILLIS_text"] == ct_label(trade_ts)
    assert at > trade_ts and down_row["trade_age_text"] == age_text(at - trade_ts)
    copies = {"spot_text", "spot_time_ct", "spot_not_live_text"}
    for body in (live, down, levels, matrix):
        assert not copies & body.keys(), copies & body.keys()
    assert live["call_wall_lean"] == down["call_wall_lean"] == "BREACHED — spot above"
    call = next(r for r in levels["levels"] if r["id"] == "call_wall")
    assert call["from_spot_text"] == f"{decimals(STRIKE_AWAY - 765.0, 2)} below spot"


def test_a_page_whose_price_has_stopped_is_told_each_minute_to_read_its_levels_again():
    """Each not-live age keeps counting.

    SPY's levels are its close values (its chain fetched after its own 16:15 option close:
    CLOSE), so while its last price (the 16:39 print) is live a page open on SPY is told by the
    levels loop's minute (server.refresh_not_live_pages) to read its levels again, and once the
    daemon's connection ends too, every minute. Judged from the print's receipt on, in that
    After-Hours session.
    """
    msg = SPY_PRINT_A_STRIKE_AWAY
    clock = clock_from(msg["ts_recv"])
    _forget()
    _publish_close(now=clock())
    lmp.record_from_level_one_equity("SPY", msg["content"], received_ts=msg["ts_recv"])

    seen = []
    try:
        with pages() as served:
            page = served.open("SPY", "levels")
            for down in (False, True, True):
                if down:
                    mark_feed_down()
                server.refresh_not_live_pages(clock())
                seen.append(served.told(page, 0.3))
    finally:
        _forget()
    assert seen == [{"levels"}, {"levels"}, {"levels"}]


#: the answers the browser tests render, each kept equal to the route's own (stopped_price_answers)
STOPPED_FIXTURES = {
    "levels": "real_spy_levels_at_a_stopped_price_2026_10_22.json",
    "confluence": "real_spy_confluence_at_a_stopped_price_2026_10_22.json",
    "terrain": "real_spy_terrain_at_a_stopped_price_2026_10_22.json",
    "strikes": "real_spy_strikes_at_a_stopped_price_2026_10_22.json",
    "surface": "real_spy_gamma_surface_at_a_stopped_price_2026_10_22.json",
    "strikes_next_close": "real_spy_strikes_after_the_next_close_2026_10_23.json",
    "surface_next_close": "real_spy_gamma_surface_after_the_next_close_2026_10_23.json",
}
#: the answers computed from the live price, which carry no copy of it or of its mark (the price
#: row's, one producer)
PRICE_MARKED = ("levels", "confluence", "terrain")


def stopped_price_answers() -> dict:
    """Return the answers the browser tests render (STOPPED_FIXTURES), as the real code serves them.

    The levels, confluence (the 2026-10-22 expiry), terrain and strikes panels
    and the heatmap's surface as the real code serves them on SPY's 2026-10-22 close
    publication with SPY's 16:39 print (773.1269) as the last price and the daemon's connection
    ended, read at the 18:00 print's instant; and the strikes panel and the
    surface on that same publication after the next day's 16:15 option
    close (2026-10-23 16:30 ET), no chain fetched since.
    """
    _forget()
    _publish_close()
    msg = SPY_PRINT_A_STRIKE_AWAY
    lmp.record_feed_heartbeat(
        daemon_status(
            msg["ts_recv"], schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": ["SPY"]}
        )
    )
    lmp.record_from_level_one_equity("SPY", msg["content"], received_ts=msg["ts_recv"])
    mark_feed_down()
    at = datetime.fromtimestamp(SPY_AFTER_HOURS_PRINT["ts_recv"], ET)
    try:
        next_close = datetime(2026, 10, 23, 16, 30, tzinfo=ET)
        surface = push_surface.gamma_surface_payload(
            "SPY", "auto", None, 0, None, None, at, requested=False
        )
        surface.pop("surface_seq")  # the publication's revision, drawn from the wall clock
        surface_next_close = push_surface.gamma_surface_payload(
            "SPY", "auto", None, 0, None, None, next_close, requested=False
        )
        surface_next_close.pop("surface_seq")
        bodies = {
            "levels": push_levels.levels_payload("SPY", "1", at),
            "confluence": push_confluence.confluence_payload("SPY", OCT22, at),
            "terrain": push_terrain.terrain("SPY", at.timestamp()),
            "strikes": push_strikes.terrain_strikes_payload(
                "SPY", "auto", None, 0, None, at.timestamp()
            ),
            "surface": surface,
            "strikes_next_close": push_strikes.terrain_strikes_payload(
                "SPY", "auto", None, 0, None, next_close.timestamp()
            ),
            "surface_next_close": surface_next_close,
        }
    finally:
        _forget()
    return json.loads(json.dumps(bodies))


def write_stopped_e2e_fixtures() -> None:
    """Regeneration utility (never called by a test).

    Schwab's /markets answers held as the tests hold them (tests/conftest.py, imported first for
    the tests' environment), then each route's answer written to its browser fixture
    (STOPPED_FIXTURES):
    python -c "import tests.conftest, tests.test_level_crosses_wire as t
    t.write_stopped_e2e_fixtures()"
    """
    for a in json.loads(MARKETS_ANSWERS.read_text(encoding="utf-8"))["answers"].values():
        if a["status"] == 200:
            time_et.record_markets(json.loads(a["body"]))
    served = stopped_price_answers()
    for route, name in STOPPED_FIXTURES.items():
        text = json.dumps(served[route], indent=1, sort_keys=True).replace("\n", "\r\n")
        (Path(__file__).parent / "fixtures" / name).write_bytes(text.encode("utf-8"))


def test_the_stopped_price_answers_the_browser_renders_are_the_routes_own():
    """The browser tests' answers are these routes', on captured data: kept equal to them.

    SPY's chain was fetched at 16:17 ET, after its own 16:15 option close, so at 18:00 its
    levels are the close values: CLOSE on every route. The next day after its close, with no
    chain fetched since, they are STALE.
    """
    served = stopped_price_answers()
    for route, name in STOPPED_FIXTURES.items():
        fx = json.loads((Path(__file__).parent / "fixtures" / name).read_text(encoding="utf-8"))
        # what differs, by key, with both values: pytest's whole-dict diff reorders and truncates
        assert fx == served[route], (
            route,
            {
                k: (
                    fx[k] if k in fx else "absent",
                    served[route][k] if k in served[route] else "absent",
                )
                for k in fx.keys() | served[route].keys()
                if k not in fx or k not in served[route] or fx[k] != served[route][k]
            },
        )
    for route in PRICE_MARKED:
        copies = {"spot", "spot_text", "spot_time_ct", "spot_not_live_text", "spot_source"}
        assert not copies & served[route].keys(), (route, copies & served[route].keys())
    assert (served["terrain"]["levels_state"], "levels_mark" in served["terrain"]) == (
        "CLOSE",
        False,
    )
    for route in ("levels", "strikes", "surface"):
        assert served[route]["levels_state"] == "CLOSE", route
    assert served["surface"]["available"] is True
    for route in ("strikes_next_close", "surface_next_close"):
        assert (served[route]["levels_state"], served[route]["levels_stale_reason"]) == (
            "STALE",
            "this ticker's options are closed and its levels were not current at the close",
        ), route


def test_a_stored_cross_is_the_row_read_back(tmp_path: Path) -> None:
    writer = CaptureWriter(tmp_path / "level_crosses.db")
    edb = EdDB(tmp_path / "level_crosses.db")
    stored = stored_crosses(writer, [_cross()])
    assert [(c.level_name, c.level_value, c.direction, c.LAST_PRICE) for c in stored] == [
        ("Gamma Call", 765.0, CROSSED_UP, STRIKE_AWAY)
    ]
    # a cross recorded live and the same cross loaded at startup are the same row, cross_id included
    assert edb.get_recent_crosses("SPY", within_sec=cross_store.CROSSES_HELD_SEC) == stored


def test_before_the_recorders_first_start_no_cross_is_stored(tmp_path: Path) -> None:
    """No database yet, then a database the Recorder has not made level_crosses in: no cross."""
    edb = EdDB(tmp_path / "level_crosses.db")
    assert edb.get_recent_crosses("SPY", within_sec=cross_store.CROSSES_HELD_SEC) == []
    with closing(sqlite3.connect(tmp_path / "level_crosses.db")) as conn:
        conn.execute("CREATE TABLE stream_write_failures (refused_topic TEXT)")
    assert edb.get_recent_crosses("SPY", within_sec=cross_store.CROSSES_HELD_SEC) == []


def test_the_database_closes_every_connection_it_opens(tmp_path: Path) -> None:
    """Storing a cross through the Recorder and reading it back leave no connection open.

    A sqlite3 connection used as a context manager commits or rolls back and stays open (Python's
    sqlite3 documentation); one left open warns when it is freed, and on Windows holds the file.
    """
    gc.collect()  # what earlier tests left is freed before this test watches
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        writer = CaptureWriter(tmp_path / "level_crosses.db")
        edb = EdDB(tmp_path / "level_crosses.db")
        stored_crosses(writer, [_cross()])
        assert len(edb.get_recent_crosses("SPY", within_sec=cross_store.CROSSES_HELD_SEC)) == 1
        gc.collect()
    assert [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)] == []
    (tmp_path / "level_crosses.db").unlink()  # Windows refuses this while a connection holds it


def test_the_console_reads_the_crosses_and_a_write_through_it_fails(tmp_path: Path) -> None:
    """The Recorder is the database's one writer (P2-DB5): the console's EdDB opens read-only.

    A cross the Recorder stored is read back through it; a write through its connection is
    refused by SQLite itself (mode=ro), and the row stands.
    """
    stored = stored_crosses(CaptureWriter(tmp_path / "level_crosses.db"), [_cross()])
    edb = EdDB(tmp_path / "level_crosses.db")
    with closing(edb._connect()) as conn, pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("DELETE FROM level_crosses")
    assert edb.get_recent_crosses("SPY", within_sec=cross_store.CROSSES_HELD_SEC) == stored


def test_the_crosses_of_one_price_are_stored_together_or_not_at_all(tmp_path: Path) -> None:
    """Induced condition: the second of the 16:39 print's crosses is refused.

    It is a level value the table does not take. Neither is stored: the Recorder keeps the
    price's message as sent with its error (stream_write_failures) and tells the caller it was
    refused, which logs it and holds neither, so the crosses table and the console's memory stay
    the same.
    """
    writer = CaptureWriter(tmp_path / "level_crosses.db")
    edb = EdDB(tmp_path / "level_crosses.db")
    sent = [asdict(_cross()), asdict(_cross("Gamma Flip", None))]
    msg = {"ticker": "SPY", "ts_utc": SPY_PRINT_A_STRIKE_AWAY["ts_recv"], "crosses": sent}
    told = writer.store_crosses(msg)
    assert (told.outcome(10.0), cross_ids(told)) == (CAPTURE_REFUSED, ())
    assert edb.get_recent_crosses("SPY", within_sec=cross_store.CROSSES_HELD_SEC) == []
    with closing(sqlite3.connect(tmp_path / "level_crosses.db")) as conn:
        (kept,) = conn.execute(
            "SELECT refused_topic, write_error FROM stream_write_failures"
        ).fetchall()
    assert kept[0] == "cross.SPY" and kept[1].startswith("IntegrityError")


def test_a_prices_crosses_are_stored_with_the_recorders_batch_and_never_before_it(
    tmp_path: Path,
) -> None:
    """While the Recorder says the crosses are held, the database holds none of them.

    INDUCED CONDITION: the writer's batch is 60 s (an input; production's is 0.25 s), so the
    16:39 print's cross, the batch's first write, waits in the open batch past the pricing
    thread's wait. Read through the console's database then, none is stored; the stop commits
    the batch, and the cross is stored once, the row the Recorder names.
    """
    db = tmp_path / "level_crosses.db"
    writer = CaptureWriter(db, batch_sec=60.0)
    edb = EdDB(db)
    msg = {
        "ticker": "SPY",
        "ts_utc": SPY_PRINT_A_STRIKE_AWAY["ts_recv"],
        "crosses": [asdict(_cross())],
    }

    def store(w: CaptureWriter) -> tuple[StoredFirst, str, list[StoredCross]]:
        told = w.store_crosses(msg)
        held = told.outcome(0.5)
        return told, held, edb.get_recent_crosses("SPY", within_sec=cross_store.CROSSES_HELD_SEC)

    told, outcome, during = asyncio.run(_running(writer, store))
    assert (outcome, during) == (CAPTURE_HELD, [])
    assert told.outcome() == CAPTURE_STORED
    stored = edb.get_recent_crosses("SPY", within_sec=cross_store.CROSSES_HELD_SEC)
    assert [c.cross_id for c in stored] == list(cross_ids(told)) and len(stored) == 1


def test_a_recorded_zone_is_kept_and_a_cross_written_now_leaves_the_retired_columns_empty(
    tmp_path: Path,
) -> None:
    """The retired columns keep their history; a cross written now writes none of them.

    The operator's decisions (messages 58 and 59): zone_before, zone_after and timeframe are
    retired, the crosses recorded with them keep them. A database holding the last real cross
    recorded with a zone (SPY's, 2026-09-25 17:25:31 ET, cross_id 14312, timeframe "1m",
    tests/fixtures/real_spy_level_crosses.json), as the database holds it, takes the 16:39 print's
    cross through the Recorder: the recorded row is unchanged, and the new row's retired columns
    are empty.
    """
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "real_spy_level_crosses.json").read_text(
            encoding="utf-8"
        )
    )["rows"]
    recorded = {k: v for k, v in rows[0].items() if k != "created_at"}
    assert (recorded["cross_id"], recorded["zone_after"], recorded["timeframe"]) == (
        14312,
        "pin_bear",
        "1m",
    )
    db = tmp_path / "level_crosses.db"
    asyncio.run(_running(CaptureWriter(db), CaptureWriter.status))  # the Recorder makes its db
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO level_crosses(cross_id, ticker, ts_utc, ts_et, level_name, level_value, "
            "direction, LAST_PRICE, zone_before, zone_after, timeframe) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            list(recorded.values()),
        )
    writer = CaptureWriter(db)
    msg = {
        "ticker": "SPY",
        "ts_utc": SPY_PRINT_A_STRIKE_AWAY["ts_recv"],
        "crosses": [asdict(_cross())],
    }
    told = asyncio.run(_running(writer, lambda w: w.store_crosses(msg)))
    assert told.outcome() == CAPTURE_STORED
    (new_id,) = cross_ids(told)
    with closing(sqlite3.connect(db)) as conn:
        ids = [r[0] for r in conn.execute("SELECT cross_id FROM level_crosses ORDER BY cross_id")]
        kept = conn.execute("SELECT * FROM level_crosses WHERE cross_id = ?", (14312,)).fetchone()
        written = conn.execute(
            "SELECT ts_et, zone_before, zone_after, timeframe FROM level_crosses "
            "WHERE cross_id = ?",
            (new_id,),
        ).fetchone()
    assert kept == tuple(recorded.values())
    assert written == (None, None, None, None)
    assert ids == [14312, new_id]


#: production's crosses id sequence on 2026-12-08 (data/ed.db's sqlite_sequence, read-only)
_PRODUCTION_CROSS_SEQ = 74013


def _old_database_with_recorded_crosses(db: Path) -> list[tuple[object, ...]]:
    """Make `db` in production's form before the schema changes, holding real recorded crosses.

    Its schema as captured (tests/fixtures/real_ed_db_schema_before_the_changes_2026_12_06.json),
    the 400 real SPY crosses of tests/fixtures/real_spy_level_crosses.json under the columns they
    were recorded in, and INDUCED: production's id sequence. Returns each row as recorded.
    """
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "real_spy_level_crosses.json").read_text(
            encoding="utf-8"
        )
    )["rows"]
    recorded = [tuple(v for k, v in r.items() if k != "created_at") for r in rows]
    _as_before_the_changes(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO level_crosses(cross_id, ticker, ts_utc, ts_et, level_name, level_value, "
            "direction, spot_at_cross, zone_before, zone_after, timeframe) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            recorded,
        )
        conn.execute(
            "UPDATE sqlite_sequence SET seq = ? WHERE name = 'level_crosses'",
            (_PRODUCTION_CROSS_SEQ,),
        )
    return sorted(recorded, key=lambda r: int(str(r[0])))


def _crosses_as_held(db: Path) -> list[tuple[object, ...]]:
    """Return every row of `db`'s level_crosses, by cross_id."""
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT * FROM level_crosses ORDER BY cross_id").fetchall()


def test_the_recorded_crosses_come_through_schema_changes_7_and_8_whole(tmp_path: Path) -> None:
    """Every recorded cross is kept, value for value; its price reads as LAST_PRICE; ts_et retires.

    The operator's decisions (messages 60 and 62 to 64). A database in production's form before
    the schema changes, holding 400 real SPY crosses, is started once: change 7 renames
    spot_at_cross to LAST_PRICE and change 8 drops ts_et's NOT NULL. Every row reads
    back as it was recorded, ts_et and the retired columns included; the console's reader reads
    the newest one's price as LAST_PRICE; the id sequence goes on from production's; and the next
    cross the Recorder writes leaves ts_et empty.
    """
    db = tmp_path / "old" / "stream_capture.db"
    recorded = _old_database_with_recorded_crosses(db)
    writer = CaptureWriter(db)  # the start: each schema change the database lacks
    assert _crosses_as_held(db) == recorded
    newest = EdDB(db).get_recent_crosses("SPY", within_sec=0.0)
    assert [(c.cross_id, c.LAST_PRICE, c.level_value) for c in newest] == [(14312, 771.5, 769.977)]
    msg = {
        "ticker": "SPY",
        "ts_utc": SPY_PRINT_A_STRIKE_AWAY["ts_recv"],
        "crosses": [asdict(_cross())],
    }
    told = asyncio.run(_running(writer, lambda w: w.store_crosses(msg)))
    assert told.outcome() == CAPTURE_STORED
    assert cross_ids(told) == (_PRODUCTION_CROSS_SEQ + 1,)
    *kept, written = _crosses_as_held(db)
    assert kept == recorded
    assert written[3] is None, "a cross written since leaves ts_et empty"


def test_levels_crossed_together_are_one_event_naming_every_level() -> None:
    """RC-88: one price crossing a strike where several levels sit is stored as one row per level.

    The one reader (state.cross_store.merged_since) serves one event per (time, value, direction)
    that names every level. Real SPY rows, tests/fixtures/real_spy_level_crosses.json (newest
    first, as the database returns them): 400 rows, 243 events, up to 6 levels on one event, held
    oldest first as the console's start holds them.
    """
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "real_spy_level_crosses.json").read_text(
            encoding="utf-8"
        )
    )["rows"]
    assert len(rows) == 400
    tk = "ZZRC88"
    stored = {f.name for f in fields(StoredCross)}  # each row as get_recent_crosses reads it
    cross_store.load([tk])  # the console's start: none recorded for it
    try:
        held = [StoredCross(**{k: v for k, v in r.items() if k in stored}) for r in rows[::-1]]
        cross_store.add(tk, held)  # as the Recorder's commits are held, oldest first
        events = cross_store.merged_since(tk, 0.0)
    finally:
        with cross_store._lock:
            cross_store._crosses.pop(tk, None)
    assert len(events) == 243
    assert max(len(e.level_names) for e in events) == 6


def test_a_cross_recorded_twice_is_one_event_naming_its_level_once():
    """The same stored row held twice (a cross that arrived twice) is one event, its level once.

    And a ticker that has no cross held, given none, holds none. INDUCED: the newest real SPY row
    of tests/fixtures/real_spy_level_crosses.json, added twice.
    """
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "real_spy_level_crosses.json").read_text(
            encoding="utf-8"
        )
    )["rows"]
    stored = {f.name for f in fields(StoredCross)}
    row = StoredCross(**{k: v for k, v in rows[0].items() if k in stored})
    tk = "ZZTWICE"
    cross_store.load([tk])  # the console's start: none recorded for it
    try:
        cross_store.add(tk, [])
        none_held = list(cross_store._crosses[tk])
        cross_store.add(tk, [row])
        cross_store.add(tk, [row])
        events = cross_store.merged_since(tk, 0.0)
    finally:
        with cross_store._lock:
            cross_store._crosses.pop(tk, None)
    assert none_held == []
    assert [(e.cross, e.level_names) for e in events] == [(row, [row.level_name])]


def test_every_cross_of_the_longest_window_is_held_and_read_however_many():
    """Every cross of a window is held and read, never the newest so many.

    SPY recorded 4,615 crosses in the 20 days to 2026-11-20 (ed.db, read-only).

    INDUCED: the 400 real SPY rows of tests/fixtures/real_spy_level_crosses.json (243 events over
    16 days) retimed a minute apart, each event's rows keeping one time, and repeated on 10 days a
    day apart: 4,000 rows in the window, more than the 1,600 once kept; and one row older than the
    window, let go.
    """
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "real_spy_level_crosses.json").read_text(
            encoding="utf-8"
        )
    )["rows"][::-1]
    stored = {f.name for f in fields(StoredCross)}
    base = [StoredCross(**{k: v for k, v in r.items() if k in stored}) for r in rows]
    minute = {t: i * 60.0 for i, t in enumerate(sorted({c.ts_utc for c in base}))}
    assert max(minute.values()) < 86400, "a day apart keeps the copies in order"
    days = [
        replace(c, ts_utc=base[0].ts_utc + d * 86400 + minute[c.ts_utc])
        for d in range(10)
        for c in base
    ]
    newest = days[-1].ts_utc
    old = replace(base[0], ts_utc=newest - cross_store.CROSSES_HELD_SEC - 1)
    tk = "ZZWIN"
    cross_store.load([tk])  # the console's start: none recorded for it
    try:
        cross_store.add(tk, [old])
        cross_store.add(tk, days)
        held = list(cross_store._crosses[tk])
        events = cross_store.merged_since(tk, 0.0)
        since_day_5 = cross_store.merged_since(tk, base[0].ts_utc + 5 * 86400)
    finally:
        with cross_store._lock:
            cross_store._crosses.pop(tk, None)
    assert held == days, "every row of the window, oldest first; the older one let go"
    assert len(events) == 10 * 243
    assert len(since_day_5) == 5 * 243
    assert [e.cross.ts_utc for e in events] == sorted(
        (e.cross.ts_utc for e in events), reverse=True
    )


def test_crosses_the_recorder_commits_late_are_held_in_their_place_by_time():
    """A price's crosses the Recorder held past the wait can be held after a newer price's.

    INDUCED: the order server._hold_answered_crosses can hold them in. Real SPY rows,
    tests/fixtures/real_spy_level_crosses.json: the newest event's rows are held first, then the
    event's before it. Every row is held oldest first, each event's rows in their stored order,
    and a window from the older event's time serves both, newest first.
    """
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "real_spy_level_crosses.json").read_text(
            encoding="utf-8"
        )
    )["rows"][::-1]
    stored = {f.name for f in fields(StoredCross)}
    crosses = [StoredCross(**{k: v for k, v in r.items() if k in stored}) for r in rows]
    before, last = sorted({c.ts_utc for c in crosses})[-2:]
    older = [c for c in crosses if c.ts_utc == before]
    newer = [c for c in crosses if c.ts_utc == last]
    tk = "ZZLATE"
    cross_store.load([tk])  # the console's start: none recorded for it
    try:
        cross_store.add(tk, newer)
        cross_store.add(tk, older)  # committed late
        held = list(cross_store._crosses[tk])
        events = cross_store.merged_since(tk, before)
    finally:
        with cross_store._lock:
            cross_store._crosses.pop(tk, None)
    assert held == older + newer, "oldest first"
    assert [e.cross.ts_utc for e in events] == [last, before]


def test_a_test_publishes_spys_close_levels_and_leaves_them():
    """SPY's 2026-10-22 close, published by the levels producer, and a cross stored for it."""
    _publish_close()
    _print(SPY_PRINT_A_STRIKE_AWAY)
    assert level_store.published_levels("SPY") is not None


def test_levels_and_crosses_an_earlier_test_published_are_not_held_for_the_next():
    """Every test starts with no levels, crosses or price levels held, as the program does.

    The test above, run before this one in the same process, published SPY's levels and left
    them: none of it is held here. MRVL's levels another test left made a read-once test read
    them as its own in mutmut's order (run 44716212849).
    """
    assert level_store.published_levels("SPY") is None
    assert "SPY" not in cross_store._crosses
