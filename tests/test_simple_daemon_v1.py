"""The simple capture daemon.

It publishes every Schwab message as sent, records every answer, and runs as one daemon at a time
(its log: tests/test_daemon_log_v1.py). Its subscriptions and its connection's life are held by
tests/test_data_path_one_watchlist_v1.py on the local Schwab streamer.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import live_market_plane as lmp
import stream_spine as ss
from app.market_data.schwab.streaming import program_lock as pl
from app.options.order_flow import streaming as ofs
from feed import connection
from tests.feed_live_helper import RTH_INSTANT, daemon_status, forget_listing, publish_capture
from tests.real_chains import TSLA

ROOT = Path(__file__).resolve().parents[1]


def test_requests_are_split_under_schwabs_message_limit():
    """A part takes, from the first, every contract whose keys fit its room, and not one more.

    TSLA's captured 2026-10-07 contracts against a room of 1,000 bytes: the keys are the symbols
    joined by commas (OCC symbols, which JSON writes as they are).
    """
    syms = [ct["symbol"] for ct in TSLA.chain]
    room = 1_000
    taken = connection.keys_that_fit(syms, room)
    chunks = [syms[:taken], syms[taken:]]
    assert sum(chunks, []) == syms
    assert len(chunks) > 1 and chunks[1]
    assert len(",".join(chunks[0])) <= room < len(",".join(syms[: taken + 1]))


# ------------------------------------------------------------------ Schwab's messages


def test_every_service_is_published_verbatim_and_only_delivered_data_counts_as_alive():
    bus, health = ss.MessageBus(), ss.HealthRegistry()
    sub = bus.subscribe("", policy=ss.LOG)
    item = {
        "key": "SPY",
        "BID_PRICE": 1.0,
        "LAST_PRICE": 2.0,
        "LAST_MIC_ID": "XADF",
        "TOTAL_VOLUME": 9,
    }

    def handler(service: str):  # each frame received at a fixed instant
        publisher = connection._publisher(service, bus, health)
        return lambda frame: publisher(frame, RTH_INSTANT)

    handler("LEVELONE_EQUITIES")({"content": [item]})
    topic, q = sub.queue.get_nowait()
    assert topic == "quote.SPY" and q["content"] == item
    assert set(q) == {"ts_recv", "timestamp", "key", "src", "content"}, "no copy beside Schwab's"
    assert q["ts_recv"] == RTH_INSTANT, "each message carries the time its frame was received"
    book = {"key": "SPY", "BOOK_TIME": 1, "BIDS": [], "ASKS": []}
    handler("NYSE_BOOK")({"content": [book, {"BIDS": []}]})
    topic, b = sub.queue.get_nowait()
    assert topic == "book.SPY" and b["content"] == book and b["service"] == "NYSE_BOOK"
    assert b["ts_recv"] == RTH_INSTANT
    assert sub.queue.empty(), "an item with no symbol is skipped"
    news = {"key": "SPY", "4": "headline"}
    handler("NEWS_HEADLINE")({"content": [news]})
    assert sub.queue.get_nowait()[1]["content"] == news
    handler("LEVELONE_OPTIONS")({"content": [{"BIDS": []}]})
    assert health.last("LEVELONE_OPTIONS") is None, "a frame that delivered nothing is not data"
    assert health.last("NYSE_BOOK") == RTH_INSTANT, "the beat is the frame's receive time"


# ------------------------------------------------------------------ the database


def test_news_and_every_subscription_answer_are_written(tmp_path):
    w = ss.CaptureWriter(tmp_path / "s.db")
    w._write_alone(
        (
            "news.SPY",
            ss.verbatim_msg(
                key="SPY", content={"4": "headline"}, src="schwab_news", ts_recv=RTH_INSTANT
            ),
        )
    )
    w._write_alone(
        (
            "sub.NYSE_BOOK",
            ss.subscription_msg(
                service="NYSE_BOOK",
                command="ADD",
                symbols=["SPY"],
                code=19,
                msg="limit",
                ts_recv=RTH_INSTANT,
            ),
        )
    )
    con = sqlite3.connect(tmp_path / "s.db")
    assert json.loads(con.execute("SELECT content FROM stream_news_raw").fetchone()[0]) == {
        "4": "headline"
    }
    assert con.execute(
        "SELECT service, command, symbols_json, code FROM stream_subscriptions"
    ).fetchone() == ("NYSE_BOOK", "ADD", '["SPY"]', 19)


# ------------------------------------------------------------------ the console side


@pytest.fixture
def tsla_listed():
    """TSLA's captured chain published, as the program publishes a chain, then forgotten."""
    at = TSLA.now
    publish_capture(TSLA.ticker, TSLA.chain, at.timestamp(), TSLA.spot, at.date().isoformat(), at)
    yield
    forget_listing(TSLA.ticker)


@pytest.mark.usefixtures("tsla_listed")
def test_one_live_rule_every_reader_agrees_fails_closed_at_one_limit_and_ages_at_now():
    """One limit for "is it live", so one moment never reads live on one card and dead on the next.

    The daemon's heartbeat is under FEED_HEARTBEAT_MAX_AGE_SEC, its Schwab socket is open, and
    it holds the symbol on that service. A service quiet for 45 s on that feed is live (Schwab
    sends changes), and its age is as of the time judged: 45 s at the beat, plus the time since.
    Two of TSLA's captured 2026-10-07 contracts, judged by TSLA's own option market, its chain
    published. The daemon's beat as the program builds it (daemon_status), STAND-IN (named): its
    socket, the symbols it holds and its OPTIONS_BOOK's age. Judged in regular hours
    (RTH_INSTANT).
    """
    a, b = TSLA.chain[0]["symbol"], TSLA.chain[1]["symbol"]
    now = RTH_INSTANT
    status: lmp.Beat = {
        **daemon_status(
            now,
            schwab_socket_open=True,
            held_symbols={
                "LEVELONE_EQUITIES": ["MU"],
                "LEVELONE_OPTIONS": [b, a],
                "OPTIONS_BOOK": [a],
            },
        ),
        "health": {"OPTIONS_BOOK": {"age_sec": 45.0}},
    }

    def diag(sym):  # the served option-contract diagnostics for `sym`
        return ofs.get_option_contract_streaming_diagnostics(sym, now)

    def readers():
        return (
            lmp.feed_live_for("MU", "LEVELONE_EQUITIES", now),
            lmp.feed_live_for(a, "LEVELONE_OPTIONS", now),
            diag(a)["feed_health"]["book_feed"]["state"],
            diag(b)["subscription_state"],
        )

    down = readers()
    limit = lmp.FEED_HEARTBEAT_MAX_AGE_SEC
    lmp.record_feed_heartbeat({**status, "status_ts": now - limit - 0.5})
    late = readers()
    lmp.record_feed_heartbeat({**status, "status_ts": now - limit + 0.5})
    live, book_text, b_book = (
        readers(),
        diag(a)["feed_health"]["book_feed"]["text"],
        lmp.feed_live_for(b, "OPTIONS_BOOK", now),
    )
    lmp.record_feed_heartbeat({**status, "schwab_socket_open": False, "status_ts": now})
    schwab_down = readers()
    assert down == (False, False, "OFFLINE", "NOT STREAMED")
    assert late == (False, False, "OFFLINE", "SUBSCRIBED")
    # the daemon's own report of its last OPTIONS_BOOK message, 45 s at its beat 2.5 s before the
    # time judged, so 47.5 s then, beside the feed's state
    assert live == (True, True, "LIVE", "SUBSCRIBED") and book_text == "LIVE · 48s"
    assert b_book is False  # B held on L1 only
    assert schwab_down == (False, False, "OFFLINE", "SUBSCRIBED")  # the daemon is up, Schwab is not


# ------------------------------------------------------------------ the process


def test_one_daemon_at_a_time_and_a_dead_owners_lock_is_reclaimed(tmp_path, caplog):
    db = tmp_path / "stream_capture.db"
    fd, lock = pl.acquire_owner_lock(db)
    try:
        with caplog.at_level(logging.CRITICAL, logger=pl.log.name), pytest.raises(SystemExit) as e:
            pl.acquire_owner_lock(db)
        assert e.value.code == pl.EXIT_OWNER_LOCK_HELD
        refused = [r.getMessage() for r in caplog.records if r.name == pl.log.name]
        assert refused == [f"another capture daemon holds {lock} (pid {os.getpid()})"], refused
    finally:
        pl.release_owner_lock(fd, lock)
    lock.write_text("999999999")  # a pid that is not running
    fd, lock = pl.acquire_owner_lock(db)
    pl.release_owner_lock(fd, lock)
    assert not lock.exists()
    for left in ("", "not a pid"):  # a daemon ended between creating the lock and writing its pid
        lock.write_text(left)
        fd, lock = pl.acquire_owner_lock(db)
        pl.release_owner_lock(fd, lock)
        assert not lock.exists()


def test_the_lock_holds_the_ports_the_program_opened_while_it_runs(tmp_path):
    """Read the program's lock as launch.py reads it (program_ports).

    No ports until the program has written them, a line not yet whole read as not written, the
    ports once written, and none once its holder has ended or released the lock.
    """
    db = tmp_path / "stream_capture.db"
    assert pl.program_ports(db) is None  # no program
    fd, lock = pl.acquire_owner_lock(db)
    try:
        assert pl.program_ports(db) is None  # its socket not opened yet
        ports = pl.Ports(console=8000)
        pl.record_ports(fd, ports)
        assert pl.program_ports(db) == ports
        whole = lock.read_text()
        lock.write_text(whole[:-1])  # INDUCED CONDITION: read while the line is being written
        assert pl.program_ports(db) is None
        lock.write_text("999999999\n" + whole.partition("\n")[2])  # a holder that has ended
        assert pl.program_ports(db) is None
    finally:
        pl.release_owner_lock(fd, lock)
    assert pl.program_ports(db) is None


def test_a_checkout_that_may_not_run_live_refuses_before_opening_anything(tmp_path):
    """The daemon started, as launch.py starts it, with its runtime root another checkout.

    Another checkout is a directory holding `.git`: it refuses and exits 2, with no lock, no log
    and no stream database written there.
    """
    other = tmp_path / "other_checkout"
    (other / ".git").mkdir(parents=True)
    env = {**os.environ, "ED_RUNTIME_ROOT": str(other)}
    r = subprocess.run(
        [sys.executable, "-m", "app.market_data.schwab.streaming.capture_main"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 2, r.stdout + r.stderr
    assert "CAPTURE DAEMON REFUSED" in r.stderr
    assert sorted(p.name for p in other.iterdir()) == [".git"], (
        "no lock, no log, no stream database"
    )
