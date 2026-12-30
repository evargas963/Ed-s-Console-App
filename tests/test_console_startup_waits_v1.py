"""The program's start, as its window shows it.

The console says what it waits for (the daemon's heartbeat, which says what the watchlist is)
and for how long, then that the wait is over. The real program (capture_main: the daemon and
the console's pages in one process) on ports of its own, with no Schwab token (Schwab is not
reached).
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import launch
import time_et
from app.market_data.schwab.streaming import capture, capture_main
from app.market_data.schwab.streaming.program_lock import Ports, ask_to_stop, program_ports
from db import stored_rows
from feed.connection import SERVICES
from tests.shared_helpers import end_tree, until

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent
WINDOWS = sys.platform == "win32"


def test_the_daemons_start_imported_starts_nothing():
    """The daemon's start module runs the program only as a program (`python -m`, its window).

    Imported, as this file imports it and as any tool reading the repository's modules may, it
    starts nothing: the import returned, and it holds the daemon's module as it is.
    """
    assert capture_main.capture is capture


def held_ports(tmp_path: Path) -> Ports | None:
    """Return the ports the program wrote in its lock, as launch.py reads them."""
    return program_ports(tmp_path / "data" / "stream_capture.db")


def answered(tmp_path: Path) -> Ports | TimeoutError:
    """Return the ports once the program's pages answer, as launch.py waits, or why they did not."""
    try:
        return launch.wait_for_pages(30, tmp_path / "data" / "stream_capture.db")
    except TimeoutError as e:
        return e


def program_env(tmp_path: Path) -> dict:
    """Return the program's environment on ports the system picks as it binds them (port 0).

    The program writes them in its lock (held_ports): a port found free and released before
    the program binds it can be taken in between, by any other program's outgoing connection
    among them.
    """
    env = dict(os.environ)
    env.update(
        ED_RUNTIME_ROOT=str(tmp_path),
        ED_CONSOLE_PORT="0",
        SCHWAB_TOKEN_PATH=str(tmp_path / "missing_schwab_token.json"),
        PYTHONIOENCODING="utf-8",
    )
    return env


def start(env: dict, own_group: bool = False) -> tuple[subprocess.Popen, list]:
    """Start the real program; return it and its window's lines, read as it writes them.

    With `own_group`, in a process group of its own on Windows, so a Ctrl+Break reaches it alone.
    """
    program = subprocess.Popen(
        [sys.executable, *launch.DAEMON_START],
        cwd=REPO,
        env=env,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if own_group and WINDOWS else 0,
    )
    lines: list = []
    window = program.stdout
    assert window is not None, "the window is piped"
    threading.Thread(target=lambda: lines.extend(window), daemon=True).start()
    return program, lines


def run_until(env: dict, done) -> str:
    """Run the program until `done(window text)` (120 s at most), then stop it: its window."""
    program, lines = start(env)
    window = lambda: "".join(list(lines))
    try:
        asyncio.run(until(lambda: done(window()) or program.poll() is not None, 120, state=window))
        assert done(window()), window()
    finally:
        end_tree(program)
    return "".join(lines)


def test_an_interrupt_in_the_window_is_the_programs_clean_stop(tmp_path):
    """Ctrl+C or Ctrl+Break in the program's window asks for its one clean stop.

    As `launch.py stop` does: it says so, writes what it holds, and exits EXIT_STOPPED, which its
    window does not restart. The real program in a process group of its own, sent Ctrl+Break on
    Windows (Windows sends a console event to another program's group as Ctrl+Break, not
    Ctrl+C; both take the same handler, capture.INTERRUPTS), Ctrl+C's SIGINT elsewhere.
    """
    program, lines = start(program_env(tmp_path), own_group=True)
    try:
        up = lambda: held_ports(tmp_path) is not None or program.poll() is not None
        asyncio.run(until(up, 120, state=lambda: "".join(lines)))
        assert (ports := held_ports(tmp_path)) is not None, "".join(lines)
        answer = answered(tmp_path)  # a page request, as the browser makes
        assert answer == ports, (answer, "".join(lines))
        os.kill(program.pid, signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGINT)
        code = program.wait(90)
    finally:
        end_tree(program)
    text = "".join(lines)
    assert "Ctrl+C: stopping cleanly" in text, text
    assert code == capture.EXIT_STOPPED, (code, text)
    assert '"GET /api/health' not in text, "a page request is not the window's"


def test_a_stop_with_a_page_open_ends_its_stream_and_does_not_wait_it_out(tmp_path):
    """A page open on the console when the program stops: the stop ends its socket itself.

    The page's one socket (/ws), as the browser holds it: the stop ends that connection itself,
    so the web server closes at once, not after its 10 s graceful timeout, and no connection is
    cancelled (each was logged as a traceback).
    """
    program, lines = start(program_env(tmp_path), own_group=True)
    page = socket.socket()
    try:
        up = lambda: held_ports(tmp_path) is not None or program.poll() is not None
        asyncio.run(until(up, 120, state=lambda: "".join(lines)))
        assert (ports := held_ports(tmp_path)) is not None, "".join(lines)
        pages = ports.console
        answer = answered(tmp_path)
        assert answer == ports, (answer, "".join(lines))
        page.settimeout(30)
        page.connect(("127.0.0.1", pages))
        page.sendall(
            b"GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        got = b""
        while b" 101 " not in got:  # the page's socket is open: the server switched protocols
            chunk = page.recv(4096)
            assert chunk, got
            got += chunk
        asked = time_et.elapsed()
        os.kill(program.pid, signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGINT)
        code = program.wait(90)
        took = time_et.elapsed() - asked
    finally:
        page.close()
        end_tree(program)
    text = "".join(lines)
    assert code == capture.EXIT_STOPPED, (code, text)
    assert "timeout graceful shutdown exceeded" not in text, text
    assert took < 8.0, f"the stop took {took:.1f} s with a page open"


def test_the_waits_own_requests_leave_the_stop_nothing_to_wait_on(tmp_path):
    """launch.py's wait for the pages takes each answer whole, so none of its connections is reset.

    A connection closed on an unread answer is reset. A reset that lands as the program closes
    its own end is refused there (WinError 10054 in asyncio's connection_lost), so the connection
    counts as open until Python's collector frees it, and a stop before then waits the web
    server's 10 s graceful timeout for it.
    INDUCED: the wait asked up to 1,000 times of one program, where a start asks until one answer
    (about 1 unread answer in 150 was reset at that moment), and the stop sent as soon as the
    window shows a reset.
    """
    program, lines = start(program_env(tmp_path), own_group=True)
    try:
        up = lambda: held_ports(tmp_path) is not None or program.poll() is not None
        asyncio.run(until(up, 120, state=lambda: "".join(lines)))
        assert (ports := held_ports(tmp_path)) is not None, "".join(lines)
        for _ in range(1000):
            answer = answered(tmp_path)
            assert answer == ports, (answer, "".join(lines))
            if "ConnectionResetError" in "".join(lines):
                break
        asked = time_et.elapsed()
        os.kill(program.pid, signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGINT)
        code = program.wait(90)
        took = time_et.elapsed() - asked
    finally:
        end_tree(program)
    text = "".join(lines)
    assert code == capture.EXIT_STOPPED, (code, text)
    assert "timeout graceful shutdown exceeded" not in text, text
    assert took < 8.0, f"the stop took {took:.1f} s after the wait's requests"
    assert "ConnectionResetError" not in text, text


def test_a_clean_stop_ends_the_process_once_everything_is_written(tmp_path):
    """Stopped as `launch.py stop` asks, the program writes everything, then its process ends.

    INDUCED: a sitecustomize of the test's own registers, as each interpreter starts, an exit
    handler that writes its process's command line to a file. Python runs such handlers as its
    own end begins, before it collects and frees, one by one, everything the program held
    (Py_FinalizeEx), which took the stop of 2026-11-30 20:05 CT 22.7 s with nothing left to
    write, its one thread in the collector. The program exits EXIT_STOPPED, every line of its log
    file in its window too, its database whole, and the file names no process of the program's:
    not the program, which ends at once, nor a calculation's process, which the stop ends
    (CalcProcess.stop). Python's own resource tracker is passed over, by name: on POSIX a
    spawned process starts it, and it ends the ordinary way once every process of the program
    has (docs/SOURCES.md: python-pipe; it wrote the file on Linux as soon as the stop ended the
    calculations' processes with the program, CI run 52637840945, which named it).
    """
    site = tmp_path / "site"
    site.mkdir()
    teardown = tmp_path / "teardown.txt"
    teardown.touch()
    (site / "sitecustomize.py").write_text(
        "import atexit\nimport sys\n\n\n"
        "def torn_down():\n"
        f"    with open({str(teardown)!r}, 'a', encoding='utf-8') as told:\n"
        "        told.write(' '.join(sys.orig_argv) + '\\n')\n\n\n"
        "atexit.register(torn_down)\n",
        encoding="utf-8",
    )
    program, lines = start({**program_env(tmp_path), "PYTHONPATH": str(site)})
    try:
        up = lambda: held_ports(tmp_path) is not None or program.poll() is not None
        asyncio.run(until(up, 120, state=lambda: "".join(lines)))
        assert held_ports(tmp_path) is not None, "".join(lines)
        ask_to_stop(tmp_path / "data" / "stream_capture.db")
        code = program.wait(90)
    finally:
        end_tree(program)
    window = "".join(lines)
    (path,) = (tmp_path / "logs").glob("stream_capture.*.log")
    logged = path.read_text(encoding="utf-8").splitlines()
    assert code == capture.EXIT_STOPPED, (code, window)
    assert any("capture daemon: stop requested (launch.py stop)" in line for line in logged)
    assert [line for line in logged if line not in window] == [], window
    # the feeds' status the program recorded as it started, in its record after its end
    recorded = stored_rows(
        tmp_path / "data" / "ed.db",
        "stream_feed_status",
        "SELECT DISTINCT feed_service FROM stream_feed_status",
    )
    assert sorted(feed_service for (feed_service,) in recorded) == sorted(SERVICES)
    torn_down = teardown.read_text(encoding="utf-8").splitlines()
    assert [told for told in torn_down if "multiprocessing.resource_tracker" not in told] == [], (
        "an interpreter of the program's tore down what it held, after the program's end"
    )


def test_the_console_says_what_it_waits_for_and_for_how_long(tmp_path):
    """In one program the daemon's heartbeat, with the watchlist, is there before the loop starts.

    Before the console's loop starts: the console says what it needed and that it had it, in
    well under a second.
    """
    env = program_env(tmp_path)
    over = "done waiting for the capture daemon's heartbeat (it says what the watchlist is) after"
    fed = "Live-plane feed started (source=the capture daemon's bus, this program)"
    text = run_until(env, lambda t: over in t and fed in t)
    assert "stored bars" not in text, "nothing is loaded from a database at the start"
    waited = re.search(re.escape(over) + r" ([\d.]+) s", text)
    assert waited is not None, text
    assert float(waited.group(1)) < 1.0, text
    assert "no capture daemon runs in this program" not in text, "the console found its daemon"
