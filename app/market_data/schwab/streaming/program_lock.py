"""The program's lock: one program at a time, where it listens, and how it is asked to stop.

The lock file sits beside the stream database. Its first line is the program's pid, written when
the program takes the lock; its second, written once the program has opened its socket, is the
port it holds (record_ports). The launcher reads it there (program_ports), so the port a page goes
to is the one the program holds, never one chosen before it bound.

The clean stop (launch.py stop) is asked by name, not over a socket (StopRequest, ask_to_stop):
the name is derived from the lock's path (stop_event_name), so each runtime -- production's, a
test's -- has its own and a stop never reaches another runtime's program.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import signal
import sys
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

import psutil

from db_authority import resolve_stream_db_path

log = logging.getLogger(__name__)

#: The program's exit codes that its window (launch.window) never runs it again after: it refused
#: to run (arguments given, or this checkout may not run live: runtime_layout), another program
#: already holds the lock, or it was stopped on request (launch.py stop).
EXIT_REFUSED = 2
EXIT_OWNER_LOCK_HELD = 3
EXIT_STOPPED = 5

#: OpenEventW's right to set an event; WaitForSingleObject's answer for a set one
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102


@dataclass(frozen=True)
class Ports:
    """The port the program's socket holds.

    It serves the console's pages and routes and the page's price socket (/ws).
    """

    console: int


def owner_lock_path(db_path: str | Path | None = None) -> Path:
    """Beside the stream database, so a worktree and production can never both stream."""
    return resolve_stream_db_path(db_path).with_name("ed.lock")


def acquire_owner_lock(db_path: str | Path | None = None) -> tuple[int, Path]:
    """Exclusive pidfile: one program at a time; a lock left by a dead process is reclaimed."""
    lock = owner_lock_path(db_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    for attempt in (1, 2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pid = _holder(lock)
            if pid is not None:
                log.critical("another capture daemon holds %s (pid %s)", lock, pid)
                raise SystemExit(EXIT_OWNER_LOCK_HELD) from None
            if attempt == 1:
                lock.unlink(missing_ok=True)
        else:
            os.write(fd, f"{os.getpid()}\n".encode())
            return fd, lock
    raise SystemExit(f"FATAL: could not acquire {lock}")


def record_ports(fd: int, ports: Ports) -> None:
    """Write the port the program's socket holds as the lock's second line (program_ports)."""
    os.write(fd, f"{json.dumps(asdict(ports))}\n".encode())


def release_owner_lock(fd: int, lock: Path) -> None:
    try:
        os.close(fd)
    finally:
        lock.unlink(missing_ok=True)


def program_ports(db_path: str | Path | None = None) -> Ports | None:
    """Return the port the running program holds (record_ports).

    None while no running program holds the lock, or while it has not opened its socket yet.
    """
    lock = owner_lock_path(db_path)
    try:
        text = lock.read_text()
    except FileNotFoundError:  # no program holds the lock
        return None
    ports = text.partition("\n")[2]
    if _holder(lock) is None or not ports.endswith("\n"):  # a line is whole once it ends
        return None
    return Ports(**json.loads(ports))


def program_pid(db_path: str | Path | None = None) -> int | None:
    """Return the pid of the program holding the lock at owner_lock_path(`db_path`); None: none."""
    return _holder(owner_lock_path(db_path))


def _holder(lock: Path) -> int | None:
    """Return the pid on the lock's first line while the program that wrote the lock runs.

    That program started before it last wrote the lock; a process holding its pid that started
    after (Windows gives an ended process's pid to a new one, as after a power loss or a
    reboot) is another program (psutil knows a process by its pid and its creation time). None
    when the lock is gone, its line holds no pid (a program ended between creating the lock and
    writing it), or its program has ended.
    """
    try:
        text, written = lock.read_text(), lock.stat().st_mtime
    except FileNotFoundError:  # the lock is gone: no program holds it
        return None
    head = text.partition("\n")[0]
    if not head.isdigit():
        return None
    try:
        started = psutil.Process(int(head)).create_time()
    except psutil.NoSuchProcess:
        log.info("the program lock's pid %s has ended", head)
        return None
    return int(head) if started <= written else None


def stop_event_name(db_path: str | Path | None = None) -> str:
    r"""Return the stop event's name for the program whose lock is at owner_lock_path(`db_path`).

    It is in the session namespace (Local\); the rest is a hash of the lock's whole path, so two
    runtimes never share a name.
    """
    lock = os.path.normcase(str(owner_lock_path(db_path).resolve()))
    return "Local\\EdConsoleStop-" + hashlib.sha256(lock.encode("utf-8")).hexdigest()[:32]


# The stop request (StopRequest) and its setter (ask_to_stop), made once a program, by the
# platform it runs on: a named event on Windows, SIGTERM elsewhere (Linux CI). Type checkers
# read this one check (typeshed's own), so each platform's calls are checked as that platform's.
if sys.platform == "win32":
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.CreateEventW.restype = _KERNEL32.OpenEventW.restype = ctypes.c_void_p
    _KERNEL32.CreateEventW.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_wchar_p,
    )
    _KERNEL32.OpenEventW.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p)
    _KERNEL32.SetEvent.argtypes = _KERNEL32.CloseHandle.argtypes = (ctypes.c_void_p,)
    _KERNEL32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    _KERNEL32.WaitForSingleObject.restype = ctypes.c_uint32

    class StopRequest:
        """The program's stop request, which launch.py stop sets (ask_to_stop).

        It is made before the program takes its lock (capture.main), so a program whose pid the
        lock holds can always be asked. It is a named manual-reset event (stop_event_name), made
        by kernel32's CreateEventW with default security: only processes of this user's logon
        session can open it. It needs no port and no secret, and set twice it stays set.
        """

        def __init__(self, db_path: str | Path | None = None) -> None:
            self._closed = False
            self._handle = _KERNEL32.CreateEventW(None, True, False, stop_event_name(db_path))
            if not self._handle:
                raise ctypes.WinError(ctypes.get_last_error())

        def wait(self, seconds: float) -> bool:
            """Whether the stop was asked for, waiting up to `seconds`; a failed wait raises."""
            if self._closed:
                raise ValueError("wait on a closed stop request")
            result = _KERNEL32.WaitForSingleObject(self._handle, round(seconds * 1000))
            if result not in (WAIT_OBJECT_0, WAIT_TIMEOUT):
                raise ctypes.WinError(ctypes.get_last_error())
            return result == WAIT_OBJECT_0

        def close(self) -> None:
            self._closed = True
            _KERNEL32.CloseHandle(self._handle)

    def ask_to_stop(db_path: str | Path | None = None) -> None:
        """Set the stop request (StopRequest) of the program whose lock is at `db_path`'s runtime.

        The lock is owner_lock_path(`db_path`). Raises OSError when there is no request to set:
        no program runs there, or it has not made its request yet.
        """
        name = stop_event_name(db_path)
        handle = _KERNEL32.OpenEventW(EVENT_MODIFY_STATE, False, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error(), f"no stop event {name} to open")
        try:
            if not _KERNEL32.SetEvent(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _KERNEL32.CloseHandle(handle)

else:

    class StopRequest:
        """The program's stop request, which launch.py stop sets (ask_to_stop).

        SIGTERM to the process holding the lock, the platform's own ask to stop, taken by this
        request's handler; close restores the handler it replaced. It names no event, so it
        takes the lock's database path only as Windows' does.
        """

        def __init__(self, _db_path: str | Path | None = None) -> None:
            self._closed = False
            self._asked = threading.Event()
            self._sigterm = signal.signal(signal.SIGTERM, lambda _sig, _frame: self._asked.set())

        def wait(self, seconds: float) -> bool:
            """Whether the stop was asked for, waiting up to `seconds` for it."""
            if self._closed:
                raise ValueError("wait on a closed stop request")
            return self._asked.wait(seconds)

        def close(self) -> None:
            self._closed = True
            signal.signal(signal.SIGTERM, self._sigterm)

    def ask_to_stop(db_path: str | Path | None = None) -> None:
        """Send SIGTERM to the program whose lock is at `db_path`'s runtime (StopRequest).

        Raises FileNotFoundError when no lock is held, ProcessLookupError when its process ended.
        """
        lock = owner_lock_path(db_path)
        if not lock.exists():
            raise FileNotFoundError(f"no program holds {lock}")
        pid = _holder(lock)
        if pid is None:
            raise ProcessLookupError("no running program holds the lock")
        os.kill(pid, signal.SIGTERM)
