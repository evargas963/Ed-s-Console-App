"""The capture daemon's log (capture.DailyLog): every line, with its wall time, in its day's file.

The newest LOG_DAYS_KEPT days are kept. No file is renamed, so the day changes while another
process holds the day's file open (Windows refuses to rename a file another process holds open).

STAND-IN: a second Python process holding the day's file open, as a log viewer or a second
daemon's start does.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import runtime_layout
from app.market_data.schwab.streaming import capture
from feed import connection
from feed.chain_sweep import price_history_message
from tests.shared_helpers import end_tree, until

REPO = Path(__file__).resolve().parent.parent


def _line(handler: logging.Handler, when: datetime, text: str) -> None:
    record = logging.LogRecord("capture", logging.INFO, __file__, 0, text, None, None)
    record.created = when.timestamp()
    handler.handle(record)


def _run_in_runtime(tmp_path: Path, script: str) -> subprocess.CompletedProcess:
    """Run `script` in a Python of its own under the runtime root `tmp_path`; return its run."""
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env={**os.environ, "ED_RUNTIME_ROOT": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )


def test_a_log_closed_before_its_first_line_closes_nothing_it_did_not_open(tmp_path):
    """The daemon stopping before it logged a line: its log has opened no day's file.

    Its close closes no stream it did not open (logging's own default, the error stream the
    program still writes to) and leaves no file.
    """
    handler = capture.DailyLog(tmp_path)
    born_with = handler.stream
    handler.close()
    assert not born_with.closed, "the stream it was born with is not its own to close"
    assert list(tmp_path.iterdir()) == []


def test_the_day_changes_while_another_process_holds_the_log_open(tmp_path):
    before = datetime(2026, 10, 8, 23, 59, 59)
    handler = capture.DailyLog(tmp_path)
    _line(handler, before, "before midnight")
    handler.flush()
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; f = open(sys.argv[1], 'a'); print('open', flush=True); "
            "time.sleep(60)",
            str(runtime_layout.daemon_log_path(tmp_path, before.date())),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "open"
        _line(handler, before + timedelta(seconds=2), "after midnight")
        handler.close()
    finally:
        end_tree(holder)
    assert (
        runtime_layout.daemon_log_path(tmp_path, before.date()).read_text(encoding="utf-8")
        == "before midnight\n"
    )
    assert (
        runtime_layout.daemon_log_path(tmp_path, date(2026, 10, 9)).read_text(encoding="utf-8")
        == "after midnight\n"
    ), "a line after midnight did not reach the new day's file"


def test_a_days_file_the_disk_will_not_open_never_raises_where_the_daemon_logs(tmp_path):
    """INDUCED CONDITION: a folder where the new day's file would be, so the disk will not open it.

    A line that day does not raise at the call that logged it (logging's own error report takes
    it); once the folder is gone the next line opens the day's file.
    """
    before = datetime(2026, 10, 8, 23, 59, 59)
    handler = capture.DailyLog(tmp_path)
    _line(handler, before, "before midnight")
    runtime_layout.daemon_log_path(tmp_path, date(2026, 10, 9)).mkdir()
    _line(handler, before + timedelta(seconds=2), "the file will not open")
    runtime_layout.daemon_log_path(tmp_path, date(2026, 10, 9)).rmdir()
    _line(handler, before + timedelta(seconds=3), "after midnight")
    handler.close()
    assert (
        runtime_layout.daemon_log_path(tmp_path, before.date()).read_text(encoding="utf-8")
        == "before midnight\n"
    )
    assert (
        runtime_layout.daemon_log_path(tmp_path, date(2026, 10, 9)).read_text(encoding="utf-8")
        == "after midnight\n"
    )


def test_the_newest_45_days_are_kept(tmp_path):
    """50 earlier days' files beside the log; at the next day's first line the 45 newest stay.

    The new day's is among them.
    """
    days = [date(2026, 8, 1) + timedelta(days=i) for i in range(50)]
    for d in days:
        runtime_layout.daemon_log_path(tmp_path, d).write_text(f"{d}\n", encoding="utf-8")
    handler = capture.DailyLog(tmp_path)
    _line(handler, datetime(2026, 9, 20, 9, 0), "the next day")
    handler.close()
    kept = sorted(tmp_path.glob("stream_capture.*.log"))
    assert capture.LOG_DAYS_KEPT == 45
    assert kept == [runtime_layout.daemon_log_path(tmp_path, d) for d in days[6:]] + [
        runtime_layout.daemon_log_path(tmp_path, date(2026, 9, 20))
    ]


def test_an_old_days_file_that_cannot_be_deleted_is_logged_and_left_for_the_next_day(
    tmp_path, caplog
):
    """50 earlier days, the oldest one's name held by a folder, which no file removal takes.

    INDUCED, as a file another process holds open is not deleted on Windows: at the next day's
    first line the other old files go, this one stays, and why is logged (the next day tries
    it again).
    """
    days = [date(2026, 8, 1) + timedelta(days=i) for i in range(50)]
    held = runtime_layout.daemon_log_path(tmp_path, days[0])
    held.mkdir()
    for d in days[1:]:
        runtime_layout.daemon_log_path(tmp_path, d).write_text(f"{d}\n", encoding="utf-8")
    handler = capture.DailyLog(tmp_path)
    with caplog.at_level(logging.WARNING, logger=capture.log.name):
        _line(handler, datetime(2026, 9, 20, 9, 0), "the next day")
    handler.close()
    assert held.is_dir()
    assert sorted(tmp_path.glob("stream_capture.*.log")) == [held] + [
        runtime_layout.daemon_log_path(tmp_path, d) for d in days[6:]
    ] + [runtime_layout.daemon_log_path(tmp_path, date(2026, 9, 20))]
    assert f"log: {held.name} not deleted, tried again the next day: " in caplog.text


def test_the_daemons_log_has_every_line_with_its_wall_time(tmp_path):
    """The daemon's log as it starts it (_start_log), under a runtime root of its own.

    A line reaches the day's file under <runtime>/logs, beginning with its date and time.
    """
    script = (
        "from app.market_data.schwab.streaming import capture; capture._start_log(); "
        "capture.log.warning('schwab: connection ended (socket closed)')"
    )
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env={**os.environ, "ED_RUNTIME_ROOT": str(tmp_path)},
        check=True,
        timeout=120,
    )
    (log,) = (tmp_path / "logs").glob("stream_capture.*.log")
    text = log.read_text(encoding="utf-8")
    assert "schwab: connection ended (socket closed)" in text
    datetime.strptime(text[:23], "%Y-%m-%d %H:%M:%S.%f")


def test_a_request_to_schwab_is_logged_once(tmp_path):
    """Feed's client asks for two real quotes: the day's file holds the one line of log_request.

    From 2026-12-06 to 12-24 the client's own library logged each request a second time with its
    whole address, 96% of a session's log. STAND-IN: the local server answers for Schwab.
    """
    script = (
        "import logging, os\n"
        "from pathlib import Path\n"
        "from app.market_data.schwab.streaming import capture\n"
        "from tests.schwab_rest_standin import SPY_QUOTES, LocalSchwab\n"
        "capture._start_log()\n"
        "schwab = LocalSchwab()\n"
        "client = schwab.client(Path(os.environ['ED_RUNTIME_ROOT']))\n"
        "client.get_quotes(sorted(SPY_QUOTES)[:2])\n"
        "schwab.close()\n"
        "logging.shutdown()\n"
    )
    _run_in_runtime(tmp_path, script)
    (log,) = (tmp_path / "logs").glob("stream_capture.*.log")
    lines = [line[24:] for line in log.read_text(encoding="utf-8").splitlines()]
    assert [line.split(" (sent ")[0] for line in lines if "/quotes" in line] == [
        "REQUEST GET /marketdata/v1/quotes 2 symbols -> 200"
    ]


def test_a_window_that_holds_its_writes_never_stops_the_daemon(tmp_path):
    """Measured 2026-11-05 05:17 to 07:07 CT: text selected in the window held every write.

    Text selected in the daemon's window held every write to it, and the daemon stopped inside
    its next log line (its event loop and its chain thread, a token refresh with them). Here
    the window holds every write for good: each line is logged at once and reaches the day's
    file. STAND-IN: the window, an error output whose write never returns.
    """
    script = (
        "import os, sys, threading, time\n"
        "class Held:\n"
        "    def write(self, text):\n"
        "        threading.Event().wait()\n"
        "    def flush(self):\n"
        "        pass\n"
        "from app.market_data.schwab.streaming import capture\n"
        "sys.stderr = Held()\n"
        "capture._start_log()\n"
        "started = time.monotonic()\n"
        "for n in range(3):\n"
        "    capture.log.warning('line %d', n)\n"
        "print(time.monotonic() - started, flush=True)\n"
        "os._exit(0)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env={**os.environ, "ED_RUNTIME_ROOT": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert float(done.stdout) < 1.0, "a log line waited on the window"
    (log,) = (tmp_path / "logs").glob("stream_capture.*.log")
    assert [line[24:] for line in log.read_text(encoding="utf-8").splitlines()] == [
        "line 0",
        "line 1",
        "line 2",
    ]


def test_a_window_line_reaches_the_window_and_not_the_days_file(tmp_path):
    """What Schwab streamed is recorded in stream_capture.db.

    The window's line of it is not written a second time in the day's file, and every other
    line still is.
    """
    script = (
        "import logging\n"
        "from app.market_data.schwab.streaming import capture\n"
        "capture._start_log()\n"
        "capture.WINDOW_ONLY.info('PUSH LEVELONE_EQUITIES: 1 messages')\n"
        "capture.log.warning('schwab: connected')\n"
        "logging.shutdown()\n"
    )
    done = _run_in_runtime(tmp_path, script)
    assert "PUSH LEVELONE_EQUITIES: 1 messages" in done.stderr
    (log,) = (tmp_path / "logs").glob("stream_capture.*.log")
    assert [line[24:] for line in log.read_text(encoding="utf-8").splitlines()] == [
        "schwab: connected"
    ]


def test_every_window_line_reaches_the_window_before_the_program_ends(tmp_path):
    """The window's lines are printed by a thread of their own from a queue.

    A program that ends the moment it has logged still prints every line it logged, in order
    (the last lines of a clean stop included).
    """
    script = (
        "from app.market_data.schwab.streaming import capture\n"
        "capture._start_log()\n"
        "for i in range(2000):\n"
        "    capture.WINDOW_ONLY.info('PUSH line %d', i)\n"
    )
    done = _run_in_runtime(tmp_path, script)
    shown = [line.split(" ", 2)[2] for line in done.stderr.splitlines() if " PUSH line " in line]
    assert shown == [f"PUSH line {i}" for i in range(2000)]


def test_a_frame_the_daemon_cannot_take_is_logged_and_the_stream_goes_on(caplog):
    """A frame with no list of items, and an item with no symbol, are logged as they came.

    Induced on real messages Schwab sent (2026-10-05 14:00 CT): one frame without its `content`,
    then one frame holding an item with its `key` taken out beside an item as Schwab sent it.
    The first is logged and nothing is published; in the second the item without a symbol is
    logged and the other is published, and the service counts as alive.
    """
    mix = json.loads((REPO / "tests/fixtures/real_stream_mix_2026_10_05_1400ct.json").read_text())
    sent = next(m for m in mix["messages"] if m["service"] == "LEVELONE_EQUITIES")
    bus, health = capture.MessageBus(), capture.HealthRegistry()
    handler = connection._publisher("LEVELONE_EQUITIES", bus, health)
    nameless = {k: v for k, v in sent["content"].items() if k != "key"}
    with caplog.at_level(logging.WARNING, logger="capture"):
        handler({"timestamp": sent["timestamp"]}, sent["ts_recv"])
        nothing = dict(bus.current)
        handler(
            {"timestamp": sent["timestamp"], "content": [nameless, sent["content"]]},
            sent["ts_recv"],
        )
    lines = [r.getMessage() for r in caplog.records]
    assert nothing == {}
    assert len(lines) == 2
    assert lines[0].startswith("LEVELONE_EQUITIES: a frame with no list of items, not taken: ")
    assert lines[1].startswith("LEVELONE_EQUITIES: an item with no symbol, not taken: ")
    assert [topic for topic, _msg in bus.current.values()] == [f"quote.{sent['content']['key']}"]


def test_what_is_no_object_in_a_frame_costs_none_of_its_other_items(caplog):
    """Induced on real messages Schwab sent (2026-10-05 14:00 CT), through the reader's dispatch.

    One frame of two data entries: a LEVELONE_EQUITIES item as sent beside an item that is no
    object, then a NYSE_BOOK item as sent with a bid level that is no object put before its own.
    Its fields named, each service's publisher takes it: the item that is no object is logged as
    it came, and the quote and the book are both published, the book with every level it sent.
    """
    mix = json.loads((REPO / "tests/fixtures/real_stream_mix_2026_10_05_1400ct.json").read_text())
    quote = next(m for m in mix["messages"] if m["service"] == "LEVELONE_EQUITIES")
    book = next(m for m in mix["messages"] if m["service"] == "NYSE_BOOK")
    damaged = json.loads(json.dumps(book["content"]))
    damaged["BIDS"] = ["no level", *damaged["BIDS"]]
    frame = {
        "data": [
            {"service": "LEVELONE_EQUITIES", "content": [quote["content"], "no item"]},
            {"service": "NYSE_BOOK", "content": [damaged]},
        ]
    }
    bus, health = capture.MessageBus(), capture.HealthRegistry()
    publishers = {s: connection._publisher(s, bus, health) for s in connection.SERVICES}
    with caplog.at_level(logging.WARNING, logger="capture"):
        connection._dispatch(publishers, frame, quote["ts_recv"])
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["LEVELONE_EQUITIES: an item with no symbol, not taken: 'no item'"]
    held = {topic: msg for topic, msg in bus.current.values()}
    assert set(held) == {f"quote.{quote['content']['key']}", f"book.{book['content']['key']}"}
    assert held[f"book.{book['content']['key']}"]["content"]["BIDS"][1:] == book["content"]["BIDS"]


def test_the_window_shows_each_second_what_schwab_streamed(caplog):
    """Real LEVELONE and book messages Schwab sent (2026-10-05 14:00 CT) through the handler.

    Through the daemon's receive handler: the window's line per service gives the messages, the
    symbols they came for, and the newest message as Schwab sent it.
    """
    mix = json.loads((REPO / "tests/fixtures/real_stream_mix_2026_10_05_1400ct.json").read_text())
    messages = mix["messages"][:400]
    bus, health = capture.MessageBus(), capture.HealthRegistry()

    async def run():
        stop = asyncio.Event()
        window = asyncio.create_task(capture.show_stream(bus, stop, every=0.05))
        await asyncio.sleep(0)
        for m in messages:
            frame = {"timestamp": m["timestamp"], "content": [m["content"]]}
            connection._publisher(m["service"], bus, health)(frame, m["ts_recv"])
        # on the bus beside them, a message that is no stream item: no line of the window's
        bus.publish(*price_history_message("SPY", "1d", {}, messages[-1]["ts_recv"]))
        services = {m["service"] for m in messages}

        def unshown() -> set[str]:
            return services - {
                r.getMessage().split(":", 1)[0].removeprefix("PUSH ")
                for r in caplog.records
                if r.getMessage().startswith("PUSH ")
            }

        # the window has shown a line for every service
        await until(lambda: not unshown(), 10, state=unshown)
        stop.set()
        await window

    with caplog.at_level(logging.INFO, logger="capture"):
        asyncio.run(run())
    shown = [r.getMessage() for r in caplog.records if r.getMessage().startswith("PUSH ")]
    assert {s.split(":", 1)[0].removeprefix("PUSH ") for s in shown} == {
        m["service"] for m in messages
    }
    for service in {m["service"] for m in messages}:
        sent = [m for m in messages if m["service"] == service]
        newest = sent[-1]["content"]
        fields = ", ".join(
            f"{k} [{len(v)}]" if isinstance(v, list) else f"{k} {v}"
            for k, v in newest.items()
            if k != "key"
        )
        assert (
            shown.count(
                f"PUSH {service}: {len(sent)} messages, "
                f"{len({m['content']['key'] for m in sent})} symbols | "
                f"newest {newest['key']}: {fields}"
            )
            == 1
        ), service
