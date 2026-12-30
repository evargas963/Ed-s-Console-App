"""The program's one reader of Schwab's stream keeps up while a whole chain is read and priced.

The capture daemon's connection (feed.connection.Connection.run_connection) on the real
schwab-py StreamClient, logged in to Schwab's streamer played locally
(tests/schwab_stream_standin.py), its market follower (follow_market) and the console's feed
bound to it (streaming.start_order_flow_stream with server.FEED_CALLBACKS), all on one event
loop as capture.run runs them. A thread samples how far behind Schwab's stream the reader is:
this computer's time less Schwab's newest time on the frames read
(feed.stream.TimedStream.schwab_ts).

Real data: SPY's whole chain as Schwab sent it, every expiry, 12,904 contracts (production's
newest complete capture, 2026-11-09 10:06:10 CT), with the spot captured with it; Schwab's
LEVELONE_EQUITIES data entry of 2026-10-12; the stored SPY books of 2026-11-02 and the stored
LEVELONE items of 2026-10-05 14:00 CT, taken back to the field numbers Schwab sends by the Feed's
field names (feed.stream.FIELD_NAMES, feed.stream.BOOK_SIDES). STAND-INS (named in the stand-ins):
the streamer's login, its heartbeat every 0.1 s (BEAT_SEC), each price reaching the daemon as a
LEVELONE_EQUITIES LAST_PRICE.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import threading
from pathlib import Path

import live_market_plane as lmp
import server
import time_et
from app.market_data.schwab.streaming import capture
from app.options.order_flow import streaming as ofs
from calc import terrain_engine
from feed import connection, stream
from feed.chain_sweep import chain_messages
from option_contract import read_chain, read_contract
from state import level_store
from stream_spine import HealthRegistry, MessageBus, verbatim_msg
from tests.real_chains import MRVL
from tests.schwab_rest_standin import LocalSchwab
from tests.schwab_stream_standin import FIELD_REPLIES, LocalStreamer
from tests.shared_helpers import TimerCountingLoop, until

_FX = Path(__file__).parent / "fixtures"
SPY = json.loads((_FX / "real_spy_full_chain_2026_11_09.json").read_text(encoding="utf-8"))
BOOKS = json.loads((_FX / "real_spy_books_2026_11_02.json").read_text(encoding="utf-8"))
_MIX = json.loads((_FX / "real_stream_mix_2026_10_05_1400ct.json").read_text(encoding="utf-8"))
#: the streamer's heartbeat: a frame every 0.1 s, so a reader held up shows within one
BEAT_SEC = 0.1


def _numbered(item: dict, fields) -> dict:
    """Return an item as stored (named) back in the field numbers Schwab sends (names' values)."""
    return {k if k == "key" else str(fields[k].value): v for k, v in item.items()}


def _book_numbered(item: dict) -> dict:
    book_fields = stream.FIELD_NAMES["NYSE_BOOK"]
    out = _numbered(item, book_fields)
    for side, level_fields, venue_fields in stream.BOOK_SIDES:
        number = str(book_fields[side].value)
        if number in out:
            out[number] = [
                {
                    **_numbered({k: v for k, v in level.items() if k != side}, level_fields),
                    str(level_fields[side].value): [
                        _numbered(venue, venue_fields) for venue in level[side]
                    ],
                }
                for level in out[number]
            ]
    return out


def test_each_frame_is_named_as_the_daemon_stored_schwabs_items():
    """_label names an entry in place, exactly as the daemon named and stored Schwab's items.

    Production stored each item named by schwab-py's label_message (a copy of the whole entry,
    then named): SPY's NYSE and NASDAQ books of 2026-11-02 with their levels and venues, and the
    LEVELONE_EQUITIES and LEVELONE_OPTIONS items of 2026-10-05 14:00 CT. Each, taken back to
    Schwab's field numbers, is named again here: the same names, values and order.
    """
    stored = {svc: [n for _ts, s, n in BOOKS["rows"] if s == svc][:20] for svc in ("NYSE_BOOK",)}
    stored["NASDAQ_BOOK"] = [n for _ts, s, n in BOOKS["rows"] if s == "NASDAQ_BOOK"][:20]
    for svc in ("LEVELONE_EQUITIES", "LEVELONE_OPTIONS"):
        stored[svc] = [m["content"] for m in _MIX["messages"] if m["service"] == svc][:200]
    for svc, items in stored.items():
        numbered = [
            _book_numbered(i) if svc.endswith("BOOK") else _numbered(i, stream.FIELD_NAMES[svc])
            for i in items
        ]
        entry = {"service": svc, "timestamp": 0, "command": "SUBS", "content": numbered}
        assert stream.label(svc, entry) is entry, "named in place, never copied"
        assert json.dumps(entry["content"]) == json.dumps(items), svc
    assert any(level["BIDS"] for i in stored["NYSE_BOOK"] for level in i["BIDS"]), "with venues"
    assert all(len(items) > 1 for items in stored.values())
    raw = copy.deepcopy(FIELD_REPLIES["level_one_equities_data"])  # Schwab's own numbers, sent
    named = {f.value for f in stream.FIELD_NAMES["LEVELONE_EQUITIES"]}
    left = {k for i in stream.label(raw["service"], raw)["content"] for k in i if k.isdigit()}
    assert left and not {int(k) for k in left} & named, (
        "each field with a name named, the rest as sent"
    )


def test_the_time_on_a_frame_is_its_newest_entry_s_or_heartbeat_s():
    """Schwab's LEVELONE_EQUITIES entry of 2026-10-12, its `timestamp` read once (sent_at).

    INDUCED: the same entry with no timestamp, which Schwab has not sent; its time is unknown and
    the frame's is its other entry's or heartbeat's.
    """
    sent = FIELD_REPLIES["level_one_equities_data"]
    none = {k: v for k, v in sent.items() if k != "timestamp"}
    assert stream.sent_at(sent) == sent["timestamp"] and stream.sent_at(none) is None
    assert stream.schwab_time({"data": [none, sent]}) == sent["timestamp"] / 1000
    beat = {"notify": [{"heartbeat": str(sent["timestamp"] + 5)}]}
    assert stream.schwab_time({"data": [none], **beat}) == (sent["timestamp"] + 5) / 1000
    assert stream.schwab_time({"data": [none]}) is None


def test_a_delivered_chain_is_read_once_for_the_levels_and_the_option_rule():
    """MRVL's whole chain as the sweep delivers it: each contract is read once, for both readers.

    The console prices it into the levels and the daemon's option rule orders it; both take the
    one read the sweep makes as it puts the chain on the bus (chain_messages). Each call of
    option_contract.read_contract is counted with Python's own monitoring (sys.monitoring), the
    code itself untouched.
    """
    tk, now = MRVL.ticker, MRVL.now.timestamp()
    bus = MessageBus()
    daemon = capture.Daemon(bus, HealthRegistry(), [tk], clock=lambda: now)
    mon = sys.monitoring
    tool = next(i for i in range(6) if mon.get_tool(i) is None)
    reads: list[None] = []
    mon.use_tool_id(tool, "read count")
    mon.register_callback(tool, mon.events.PY_START, lambda _code, _offset: reads.append(None))
    mon.set_local_events(tool, read_contract.__code__, mon.events.PY_START)

    async def go():
        stop = asyncio.Event()
        ofs.bind_daemon(daemon)
        assert ofs.start_order_flow_stream(**server.FEED_CALLBACKS)
        follower = asyncio.create_task(daemon.follow_market(stop))
        try:
            bus.publish(
                f"quote.{tk}",
                verbatim_msg(
                    key=tk,
                    src="schwab_l1",
                    ts_recv=now,
                    content={"key": tk, "LAST_PRICE": MRVL.spot},
                ),
            )
            delivered = await asyncio.to_thread(
                chain_messages, tk, [dict(c) for c in MRVL.chain], now, MRVL.spot, now, False
            )
            for topic, msg in delivered:
                bus.publish(topic, msg)
            await until(
                lambda: tk in daemon._ranked and level_store.published_levels(tk) is not None, 120
            )
            return [ct for _topic, msg in delivered for ct in msg["contracts"]]
        finally:
            stop.set()
            ofs.stop_order_flow_stream()
            ofs.bind_daemon(None)
            await asyncio.wait_for(follower, 10)

    try:
        read = asyncio.run(go())
    finally:
        mon.set_local_events(tool, read_contract.__code__, 0)
        mon.free_tool_id(tool)
        lmp._by_ticker.pop(tk, None)
        levels = level_store.published_levels(tk)
        with level_store._lock:
            level_store._levels.pop(tk, None)
    assert levels is not None, f"no levels published for {tk}"
    assert len(reads) == len(MRVL.chain) == len(read), "each contract read once"
    assert all(a is b for a, b in zip(levels.sent_chain, read, strict=True)), (
        "the levels: that read"
    )
    ranked = capture.shown_first(
        read, MRVL.spot, now, time_et.option_close_product(tk), time_et.sessions()
    )
    assert daemon._ranked[tk] == ranked, "the rule: that read"


def test_the_reader_takes_each_frame_with_no_timer_of_its_own(tmp_path):
    """Schwab's heartbeat every 10 ms for 2 s: about 200 frames, each read as it comes.

    The reader raced each frame against the wake for a request to send, with a timeout: two
    tasks and a timer on the event loop for every frame. It now awaits each frame alone, a
    task of its own sends what is asked, and the connection is checked once a second (READ_SEC):
    over 2 s the loop schedules at most that check's timers and the websockets library's own
    (its keepalive), never one per frame.
    """
    streamer = LocalStreamer({}, data={}, beat=0.01)
    rest = LocalSchwab(streamer.url)
    client = rest.client(tmp_path)
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    loop = TimerCountingLoop()
    conn = daemon.connection

    async def go() -> tuple[int, float]:
        stop = asyncio.Event()
        run = asyncio.create_task(conn.run_connection(client, stop))
        await until(lambda: conn.stream is not None and conn.stream.schwab_ts is not None, 30)
        stream = conn.stream
        assert stream is not None, "the stream is connected"
        before, started = loop.timers, time_et.now()
        await time_et.set_within(stop, 2.0)  # this wait's own timer: one
        scheduled = loop.timers - before - 1
        schwab_ts = stream.schwab_ts
        assert schwab_ts is not None, "Schwab's time, read once the stream had one"
        behind = time_et.now() - schwab_ts
        assert time_et.now() - started >= 2.0
        stop.set()
        await asyncio.wait_for(run, 30)
        return scheduled, behind

    try:
        scheduled, behind = loop.run_until_complete(go())
    finally:
        loop.close()
        streamer.close()
        rest.close()
    assert behind < 0.5, f"the frames were not read as they came: {behind:.2f} s behind"
    assert scheduled <= 2 / connection.READ_SEC + 2, f"{scheduled} timers in 2 s of ~200 frames"


def test_the_status_says_why_schwab_is_down_only_while_it_is(tmp_path):
    """Before the stream logs in, the daemon's status says why Schwab is not connected.

    While Schwab's frames arrive, it says nothing is down: the socket is open and `schwab_down`
    is None, never the login word it started with.
    """
    streamer = LocalStreamer({}, data={}, beat=0.05)
    rest = LocalSchwab(streamer.url)
    client = rest.client(tmp_path)
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    conn = daemon.connection
    before = daemon.status(time_et.now())

    async def go() -> lmp.DaemonStatus:
        stop = asyncio.Event()
        run = asyncio.create_task(conn.run_connection(client, stop))
        await until(lambda: conn.stream is not None and conn.stream.schwab_ts is not None, 30)
        during = daemon.status(time_et.now())
        stop.set()
        await asyncio.wait_for(run, 30)
        return during

    try:
        during = asyncio.run(go())
    finally:
        streamer.close()
        rest.close()
    assert before["schwab_socket_open"] is False
    assert before["schwab_down"] == connection.SCHWAB_CONNECTING
    assert during["schwab_socket_open"] is True
    assert during["schwab_down"] is None


def test_the_reader_keeps_up_while_spys_whole_chain_is_read_and_priced(tmp_path):
    """SPY's 12,904 contracts reach the option rule and the console: none of it on the loop.

    The chain is read, laid out, ordered, priced and its heatmap stamped while Schwab's frames
    arrive. Production (2026-11-09) ran the read, the order and the stamp on the event loop that
    reads Schwab's stream, and the reader fell up to 17.97 s behind Schwab. Here none of that
    work runs on the loop's thread: each of its functions is watched with Python's own
    monitoring (sys.monitoring), which names the thread every call runs on. The levels' own
    calculation (compute_terrain) runs on no thread of this process at all: it is a job of
    the levels' process (server.LEVELS; operator 2026-12-29, the lag). (How far behind
    Schwab the reader falls is no measure of it: the reader also takes turns at the interpreter
    lock with the pricing thread, by the computer's speed -- Linux CI 0.37 s against a 0.33 s
    read.)
    """
    calls: list[tuple[str, int]] = []  # (function, the thread it ran on)
    loop_thread: list[int] = []
    streamer = LocalStreamer({}, data={}, beat=BEAT_SEC)
    rest = LocalSchwab(streamer.url)
    client = rest.client(tmp_path)
    bus = MessageBus()
    daemon = capture.Daemon(bus, HealthRegistry(), ["SPY"], clock=lambda: SPY["capture_ts_utc"])
    conn = daemon.connection
    behind: list[float] = []
    sampled = threading.Event()

    def sample() -> None:
        while not sampled.wait(0.01):
            if conn.stream is not None and conn.stream.schwab_ts is not None:
                behind.append(time_et.now() - conn.stream.schwab_ts)

    async def go():
        loop = asyncio.get_running_loop()
        loop_thread.append(threading.get_ident())
        stop = asyncio.Event()
        ofs.bind_daemon(daemon)  # as capture.serve_console binds it
        assert ofs.start_order_flow_stream(**server.FEED_CALLBACKS)
        tasks = [
            asyncio.create_task(conn.run_connection(client, stop)),
            asyncio.create_task(daemon.follow_market(stop)),
        ]
        sampler = threading.Thread(target=sample, daemon=True)
        try:
            await until(lambda: conn.held["LEVELONE_EQUITIES"], 30)
            sampler.start()
            bus.publish(
                "quote.SPY",
                verbatim_msg(
                    key="SPY",
                    src="schwab_l1",
                    ts_recv=daemon.clock(),
                    content={"key": "SPY", "LAST_PRICE": SPY["spot"]},
                ),
            )
            # made on a thread of its own, as the chain sweep makes them
            delivered = await asyncio.to_thread(
                chain_messages,
                "SPY",
                SPY["chain"],
                SPY["capture_ts_utc"],
                SPY["spot"],
                SPY["capture_ts_utc"],
                False,
            )
            for topic, msg in delivered:  # each its own callback, as the sweep's publish puts it
                loop.call_soon(bus.publish, topic, msg)
            # the rule picked from the read chain and Schwab holds it; the console priced it
            await until(
                lambda: (
                    conn.held["LEVELONE_OPTIONS"]
                    and (spy := level_store.published_levels("SPY")) is not None
                    and spy.surface_maker is not None
                ),
                180,
                lambda: {
                    "held": len(conn.held["LEVELONE_OPTIONS"]),
                    "options": len(daemon.option_order),
                    "levels": level_store.published_levels("SPY") is not None,
                    "why": level_store.chain_failure("SPY"),
                },
            )
            # a page shows its heatmap: the grid is built and stamped where a panel's frame is
            # built, on a thread of its own (live_ui's lane), never on this loop
            shown = level_store.published_levels("SPY")
            assert shown is not None
            assert await asyncio.to_thread(getattr, shown, "gamma_surface") is not None
            # the beats that restamp it: every piece of the work has run
            await until(
                lambda: {name for name, _thread in calls} == set(work) - {elsewhere},
                30,
                lambda: sorted({name for name, _thread in calls}),
            )
            # the sampler wakes by the computer's timer, not every 0.01 s: until it has sampled
            await until(lambda: len(behind) > 100, 30, lambda: len(behind))
        finally:
            sampled.set()
            sampler.join(5)
            stop.set()
            ofs.stop_order_flow_stream()
            ofs.bind_daemon(None)
            await asyncio.wait_for(asyncio.gather(*tasks), 30)

    work = {
        f.__name__: f.__code__
        for f in (
            read_chain,
            capture.strike_ladders,
            capture.shown_first,
            terrain_engine.compute_terrain,
            server.restamp_open_surfaces,
            server._stamp_gamma_surface_cell_stream_state,
        )
    }
    #: watched as the rest is, and called by no thread here: the levels' process calculates it
    elsewhere = terrain_engine.compute_terrain.__name__
    by_code = {code: name for name, code in work.items()}
    mon = sys.monitoring
    tool = next(i for i in range(6) if mon.get_tool(i) is None)
    mon.use_tool_id(tool, "thread of each call")
    mon.register_callback(
        tool,
        mon.events.PY_START,
        lambda code, _o: calls.append((by_code[code], threading.get_ident())),
    )
    for code in work.values():
        mon.set_local_events(tool, code, mon.events.PY_START)
    try:
        asyncio.run(go())
    finally:
        for code in work.values():
            mon.set_local_events(tool, code, 0)
        mon.free_tool_id(tool)
        streamer.close()
        rest.close()
        lmp._by_ticker.pop("SPY", None)
        with level_store._lock:
            level_store._levels.pop("SPY", None)
    # no cap of ours: every SPY contract the rule ranks is asked, Schwab's answer decides
    wanted = daemon.wanted()["LEVELONE_OPTIONS"]
    assert wanted == daemon.option_order and len(set(wanted)) > 3000, len(wanted)
    assert len(behind) > 100, "the reader was sampled throughout"
    assert set(work) - {elsewhere} == {name for name, _thread in calls}, (
        "every piece of the work ran, the levels' calculation in no thread of this process"
    )
    assert not sorted({name for name, thread in calls if thread == loop_thread[0]}), (
        "ran on the event loop's thread"
    )


def test_the_program_leaves_pythons_thread_switch_interval_alone(tracked_files):
    """No file of the program sets the interpreter's thread switch interval (5 ms, Python's own).

    The program set 0.5 ms from 2026-12-24 14:38 CT, and its first regular session with it
    (2026-12-28) ran 9 to 17 s behind Schwab and lost the connection. Measured 2026-12-28 with
    this file's reader on the local streamer, 3,000 items a second in 60 frames beside three
    threads pricing SPY's chain, 20 s each: at 5 ms the reader ran 0.05 s behind Schwab (median;
    most 0.51 s) on 1.0 processor cores, the same at 1 ms and 2 ms; at 0.5 ms 5.9 s behind and
    falling further (most 11.0 s) on 2.7 cores (docs/SOURCES.md python-switch-interval). A test
    that needs its threads to take turns sets its own, and puts it back.
    """
    root = Path(__file__).resolve().parent.parent
    program = [p for p in tracked_files if p.endswith(".py") and not p.startswith("tests/")]
    setters = [p for p in program if "setswitchinterval" in (root / p).read_text(encoding="utf-8")]
    assert len(program) > 50 and setters == []
