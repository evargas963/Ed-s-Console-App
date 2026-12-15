"""A start shows each ticker's price levels as last posted, until its first build replaces them.

As a bank opens on each account's posted balance and reconciles it with its journal. Schwab's SPY
1-minute bars to 15:00 ET on Friday 2026-10-02 as the capture daemon recorded them
(tests/liquidity_friday.py) and Schwab's SPY daily candles of 2026-10-07
(tests/feed_live_helper.price_history), under a stand-in ticker: the snapshot their producer
builds (server._publish_price_levels) is posted to the Recorder (CaptureWriter.post, the
ticker's row of posted_price_levels), read back by a start (server._load_posted_price_levels)
and served at once for its own session alone, until the build from the bars replaces it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import closing
from dataclasses import astuple
from datetime import date, datetime, timedelta
from pathlib import Path

import server
from app.options.order_flow import streaming as ofs
from calc.liquidity_value_engine import (
    PriceLevelSnapshot,
    PriceLevelValue,
    posted_snapshot,
    snapshot_from_posted,
)
from calc.micro_structure import Candle
from db import stored_rows
from feed.chain_sweep import markets_message
from json_blob_codec import decode_json_blob, encode_json_blob
from push import levels as push_levels
from push import liquidity as push_liquidity
from state import bar_store, price_level_store
from state.price_level_store import canonical_price_level_snapshot
from stream_spine import CaptureWriter, Item, RowWritten, writer_connection
from tests.feed_live_helper import (
    daemon_bars,
    forget_bars,
    newest_bars,
    price_history,
    recorder,
)
from tests.liquidity_friday import FRIDAY, friday_bars
from time_et import ET

ROOT = Path(__file__).resolve().parent.parent
#: STAND-IN: the ticker SPY's bars and candles are held under, so no other test's SPY is touched
TK = "ZZPOSTED"
#: Saturday noon ET: the market Closed, its session Friday's (time_et.market_session_date)
SATURDAY = datetime(2026, 10, 3, 12, 0, tzinfo=ET)
#: Monday 2026-10-05 08:00 ET, in its pre-market: the market's session is Monday's
MONDAY = datetime(2026, 10, 5, 8, 0, tzinfo=ET)
#: Schwab's /markets answers captured 2026-10-07, the sessions a fresh program holds once stored
MARKETS = json.loads(
    (ROOT / "tests" / "fixtures" / "real_schwab_markets_2026_10_07.json").read_text(
        encoding="utf-8"
    )
)["answers"]


def _bar_messages(bars, tk: str = TK) -> list[tuple[str, dict]]:
    """Schwab's bars and daily answer, (topic, message), as the daemon pushes them to the writer.

    For ticker `tk` (TK unless named).
    """
    daily = {
        "ticker": tk,
        "history_series": "1d",
        "pricehistory": price_history("SPY", "1d")["body"],
    }
    return [
        (f"pricehistory.{tk}.1d", daily),
        *(
            (
                f"bar1m.{tk}",
                {
                    "key": tk,
                    "content": {
                        "CHART_TIME_MILLIS": b["timestamp"],
                        "OPEN_PRICE": b["open"],
                        "HIGH_PRICE": b["high"],
                        "LOW_PRICE": b["low"],
                        "CLOSE_PRICE": b["close"],
                        "VOLUME": b["volume"],
                    },
                },
            )
            for b in bars
        ),
    ]


def _one_more_bar() -> list[dict]:
    """Return the Friday bars and the 15:00 minute after them, Schwab's newest receipt of it."""
    at = int(FRIDAY.timestamp() * 1000)
    (r,) = [
        b
        for b in newest_bars(daemon_bars("real_daemon_bars_spy_tsla_2026_10_01_02.json"), "SPY")
        if b["bar_start_ms"] == at
    ]
    return [
        *friday_bars(),
        {k: r[k] for k in ("open", "high", "low", "close", "volume")} | {"timestamp": at},
    ]


def _build(bars, now: datetime) -> PriceLevelSnapshot:
    """Write `bars` and Schwab's daily answer as the bar writer does; return the levels built."""
    server._write_streamed_bars(_bar_messages(bars), now)  # the bar writer's own write
    snap = canonical_price_level_snapshot(TK, now)
    assert snap is not None
    return snap


def _slots(snap: PriceLevelSnapshot) -> tuple:
    """Every slot of `snap`, each level's every slot too, with its type: what equality means."""
    return tuple(
        (
            [(k, [(s, getattr(v, s)) for s in PriceLevelValue.__slots__]) for k, v in value.items()]
            if name == "levels"
            else (type(value), value)
        )
        for name in PriceLevelSnapshot.__slots__
        for value in [getattr(snap, name)]
    )


def _rows(path: Path) -> list[tuple]:
    """Return every row of posted_price_levels at `path`, read as the console reads the record."""
    return stored_rows(
        path,
        "posted_price_levels",
        "SELECT ticker, session_date, posted_ts, posted_snapshot FROM posted_price_levels",
    )


def test_a_posted_snapshot_reads_back_as_it_was_built():
    """Every slot of Schwab's Friday levels, each number with every digit, through JSON and back.

    Each VWAP point and each profile bin a pair again, the session a date: the snapshot read back
    from the Recorder's encoding is the one the producer built.
    """
    forget_bars(TK)
    try:
        built = _build(friday_bars(), FRIDAY)
        back = snapshot_from_posted(
            decode_json_blob(encode_json_blob(posted_snapshot(built), default=None))
        )
    finally:
        forget_bars(TK)
    assert _slots(back) == _slots(built)
    assert built.volume_profile is not None and back.volume_profile is not None
    assert astuple(back.volume_profile) == astuple(built.volume_profile)
    assert {"PDH", "PD_POC", "ORB_HIGH", "OVERNIGHT_HIGH", "VWAP", "TODAY_POC"} <= set(back.levels)
    assert type(back.session_date) is date and back.session_date == date(2026, 10, 2)
    assert all(type(p) is tuple for p in back.vwap_series)
    assert all(type(b) is tuple for b in back.volume_profile.bins)


def test_a_snapshot_kept_before_its_names_changed_reads_back_as_built():
    """A snapshot the Recorder kept before 2026-12-08 holds each level's price as `price` and its
    profile's bar count as `bars`.

    INDUCED: Schwab's Friday snapshot kept under the names it had then. It reads back with every
    slot as built (a record is read as written).
    """
    forget_bars(TK)
    try:
        built = _build(friday_bars(), FRIDAY)
    finally:
        forget_bars(TK)
    kept = json.loads(json.dumps(posted_snapshot(built)))
    kept["volume_profile"]["bars"] = kept["volume_profile"].pop("bars_read")
    for level in kept["levels"]:
        level["price"] = level.pop("session_level_price")
    back = snapshot_from_posted(kept)
    assert _slots(back) == _slots(built)
    assert built.volume_profile is not None and back.volume_profile is not None
    assert astuple(back.volume_profile) == astuple(built.volume_profile)
    assert back.volume_profile.bars_read == built.volume_profile.bars_read > 0


def test_each_new_snapshot_replaces_the_tickers_one_row(tmp_path):
    """The producer posts each snapshot it builds; the Recorder keeps the ticker's newest alone.

    Friday 15:00's levels, then the next minute's bar: one row, the newest posted, at its time.
    Two postings of one ticker in one of the writer's batches (its INSERT of many rows): the
    later stands.
    """
    path = tmp_path / "ed.db"
    recorder(path)
    forget_bars(TK)
    later = FRIDAY + timedelta(minutes=1)
    try:
        first = _build(friday_bars(), FRIDAY)
        rows_first = _rows(path)
        newer = _build(_one_more_bar(), later)
        rows_newer = _rows(path)
    finally:
        ofs.bind_daemon(None)
        forget_bars(TK)
    assert [(t, d, ts) for t, d, ts, _b in rows_first] == [(TK, "2026-10-02", FRIDAY.timestamp())]
    assert decode_json_blob(rows_first[0][3]) == json.loads(json.dumps(posted_snapshot(first)))
    assert newer.bars_used == first.bars_used + 1
    assert [(t, d, ts) for t, d, ts, _b in rows_newer] == [(TK, "2026-10-02", later.timestamp())]
    assert decode_json_blob(rows_newer[0][3]) == json.loads(json.dumps(posted_snapshot(newer)))

    batch = tmp_path / "batch.db"
    writer = CaptureWriter(batch)
    items: list[Item] = [
        (
            f"postedlevels.{TK}",
            {"ticker": TK, "posted_ts": t, "posted_snapshot": posted_snapshot(s)},
        )
        for s, t in ((first, FRIDAY.timestamp()), (newer, later.timestamp()))
    ]
    with closing(writer_connection(batch)) as conn, conn:
        out = writer.stored_all(conn, items)
    tables = [o.table_name if isinstance(o, RowWritten) else o for _i, o in out]
    assert tables == ["posted_price_levels", "posted_price_levels"]
    (row,) = _rows(batch)
    assert row[2] == later.timestamp()
    assert decode_json_blob(row[3]) == json.loads(json.dumps(posted_snapshot(newer)))


def test_a_restart_shows_the_posted_levels_until_the_build_from_the_bars_replaces_them(tmp_path):
    """The levels served after a restart, before any bar is written, are the posted ones.

    Friday's levels posted; then a restart, holding no bar and no level: the start reads the
    posted row back and the `levels` panel and the liquidity zones serve exactly what they served
    before it, while the hold rates, counted from bars not yet read back, are "-" with why. Then
    the bar writer writes the record and the next minute's bar: its build replaces the posted
    snapshot, and the Recorder's row with it.
    """
    path = tmp_path / "ed.db"
    recorder(path)
    forget_bars(TK)
    later = FRIDAY + timedelta(minutes=1)
    try:
        _build(friday_bars(), FRIDAY)
        levels_before = push_levels.levels_payload(TK, "1", SATURDAY)
        zones_before = push_liquidity.liquidity_snapshot(TK, SATURDAY)
        forget_bars(TK)  # the restart: nothing held
        held = server._load_posted_price_levels(path)
        was_posted = price_level_store.posted(TK, SATURDAY)
        held_snap = canonical_price_level_snapshot(TK, SATURDAY)
        levels_posted = push_levels.levels_payload(TK, "1", SATURDAY)
        zones_posted = push_liquidity.liquidity_snapshot(TK, SATURDAY)
        newer = _build(_one_more_bar(), later)
        still_posted = price_level_store.posted(TK, SATURDAY)
        (row,) = _rows(path)
    finally:
        ofs.bind_daemon(None)
        forget_bars(TK)
    assert held == 1 and was_posted
    assert held_snap is not None, "the posted levels held after the restart"
    assert levels_posted == levels_before
    assert zones_posted["zones"] == zones_before["zones"]
    assert "hold_rates" in zones_posted and "hold_rates" in zones_before, "both zone panels"
    assert zones_posted["snapshot_time_ct"] == zones_before["snapshot_time_ct"]
    assert all(r["text"] == "-" for r in zones_posted["hold_rates"])
    assert [r["level"] for r in zones_posted["hold_rates"]] == [
        r["level"] for r in zones_before["hold_rates"]
    ]
    assert zones_posted["hold_note"] == push_liquidity.NOT_COUNTED_NOTE
    assert not still_posted and newer is not held_snap
    assert newer.bars_used == held_snap.bars_used + 1
    assert row[2] == later.timestamp()
    assert decode_json_blob(row[3]) == json.loads(json.dumps(posted_snapshot(newer)))


def test_a_row_posted_in_another_shape_is_not_held_and_the_rest_are(tmp_path, caplog):
    """A row an earlier program posted, of a shape this one does not read, is logged, not held.

    INDUCED: a second ticker's row lacking the snapshot's bars_used, as a program before that slot
    would have posted it, through the Recorder. The start goes on: the other ticker's levels are
    held.
    """
    path = tmp_path / "ed.db"
    writer = recorder(path)
    forget_bars(TK)
    try:
        built = _build(friday_bars(), FRIDAY)
        older = {k: v for k, v in posted_snapshot(built).items() if k != "bars_used"}
        writer.post({"ticker": "ZZOLDER", "posted_ts": 1.0, "posted_snapshot": older})
        forget_bars(TK)
        with caplog.at_level("WARNING", logger="ed_server"):
            held = server._load_posted_price_levels(path)
        shown = canonical_price_level_snapshot(TK, SATURDAY)
        other = canonical_price_level_snapshot("ZZOLDER", SATURDAY)
    finally:
        ofs.bind_daemon(None)
        forget_bars(TK, "ZZOLDER")
    assert held == 1 and shown is not None and other is None
    assert any("posted price levels of ZZOLDER not held" in r.getMessage() for r in caplog.records)


def test_with_no_recorder_the_levels_are_published_and_the_post_is_logged(caplog):
    """No Recorder runs (no daemon bound): the levels are built and served; the post is logged."""
    forget_bars(TK)
    try:
        with caplog.at_level("WARNING", logger="ed_server"):
            snap = _build(friday_bars(), FRIDAY)
    finally:
        forget_bars(TK)
    assert {"PDH", "VWAP", "TODAY_POC"} <= set(snap.levels)
    assert any(
        r.getMessage() == f"price levels of {TK} not posted: no Recorder runs"
        for r in caplog.records
    )


def test_a_ticker_whose_levels_cannot_be_posted_costs_no_other_ticker_its_levels(tmp_path, caplog):
    """INDUCED: the Recorder's database, once made, turns into no database: each post fails.

    Two tickers' Friday bars and daily answer written together, as the bar writer writes what
    arrived together: the first ticker's post fails, logged with its error, and the second's
    levels are still built (its post fails and is logged too). The bar writer goes on.
    """
    db = tmp_path / "ed.db"
    other = f"{TK}2"
    messages = _bar_messages(friday_bars())
    forget_bars(TK, other)
    recorder(db)
    db.write_bytes(b"not a database" * 100)
    try:
        with caplog.at_level("WARNING", logger="ed_server"):
            server._write_streamed_bars([*messages, *_bar_messages(friday_bars(), other)], FRIDAY)
        built = canonical_price_level_snapshot(other, FRIDAY)
    finally:
        ofs.bind_daemon(None)
        forget_bars(TK, other)
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert built is not None and {"PDH", "VWAP"} <= set(built.levels)
    for tk in (TK, other):
        assert any(
            m.startswith(f"pages of {tk} not told of its bars or its price levels not built: ")
            and "not a database" in m
            for m in said
        ), said


def test_a_build_that_fails_posts_nothing_and_replaces_nothing(tmp_path, caplog):
    """A build of the levels that fails is logged; the levels held and the Recorder's row stand.

    Friday's levels posted, then read back as a start holds them. INDUCED: a bar held through the
    bar store's own writer with a price that is no number, which the intake (server._schwab_bar)
    never keeps, so the next build fails. The posted levels stay on screen as they were, the row is
    not replaced, and the failure is logged (server._publish_price_levels).
    """
    path = tmp_path / "ed.db"
    recorder(path)
    forget_bars(TK)
    try:
        _build(friday_bars(), FRIDAY)
        (row_before,) = _rows(path)
        forget_bars(TK)  # the restart: nothing held
        server._load_posted_price_levels(path)
        held = canonical_price_level_snapshot(TK, FRIDAY)
        bar_store.keep_bar(TK, Candle(FRIDAY.timestamp(), "no number", 1.0, 1.0, 1.0, 1))
        with caplog.at_level("WARNING", logger="ed_server"):
            server._publish_price_levels(TK, FRIDAY)
        after = canonical_price_level_snapshot(TK, FRIDAY)
        still_posted = price_level_store.posted(TK, FRIDAY)
        (row_after,) = _rows(path)
    finally:
        ofs.bind_daemon(None)
        forget_bars(TK)
    assert held is not None and after is held and still_posted
    assert row_after == row_before
    assert any(f"price levels for {TK} not built" in r.getMessage() for r in caplog.records)


#: a fresh program's start (capture.serve_console's start_services), then the `levels` panel of
#: the stand-in ticker at each instant asked, and whether its levels are the posted ones
FRESH_START = """
import json
import sys
from datetime import datetime

import server
from push import levels as push_levels
from state import price_level_store

server.start_services()
try:
    shown = {
        at: [
            push_levels.levels_payload(sys.argv[1], "1", datetime.fromisoformat(at)),
            price_level_store.posted(sys.argv[1], datetime.fromisoformat(at)),
        ]
        for at in sys.argv[2:]
    }
finally:
    server.stop_services()
print(json.dumps(shown))
"""


def test_a_fresh_program_shows_the_posted_levels_at_once_for_their_own_session_alone(tmp_path):
    """The real start of a fresh program, which holds nothing, shows Friday's posted levels at once.

    Its record holds Schwab's /markets answers and the posted row, no bar: so whatever its bar
    writer does, the levels it serves are the posted ones. On Saturday, Friday's session, the
    `levels` panel is the one served before the restart; on Monday, its own session, none is
    published: Friday's levels are never shown as Monday's.
    """
    path = tmp_path / "data" / "ed.db"
    writer = recorder(path)
    for n, (day, a) in enumerate(MARKETS.items()):  # as the daemon's Recorder writes each answer
        if a["status"] == 200:
            writer._write_alone(markets_message(day, 200, json.loads(a["body"]), n + 1.0))
    forget_bars(TK)
    try:
        _build(friday_bars(), FRIDAY)
        before = push_levels.levels_payload(TK, "1", SATURDAY)
        monday = push_levels.levels_payload(TK, "1", MONDAY)
    finally:
        ofs.bind_daemon(None)
        forget_bars(TK)
    run = subprocess.run(
        [sys.executable, "-c", FRESH_START, TK, SATURDAY.isoformat(), MONDAY.isoformat()],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            **os.environ,
            "ED_RUNTIME_ROOT": str(tmp_path),
            "SCHWAB_TOKEN_PATH": str(tmp_path / "missing_schwab_token.json"),
            "PYTHONIOENCODING": "utf-8",
        },
        timeout=120,
    )
    assert run.returncode == 0, run.stderr
    shown = json.loads(run.stdout.splitlines()[-1])
    assert shown[SATURDAY.isoformat()] == [json.loads(json.dumps(before)), True]
    assert shown[MONDAY.isoformat()] == [json.loads(json.dumps(monday)), False]
    assert monday["snapshot_time_ct"] is None
    # none published: no words for the pill, and its state says so (never a published one's)
    assert (monday["snapshot_said"], monday["snapshot_state"]) == (None, "none")
    # the expected move is not shown either: it is read off the prior close, none held here
    assert [a["family"] for a in monday["families_absent"]] == ["price_levels", "expected_move"]
