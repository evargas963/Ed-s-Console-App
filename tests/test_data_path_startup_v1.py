"""The capture daemon's start, Schwab to the screen.

The stop takes only this checkout's processes; why Schwab is not connected reaches the daemon's
log and /api/health on its heartbeat; a module that fails to load, and a chain sweep thread that
ends on an error, leave their reason in the daemon's log. Its window's tests are the launcher's
(tests/test_launch_v1.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

import psutil
import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from uvicorn.server import ServerState
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

import db
import launch
import live_market_plane as lmp
import server
import time_et
from app.market_data.schwab.streaming import capture, live_ui
from app.market_data.schwab.streaming.program_lock import Ports, program_ports
from calibration.complete_chain_capture import CAPTURE_BASIS
from feed.chain_sweep import chain_messages
from feed.schwab_client import build_client_from_token
from option_contract import read_chain
from runtime_layout import runtime_root
from state import level_store, price_level_store
from stream_spine import CaptureWriter, HealthRegistry, MessageBus, verbatim_msg
from tests.call_count import calls
from tests.capture_store import store_capture
from tests.feed_live_helper import daemon_status
from tests.page_on_socket import Pages
from tests.real_chains import CRWD, MRVL, NFLX
from tests.shared_helpers import end_tree, until
from tests.test_live_push_channel_v1 import listener, page_socket_stats, serve_page_socket
from tests.test_one_levels_producer_v1 import _drain

REPO = Path(__file__).resolve().parent.parent


def _down(status: lmp.DaemonStatus) -> str:
    """Why Schwab is not connected, as the daemon's status says it: the daemon says why."""
    down = status["schwab_down"]
    assert down is not None, status
    return down


def _spy_0dte() -> tuple[dict, list[dict]]:
    """Return SPY's 2026-09-22 same-day chain capture and a copy of each of its contracts."""
    fixture = json.loads(
        (REPO / "tests" / "fixtures" / "real_spy_0dte_chain.json").read_text(encoding="utf-8")
    )
    return fixture, [dict(c) for c in fixture["chain"]]


async def _following(
    daemon, bus, contracts: list, now: float
) -> tuple[asyncio.Event, asyncio.Task]:
    """Start the daemon's follow_market, then put SPY's `contracts` on its bus as the sweep does.

    Return the event that stops it and its task.
    """
    stop = asyncio.Event()
    task = asyncio.create_task(daemon.follow_market(stop))
    await asyncio.sleep(0)
    for topic, msg in chain_messages("SPY", contracts, now, None, None, False):
        bus.publish(topic, msg)
    return stop, task


def test_a_page_is_refused_while_the_program_serves_no_prices():
    """The program's web server answers the page's price socket (/ws) only while it serves prices.

    The program serves prices in live_ui.serve_live_ui: a page that comes before is refused, and
    its reconnect keeps its schedule, never served rows nobody produces.
    """

    async def go():
        sock, url = listener()
        web = capture._PagesServer(
            uvicorn.Config(server.app, **{**capture.PAGES, "lifespan": "off"})
        )
        serving = asyncio.create_task(web.serve(sockets=[sock]))
        try:
            with pytest.raises(InvalidStatus) as refused:
                async with connect(f"{url}/ws"):
                    pass
        finally:
            web.should_exit = True
            await serving
        return refused.value.response.status_code

    assert asyncio.run(asyncio.wait_for(go(), 30)) == 403


def test_the_stop_takes_only_this_checkouts_processes(tmp_path):
    """launch.stop finds the program by launch.running.

    Of two processes started the same way, the
    one started in this checkout's folder (as its batch is) is found, and the one started in
    another folder (another checkout's program, a test's) is not, so the stop never waits on it
    instead of this one. Induced test condition: two sleeping Pythons started by a script of this
    test's own.
    """
    start = ["-c", f"import time; time.sleep(60)  # {os.getpid()}-{uuid.uuid4().hex}"]
    ours, theirs = (
        subprocess.Popen([sys.executable, *start], cwd=cwd) for cwd in (launch.ROOT, tmp_path)
    )
    try:

        def found_ours() -> set[int] | None:
            found = {p.pid for p in launch.running(start, runtime_root())}
            return found if ours.pid in found else None

        found = asyncio.run(until(found_ours, seconds=10))
        assert isinstance(found, set), found
        theirs_tree = {theirs.pid} | {
            c.pid for c in psutil.Process(theirs.pid).children(recursive=True)
        }
        assert ours.pid in found, f"this checkout's process {ours.pid} was not found: {found}"
        assert not found & theirs_tree, (
            f"another checkout's process was taken for this one's: {found & theirs_tree}"
        )
    finally:
        for p in (ours, theirs):
            end_tree(p)


def test_the_stop_takes_only_this_runtimes_processes(tmp_path):
    """launch.running takes a process of this checkout as the runtime's only when it runs there.

    INDUCED: two sleeping Pythons run the same line from this checkout, one in the runtime asked
    about and one in another, as a full test run starts other tests' programs from the checkout,
    each in a runtime of its own (ED_RUNTIME_ROOT). Only the first is the runtime's, so the stop
    waits on it alone. Each is taken with the processes under it (a venv's python.exe runs the
    interpreter as its child).
    """
    ours, other = tmp_path / "ours", tmp_path / "other"
    start = ["-c", f"import time; time.sleep(60)  # {os.getpid()}-{uuid.uuid4().hex}"]
    started = {
        runtime: subprocess.Popen(
            [sys.executable, *start],
            cwd=launch.ROOT,
            env={**os.environ, "ED_RUNTIME_ROOT": str(runtime)},
        )
        for runtime in (ours, other)
    }
    try:
        found = {p.pid for p in launch.running(start, ours)}
        trees = {
            runtime: {proc.pid, *(c.pid for c in psutil.Process(proc.pid).children(recursive=True))}
            for runtime, proc in started.items()
        }
    finally:
        for proc in started.values():
            end_tree(proc)
    assert found, "the runtime's own process is taken"
    assert found <= trees[ours], (found, trees)
    assert not found & trees[other], f"another runtime's process was taken: {found, trees}"


def test_a_chain_sweep_that_ends_on_an_error_is_logged(tmp_path, caplog):
    """A forced thread error ends the sweep's thread and run_chains, logged with its traceback.

    The sweep's client raises an error the sweep does not catch (one
    not an Exception), its thread ends, the daemon's log has it with its traceback, and
    run_chains ends with it, before any stop (run then ends the daemon).
    """

    class ForcedThreadError(BaseException):
        pass

    def client():
        raise ForcedThreadError("forced in a chain sweep thread")

    sqlite3.connect(tmp_path / "ed_console.db").close()
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), ["SPY"])

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(
            capture.run_chains(
                daemon,
                tmp_path / "ed_console.db",
                client,
                stop,
                failures=CaptureWriter(tmp_path / "stream_capture.db"),
            )
        )
        await asyncio.wait_for(task, timeout=30)  # the sweep's end ends it, with no stop
        assert not stop.is_set()

    with caplog.at_level("ERROR", logger="capture"):
        asyncio.run(go())
    record = next(r for r in caplog.records if "chain sweep: ended" in r.getMessage())
    assert (
        record.getMessage()
        == "chain sweep: ended on ForcedThreadError: forced in a chain sweep thread"
    )
    assert record.exc_info is not None and record.exc_info[0] is ForcedThreadError


def test_a_chain_that_cannot_be_read_fails_where_the_sweep_reads_it():
    """Induced condition: SPY's 2026-09-22 same-day chain with one contract replaced by text.

    Text, not a contract, so reading the chain raises, where it is read once: as the sweep puts
    it on the bus (chain_messages), before any reader takes it.
    """
    _fixture, contracts = _spy_0dte()
    contracts[0] = "not a contract"
    with pytest.raises(AttributeError, match="get"):
        chain_messages("SPY", contracts, time_et.now(), None, None, False)


def test_a_contract_with_no_symbol_is_left_out_of_the_recorded_strikes():
    """Induced condition: SPY's 2026-09-22 same-day chain with one contract's symbol taken out.

    On the daemon's bus. The strike ladders the daemon records from hold every other contract
    and no blank symbol (rule 2: no symbol is no contract to stream or record), and
    follow_market keeps running.
    """
    fixture, contracts = _spy_0dte()
    del contracts[0]["symbol"]
    bus = MessageBus()
    now = fixture["ts_utc"]
    daemon = capture.Daemon(bus, HealthRegistry(), ["SPY"], clock=lambda: now)

    async def go():
        stop, task = await _following(daemon, bus, contracts, now)
        await until(lambda: "SPY" in daemon._ladders or task.done(), 5)
        running = not task.done()
        stop.set()
        await asyncio.wait_for(task, timeout=10)
        return running

    assert asyncio.run(go())
    held = [s for _exp, _ends, by in daemon._ladders["SPY"] for syms in by.values() for s in syms]
    assert None not in held
    assert len(held) == len(contracts) - 1


def test_a_contract_with_no_side_is_left_out_of_the_option_rule_on_a_price():
    """Induced condition: SPY's 2026-09-22 same-day chain with one contract's putCall taken out.

    Captured 16:46 UTC, at that time, arriving before SPY has a price. When SPY's price comes
    the option rule orders the chain without it (rule 2: no side is no contract to stream), and
    follow_market keeps running.
    """
    fixture, contracts = _spy_0dte()
    del contracts[0]["putCall"]
    no_side = contracts[0]["symbol"]
    bus = MessageBus()
    now = fixture["ts_utc"]
    daemon = capture.Daemon(bus, HealthRegistry(), ["SPY"], clock=lambda: now)

    async def go():
        stop, task = await _following(daemon, bus, contracts, now)
        await until(lambda: "SPY" in daemon._ladders or task.done())  # the chain is taken first
        bus.publish(
            "quote.SPY",
            verbatim_msg(
                key="SPY",
                src="schwab_l1",
                ts_recv=now,
                content={"key": "SPY", "LAST_PRICE": fixture["spot"]},
            ),
        )
        await until(lambda: "SPY" in daemon._ranked or task.done(), 5)
        running = not task.done()
        stop.set()
        await asyncio.wait_for(task, timeout=10)
        return running

    lmp._by_ticker.pop("SPY", None)
    try:
        assert asyncio.run(go())
        assert no_side not in daemon._ranked["SPY"]
        assert len(daemon._ranked["SPY"]) == len(contracts) - 1
    finally:
        lmp._by_ticker.pop("SPY", None)  # the plane row its price wrote


def test_a_plane_row_listener_that_fails_ends_the_market_follower():
    """Induced condition: a row listener that raises, added through the plane's own listener API.

    Added through add_row_listener. SPY's price (its 2026-09-22 capture's) reaches the plane:
    follow_market ends on the listener's error instead of the plane swallowing it.
    """
    fixture, _contracts = _spy_0dte()
    bus = MessageBus()
    daemon = capture.Daemon(bus, HealthRegistry(), ["SPY"])

    def failing(ticker):
        raise RuntimeError(f"a listener that fails on {ticker}")

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(daemon.follow_market(stop))
        await asyncio.sleep(0)
        bus.publish(
            "quote.SPY",
            verbatim_msg(
                key="SPY",
                src="schwab_l1",
                ts_recv=fixture["ts_utc"],
                content={"key": "SPY", "LAST_PRICE": fixture["spot"]},
            ),
        )
        await asyncio.wait_for(task, timeout=10)

    lmp.add_row_listener(failing)
    try:
        with pytest.raises(RuntimeError, match="a listener that fails on SPY"):
            asyncio.run(go())
    finally:
        lmp.remove_row_listener(failing)
        lmp._by_ticker.pop("SPY", None)  # the plane row its price wrote


def test_why_schwab_is_not_connected_reaches_the_log_and_api_health(tmp_path, caplog):
    """The daemon's one client, built by the real builder from a token file that does not exist.

    The connection fails; the daemon's log has why, with its traceback, and its heartbeat, taken
    from the daemon's price socket as the console takes it, gives /api/health the same words with
    since when.
    """
    schwab_client = capture.OneSchwabClient(
        lambda: build_client_from_token(
            str(tmp_path / "missing_token.json"), "LiveLookingKey", "LiveLookingSecret"
        )
    )
    bus = MessageBus()
    daemon = capture.Daemon(bus, HealthRegistry(), ["SPY"])
    sock, url = listener()

    async def go():
        stop = asyncio.Event()
        ui = asyncio.create_task(serve_page_socket(stop, sock, {"heartbeat_fn": daemon.status}))
        run = asyncio.create_task(daemon.run(schwab_client, stop))
        # run() logs why before it sets the status that says so
        await until(lambda: _down(daemon.status(time_et.now())).startswith("NOT CONNECTED"))
        async with connect(f"{url}/ws", max_size=None) as ws:
            await ws.send(json.dumps({"op": "subscribe", "symbols": ["SPY"]}))
            while (msg := json.loads(await asyncio.wait_for(ws.recv(), 5)))["type"] != "feed":
                pass
        stop.set()
        await asyncio.gather(ui, run)
        return msg["feed"]

    with caplog.at_level("WARNING", logger="capture"):
        feed = asyncio.run(go())
    assert feed["schwab_socket_open"] is False
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("schwab: connection ended")
    ]
    assert logged and logged[0].startswith(
        "schwab: connection ended (ConnectionError: no Schwab client (Token file not found"
    ), logged
    ended = next(r for r in caplog.records if r.getMessage().startswith("schwab: connection ended"))
    assert ended.exc_info is not None and ended.exc_info[0] is ConnectionError, ended.exc_info
    lmp.record_feed_heartbeat(feed)
    capabilities = server.health()["capabilities"]
    assert "schwab_reason" in capabilities, capabilities
    reason = capabilities["schwab_reason"]
    assert reason is not None, "the daemon says why Schwab is not connected"
    assert re.fullmatch(
        r"NOT CONNECTED since \w{3} \d\d/\d\d \d\d:\d\d [AP]M CT: "
        r"ConnectionError: no Schwab client \(Token file not found.*",
        reason,
        re.S,
    ), reason


def test_a_browser_that_stopped_reading_is_dropped_others_keep_beats_and_the_stop_is_not_held(
    caplog,
):
    """The daemon's price socket and two real browser sockets, one of which stops reading.

    The price socket is serve_live_ui, its heartbeat the daemon's own status, at /ws on the
    program's web server. Of the two real browser sockets, one reads every frame, one stops
    reading once its one-message queue is full. The one that stopped reading is found once (its
    buffers full for HEARTBEAT_SEC, so its beat is not taken), dropped (its connection aborted by
    live_ui.PageSocket: a close frame cannot be written to a browser that does not read), and its
    handler ends; the reading browser takes each of the next four beats in time (no other beat
    fails); the daemon's stop ends the server with no error. Induced test condition: each beat
    carries a 2 MB pad, so the stalled socket's buffers fill in seconds (the real status, a few
    KB, takes far longer).
    """
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), ["SPY"])

    async def go():
        stop = asyncio.Event()
        sock, url = listener()
        daemon_side = asyncio.create_task(
            serve_page_socket(
                stop,
                sock,
                {"heartbeat_fn": lambda now: {**daemon.status(now), "pad": "x" * 2_000_000}},
            )
        )
        stats = await page_socket_stats()
        beats: asyncio.Queue[float] = asyncio.Queue()  # each beat's arrival, as it arrives
        async with (
            connect(f"{url}/ws", max_size=None) as reading,
            connect(f"{url}/ws", max_queue=1, max_size=None, close_timeout=1) as stalled,
        ):

            async def read_all():
                async for frame in reading:
                    if json.loads(frame)["type"] == "feed":
                        beats.put_nowait(time_et.elapsed())

            async def four_beats_after(start: float) -> None:
                taken = 0
                while taken < 4:
                    taken += await beats.get() > start

            reader = asyncio.create_task(read_all())
            await until(lambda: stats.get("clients") == 2, 3)
            await until(lambda: stats.get("clients") == 1, 15)  # the stalled one dropped
            dropped_at, at_drop = time_et.elapsed(), stats["beat_send_failures"]
            await asyncio.wait_for(four_beats_after(dropped_at), 10 * live_ui.HEARTBEAT_SEC)
            missed = stats["beat_send_failures"] - at_drop
            stop.set()
            await asyncio.wait_for(daemon_side, 5)
            reader.cancel()
        return at_drop, missed, stalled.local_address

    at_drop, missed, address = asyncio.run(asyncio.wait_for(go(), 40))
    # the stalled page's beat that was waiting when it was dropped, if one was, ended with it
    assert at_drop <= 1, f"{at_drop} beats failed before the stalled page was dropped"
    assert missed == 0, f"the reading browser missed {missed} beats"
    dropped = [r.getMessage() for r in caplog.records if "stopped reading" in r.getMessage()]
    assert dropped == [
        f"live ui: a page stopped reading (a beat unread); dropping it: {tuple(address)}"
    ], dropped


def test_a_page_whose_buffers_drain_within_a_beat_is_kept(caplog):
    """A page's socket whose writing pauses, then resumes within HEARTBEAT_SEC: the page stays.

    live_ui.PageSocket on a real loopback connection, its flow control called as asyncio calls it
    (INDUCED: the order, a pause and then a resume, where a page reads a burst late): the drop the
    pause set is cancelled, so after more than a beat the connection is open and nothing was said.
    A page that reads a frame late is reading; dropping it would blank its screen.
    """
    config = uvicorn.Config(server.app, ws=live_ui.PageSocket)
    config.load()
    held = ServerState()

    async def go() -> bool:
        loop = asyncio.get_running_loop()
        srv = await loop.create_server(
            lambda: live_ui.PageSocket(config, held, {}), live_ui.CONSOLE_HOST, 0
        )
        port = srv.sockets[0].getsockname()[1]
        _reader, writer = await asyncio.open_connection(live_ui.CONSOLE_HOST, port)
        try:
            await until(lambda: held.connections, 5)
            page = next(iter(held.connections))
            page.pause_writing()  # its buffers full: a drop is due in HEARTBEAT_SEC
            page.resume_writing()  # it read: the drop is called off
            await asyncio.sleep(live_ui.HEARTBEAT_SEC * 1.5)  # INDUCED: past the drop's time
            return page.transport.is_closing()
        finally:
            writer.close()
            srv.close()
            await srv.wait_closed()

    with caplog.at_level("WARNING", logger=live_ui.__name__):
        closed = asyncio.run(asyncio.wait_for(go(), 15))
    assert closed is False, "the page was dropped"
    assert not [r for r in caplog.records if "stopped reading" in r.getMessage()]


@pytest.mark.alone
def test_the_stop_ends_the_real_daemon_and_says_when_it_could_not_ask(tmp_path):
    """The real daemon as its batch runs it, in a folder of its own with launch.py beside it.

    So the stop reaches nothing else; no Schwab token, ports the system picks as it binds them.
    Another checkout's stop leaves it alone. A stop from a runtime where no program made its stop
    request (no lock, or a lock whose holder has ended), so another runtime's, cannot ask it: it
    says so and that the daemon is still running, exit 1. A page on the daemon's own pages' port,
    /ws, is answered with what it subscribed to and takes the daemon's beat; a stop in the
    daemon's runtime, that page connected, ends the daemon and the page's socket with it, exit 0.
    Induced test condition: the runtime folders a stop reads, of the test's own.
    """
    home, other = tmp_path / "checkout", tmp_path / "other" / "checkout"
    for folder in (home, other):
        folder.mkdir(parents=True)
        shutil.copy(launch.ROOT / "launch.py", folder)
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(30)
    env = {
        **os.environ,
        "PYTHONPATH": str(launch.ROOT),
        "ED_RUNTIME_ROOT": str(tmp_path),
        "SCHWAB_TOKEN_PATH": str(tmp_path / "missing_token.json"),
    }
    daemon = subprocess.Popen([sys.executable, *launch.DAEMON_START], cwd=home, env=env)
    started: list[subprocess.Popen] = [daemon]

    def stop(folder: Path, runtime: Path = tmp_path) -> subprocess.Popen:
        started.append(
            subprocess.Popen(
                [sys.executable, "launch.py", "stop"],
                cwd=folder,
                env={**env, "ED_RUNTIME_ROOT": str(runtime)},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
        return started[-1]

    def runtime_holding(lock: str | None) -> Path:
        """Make a runtime folder of its own holding `lock` as its lock (None: no lock)."""
        runtime = tmp_path / f"runtime_{uuid.uuid4().hex}"
        (runtime / "data").mkdir(parents=True)
        if lock is not None:
            (runtime / "data" / "ed.lock").write_text(lock, encoding="utf-8")
        return runtime

    try:
        ports_written = lambda: program_ports(tmp_path / "data" / "stream_capture.db") is not None
        asyncio.run(until(lambda: daemon.poll() is not None or ports_written(), seconds=60))
        assert ports_written(), daemon.poll()
        elsewhere = stop(other)
        out, err = elsewhere.communicate(timeout=60)
        assert (elsewhere.returncode, out) == (0, "Ed Console: not running\n"), err
        assert daemon.poll() is None
        ended_holder = f"{gone.pid}\n{json.dumps(asdict(Ports(console=1)))}\n"
        asked_at = time_et.elapsed()
        not_asked = [stop(home, runtime_holding(lock)) for lock in (None, ended_holder)]
        for p in not_asked:
            out, err = p.communicate(timeout=90)
            # a stop that could not ask answers at once: no wait for an end it did not ask for
            assert time_et.elapsed() - asked_at < launch.STOP_WAIT_SEC, (out, err)
            assert p.returncode == 1, (out, err)
            assert "Ed Console: not asked to stop: " in err
            assert "Ed Console: still running (" in out
        ports = program_ports(tmp_path / "data" / "stream_capture.db")
        assert ports is not None, "the program wrote its ports"
        console = ports.console

        async def page_through_the_stop():
            # unread frames queue without bound, so the page still reads the program's close
            async with connect(f"ws://127.0.0.1:{console}/ws", max_queue=None) as page:
                await page.send(json.dumps({"op": "subscribe", "symbols": ["spy"]}))
                # a beat may come before the subscribe is read: the page's rows only after it
                before = []
                while (frame := json.loads(await asyncio.wait_for(page.recv(), 30)))["type"] != (
                    "symbols"
                ):
                    before.append(frame)
                assert [f.get("rows") for f in before] == [[]] * len(before), before
                frames = [frame, json.loads(await asyncio.wait_for(page.recv(), 30))]
                while frames[-1]["type"] != "feed":
                    frames.append(json.loads(await asyncio.wait_for(page.recv(), 30)))
                stopping = stop(home)
                await asyncio.wait_for(page.wait_closed(), 60)
            return frames, stopping

        frames, stopping = asyncio.run(page_through_the_stop())
        assert frames[0] == {
            "type": "symbols",
            "symbols": [{"requested": "spy", "key": "SPY", "display": "SPY"}],
        }, frames
        assert frames[-1]["feed"]["schwab_socket_open"] is False  # no token: Schwab not reached
        assert daemon.wait(60) == capture.EXIT_STOPPED  # reaped: the stop sees it gone on Linux too
        out, err = stopping.communicate(timeout=60)
        assert (stopping.returncode, out) == (0, "Ed Console: stopped\n"), err
    finally:
        for p in started:
            end_tree(p)


@pytest.mark.alone
def test_the_stop_reads_no_process_parent(tmp_path):
    """A stop in a checkout where nothing runs answers at once.

    It does so though reading a process's parent is slow, as psutil's is on Windows (one
    snapshot of every process per parent), and so is reading a process's folder, as psutil's is
    for a process whose memory gives a partial copy (it retries for a second; a sandboxed
    browser's does): the scan asks no parent, and no folder of a process whose line does not run
    the program. Induced test condition: each parent read and each folder read held for 1 s.
    """
    home, slow = tmp_path / "checkout", tmp_path / "slow"
    for folder in (home, slow):
        folder.mkdir()
    shutil.copy(launch.ROOT / "launch.py", home)
    (slow / "sitecustomize.py").write_text(
        "import time\n\nimport psutil\n\nplatform = psutil._psplatform.Process\n"
        "read = platform.ppid\nplatform.ppid = lambda self: time.sleep(1) or read(self)\n"
        "folder = platform.cwd\nplatform.cwd = lambda self: time.sleep(1) or folder(self)\n",
        encoding="utf-8",
    )
    stopping = subprocess.run(
        [sys.executable, "launch.py", "stop"],
        cwd=home,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(slow), str(launch.ROOT)))},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (stopping.returncode, stopping.stdout) == (0, "Ed Console: not running\n"), (
        stopping.stderr
    )


@pytest.mark.alone
def test_a_daemon_that_ends_without_being_asked_is_not_reported_stopped(tmp_path):
    """The real daemon found while it loads, its stop request not made yet, then ending on its own.

    The stop could not ask it, so it answers at once, never "stopped": still running, exit 1, with
    no wait for an end it did not ask for. The daemon then ends on its own,
    because its pages' port is held, the code its window restarts on. Induced test condition: the
    daemon's load is held until the stop has found it and said it could not ask it, however late
    the stop starts.
    """
    home, site = tmp_path / "checkout", tmp_path / "site"
    for folder in (home, site):
        folder.mkdir()
    shutil.copy(launch.ROOT / "launch.py", home)
    asked = tmp_path / "the stop asked"
    (site / "sitecustomize.py").write_text(
        "import pathlib, sys, time\n"
        'if "-m" in sys.orig_argv:\n'
        f"    while not pathlib.Path({str(asked)!r}).exists():\n"
        "        time.sleep(0.05)\n",
        encoding="utf-8",
    )
    with socket.create_server((live_ui.CONSOLE_HOST, 0)) as held:  # where the daemon binds
        env = {
            **os.environ,
            "PYTHONPATH": str(launch.ROOT),
            "ED_RUNTIME_ROOT": str(tmp_path),
            "ED_CONSOLE_PORT": str(held.getsockname()[1]),
            "SCHWAB_TOKEN_PATH": str(tmp_path / "missing_token.json"),
        }
        loading = {**env, "PYTHONPATH": os.pathsep.join((str(site), str(launch.ROOT)))}
        daemon = subprocess.Popen([sys.executable, *launch.DAEMON_START], cwd=home, env=loading)
        started: list[subprocess.Popen] = [daemon]
        try:
            stopping = subprocess.Popen(
                [sys.executable, "launch.py", "stop"],
                cwd=home,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            started.append(stopping)
            said: list[str] = []
            told, warned = stopping.stdout, stopping.stderr
            assert told is not None and warned is not None, "both pipes asked for"

            def take_the_answer():
                # the stop found the daemon and could not ask it (no stop request yet): the
                # daemon's load goes on
                for line in warned:
                    said.append(line)
                    if "Ed Console: not asked to stop: " in line:
                        asked.write_text("", encoding="utf-8")

            reader = threading.Thread(target=take_the_answer, daemon=True)
            reader.start()
            assert daemon.wait(60) == 1  # reaped: the stop sees it gone on Linux too
            out = told.read()
            stopping.wait(60)
            reader.join(60)
            told.close()  # both read to their end: the pipes are closed
            warned.close()
            err = "".join(said)
        finally:
            for p in started:
                end_tree(p)
    assert stopping.returncode == 1, (out, err)
    assert "Ed Console: not asked to stop: " in err
    assert "Ed Console: still running (" in out
    assert "stopped" not in out


def test_a_process_that_only_names_the_console_is_not_the_console():
    """A shell and Pythons in the checkout that name the program are not taken for it.

    They name it (Ed Console, capture_main) in their text or as an argument of their own, as a
    process search does.
    """
    named = launch.DAEMON_START[-1]
    wait = ["cmd", "/c", f"ping -n 30 127.0.0.1 >nul & rem {named}"]
    if sys.platform != "win32":
        wait = ["sh", "-c", f"sleep 30; echo {named}"]
    sleep = "import time; time.sleep(30)"
    searches = [
        subprocess.Popen(argv, cwd=launch.ROOT)
        for argv in (
            wait,
            [sys.executable, "-c", f"{sleep}  # {named}"],
            [sys.executable, "-c", sleep, named],
            [sys.executable, "-c", sleep, *launch.DAEMON_START],
        )
    ]
    try:
        for p in searches:
            asyncio.run(
                until(lambda p=p: named in " ".join(psutil.Process(p.pid).cmdline()), seconds=10)
            )
            assert named in " ".join(psutil.Process(p.pid).cmdline())
        found = {p.pid for p in launch.running(launch.DAEMON_START, runtime_root())}
        assert not found & {p.pid for p in searches}
    finally:
        for p in searches:
            end_tree(p)


def test_a_module_that_fails_to_load_shows_its_reason_in_the_daemons_window(tmp_path):
    """The daemon run as its window runs it (`python`), with schwab-py missing.

    Its error output, the window, has why, and it exits 1, which the window restarts on.
    """
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        "import sys\n"
        "class _Missing:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'schwab' or name.startswith('schwab.'):\n"
        "            raise ModuleNotFoundError(f\"No module named '{name}'\", name=name)\n"
        "sys.meta_path.insert(0, _Missing())\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": str(site), "ED_RUNTIME_ROOT": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, "-m", "app.market_data.schwab.streaming.capture_main"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 1
    assert "ModuleNotFoundError: No module named 'schwab'" in done.stderr, done.stderr


def test_a_daemon_whose_pages_port_is_held_ends_at_once_with_why_and_its_window_restarts_it(
    tmp_path,
):
    """Another socket holds the pages' port (the page's price socket's too).

    The daemon, run as
    its window runs it, ends as it opens its sockets, with the bind's error naming the port in its
    log and an exit code its window restarts on (not EXIT_STOPPED), instead of running with no
    browser served.
    """
    with socket.create_server((live_ui.CONSOLE_HOST, 0)) as held:  # where the daemon binds
        port = held.getsockname()[1]
        env = {
            **os.environ,
            "ED_RUNTIME_ROOT": str(tmp_path),
            "ED_CONSOLE_PORT": str(port),
            "SCHWAB_TOKEN_PATH": str(tmp_path / "missing_token.json"),
        }
        done = subprocess.run(
            [sys.executable, "-m", "app.market_data.schwab.streaming.capture_main"],
            cwd=REPO,
            env=env,
            capture_output=True,
            timeout=60,
        )
    (path,) = (tmp_path / "logs").glob("stream_capture.*.log")
    log = path.read_text(encoding="utf-8")
    assert done.returncode == 1, (done.returncode, log)
    assert "capture daemon: ended by an error" in log, log
    assert f"({live_ui.CONSOLE_HOST!r}, {port})" in log, log  # the bind names its address
    assert "OSError" in log, log


def _store_as_the_daemon_writes(chain) -> None:
    """Store a real capture as the daemon writes it: one row per expiry, at the capture's time."""
    by_expiry: dict = {}
    for ct in chain.chain:
        by_expiry.setdefault(ct["expirationDate"][:10], []).append(dict(ct))
    for expiry, cts in by_expiry.items():
        store_capture(
            server.get_db().db_path,
            ticker=chain.ticker,
            expiry=expiry,
            contracts=cts,
            spot=chain.spot,
            completeness_basis=CAPTURE_BASIS,
            ts_utc=chain.now.timestamp(),
        )


def test_the_stored_levels_are_priced_while_a_page_on_another_ticker_takes_ticks():
    """At a console start, stored captures are priced while a page views a streamed ticker.

    The stored captures of the tickers the daemon has not delivered yet are priced while a page
    views a ticker whose options stream. Through the real code, on Schwab's
    captures (tests/real_chains.py): CRWD's chain delivered and priced, a page open on it
    (its socket); MRVL's and NFLX's captures stored as the daemon writes them (one row per
    expiry, at each capture's time) and queued by the startup load. Induced test condition: one
    of CRWD's contracts ticks back to back (_on_stream_tick, a reprice on each), so a tick lands
    during every pricing. Both stored captures are priced within 10 s, and CRWD is repriced
    meanwhile.
    """
    tk, stored = "CRWD", (MRVL, NFLX)
    names = tuple(c.ticker for c in stored)
    contracts = [dict(ct) for ct in CRWD.chain]
    for chain in stored:
        _store_as_the_daemon_writes(chain)
    with level_store._lock:  # held by another test on this worker
        for name in names:
            level_store._levels.pop(name, None)
    with server._chains_waiting_lock:
        server._chains_delivered.difference_update(names)
    served = Pages()
    served.open(tk)
    ticking = threading.Event()

    def ticks():
        while not ticking.is_set():
            server._on_stream_tick(contracts[0]["symbol"])
            time.sleep(0)

    ticker = threading.Thread(target=ticks, daemon=True)

    def priced() -> set[str]:
        with level_store._lock:
            return {name for name in names if name in level_store._levels}

    try:
        server._on_chain(
            tk,
            read_chain(contracts),
            CRWD.now.timestamp(),
            None,
            (CRWD.spot, CRWD.now.timestamp()),
            False,
        )
        server.chain_pricing.submit(lambda: None).result(timeout=60)
        done: set[str] = set()

        def load_while_ticking():
            ticker.start()
            try:
                assert server._load_stored_levels(list(names)) == 2
                asyncio.run(until(lambda: priced() == set(names), seconds=10, state=priced))
                done.update(priced())
            finally:
                ticking.set()
                ticker.join(10)

        # every pricing job that ran: the two stored captures', the rest CRWD's reprices
        jobs = calls({"_price_chain": server._price_chain.__code__}, load_while_ticking)
        repriced = jobs["_price_chain"] - len(names)
    finally:
        _drain()  # what still waits is priced
        served.stop()
        with level_store._lock:
            for name in (tk, *names):
                level_store._levels.pop(name, None)
        with server._chains_waiting_lock:
            server._chains_delivered.discard(tk)
        # later tests read the newest capture
        with closing(sqlite3.connect(server.get_db().db_path)) as conn, conn:
            conn.executemany(
                "DELETE FROM complete_chain_captures WHERE ticker=? AND ts_utc=?",
                [(c.ticker, c.now.timestamp()) for c in stored],
            )
    assert repriced > 0, "CRWD took no reprice from its ticks"
    assert done == set(names), f"priced while the page's ticker took ticks: {sorted(done)}"


def test_the_stop_drops_what_waits_to_be_priced_so_the_exit_waits_on_no_pricing():
    """At the stop, the stored captures waiting to be priced are not priced.

    The program's exit waits for the pricing thread (a ThreadPoolExecutor's worker, joined at
    interpreter exit after every pricing queued before it), so what waits at the stop is dropped
    and the exit waits on the one pricing already running. Through the real code, on Schwab's
    captures (tests/real_chains.py): MRVL's and NFLX's stored as the daemon writes them and
    queued by the startup load while a pricing runs. Induced test condition: the running pricing
    is the test's own job on the pricing thread, held until the stop has been made.
    """
    names = (MRVL.ticker, NFLX.ticker)
    for chain in (MRVL, NFLX):
        _store_as_the_daemon_writes(chain)
    with level_store._lock:  # held by another test on this worker
        for name in names:
            level_store._levels.pop(name, None)
    with server._chains_waiting_lock:
        server._chains_delivered.difference_update(names)
    running = threading.Event()
    held = server.chain_pricing.submit(running.wait, 60)
    try:
        assert server._load_stored_levels(list(names)) == 2  # both wait behind the running one
        server.stop_terrain_loop()
    finally:
        running.set()
        held.result(timeout=60)
        server.chain_pricing.submit(lambda: None).result(timeout=60)  # what was queued has run
        with level_store._lock:
            priced = {name for name in names if level_store._levels.pop(name, None) is not None}
        # later tests read the newest
        with closing(sqlite3.connect(server.get_db().db_path)) as conn, conn:
            conn.executemany(
                "DELETE FROM complete_chain_captures WHERE ticker=? AND ts_utc=?",
                [(c.ticker, c.now.timestamp()) for c in (MRVL, NFLX)],
            )
    assert priced == set(), f"priced after the stop: {sorted(priced)}"
    with server._chains_waiting_lock:
        assert server._chains_waiting == {}


def test_a_database_path_under_backups_is_refused_as_any_other_non_canonical_path(tmp_path):
    """No database backups are kept (operator 2026-10-10).

    A path under backups/db/ is no class of its own. The console's database (db.EdDB) refuses it
    as it refuses every path but the canonical one, named unknown.
    """
    with pytest.raises(ValueError, match=r"non-canonical database path"):
        db.EdDB(tmp_path / "backups" / "db" / "ed_console.db", allow_noncanonical=False)


@pytest.fixture
def said(caplog):
    """Return each message the test logged that begins with a prefix, as a function of it."""

    def logged(prefix: str) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]

    return logged


def test_the_levels_loop_says_once_what_it_waits_for_then_that_the_wait_is_over(caplog, said):
    """The console started before the daemon's first heartbeat: its levels loop waits for it.

    It says what it waits for at once, and again only every WAITING_LOG_EVERY_SEC, never at each
    half-second look: over a wait of more than a second it says so once. Once the heartbeat
    names the watchlist (INDUCED: one ticker the database holds nothing of, at MRVL's captured
    chain's instant) it says the wait is over, with how long it took.
    """
    assert lmp.watchlist() is None, "no heartbeat yet"
    stop = threading.Event()
    loop = threading.Thread(target=server._terrain_loop, args=(stop, 60.0), name="terrain-loop")
    waited = "waiting for the capture daemon's heartbeat"
    with caplog.at_level("INFO", logger="ed_server"):
        loop.start()
        try:
            threading.Event().wait(1.2)  # at least two more half-second looks
            before = said(waited)
            lmp.record_feed_heartbeat(
                daemon_status(MRVL.now.timestamp(), schwab_socket_open=True, watchlist=["ZZZZ"])
            )
            asyncio.run(until(lambda: said("done waiting for the capture daemon's"), 30))
        finally:
            stop.set()
            loop.join(10)
    assert not loop.is_alive(), "the stop did not end the loop"
    assert len(before) == 1 and before[0].endswith("(0 s so far)"), before
    assert len(said("done waiting for the capture daemon's heartbeat")) == 1


def test_a_stop_before_the_daemon_says_the_watchlist_ends_the_levels_loop_quietly():
    """The console stopped before the daemon's first heartbeat: no watchlist was ever said.

    The levels loop's wait ends with the stop, and the loop ends there, loading and publishing
    nothing for a watchlist it does not have.
    """
    assert lmp.watchlist() is None
    stop = threading.Event()
    stop.set()
    server._terrain_loop(stop)
    assert lmp.watchlist() is None


def test_the_levels_loop_logs_its_status_each_time_one_is_due(caplog):
    """Once the daemon has said what the watchlist is: the status line, each time one is due.

    INDUCED: a status due every 0.05 s, where the program's is every STATUS_EVERY_SEC, and a
    watchlist of one ticker the database holds nothing of, in a heartbeat at MRVL's captured
    chain's instant, long past, so the daemon is not reporting. The loop waits for each status
    itself, and the stop ends that wait at once.
    """
    lmp.record_feed_heartbeat(
        daemon_status(MRVL.now.timestamp(), schwab_socket_open=True, watchlist=["ZZZZ"])
    )
    stop = threading.Event()
    loop = threading.Thread(target=server._terrain_loop, args=(stop, 0.05), name="terrain-loop")

    def statuses() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.getMessage().startswith("alive | ")]

    with caplog.at_level("INFO", logger="ed_server"):
        loop.start()
        try:
            asyncio.run(until(lambda: len(statuses()) >= 2, 30, state=statuses))
        finally:
            stop.set()
            loop.join(10)
    assert not loop.is_alive(), "the stop did not end the loop's wait"
    assert all(" | last watchlist: 1 tickers (daemon not reporting) | " in s for s in statuses())


def test_the_levels_loop_logs_a_failed_status_and_goes_on(caplog, said):
    """INDUCED: once the loop runs, the daemon's heartbeat names a watchlist entry not a ticker.

    Each status it runs then fails (a None has no storage key): the loop logs the failure with its
    kind and keeps its time, and once the heartbeat names a ticker again its status is logged
    again. A failure it let out would end the loop, and with it the status line and the price
    levels of each new session. The status every 0.05 s and the heartbeat at MRVL's captured
    chain's instant, as in the test above.
    """

    def beat(watchlist: list[str | None]) -> None:
        lmp.record_feed_heartbeat(
            daemon_status(MRVL.now.timestamp(), schwab_socket_open=True, watchlist=watchlist)
        )

    def every() -> list[str]:  # what was logged, for a wait that ends empty
        return said("")

    beat(["ZZZZ"])
    stop = threading.Event()
    loop = threading.Thread(target=server._terrain_loop, args=(stop, 0.05), name="terrain-loop")
    with caplog.at_level("INFO", logger="ed_server"):
        loop.start()
        try:
            asyncio.run(until(lambda: said("alive | "), 30, state=every))
            beat([None])
            asyncio.run(until(lambda: said("levels loop: "), 30, state=every))
            beat(["ZZZZ"])
            logged = len(said("alive | "))
            asyncio.run(until(lambda: len(said("alive | ")) > logged, 30, state=every))
        finally:
            stop.set()
            loop.join(10)
    assert not loop.is_alive(), "the stop did not end the loop's wait"
    assert said("levels loop: AttributeError: "), said("levels loop: ")


#: the levels loop in a program whose database cannot be read: the child's lines, as JSON
_START_FAILS = """
import json, logging, sys, threading
import live_market_plane as lmp
import server
from tests.feed_live_helper import daemon_status
said = []
class Kept(logging.Handler):
    def emit(self, record):
        said.append((record.levelname, record.getMessage()))
logging.getLogger().addHandler(Kept())
logging.getLogger().setLevel(logging.INFO)
lmp.record_feed_heartbeat(
    daemon_status(float(sys.argv[1]), schwab_socket_open=True, watchlist=["ZZZZ"])
)
stop = threading.Event()
loop = threading.Thread(target=server._terrain_loop, args=(stop, 0.05), daemon=True)
loop.start()
for _ in range(400):
    if sum(m.startswith("alive | ") for _l, m in said) >= 3 or stop.wait(0.05):
        break
alive = loop.is_alive()
stop.set()
loop.join(10)
print(json.dumps({"alive": alive, "said": said}))
"""


def test_a_levels_loop_whose_start_fails_says_why_and_runs_on(tmp_path):
    """INDUCED: the program's database is not a database, so the levels loop's start fails.

    In a program of its own (its runtime root a scratch folder whose data/ed.db holds bytes that
    are no SQLite file), the loop's start (the stored crosses read) fails: it is logged with its
    error, the status line goes on each time one is due, and each status tries the start again.
    """
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "ed.db").write_bytes(b"not a database" * 100)
    repo = Path(__file__).resolve().parent.parent
    done = subprocess.run(
        [sys.executable, "-c", _START_FAILS, str(MRVL.now.timestamp())],
        cwd=repo,
        env={**os.environ, "ED_RUNTIME_ROOT": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout.strip().splitlines()[-1])
    failed = [m for lv, m in out["said"] if lv == "WARNING" and "its start failed" in m]
    statuses = [m for _lv, m in out["said"] if m.startswith("alive | ")]
    assert out["alive"], "the levels loop ended"
    assert failed and "DatabaseError" in failed[0], out["said"]
    assert len(statuses) >= 3 and len(failed) >= 2, "each status tries the start again"


def test_the_first_levels_wait_for_the_record_the_start_read_back(caplog):
    """A start's first price levels are built once the bar writer has written the record read back.

    The record a start reads back (its recorded bars and price history) is written by the bar
    writer first, which then says so (SERVICES.read_back); until then the levels loop builds no
    levels, so none is built from bars and candles not yet held, each family shown absent though
    the record holds it. INDUCED: the bar writer still writing (its read-back not yet said), and a
    watchlist of one stand-in ticker held nowhere, in a heartbeat at MRVL's captured chain's
    instant, long past.
    """
    tk = "ZZREADBACK"
    lmp.record_feed_heartbeat(
        daemon_status(MRVL.now.timestamp(), schwab_socket_open=True, watchlist=[tk])
    )
    said, server.SERVICES.read_back = server.SERVICES.read_back, threading.Event()
    stop = threading.Event()
    loop = threading.Thread(target=server._terrain_loop, args=(stop, 3600.0), name="terrain-loop")

    def published() -> list[str]:
        return [d for t, d in price_level_store._MATERIALIZED_SNAPSHOTS if t == tk]

    def waiting() -> list[str]:
        return [r.getMessage() for r in caplog.records if "the record read back" in r.getMessage()]

    with caplog.at_level("INFO", logger="ed_server"):
        loop.start()
        try:
            # the loop's first step once the heartbeat is in: its wait, or levels built at once
            asyncio.run(until(lambda: waiting() or published(), 30, state=waiting))
            before = published()
            server.SERVICES.read_back.set()  # the bar writer has written the record read back
            asyncio.run(until(published, 30, state=published))
        finally:
            stop.set()
            loop.join(10)
            server.SERVICES.read_back = said
            for key in [k for k in price_level_store._MATERIALIZED_SNAPSHOTS if k[0] == tk]:
                price_level_store._MATERIALIZED_SNAPSHOTS.pop(key)
    assert before == [], "levels built before the record read back was written"


def test_the_stored_chains_are_priced_while_the_record_read_back_is_written():
    """A start's stored option levels are priced at once; only its price levels wait.

    A stored chain's levels read no bar, so the levels loop queues the stored chains before it
    waits for the bar writer's read-back (SERVICES.read_back). Through the real code, on
    Schwab's capture of MRVL (tests/real_chains.py) stored as the daemon writes it. INDUCED: the
    bar writer still writing its read-back, and a heartbeat at MRVL's captured chain's instant
    whose watchlist is MRVL alone.
    """
    _store_as_the_daemon_writes(MRVL)
    with level_store._lock:  # held by another test on this worker
        level_store._levels.pop(MRVL.ticker, None)
    with server._chains_waiting_lock:
        server._chains_delivered.discard(MRVL.ticker)
    lmp.record_feed_heartbeat(
        daemon_status(MRVL.now.timestamp(), schwab_socket_open=True, watchlist=[MRVL.ticker])
    )
    said, server.SERVICES.read_back = server.SERVICES.read_back, threading.Event()
    stop = threading.Event()
    loop = threading.Thread(target=server._terrain_loop, args=(stop, 3600.0), name="terrain-loop")

    def priced() -> bool:
        with level_store._lock:
            return MRVL.ticker in level_store._levels

    loop.start()
    try:
        asyncio.run(until(priced, 60, state=priced))
        written = server.SERVICES.read_back.is_set()
    finally:
        stop.set()
        loop.join(10)
        server.SERVICES.read_back = said
        _drain()  # what still waits is priced
        with level_store._lock:
            level_store._levels.pop(MRVL.ticker, None)
        with closing(sqlite3.connect(server.get_db().db_path)) as conn, conn:
            conn.execute(
                "DELETE FROM complete_chain_captures WHERE ticker=? AND ts_utc=?",
                (MRVL.ticker, MRVL.now.timestamp()),
            )
    assert not written, "priced only once the read-back was written"


def _levels_loops() -> set[threading.Thread]:
    """Return the levels loops running now (start_terrain_loop names each thread)."""
    return {t for t in threading.enumerate() if t.name == "terrain-loop" and t.is_alive()}


def test_a_stop_then_a_start_ends_the_stopped_levels_loop():
    """A stop followed at once by a start, as each console a test opens and closes does.

    The stopped loop ends, waiting for no wake of its own, and the new start runs the one loop.
    Through the real start and stop (start_services' and stop_services'), before the daemon says
    what the watchlist is, so each loop waits for it.
    """
    assert lmp.watchlist() is None
    before = _levels_loops()
    server.start_terrain_loop()
    stopped = _levels_loops() - before
    server.stop_terrain_loop()
    server.start_terrain_loop()
    try:
        for thread in stopped:
            thread.join(timeout=10)
        assert stopped and not any(t.is_alive() for t in stopped), "the stopped loop runs on"
        assert len(_levels_loops() - before) == 1
    finally:
        server.stop_terrain_loop()


def test_a_second_start_runs_no_second_levels_loop_and_the_stop_ends_a_waiting_reprice():
    """A start while the levels loop runs starts none; the stop cancels a reprice that waits.

    Through the real start and stop: the second start leaves the one loop; a reprice timer armed
    (as a tick sooner than REPRICE_EVERY_SEC arms it) is cancelled by the stop, and a timer that
    fires after the stop queues nothing (it finds itself dropped).
    """
    before = _levels_loops()
    server.start_terrain_loop()
    server.start_terrain_loop()
    try:
        assert len(_levels_loops() - before) == 1
        with server._reprice_lock:
            server._arm_reprice("ZZSTOPPED", 30.0)
            armed = server._reprice_timers["ZZSTOPPED"]
    finally:
        server.stop_terrain_loop()
    armed.join(timeout=5)
    assert not armed.is_alive() and "ZZSTOPPED" not in server._reprice_timers
    server._reprice_due("ZZSTOPPED", 0.0)  # its handler, run after the stop (dropped: no time read)
    with server._chains_waiting_lock:
        assert "ZZSTOPPED" not in server._chains_waiting


def test_the_program_listens_on_this_computer_alone():
    """The program's one listening socket, its pages and /ws, is bound to 127.0.0.1 alone.

    The operator opens the console on this computer only (2026-11-27): no other machine on the
    network reaches its pages or its socket. The port is the system's pick (conftest).
    """
    with capture.open_sockets() as sock:
        assert sock.getsockname()[0] == "127.0.0.1"


def test_a_request_naming_another_host_reaches_no_route():
    """INDUCED: requests and a socket naming another host than the console's (DNS rebinding).

    A page another site serves, its name pointed at this computer, reaches the program with its
    own name in Host: every route answers 400 before it runs (the watchlist is neither added to
    nor removed from, the build is not read), and the socket is refused. The console by its
    address or by localhost, with or without its port, is served.
    """
    for host in ("attacker.example", "attacker.example:8000"):
        client = TestClient(server.app, base_url=f"http://{host}")
        assert client.get("/api/build").status_code == 400, host
        assert client.get("/api/health").status_code == 400, host
        assert client.post("/api/watchlist", json={"ticker": "ZZZZ"}).status_code == 400, host
        assert client.delete("/api/watchlist/SPY").status_code == 400, host
        assert client.post("/api/flow-contract", json={"contract": None}).status_code == 400, host
        with pytest.raises(WebSocketDenialResponse):
            client.websocket_connect("/ws").__enter__()
    for own in ("127.0.0.1", "localhost", "127.0.0.1:8000", "localhost:8000"):
        client = TestClient(server.app, base_url=f"http://{own}")
        assert client.get("/api/build").status_code == 200, own


#: a program of its own whose levels pricing has one job running and three queued when its stop
#: comes (server.stop_pricing, as capture.run calls it once the Recorder has ended); each job
#: says when it runs, and the running one ends only after the stop
_QUEUED_AT_THE_STOP = """
import threading

import server

started, release = threading.Event(), threading.Event()


def job(n):
    if n == 0:
        started.set()
        release.wait(60)
    print(f"ran {n}", flush=True)


futures = [server.chain_pricing.submit(job, n) for n in range(4)]
started.wait(60)
server.stop_pricing()
print("cancelled", [f.cancelled() for f in futures[1:]], flush=True)
release.set()
"""


def test_the_stop_lets_go_of_the_levels_pricing_still_queued():
    """The program's stop cancels the pricing still queued; the one running ends.

    INDUCED: one pricing running and three queued as the stop comes, in a program of its own
    (the interpreter's exit is the program's). A pool never shut down runs every queued job
    before the interpreter exits, after the Recorder has ended: each records nothing, no page
    shows it, and the stop waits out them all.
    """
    ran = subprocess.run(
        [sys.executable, "-c", _QUEUED_AT_THE_STOP],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.splitlines() == ["cancelled [True, True, True]", "ran 0"]
