"""A restart prices the stored chains on Schwab's stored /markets answers, and holds its bars.

$SPX's AM-settled monthly
contracts of 2026-10-16 as captured 2026-09-28, and Schwab's answers of 2026-10-07 as the daemon
stores them, in a fresh console process, which holds no answer when it starts. SPY's
CHART_EQUITY bars as the Recorder kept them, archived and live, read at start.
"""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

import app.options.order_flow.streaming as ofs
import server
from calc.math_levels import compute_charm_by_strike, pick_charm_wall_strikes
from instrument_identity import ticker_storage_key
from option_contract import read_chain
from state import bar_store
from stream_spine import CaptureWriter, archive_block, topic_key
from tests.test_console_startup_waits_v1 import program_env, run_until
from time_et import ET, INDEX_OPTIONS, et_date, sessions, valuation_instant

FX = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).parent.parent
ANSWERS = json.loads((FX / "real_schwab_markets_2026_10_07.json").read_text(encoding="utf-8"))[
    "answers"
]
CHAIN = FX / "real_spx_chain_contracts_2026_09_28.json"
EXPIRY = "2026-10-16"


def _record_answers(path: Path) -> int:
    """Store Schwab's answers as the daemon's writer stores them, each with a later time.

    Before them, inserted last, an older answer for the expiry with no option session (induced
    test condition: two answers for one date, as the daemon's asks of two days are, the older
    cut). Returns how many dates have a 200: the answers a start holds, each date's newest.
    """
    path.parent.mkdir(parents=True)
    rows = [(n + 1.0, d, a["status"], a["body"]) for n, (d, a) in enumerate(ANSWERS.items())]
    day = json.loads(ANSWERS[EXPIRY]["body"])
    rows.append((0.0, EXPIRY, 200, json.dumps({**day, "option": {}})))
    CaptureWriter(path)  # the database as the Recorder makes it at its start
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO stream_markets_raw(ts_recv,market_date,status_code,market_hours) "
            "VALUES(?,?,?,?)",
            rows,
        )
    conn.close()
    return len({r[1] for r in rows if r[2] == 200})


FRESH_CONSOLE = """
import json
import sys
from pathlib import Path

import server
from calibration.complete_chain_capture import CAPTURE_BASIS
from push import terrain as push_terrain
from tests.capture_store import store_capture

chain =json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
store_capture(
    server.get_db().db_path,
    ticker=chain["ticker"],
    expiry=sys.argv[2],
    contracts=chain["contracts"],
    spot=chain["spot"],
    chain_spot=chain["spot"],
    completeness_basis=CAPTURE_BASIS,
    ts_utc=chain["ts_utc"],
)
server.start_services()  # as the program starts (capture.serve_console)
try:
    server._load_stored_levels([chain["ticker"]])
    while True:
        server.chain_pricing.submit(lambda: None).result(timeout=60)
        with server._chains_waiting_lock:
            if not server._chains_waiting:
                break
    tk = server.ticker_storage_key(chain["ticker"])
    served = push_terrain.terrain(tk, chain["ts_utc"])
finally:
    server.stop_services()
print(json.dumps([served["call_charm_wall"], served["put_charm_wall"]]))
"""


def _env(tmp_path: Path) -> dict:
    return {
        **os.environ,
        "ED_RUNTIME_ROOT": str(tmp_path),
        "SCHWAB_TOKEN_PATH": str(tmp_path / "missing_schwab_token.json"),
        "PYTHONIOENCODING": "utf-8",
    }


def test_a_stored_chain_is_priced_on_the_stored_market_answers(tmp_path):
    _record_answers(tmp_path / "data" / "ed.db")
    run = subprocess.run(
        [
            sys.executable,
            "-c",
            FRESH_CONSOLE,
            str(CHAIN),
            EXPIRY,
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=_env(tmp_path),
        timeout=120,
    )
    assert run.returncode == 0, run.stderr
    chain = json.loads(CHAIN.read_text(encoding="utf-8"))
    now = valuation_instant(datetime.fromtimestamp(chain["ts_utc"], ET), INDEX_OPTIONS)
    book = compute_charm_by_strike(
        read_chain(chain["contracts"]),
        chain["spot"],
        now=now,
        sessions=sessions(),
        product=INDEX_OPTIONS,
    )
    assert book and all(b["net_charm"] is not None for b in book.values())
    assert json.loads(run.stdout.splitlines()[-1]) == list(pick_charm_wall_strikes(book))


@pytest.mark.parametrize("store", ["answers", "none yet"])
def test_the_console_holds_the_answers_before_its_loops_and_its_feed(tmp_path, store):
    """The real program, its window as Ed sees it, with no Schwab token.

    capture_main: the daemon and the console's pages in one process. The answers the daemon
    recorded are held before the console's loop and its feed start; with none recorded yet (the
    program's writer makes the tables at its start), it holds 0.
    """
    path = tmp_path / "data" / "ed.db"
    held = _record_answers(path) if store == "answers" else 0
    env = program_env(tmp_path)
    waited, fed = "waiting for the capture daemon's heartbeat", "Live-plane feed started"
    text = run_until(env, lambda t: waited in t and fed in t)
    at = text.index(f"Recorded market answers held: {held}")
    assert at < text.index(waited) and at < text.index(fed)
    assert text.count("Recorded market answers held:") == 1, "the answers are loaded once"
    assert "no capture daemon runs in this program" not in text, "the console found its daemon"


#: SPY's CHART_EQUITY rows as the Recorder kept them: 2026-11-10 from the archive, 2026-11-24 from
#: the live table (the fixture names its source), each (ts_recv, key, content, timestamp)
RECORDED = json.loads(gzip.decompress((FX / "real_spy_recorded_bars_2026_11.json.gz").read_bytes()))
#: STAND-IN: the ticker SPY's recorded rows are stored under, so no other test's SPY is touched
BARS_TK = "ZZSTORED"


def test_a_start_reads_every_recorded_bar_from_the_archive_and_the_live_table(tmp_path):
    """The bars the record holds, archived and live, are held at start as Schwab sent them.

    SPY's recorded rows of two days, stored as the Recorder stores them: one day in an archive
    block (stream_spine.archive_block, the table's columns without rowid, as _archive_part keeps
    them), the other in the live table. A start reads them (server._load_stored_bars) and the
    bar writer keeps each as it keeps a streamed bar: every recorded minute is held, in time
    order, each with Schwab's prices and volume (worked out here from the rows), a minute sent
    twice held once, its newest. An archive block older than STORED_BARS_SEC before the
    archive's newest is not read.
    """
    archived = [(ts, BARS_TK, n, timestamp) for ts, _k, n, timestamp in RECORDED["archived"]]
    live = [(ts, BARS_TK, n, timestamp) for ts, _k, n, timestamp in RECORDED["live"]]
    # INDUCED: the archived day again, 93 days earlier, past what a start reads (STORED_BARS_SEC)
    back = 93 * 86_400.0
    older = [
        (
            ts - back,
            BARS_TK,
            json.dumps(
                {
                    **(n := json.loads(content)),
                    "CHART_TIME_MILLIS": n["CHART_TIME_MILLIS"] - back * 1000,
                }
            ),
            timestamp,
        )
        for ts, _k, content, timestamp in archived
    ]
    path = tmp_path / "ed.db"
    CaptureWriter(path)  # the database as the Recorder makes it at its start
    with closing(sqlite3.connect(path)) as conn, conn:
        for block in (older, archived):
            conn.execute(
                "INSERT INTO stream_archive(archived_table, first_ts_recv, last_ts_recv, "
                "row_count, column_names, archive_block) VALUES (?,?,?,?,?,?)",
                (
                    "stream_bars_raw",
                    block[0][0],
                    block[-1][0],
                    len(block),
                    json.dumps(["ts_recv", "key", "content", "timestamp"]),
                    archive_block(block),
                ),
            )
        conn.executemany(
            "INSERT INTO stream_bars_raw(ts_recv,key,content,timestamp) VALUES(?,?,?,?)",
            live,
        )
    conn.close()
    while not ofs.streamed_bars.empty():
        ofs.streamed_bars.get_nowait()
    try:
        queued = server._load_stored_bars(path)
        while not ofs.streamed_bars.empty():
            bar = ofs.streamed_bars.get_nowait()
            assert bar is not None, "no stop is queued"
            topic, msg = bar
            server._write_streamed_bar(ticker_storage_key(topic_key(topic)), msg)  # as the writer
        held = bar_store.bars_1m(BARS_TK, bar_store.BARS_KEPT)
    finally:
        bar_store._bars.pop(BARS_TK, None)
    want: dict[float, tuple] = {}
    for _ts, _k, content, _timestamp in [*archived, *live]:
        n = json.loads(content)
        want[n["CHART_TIME_MILLIS"] / 1000.0] = (
            n["OPEN_PRICE"],
            n["HIGH_PRICE"],
            n["LOW_PRICE"],
            n["CLOSE_PRICE"],
            n["VOLUME"],
        )
    assert queued == len(archived) + len(live)
    assert {
        b.bar_start_ts: (b.OPEN_PRICE, b.HIGH_PRICE, b.LOW_PRICE, b.CLOSE_PRICE, b.VOLUME)
        for b in held
    } == want
    assert [b.bar_start_ts for b in held] == sorted(want), "every recorded minute, in time order"
    days = {et_date(b.bar_start_ts).isoformat() for b in held}
    sent = {et_date(t).isoformat() for t in want}
    assert {"2026-11-10", "2026-11-24"} <= days == sent, "the archived day and the live one"


def test_a_start_reads_back_each_series_newest_recorded_answer(tmp_path):
    """Schwab's daily candles the record holds are held from the start, as the daemon pushed them.

    $SPX's /pricehistory daily answer of 2026-11-03, a row of stream_pricehistory_raw as the
    Recorder stored it (real_schwab_daily_spx_2026_10.json), under a stand-in ticker, with an
    older answer of the same series before it. A start reads back the newest
    (server._load_stored_price_history) and the bar writer takes it as a pushed answer: every
    daily candle held, with Schwab's prices, worked out here from the answer. INDUCED: the older
    answer, the same one a day earlier without its newest candle.
    """
    row = json.loads((FX / "real_schwab_daily_spx_2026_10.json").read_text(encoding="utf-8"))
    answer = row["pricehistory"]
    older = {**answer, "candles": answer["candles"][:-1]}
    path = tmp_path / "ed.db"
    CaptureWriter(path)  # the database as the Recorder makes it at its start
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO stream_pricehistory_raw(ts_recv,ticker,history_series,pricehistory) "
            "VALUES(?,?,?,?)",
            [
                (row["ts_recv"] - 86_400.0, BARS_TK, "1d", json.dumps(older)),
                (row["ts_recv"], BARS_TK, "1d", json.dumps(answer)),
            ],
        )
    conn.close()
    while not ofs.streamed_bars.empty():
        ofs.streamed_bars.get_nowait()
    try:
        queued = server._load_stored_price_history(path)
        while not ofs.streamed_bars.empty():
            queued_answer = ofs.streamed_bars.get_nowait()
            assert queued_answer is not None, "no stop is queued"
            server._write_price_history(queued_answer[1])  # as the bar writer does
        held = bar_store.series(BARS_TK, "1d")
    finally:
        bar_store._series.pop((BARS_TK, "1d"), None)
    assert queued == 1, "each series' newest answer, once"
    assert [
        (c.bar_start_ts, c.OPEN_PRICE, c.HIGH_PRICE, c.LOW_PRICE, c.CLOSE_PRICE, c.VOLUME)
        for c in held
    ] == [
        (k["datetime"] / 1000.0, k["open"], k["high"], k["low"], k["close"], k["volume"])
        for k in answer["candles"]
    ]
