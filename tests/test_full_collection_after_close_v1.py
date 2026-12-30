"""The program runs no full garbage collection during the session, and one after each close.

docs/DATA_FLOW.md §3.1: as it starts, the program sets Python's collector so its oldest generation
is not collected by itself (capture.set_collector), and after each close of the last option market
it was running for, it runs one full collection and logs how long it took and what it freed
(capture.collect_after_close). Python's own documents say why (docs/SOURCES.md: python-gc-module,
cpython-gc-design): a full collection's cost "is proportional to the total number of long-lived
objects", and it stops every thread while it runs.

Real data: Schwab's /markets answers as tests/conftest.py holds them: 2026-10-07, 10-08 and 10-09
are market days whose last option market (IND) closes 16:15 ET, and 2026-10-10 is a Saturday with
none. INDUCED: the daemon's clock, which the tests move; the reference cycles, made here so the
count the collection frees is known; a program that has not yet been sent the day's /markets
answer.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import re
import socket
import subprocess
import sys
import weakref
from pathlib import Path

import pytest

import time_et
from app.market_data.schwab.streaming import capture, live_ui
from tests.conftest import MARKETS_ANSWERS
from tests.shared_helpers import et_ts, until

REPO = Path(__file__).resolve().parent.parent
#: the daemon's line for one collection: seconds, objects freed, objects it could not free
_LINE = re.compile(
    r"garbage collection after the close: (\d+\.\d\d) s, (\d+) objects freed, "
    r"(\d+) it could not free"
)
#: reference cycles a test makes
_RINGS = 500


class _Ring:
    """An object that refers to itself: unreachable once dropped, and freed only by a collection."""

    def __init__(self) -> None:
        self.next = self


def _allocate() -> None:
    """Make and drop enough container objects for many young and middle collections."""
    kept: list[list[int]] = []
    for i in range(300_000):
        kept.append([i])
        if len(kept) > 50_000:
            del kept[:25_000]


def _in_the_oldest_generation() -> weakref.ref[_Ring]:
    """Leave _RINGS unreachable cycles in the oldest generation; return a weak hold on one.

    INDUCED: held through one full collection they move to the oldest generation; dropped, only a
    full collection frees them.
    """
    rings = [_Ring() for _ in range(_RINGS)]
    one = weakref.ref(rings[0])
    gc.collect()
    del rings
    return one


def _collections(caplog) -> list[tuple[float, int, int]]:
    """Return each collection the daemon logged: (seconds, objects freed, objects not freed)."""
    found = [_LINE.fullmatch(r.getMessage()) for r in caplog.records if r.name == capture.log.name]
    return [(float(m[1]), int(m[2]), int(m[3])) for m in found if m]


class _Clock:
    """The daemon's clock, at the ET time the test sets (INDUCED), counting each read of it."""

    def __init__(self, at: str) -> None:
        self.at, self.reads = et_ts(at), 0

    def __call__(self) -> float:
        self.reads += 1
        return self.at


async def _looks(clock: _Clock, n: int = 20) -> None:
    """Return once the daemon's loop has looked at `clock` `n` more times."""
    reads = clock.reads + n
    await until(lambda: clock.reads >= reads)


def test_the_collector_as_the_program_sets_it_runs_no_full_collection_by_itself():
    """The oldest generation is left alone; the young and middle keep Python's own thresholds.

    With the collector as the program's start sets it (as tests/conftest.py sets it for every
    test), making and dropping 300,000 containers runs many young and middle collections and not
    one of the oldest generation, and cycles that live there stay until a full collection is
    asked for.
    """
    young, middle, _oldest = gc.get_threshold()
    assert gc.get_threshold() == (young, middle, capture.NO_FULL_COLLECTION)
    one = _in_the_oldest_generation()
    before = gc.get_stats()
    _allocate()
    after = gc.get_stats()
    assert after[0]["collections"] - before[0]["collections"] > 10
    assert after[1]["collections"] - before[1]["collections"] > 1
    assert after[2]["collections"] == before[2]["collections"]
    assert one() is not None  # no full collection ran: the cycle is still held
    assert gc.collect() >= _RINGS and one() is None  # asked for, it frees them


def test_the_program_sets_its_collector_as_it_starts(tmp_path):
    """The real program, run as its window runs it, says in its log how its collector is set.

    Its pages' port is held by another socket, so it ends as it opens its sockets (after the
    start of its log and the setting). The line carries the thresholds read back from the
    collector: Python's own for the young and middle generations, and the oldest never reached.
    """
    young, middle, _oldest = gc.get_threshold()
    with socket.create_server((live_ui.CONSOLE_HOST, 0)) as held:
        env = {
            **os.environ,
            "ED_RUNTIME_ROOT": str(tmp_path),
            "ED_CONSOLE_PORT": str(held.getsockname()[1]),
            "SCHWAB_TOKEN_PATH": str(tmp_path / "missing_token.json"),
        }
        subprocess.run(
            [sys.executable, "-m", "app.market_data.schwab.streaming.capture_main"],
            cwd=REPO,
            env=env,
            capture_output=True,
            timeout=120,
            check=False,
        )
    (path,) = (tmp_path / "logs").glob("stream_capture.*.log")
    log = path.read_text(encoding="utf-8")
    assert (
        f"garbage collection: thresholds {young}, {middle}, {capture.NO_FULL_COLLECTION}: "
        "no full collection in the session, one after each close"
    ) in log, log
    timer = "timer: Windows gives this program 1 ms ticks"
    assert (timer if sys.platform == "win32" else "timer: this system's own") in log, log


#: a program that counts how many 1 ms timed waits end in half a second, as it starts and once
#: it has set its timer as the real program does (capture.set_timer), and prints the two counts
WAITS = (
    "import threading, time\n"
    "from app.market_data.schwab.streaming import capture\n"
    "def waits():\n"
    "    stop, never, count = threading.Event(), threading.Event(), [0]\n"
    "    def waiting():\n"
    "        while not stop.is_set():\n"
    "            never.wait(0.001)\n"
    "            count[0] += 1\n"
    "    thread = threading.Thread(target=waiting)\n"
    "    thread.start()\n"
    "    time.sleep(0.5)\n"
    "    stop.set()\n"
    "    thread.join()\n"
    "    return count[0]\n"
    "before = waits()\n"
    "capture.set_timer()\n"
    "print(before, waits())\n"
)


@pytest.mark.alone
def test_a_timed_wait_ends_when_it_is_due_once_the_program_has_set_its_timer():
    """With the timer as the program's start sets it, a 1 ms wait ends in about a millisecond.

    A thread's wait for the interpreter is a timed wait of 5 ms; Windows ends one on its timer's
    next tick, 15.6 ms for a process that asked for nothing finer (measured 2026-12-29: 33 waits
    of 1 ms ended in half a second as a process starts, 328 to 339 once it asked for 1 ms
    ticks). In a process of its own, as the timer is the process's: at least 150 end in half a
    second once the timer is set, on every system, and no fewer than before it was.
    """
    said = subprocess.run(
        [sys.executable, "-c", WAITS], cwd=REPO, capture_output=True, text=True, timeout=120
    )
    before, after = (int(count) for count in said.stdout.split())
    assert after >= 150, (before, after)
    assert after >= before * 0.8, (before, after)


def test_one_full_collection_runs_after_each_close_and_none_in_the_session(caplog):
    """Wednesday 2026-10-07 15:00 ET to Saturday 10-10: one collection per close, logged.

    In the session nothing is collected from the oldest generation, however often the loop
    looks. Once the last option market has closed (16:15 ET) one full collection runs: it frees
    the cycles and its line gives the count. It does not run again for that close, nor in
    Thursday's session; Thursday's close has its own; a Saturday, with no session, has none.
    """
    clock = _Clock("2026-10-07 15:00")
    seen: dict[str, object] = {}

    async def go() -> None:
        stop = asyncio.Event()
        loop = asyncio.create_task(capture.collect_after_close(clock, stop, every=0.01))
        one = _in_the_oldest_generation()
        oldest = gc.get_stats()[2]["collections"]
        _allocate()
        await _looks(clock)
        seen["in session"] = (
            gc.get_stats()[2]["collections"] - oldest,
            one() is not None,
            len(_collections(caplog)),
        )
        clock.at = et_ts("2026-10-07 16:16")
        await until(lambda: _collections(caplog))
        await _looks(clock)
        seen["after the close"] = (one() is None, len(_collections(caplog)))
        clock.at = et_ts("2026-10-08 10:00")
        two = _in_the_oldest_generation()
        await _looks(clock)
        seen["next session"] = (two() is not None, len(_collections(caplog)))
        clock.at = et_ts("2026-10-08 16:16")
        await until(lambda: len(_collections(caplog)) == 2)
        clock.at = et_ts("2026-10-09 16:20")
        await until(lambda: len(_collections(caplog)) == 3)
        clock.at = et_ts("2026-10-10 12:00")
        await _looks(clock)
        seen["saturday"] = (two() is None, len(_collections(caplog)))
        stop.set()
        await loop

    with caplog.at_level(logging.INFO, logger=capture.log.name):
        asyncio.run(go())
    assert seen["in session"] == (0, True, 0)
    assert seen["after the close"] == (True, 1)
    assert seen["next session"] == (True, 1)
    assert seen["saturday"] == (True, 3)
    first, second, _third = _collections(caplog)
    assert first[1] >= _RINGS and second[1] >= _RINGS  # each freed its day's cycles
    assert first[2] == second[2] == 0  # nothing it could not free


def test_a_start_after_the_close_runs_no_collection_for_it(caplog):
    """A program started after the day's close holds nothing a session left: no collection.

    Wednesday 2026-10-07 17:00 ET, after the 16:15 close, with Schwab's answer for the day held;
    and the same start before any /markets answer has arrived (INDUCED: none held), the answers
    arriving a moment later through the program's own intake. Neither runs a collection for the
    close that came before the start; Thursday's close, which the program runs through, does.
    """
    answers = [
        json.loads(a["body"])
        for a in json.loads(MARKETS_ANSWERS.read_text(encoding="utf-8"))["answers"].values()
        if a["status"] == 200
    ]

    async def started(held: bool) -> tuple[int, int]:
        clock = _Clock("2026-10-07 17:00")
        if not held:
            time_et.HELD.sessions = {}  # INDUCED: a program that has just started holds none
        stop = asyncio.Event()
        loop = asyncio.create_task(capture.collect_after_close(clock, stop, every=0.01))
        await _looks(clock)
        for answer in answers:
            time_et.record_markets(answer)
        await _looks(clock)
        before = len(_collections(caplog))
        clock.at = et_ts("2026-10-08 16:16")
        await until(lambda: len(_collections(caplog)) == before + 1)
        stop.set()
        await loop
        return before, len(_collections(caplog))

    with caplog.at_level(logging.INFO, logger=capture.log.name):
        assert asyncio.run(started(held=True)) == (0, 1)
        assert asyncio.run(started(held=False)) == (1, 2)
