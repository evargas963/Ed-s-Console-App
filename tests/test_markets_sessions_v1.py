"""The market's sessions are Schwab's GET /markets answers (operator 2026-10-07).

The daemon asks
for equity and option once per date per ET day -- today, the 7 days before it Schwab answers, and
each expiry date of the chains, whatever the number of tickers -- records every answer as sent, and
the console takes each 200 as that date's sessions. What Schwab streams is shown whatever the
session label says.

Real data: Schwab's /markets answers for every date it answered on 2026-10-07, with its 400 on each
side (tests/fixtures/real_schwab_markets_2026_10_07.json, held by tests/conftest.py and served by
the stand-in host, tests/schwab_rest_standin.py), and CRWD's LEVELONE_EQUITIES message of
2026-10-07 10:38 ET (tests/fixtures/real_crwd_quote_2026_10_07.json).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import live_market_plane as lmp
import server
import time_et
from app.market_data.schwab.streaming import capture
from app.market_data.schwab.streaming.live_ui import LiveUiServer
from app.options.order_flow import streaming as ofs
from feed.chain_sweep import ChainSweep
from option_contract import read_chain
from push import verdict as push_verdict
from stream_spine import LOG, CaptureWriter, HealthRegistry, MessageBus
from tests.feed_live_helper import daemon_status, mark_feed_live, quote_on_the_bus
from tests.schwab_rest_standin import CHAINS, MARKETS, MARKETS_ANSWERS, LocalSchwab
from time_et import ET

FX = Path(__file__).resolve().parent / "fixtures"


def _et(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=ET)


# ── question 1: we get what we asked Schwab for, exactly as sent ─────────────────────────────


def _session(day: str) -> time_et.Session:
    """`day`'s sessions as Schwab's /markets answered them: an answer is held for it."""
    held = time_et.session(day)
    assert held is not None, day
    return held


def test_the_daemon_asks_each_date_once_and_records_every_answer_as_sent(tmp_path):
    """The real sweep on the daemon's thread, SPY and TSLA on the watchlist.

    The sweep is capture.run_chains, on the wall clock. Each of today and the 7 days before it,
    and each expiry from today on, asked once -- not once per ticker -- each answer published and
    written by the one writer into stream_markets_raw exactly as Schwab sent it, with its status.
    """
    db = tmp_path / "stream_capture.db"
    schwab = LocalSchwab()
    client = schwab.client(tmp_path)
    today = time_et.et_date(time_et.now())
    # an expiry that has passed is left out of the chain (schwab_client.option_expiries), so it is
    # not a markets date. Schwab answers /markets only 7 days back.
    wanted = {(today - timedelta(days=n)).isoformat() for n in range(8)} | {
        e for e, _c, _s in CHAINS.values() if date.fromisoformat(e) >= today
    }

    def rows():
        if not db.exists():
            return []
        con = sqlite3.connect(db)
        try:
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='stream_markets_raw'"
            ).fetchone():
                return []
            return con.execute(
                "SELECT market_date, status_code, market_hours FROM stream_markets_raw "
                "ORDER BY rowid"
            ).fetchall()
        finally:
            con.close()

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health, ["SPY", "TSLA"])
        writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
        written = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        sweep = asyncio.create_task(
            capture.run_chains(
                daemon, tmp_path / "ed_console.db", lambda: client, stop, failures=writer
            )
        )
        deadline = asyncio.get_running_loop().time() + 30
        while {r[0] for r in rows()} < wanted and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
        stop.set()
        await asyncio.gather(written, sweep)  # the sweep's pass in progress ends first
        return daemon.chains

    try:
        sweep = asyncio.run(go())
        assert sweep is not None, "the daemon ran its chain sweep"
        # the sweep's next pass asks for the same dates (ChainSweep.step): none is asked again
        sweep.fetch_markets(lambda: client, sorted(wanted), threading.Event())
    finally:
        schwab.close()
    asked = [q["date"] for q in schwab.asked(MARKETS)]
    assert sorted(asked) == sorted(wanted), "each date once, whatever the number of tickers"
    assert all(q["markets"] == "equity,option" for q in schwab.asked(MARKETS))
    recorded = rows()
    assert sorted(r[0] for r in recorded) == sorted(wanted)
    for day, status, hours in recorded:
        sent = MARKETS_ANSWERS[day] if day in MARKETS_ANSWERS else None
        assert status is not None, day
        if sent is not None:
            assert (status, json.loads(hours)) == (sent["status"], json.loads(sent["body"])), day


def test_the_sweep_holds_each_200_answer_never_a_400_and_the_console_writes_none_again(tmp_path):
    """The chain sweep (ChainSweep.fetch_markets) takes a 200 as that date's sessions.

    It is their one writer. Schwab's 400 (more than 7 days back) is no session: the date stays
    unknown. The console's intake of the answer the sweep publishes (streaming._ingest_pushed)
    writes none again: the sweep and the console are one program, one store (launch.py).
    2026-10-07's sessions are taken out first, so each writer's own write is seen.
    """
    held = time_et.HELD.sessions
    published: list[tuple[str, Any]] = []  # (topic, message) as the bus hands it over
    schwab = LocalSchwab()
    sweep = ChainSweep(
        tmp_path / "ed_console.db",
        [],
        lambda topic, msg: published.append((topic, msg)),
        clock=lambda: _et("2026-10-07 10:00").timestamp(),
        failures=CaptureWriter(tmp_path / "ed_console.db"),
        streamed=lambda _symbol: None,
    )
    try:
        client = schwab.client(tmp_path, 100)
        time_et.HELD.sessions = {d: s for d, s in held.items() if d != "2026-10-07"}
        sweep.fetch_markets(lambda: client, ["2026-09-29", "2026-10-07"], threading.Event())
        recorded, before = time_et.session("2026-10-07"), time_et.session("2026-09-29")
        time_et.HELD.sessions = {d: s for d, s in held.items() if d != "2026-10-07"}
        for topic, msg in published:
            ofs._ingest_pushed(topic, msg)  # the bus message, as the console's _bus_loop hands it
        again = time_et.session("2026-10-07")
    finally:
        schwab.close()
        time_et.HELD.sessions = held
    assert [(topic, msg["status_code"]) for topic, msg in published] == [
        ("markets.2026-09-29", MARKETS_ANSWERS["2026-09-29"]["status"]),
        ("markets.2026-10-07", 200),
    ]
    assert before is None
    assert recorded is not None and recorded.isOpen
    assert recorded.regular_hours == ((_et("2026-10-07 09:30"), _et("2026-10-07 16:00")),)
    assert again is None, "the console writes no session again"


# ── question 3: each session reading is correct against Schwab's answer ──────────────────────


def test_the_sessions_are_the_windows_schwab_sent_on_a_normal_day_a_holiday_and_an_early_close():
    normal, holiday, early = (_session(d) for d in ("2026-10-07", "2026-11-26", "2026-11-27"))
    assert (normal.pre_hours, normal.post_hours) == (
        ((_et("2026-10-07 07:00"), _et("2026-10-07 09:30")),),
        ((_et("2026-10-07 16:00"), _et("2026-10-07 20:00")),),
    )
    assert normal.option_windows("EQO") == ((_et("2026-10-07 09:30"), _et("2026-10-07 16:00")),)
    assert normal.option_windows("IND") == ((_et("2026-10-07 09:30"), _et("2026-10-07 16:15")),)
    assert (
        holiday.isOpen is False
        and holiday.regular_hours == ()
        and holiday.option_windows("EQO") == ()
    )
    assert early.regular_hours == ((_et("2026-11-27 09:30"), _et("2026-11-27 13:00")),)
    assert early.post_hours == ((_et("2026-11-27 13:00"), _et("2026-11-27 17:00")),)
    assert early.option_windows("IND") == ((_et("2026-11-27 09:30"), _et("2026-11-27 13:15")),)


def test_the_label_follows_schwabs_windows():
    label = time_et.session_label
    assert label(_et("2026-10-07 06:59")) == time_et.CLOSED  # Schwab's pre-market opens 07:00
    assert label(_et("2026-10-07 07:00")) == time_et.PRE_MARKET
    assert label(_et("2026-10-07 09:30")) == time_et.RTH
    assert label(_et("2026-10-07 16:00")) == time_et.AFTER_HOURS
    assert label(_et("2026-10-07 20:00")) == time_et.CLOSED
    assert label(_et("2026-11-27 13:00")) == time_et.AFTER_HOURS  # the early close
    assert label(_et("2026-11-27 17:00")) == time_et.CLOSED
    assert label(_et("2026-11-26 12:00")) == time_et.CLOSED  # Thanksgiving
    assert label(_et("2027-10-09 12:00")) == time_et.UNKNOWN  # beyond what Schwab answers
    assert time_et.closed_since(_et("2026-10-10 12:00")) == _et("2026-10-09 20:00")


def test_market_hours_are_schwabs_regular_session_and_the_option_close():
    """docs/decisions.md 2026-12-01, no restart in market hours: RTH, and options to their close.

    Schwab's /markets of 2026-10-07: RTH 09:30-16:00 ET, IND's options to 16:15. The early close
    of 2026-11-27: RTH to 13:00, IND to 13:15. Thanksgiving is closed; a date not answered is None.
    """
    hours = time_et.market_hours
    assert [
        hours(_et(f"2026-10-07 {t}"))
        for t in ("07:00", "09:29", "09:30", "16:00", "16:14", "16:15", "20:00")
    ] == [False, False, True, True, True, False, False]
    assert [hours(_et(f"2026-11-27 {t}")) for t in ("13:10", "13:15")] == [True, False]
    assert hours(_et("2026-11-26 12:00")) is False
    assert hours(_et("2027-10-09 12:00")) is None


def test_the_pre_market_begins_with_the_first_trade_schwab_streams_that_day():
    """Schwab's own messages of 2026-11-11, before its /markets pre-market (07:00 ET).

    tests/fixtures/real_premarket_first_prints_2026_11_11.json: /markets for that date as sent,
    and for SPY, TSLA and IWM the full refresh a restart took at 03:13 ET (each one's last trade
    made the evening before, 19:59 ET) and the first message of the day with a trade (04:00:00 to
    04:00:01 ET). The evening's trades leave the label Closed and the prices not live, at a
    restart too; from the day's first trade the label is Pre-Market and the prices are live, to
    07:00 ET, where Schwab's window goes on. A trade received twice, and a later one, move
    nothing. Operator 2026-11-11, at 04:17 ET: "it is premarket", "the data should be live".
    """
    fx = json.loads(
        (FX / "real_premarket_first_prints_2026_11_11.json").read_text(encoding="utf-8")
    )
    evening = [m for m in fx["messages"] if m["which"] == "last print of the evening"]
    first = [m for m in fx["messages"] if m["which"] == "first print of the day"]
    tickers = sorted({m["ticker"] for m in fx["messages"]})
    held, label = time_et.HELD.sessions, time_et.session_label

    def states(at: str) -> set:
        now = _et(at).timestamp()
        mark_feed_live(*tickers, now=now)
        return {lmp.live_state(tk, "LEVELONE_EQUITIES", now) for tk in tickers}

    def take(messages) -> None:
        for m in messages:
            quote_on_the_bus(m["content"], m["ts_recv"])

    try:
        time_et.record_markets(fx["markets"])
        take(evening)
        assert label(_et("2026-11-11 04:17")) == time_et.CLOSED
        assert {why for _state, why in states("2026-11-11 04:17")} == {
            "outside Schwab's market hours"
        }
        take(first)
        opened = min(m["content"]["TRADE_TIME_MILLIS"] for m in first) / 1000
        assert time_et.HELD.first_trade["2026-11-11"] == datetime.fromtimestamp(opened, ET)
        assert label(_et("2026-11-11 04:00")) == time_et.CLOSED  # before that trade was made
        assert label(_et("2026-11-11 04:00:01")) == time_et.PRE_MARKET
        assert label(_et("2026-11-11 04:17")) == time_et.PRE_MARKET
        assert label(_et("2026-11-11 06:59:59")) == time_et.PRE_MARKET
        assert label(_et("2026-11-11 07:00")) == time_et.PRE_MARKET  # Schwab's own window
        assert label(_et("2026-11-11 09:30")) == time_et.RTH
        assert label(_et("2026-11-11 20:00")) == time_et.CLOSED
        assert states("2026-11-11 04:17") == {(lmp.LIVE, None)}
        assert time_et.market_session_date(_et("2026-11-11 04:17")) == date(2026, 11, 11)
        before = time_et.HELD.first_trade
        take(first)
        assert time_et.HELD.first_trade is before
    finally:
        time_et.HELD.sessions = held
        time_et.HELD.first_trade = {}
        for tk in tickers:
            lmp._by_ticker.pop(tk, None)


def test_an_index_update_before_the_first_stock_trade_leaves_the_session_closed():
    """Schwab's own messages of 2026-12-07: $VIX's value at 03:15 ET is no stock trade.

    tests/fixtures/real_index_update_before_premarket_2026_12_07.json: /markets for that date as
    sent, $VIX's full refresh (EXCHANGE_NAME "Index", Schwab's name for an index's exchange) and
    its first update of the day, which carries TRADE_TIME_MILLIS 03:15:01 ET. The pre-market
    begins with the day's first stock trade (operator 2026-11-11), so the label stays Closed and no
    first trade is held for the day. The production header read PRE-MARKET at 03:2x ET that night.
    """
    fx = json.loads(
        (FX / "real_index_update_before_premarket_2026_12_07.json").read_text(encoding="utf-8")
    )
    first = fx["first_index_update"]
    held, held_first = time_et.HELD.sessions, time_et.HELD.first_trade
    try:
        time_et.record_markets(fx["markets"])
        time_et.HELD.first_trade = {}
        assert fx["refresh"]["content"]["EXCHANGE_NAME"] == "Index"
        quote_on_the_bus(fx["refresh"]["content"], fx["refresh"]["ts_recv"])
        assert quote_on_the_bus(first["content"], first["ts_recv"])  # its row is published
        assert first["content"]["TRADE_TIME_MILLIS"] == lmp.get_quote("$VIX").TRADE_TIME_MILLIS
        assert "2026-12-07" not in time_et.HELD.first_trade
        assert time_et.session_label(_et("2026-12-07 03:20")) == time_et.CLOSED
    finally:
        time_et.HELD.sessions, time_et.HELD.first_trade = held, held_first
        lmp._by_ticker.pop("$VIX", None)


def test_every_beat_to_the_page_carries_the_session_at_that_beat():
    """The header's session is the daemon's status on each beat of the page's socket.

    A page open across 07:00 ET is sent Closed, then Pre-Market on the next beat.
    """
    clock = iter(_et(t).timestamp() for t in ("2026-10-07 06:59", "2026-10-07 07:00"))
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    recorded: list[lmp.Beat] = []
    ui = LiveUiServer(
        daemon.status,
        panels=server.PAGE_PANELS,
        on_select=server.ticker_selected,
        record_heartbeat=recorded.append,
        clock=lambda: next(clock),
    )
    assert [ui.beat()["market_session"], ui.beat()["market_session"]] == [
        time_et.CLOSED,
        time_et.PRE_MARKET,
    ]
    assert [hb["market_session"] for hb in recorded] == [time_et.CLOSED, time_et.PRE_MARKET]


def test_the_option_sessions_are_the_windows_schwab_sent():
    """Schwab's /markets answer of 2026-11-02 sends the options' extended windows.

    It sends each option market's preMarket (07:30 to 09:25 ET) and stock options' postMarket
    (to 16:15), the schedule of its Extended Hours agreement of 2026-10-30: options are open
    inside those windows, as sent, and not between them.
    """
    fx = json.loads((FX / "real_schwab_markets_2026_11_02.json").read_text(encoding="utf-8"))
    time_et.record_markets(fx["body"])
    expected = {
        "07:29": False,
        "07:30": True,
        "09:24": True,
        "09:25": False,
        "09:30": True,
        "16:14": True,
        "16:15": False,
    }
    assert {t: time_et.options_open(_et(f"2026-11-02 {t}")) for t in expected} == expected
    assert time_et.options_opened(_et("2026-11-02 12:00")) == _et("2026-11-02 07:30")
    assert time_et.option_market_open(_et("2026-11-02 08:00")) is False  # the close values' window
    # the stock options' post-market begins at 16:00 inside the index options' regular window
    began = {"07:29": None, "09:24": "07:30", "09:27": None, "09:30": "09:30", "16:05": "09:30"}
    assert {t: time_et.option_window_began(_et(f"2026-11-02 {t}")) for t in began} == {
        t: b and _et(f"2026-11-02 {b}") for t, b in began.items()
    }


def test_the_stock_options_day_runs_through_schwabs_post_market_and_so_does_their_time_left():
    """Schwab's /markets answer of 2026-11-11: both option markets' days end at 16:15 ET.

    Stock and ETF options (EQO) trade 09:30 to 16:00 ET and on in their post-market to 16:15,
    joined as one day; index options (IND) 09:30 to 16:15. Expiring stock options trade in that
    post-market (Schwab's close captures: TSLA's and META's to about 16:14 since 2026-10-19), and
    Schwab's own Greeks run to 16:15. AMZN's contracts expiring that day carry Schwab's
    expirationDate 16:00 ET, yet have time left until 16:15, the close their market reads from.
    The 2026-11-27 half day sends no post-market: stock options end at 13:00, index at 13:15.
    """
    fx = json.loads((FX / "real_schwab_markets_2026_11_11.json").read_text(encoding="utf-8"))
    time_et.record_markets(fx["body"])
    day = ((_et("2026-11-11 09:30"), _et("2026-11-11 16:15")),)
    s = _session("2026-11-11")
    assert (
        s.option_windows(time_et.EQUITY_OPTIONS) == s.option_windows(time_et.INDEX_OPTIONS) == day
    )
    assert time_et.option_market_open(_et("2026-11-11 16:10"), time_et.EQUITY_OPTIONS) is True
    assert time_et.option_market_open(_et("2026-11-11 16:15"), time_et.EQUITY_OPTIONS) is False
    assert time_et.options_closed_at(_et("2026-11-11 16:20"), time_et.EQUITY_OPTIONS) == _et(
        "2026-11-11 16:15"
    )
    chain = json.loads((FX / "real_amzn_full_chain_2026_10_29.json").read_text(encoding="utf-8"))
    sent = {
        c.expirationDate
        for c in read_chain(chain["chain"])
        if c.expirationDate[:10] == "2026-11-11"
    }
    assert sent == {"2026-11-11T21:00:00.000+00:00"}  # 16:00 ET, as Schwab sent it
    (expiration,) = sent
    product = time_et.option_close_product("AMZN")
    left = {
        t: time_et.time_to_expiry_years(
            expiration, _et(f"2026-11-11 {t}"), sessions=time_et.sessions(), product=product
        )
        for t in ("15:00", "16:00", "16:10", "16:15", "16:20")
    }
    year = time_et.YEAR_SECONDS
    assert left == {
        "15:00": 4500 / year,
        "16:00": 900 / year,
        "16:10": 300 / year,
        "16:15": 0.0,
        "16:20": 0.0,
    }
    assert _session("2026-11-27").option_windows(time_et.EQUITY_OPTIONS) == (
        (_et("2026-11-27 09:30"), _et("2026-11-27 13:00")),
    )


def test_after_schwabs_break_the_levels_are_not_live_and_say_why():
    """Schwab's option windows of 2026-11-02 stop at 09:25 ET and start again at 09:30.

    No chain is asked for between them, so at 09:30 the levels are from before the break. They
    stand, not live, with their age, and the reason is the break, until the first chain since
    arrives. Past two of the sweep's rounds with none, the reason is the sweep's. A round of
    150 s or more still names the break: the age at 09:30 is inside two rounds, yet the chain is
    from before the window.
    """
    fx = json.loads((FX / "real_schwab_markets_2026_11_02.json").read_text(encoding="utf-8"))
    time_et.record_markets(fx["body"])
    before_break = _et("2026-11-02 09:23").timestamp()

    def verdict(
        clock: str, chain: float, round_sec: float = 137.0
    ) -> tuple[str, str | None, str | None]:
        now = _et(f"2026-11-02 {clock}").timestamp()
        lmp.record_feed_heartbeat(
            daemon_status(now, schwab_socket_open=True, chain_round_sec=round_sec)
        )
        v = push_verdict.terrain_staleness(chain, "SPY", now=now, levels_ts_utc=chain)
        return v["levels_state"], v["levels_stale_reason"], v["levels_age_text"]

    assert verdict("09:24", before_break) == ("LIVE", "", "60s")
    reopened = (
        ": Schwab's option session reopened Mon 11/02 08:30 AM CT and its first chain since "
        "has not arrived"
    )
    assert verdict("09:31", before_break) == ("STALE", "levels are 480s old" + reopened, "8m")
    assert verdict("09:34", before_break) == ("STALE", "levels are 660s old" + reopened, "11m")
    assert verdict("09:31", _et("2026-11-02 09:30:20").timestamp()) == ("LIVE", "", "40s")
    # 274 s (two rounds of 137 s) after the reopening with no chain: the sweep is late
    late = verdict("09:36", before_break)
    assert late[0] == "STALE" and late[1] == (
        "levels are 780s old; the daemon's chain sweep has not delivered this ticker in two of "
        "its rounds (137s each)"
    )
    # rounds of 150 s and 200 s: at the reopening the age is inside two rounds, the chain still
    # from before the break
    at_break = _et("2026-11-02 09:25").timestamp()
    assert verdict("09:30", at_break, 150.0) == ("STALE", "levels are 300s old" + reopened, "5m")
    assert verdict("09:31", at_break, 200.0) == ("STALE", "levels are 360s old" + reopened, "6m")


def test_the_options_are_open_until_the_last_option_market_closes():
    """Schwab's /markets: EQO to 16:00 ET, IND to 16:15 ET.

    SPY's, QQQ's and IWM's options trade to 16:15 too; the options are open until the last of
    them closes.
    """
    assert time_et.option_market_open(_et("2026-10-07 16:05")) is True
    assert time_et.option_market_open(_et("2026-10-07 16:15")) is False
    assert time_et.options_closed_at(_et("2026-10-07 16:20")) == _et("2026-10-07 16:15")
    assert time_et.options_closed_at(_et("2026-10-10 12:00")) == _et("2026-10-09 16:15")
    assert time_et.option_market_open(_et("2027-10-09 12:00")) is None


def test_a_chain_is_valued_at_its_close_for_the_rest_of_that_day_and_on_the_clock_otherwise():
    """After Friday 2026-10-09's close the book is valued at that close for the rest of Friday.

    The close is IND 16:15 ET, EQO 16:00. On the weekend, on Monday 2026-10-12 before the open,
    inside the window and on a date whose answer is not held, it is the clock.
    """
    after = _et("2026-10-09 18:00")
    assert time_et.valuation_instant(after, time_et.INDEX_OPTIONS) == _et("2026-10-09 16:15")
    assert time_et.valuation_instant(after, time_et.EQUITY_OPTIONS) == _et("2026-10-09 16:00")
    for at in (
        _et("2026-10-10 12:00"),
        _et("2026-10-11 20:00"),
        _et("2026-10-12 08:00"),
        _et("2026-10-12 11:00"),
        _et("2027-10-09 12:00"),
    ):
        for product in (time_et.INDEX_OPTIONS, time_et.EQUITY_OPTIONS):
            assert time_et.valuation_instant(at, product) == at, (at, product)


def test_a_closed_day_is_outside_every_option_market():
    """Saturday 2026-10-10, held: Schwab's /markets answer for it is a closed day.

    A closed day with no option window, so no option market, and neither EQO nor IND, is open at
    any hour of it.
    """
    for hour in (9, 12, 16):
        at = _et(f"2026-10-10 {hour:02d}:00")
        assert time_et.session("2026-10-10") is not None
        assert [
            time_et.option_market_open(at, p)
            for p in (None, time_et.EQUITY_OPTIONS, time_et.INDEX_OPTIONS)
        ] == [False, False, False]


def test_time_to_expiry_runs_to_schwabs_close_of_the_expiry_date():
    """Schwab's expirationDate is not the settlement.

    An AM-settled $SPX monthly carries 16:00 ET of its date. T runs to the EQO regular close
    Schwab's /markets sent for the expiry date -- 13:00 on the 2026-11-27 early close -- or its
    09:30 open for settlementType "A"; none on a date Schwab says has no session. Beyond the year
    /markets answers every contract runs to Schwab's expirationDate as sent. On a nearer date
    with no answer held (a request that failed), a PM-settled one does and an AM-settled one has
    none: its settlement may have passed.
    """
    year = time_et.YEAR_SECONDS
    at = _et("2026-11-27 10:00")
    held = time_et.sessions()
    assert (
        time_et.time_to_expiry_years("2026-11-27T21:00:00.000+00:00", at, sessions=held)
        == 3 * 3600 / year
    )
    assert (
        time_et.time_to_expiry_years(
            "2026-11-27T21:00:00.000+00:00",
            _et("2026-11-27 09:00"),
            sessions=held,
            settlement_type="A",
        )
        == 1800 / year
    )
    assert time_et.time_to_expiry_years("2026-11-26T21:00:00.000+00:00", at, sessions=held) is None
    far = "2027-12-17T21:00:00.000+00:00"  # $SPX's, as Schwab sent it
    for settlement in ("P", "A"):
        assert (
            time_et.time_to_expiry_years(far, at, sessions=held, settlement_type=settlement)
            == (datetime.fromisoformat(far).timestamp() - at.timestamp()) / year
        )
    unanswered = "2027-11-19T21:00:00.000+00:00"  # within a year of `at`, after the held answers
    assert (
        time_et.time_to_expiry_years(unanswered, at, sessions=held, settlement_type="P")
        == (datetime.fromisoformat(unanswered).timestamp() - at.timestamp()) / year
    )
    assert time_et.time_to_expiry_years(unanswered, at, sessions=held, settlement_type="A") is None


# ── question 2: the screen shows what Schwab streams, whatever the label says ────────────────


def test_a_stock_quote_before_schwabs_pre_market_is_shown():
    """Operator 2026-10-07: stock quotes from 04:00 ET come through.

    At 05:00 ET Schwab's /markets
    says Closed (pre-market opens 07:00): CRWD's quote, received then, is the price served.
    INDUCED: the captured quote, received 10:38 ET, is received at 05:00 ET.
    """
    fx = json.loads((FX / "real_crwd_quote_2026_10_07.json").read_text(encoding="utf-8"))
    tk, native = fx["ticker"], fx["content"]
    at = _et("2026-10-07 05:00").timestamp()
    try:
        lmp.record_from_level_one_equity(tk, native, received_ts=at)
        mark_feed_live(tk)
        assert time_et.session_label(_et("2026-10-07 05:00")) == time_et.CLOSED
        assert (
            lmp.outage(tk, "LEVELONE_EQUITIES", at)
            == "Schwab LEVELONE_EQUITIES feed down during CLOSED"
        )
        assert server.resolve_spot(tk, now=at)[0] == native["LAST_PRICE"]
    finally:
        lmp._by_ticker.pop(tk, None)
