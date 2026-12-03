"""db.inventory: what the census counts in each database, read without writing.

Read from databases the Recorder itself made (CaptureWriter's schema and its write of a captured
SPY print's level cross, store_crosses).
"""

from __future__ import annotations

import re

import pytest

from calc.terrain_read import CROSSED_UP
from db import ColumnInventory, LevelCrossEvent, inventory
from stream_spine import CAPTURE_TABLE, READ_INDEXES, STREAM_SCHEMA_SQL, CaptureWriter
from tests.feed_live_helper import stored_crosses
from tests.real_chains import SPY_PRINT_A_STRIKE_AWAY

CREATED = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \(", STREAM_SCHEMA_SQL)


def _block(table: str) -> str:
    return STREAM_SCHEMA_SQL.split(f"CREATE TABLE IF NOT EXISTS {table} (", 1)[1].split(");", 1)[0]


def test_every_stream_table_the_writer_creates_is_counted_with_its_columns(tmp_path):
    """A new database the writer made: every table counted, with its columns and indexes."""
    path = tmp_path / "stream_capture.db"
    CaptureWriter(path)

    tables = {t.name: t for t in inventory(path)}

    # the stream's tables and the chain history's, which the writer writes too (store_capture)
    assert set(tables) == {*CREATED, CAPTURE_TABLE}
    assert all(t.rows == 0 for t in tables.values())
    quotes = [c.name for c in tables["stream_quotes_raw"].columns]
    # Schwab's item as sent, nothing copied out of it beside it (every row checked, ONE-DB)
    assert quotes == ["ts_recv", "symbol", "native_json", "schwab_ts"]
    assert "src" not in quotes  # one value in every row: dropped (ONE-DB)
    for table, index in READ_INDEXES.items():
        name = index.split()[2]
        assert name in tables[table].indexes
    assert [c.name for c in tables["stream_spill_progress"].columns] == [
        w.split()[0] for w in _block("stream_spill_progress").strip().split(",")
    ]


def test_a_console_row_is_counted_and_the_sqlite_clock_column_shows_its_default(tmp_path):
    """A captured SPY print's level cross, stored: its row counted, its table's columns listed."""
    path = tmp_path / "ed_console.db"
    stored_crosses(
        CaptureWriter(path),
        [
            LevelCrossEvent(
                ticker="SPY",
                ts_utc=SPY_PRINT_A_STRIKE_AWAY["ts_recv"],
                ts_et="2026-10-22 16:39:03 ET",
                level_name="Call wall",
                level_value=765.0,
                direction=CROSSED_UP,
                spot_at_cross=SPY_PRINT_A_STRIKE_AWAY["native"]["LAST_PRICE"],
                zone_before=None,
                zone_after=None,
                timeframe="1m",
            )
        ],
    )

    (crosses,) = [t for t in inventory(path) if t.name == "level_crosses"]

    assert crosses.rows == 1
    # the SQLite clock column (created_at) is gone: no column has a default of SQLite's own
    assert [c for c in crosses.columns if c.default_sql is not None] == []
    assert ColumnInventory("ticker", None) in crosses.columns
    assert crosses.indexes == ("idx_cross_ticker_ts",)


def test_reading_writes_nothing_to_the_database(tmp_path):
    """The inventory leaves the database's bytes as they were and writes no WAL."""
    path = tmp_path / "stream_capture.db"
    CaptureWriter(path)
    before = path.read_bytes()

    inventory(path)

    assert path.read_bytes() == before
    assert (
        not path.with_name(path.name + "-wal").exists()
        or path.with_name(path.name + "-wal").stat().st_size == 0
    )


def test_a_database_that_is_not_there_raises_and_is_not_made(tmp_path):
    """A path with no database: SQLite's error is raised and no file is made."""
    path = tmp_path / "not_there.db"

    with pytest.raises(Exception, match="unable to open database"):
        inventory(path)

    assert not path.exists()
