"""The program's clean stop by name, through the real code.

program_lock.StopRequest, ask_to_stop and capture.stop_on_request: on Windows a named event in
this user's session, elsewhere SIGTERM to the process holding the lock. The whole path, launch.py
stop against the real program, is tests/test_data_path_startup_v1.py; the stop with held writes,
tests/test_data_path_writer_failures_v1.py.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import psutil
import pytest

import time_et
from app.market_data.schwab.streaming import capture
from app.market_data.schwab.streaming.program_lock import (
    EXIT_OWNER_LOCK_HELD,
    StopRequest,
    acquire_owner_lock,
    ask_to_stop,
    owner_lock_path,
    release_owner_lock,
    stop_event_name,
)
from tests.shared_helpers import until

pytestmark = pytest.mark.rail


async def _waiting(before: set[threading.Thread]) -> None:
    """Return once the program's waiter is in its wait: a thread of its own ("stop request").

    `before` is the threads that ran before the waiter started.
    """
    await until(
        lambda: any(t.name.startswith("stop request") for t in set(threading.enumerate()) - before)
    )


def test_each_runtime_has_its_own_stop_and_a_stop_reaches_only_its_own(tmp_path):
    """Two runtimes, as production's and a test's: a stop reaches only its own runtime's program.

    Their stop events are named apart, in the session namespace; a stop asked in the runtime
    where no program runs is an error, and the other runtime's program is not asked; asked in
    its own, it is.
    """
    ours, theirs = (tmp_path / name / "stream_capture.db" for name in ("ours", "theirs"))
    ours.parent.mkdir()
    assert stop_event_name(ours) != stop_event_name(theirs)
    assert stop_event_name(ours).startswith("Local\\")
    request = StopRequest(ours)
    fd, lock = acquire_owner_lock(ours)
    try:
        with pytest.raises(OSError):
            ask_to_stop(theirs)
        asked_elsewhere = request.wait(0.2)
        ask_to_stop(ours)
        asked_here = request.wait(5)
    finally:
        release_owner_lock(fd, lock)
        request.close()
    assert not asked_elsewhere, "a stop in another runtime reached this program"
    assert asked_here


def test_a_stop_with_no_program_running_is_an_error_to_report(tmp_path):
    """No program runs in the runtime (no lock, no stop event): the stop cannot ask.

    It says why with an OSError, which launch.py stop reports ("not asked to stop") instead of
    crashing.
    """
    with pytest.raises(OSError):
        ask_to_stop(tmp_path / "stream_capture.db")


def test_a_stop_where_the_lock_names_a_program_that_ended_is_an_error_to_report(tmp_path):
    """The lock left by a program that ended without releasing it (its window closed).

    No program runs to ask: the stop says why with an OSError, as with no lock (on POSIX the
    lock's process is gone; on Windows no program holds the stop event). INDUCED: the lock
    holds the pid of a process of the test's own that has ended.
    """
    db = tmp_path / "stream_capture.db"
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait(30)
    owner_lock_path(db).write_text(f"{ended.pid}\n", encoding="utf-8")
    with pytest.raises(OSError):
        ask_to_stop(db)


def test_a_stop_asked_twice_stops_the_program_once(tmp_path, caplog):
    """launch.py stop run twice: the program's stop is set once.

    The request stays set, and the program's one waiter sets the program's stop once and ends.
    """
    db = tmp_path / "stream_capture.db"
    request = StopRequest(db)
    fd, lock = acquire_owner_lock(db)

    async def go():
        stop = asyncio.Event()
        waiter = asyncio.create_task(capture.stop_on_request(stop, request))
        await asyncio.to_thread(ask_to_stop, db)
        await asyncio.to_thread(ask_to_stop, db)
        await asyncio.wait_for(waiter, timeout=10)
        return stop.is_set()

    try:
        with caplog.at_level(logging.INFO, logger=capture.log.name):
            stopped = asyncio.run(go())
    finally:
        release_owner_lock(fd, lock)
        request.close()
    said = [r.getMessage() for r in caplog.records if "stop requested" in r.getMessage()]
    assert stopped
    assert said == ["capture daemon: stop requested (launch.py stop)"], said


def test_a_stop_is_taken_while_every_shared_worker_thread_is_busy(tmp_path):
    """A stop is taken at once while the program's shared worker threads are all busy.

    The panels and the chain sweep keep them busy in market hours. Induced: the loop's default
    pool (the one asyncio.to_thread and the page's panels use) is two threads, both held by work
    that does not end until the test lets it; the stop is asked and must end the waiter well
    within launch.py stop's wait. On 2026-11-16 a stop asked at
    12:16 in market hours was not taken for over 30 s, and launch.py stop said "still running".
    """
    db = tmp_path / "stream_capture.db"
    request = StopRequest(db)
    fd, lock = acquire_owner_lock(db)
    release = threading.Event()
    held = threading.Barrier(3)  # the two shared threads and this test

    def hold() -> None:
        held.wait(10)
        release.wait(60)

    async def go():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        busy = [loop.run_in_executor(None, hold) for _ in range(2)]
        held.wait(10)  # both shared threads are held
        stop, before = asyncio.Event(), set(threading.enumerate())
        waiter = asyncio.create_task(capture.stop_on_request(stop, request))
        await _waiting(before)
        ask_to_stop(db)
        try:
            # taken within its wait, with a second to spare; later raises TimeoutError
            await asyncio.wait_for(waiter, timeout=capture.STOP_WAIT_SEC + 1.0)
            return stop.is_set()
        finally:
            release.set()
            await asyncio.gather(*busy)

    try:
        stopped = asyncio.run(go())
    finally:
        release.set()
        release_owner_lock(fd, lock)
        request.close()
    assert stopped


def test_the_programs_own_stop_ends_the_waiter_at_once(tmp_path):
    """The program stops for another reason while the waiter waits: the waiter ends at once.

    The reason is Ctrl+C or a part that ended; the waiter ends within its wait
    (capture.STOP_WAIT_SEC), so the program's shutdown never waits on it, and nothing was asked.
    """
    request = StopRequest(tmp_path / "stream_capture.db")

    async def go():
        stop, before = asyncio.Event(), set(threading.enumerate())
        waiter = asyncio.create_task(capture.stop_on_request(stop, request))
        await _waiting(before)
        stop.set()
        started = time_et.elapsed()
        await asyncio.wait_for(waiter, timeout=10)
        return time_et.elapsed() - started

    try:
        took = asyncio.run(go())
        asked = request.wait(0)
    finally:
        request.close()
    assert took < capture.STOP_WAIT_SEC + 1.0, f"the waiter held the stop {took:.2f} s"
    assert not asked


def test_a_closed_stop_request_refuses_a_wait_and_a_waiting_program_ends_naming_it(tmp_path):
    """Waiting on a closed request is refused, never read as "not asked yet".

    A wait that answers "not asked" when it could not wait would leave the program deaf to every
    stop, with nothing logged; the waiter raises instead, so the program ends naming it.
    """
    request = StopRequest(tmp_path / "stream_capture.db")
    request.close()
    with pytest.raises(ValueError, match="closed stop request"):
        request.wait(0)

    async def go():
        stop = asyncio.Event()
        await capture.stop_on_request(stop, request)

    with pytest.raises(ValueError, match="closed stop request"):
        asyncio.run(go())


def test_a_lock_whose_pid_a_later_process_holds_is_taken_and_a_running_ones_is_not(tmp_path):
    """INDUCED: the lock a program left at a power loss, its pid now another process's.

    The lock's first line names a running process (this test's own) that started after the lock
    was last written (its time set an hour before that process began, os.utime): the pid was
    given to a new process, as Windows gives an ended process's pid. The next start takes the
    lock. A lock written by a running program after it began is that program's: refused.
    """
    db = tmp_path / "data" / "stream_capture.db"
    lock = owner_lock_path(db)
    lock.parent.mkdir(parents=True)
    me = psutil.Process()
    lock.write_text(f"{me.pid}\n")
    before = me.create_time() - 3600
    os.utime(lock, (before, before))
    fd, taken = acquire_owner_lock(db)
    try:
        assert taken == lock and lock.read_text() == f"{me.pid}\n"
        with pytest.raises(SystemExit) as refused:
            acquire_owner_lock(db)
    finally:
        release_owner_lock(fd, taken)
    assert refused.value.code == EXIT_OWNER_LOCK_HELD
