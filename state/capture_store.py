"""Every ticker's newest chain captures, as the sweep took them: the live path's history.

A capture is the chain the sweep stored as a day's close capture (feed.chain_sweep), marked on
its chain messages; the console keeps it here as it arrives (server._on_chain), the newest of each
of the CAPTURE_DAYS newest market days, each a StoredCapture as db.last_capture_per_day reads
them back. A ticker's stored
captures are loaded once, the first time it is asked for (the startup loader, rule 6); from then
on every live reader reads them here, never the database.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from calibration.complete_chain_capture import StoredCapture
from db import last_capture_per_day
from instrument_identity import ticker_storage_key

#: the market days of captures the levels read (today's and the prior day: the two newest)
CAPTURE_DAYS = 2

#: ticker -> its captures, newest first, one per ET date (each a new list, never mutated)
_held: dict[str, list[StoredCapture]] = {}
#: ticker -> the captures kept while its first load reads the database, in arrival order
_kept_while_loading: dict[str, list[StoredCapture]] = {}
#: ticker -> set when its load in progress ends: every other ask waits for that one load
_loading: dict[str, threading.Event] = {}
_lock = threading.Lock()


def held(ticker: str) -> list[StoredCapture] | None:
    """Return the ticker's captures as held, newest first; None before they are loaded."""
    with _lock:
        return _held.get(ticker_storage_key(ticker))


def captures(
    db_path: Path | str,
    ticker: str,
    read: Callable[[Path | str, str, int], list[StoredCapture]] = last_capture_per_day,
) -> list[StoredCapture]:
    """Return the ticker's newest capture of each of its CAPTURE_DAYS newest days, newest first.

    Loaded once from the database the first time the ticker is asked for (its stored history),
    by `read` (last_capture_per_day, here or in a process of its own: server.stored_captures);
    from then on what the sweep marked as captures, kept as they arrive (keep). Asked by two
    threads at once, one loads and the other waits for that load. The load reads with no lock
    held, so keep, on the event loop, never waits on it; a capture kept meanwhile is held beside
    what the load read. A load that fails raises in its asker, and the next ask loads again.
    """
    tk = ticker_storage_key(ticker)
    while True:
        with _lock:
            if tk in _held:
                return _held[tk]
            loads = tk not in _loading
            if loads:
                _loading[tk] = threading.Event()
                _kept_while_loading.setdefault(tk, [])
            ends = _loading[tk]
        if loads:
            break
        ends.wait()  # another ask's load: its captures, or the next ask loads again
    try:
        loaded = read(db_path, tk, CAPTURE_DAYS)
        with _lock:
            for capture in _kept_while_loading.pop(tk, []):
                loaded = _with(capture, loaded)
            _held[tk] = loaded
            return loaded
    finally:
        with _lock:
            del _loading[tk]
        ends.set()


def keep(ticker: str, capture: StoredCapture) -> None:
    """Keep a capture the sweep just stored: the newest of its ET date, ahead of older days.

    Called on the event loop as the chain arrives, so it reads no database and waits on none: a
    ticker whose captures are being loaded holds it for the load, and one never asked for needs
    nothing kept, for the sweep stores a capture before it delivers its chain
    (feed.chain_sweep.deliver), and the first load reads it.
    """
    tk = ticker_storage_key(ticker)
    with _lock:
        if tk in _held:
            _held[tk] = _with(capture, _held[tk])
        elif tk in _kept_while_loading:
            _kept_while_loading[tk].append(capture)


def _with(capture: StoredCapture, held: list[StoredCapture]) -> list[StoredCapture]:
    """Return `held` with `capture` as the newest of its ET date, ahead of older days."""
    older = [c for c in held if c.et_date != capture.et_date]
    return [capture, *older][:CAPTURE_DAYS]


def newest_ts(db_path: Path | str, ticker: str) -> float | None:
    """When the ticker's newest capture was taken; None with none."""
    held = captures(db_path, ticker)
    return held[0].chain_began_ts if held else None


def clear() -> None:
    """Drop every ticker's captures: each next ask loads its stored ones again (a test's start)."""
    with _lock:
        _held.clear()
        _kept_while_loading.clear()
