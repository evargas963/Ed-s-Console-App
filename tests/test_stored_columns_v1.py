"""Every column of the database is in the dictionary, tied to its source and its writer.

`docs/stored_columns.csv` is the database's half of the data dictionary (operator 2026-12-06: "the
entire repo need to tick and tie with these fields"; BCBS 239 Principle 2, `docs/SOURCES.md`
bcbs-239): one row per column of the Recorder's schema (`stream_spine.STREAM_SCHEMA_SQL`), saying
what it holds, the function that makes its value, and where the value comes from:

- `schwab:<field>`: Schwab's, as sent: that exact row of `docs/schwab_fields.csv`;
- `unlisted:<name>`: Schwab's, a field the list does not hold yet;
- `http:status`: the HTTP status of Schwab's answer;
- `asked:<what>`: what the program asked Schwab for;
- `watchlist:ticker`: the watchlist ticker the row is about;
- `clock:<event>`: our clock's reading at that event (AGENTS.md rule 8);
- `derived:<producer>`: a value of `docs/derived_register.md`, computed by that producer, which the
  register names, as the served half says it;
- `ours:<what>`: made by the program, by the row's writer.

A name alone ties nothing: `day` is a field of Schwab's /chains answer and the Eastern Time day of
our own checkpoint. So each column names its source outright, and a column added to the schema
without its row, a row whose column is gone, a Schwab field the list does not hold (in this half or
the served one, `docs/served_fields.csv`) and a writer that does not exist each fail here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import stream_spine
from tests.shared_helpers import defined, dictionary_rows, off_schwabs_list, origins

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
KINDS = ("schwab", "unlisted", "http", "asked", "watchlist", "clock", "derived", "ours")
TABLE = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", re.DOTALL)
COLUMN = re.compile(r"^\s+(\w+)\s+(?:TEXT|REAL|INTEGER|BLOB)\b", re.MULTILINE)


def _rows() -> list[dict[str, str]]:
    return dictionary_rows("stored_columns.csv")


def test_the_dictionary_holds_every_column_of_the_schema_and_no_other() -> None:
    """Each (table, column) of the schema has one row, and each row is a column of the schema."""
    schema = sorted(
        (table, column)
        for table, body in TABLE.findall(stream_spine.STREAM_SCHEMA_SQL)
        for column in COLUMN.findall(body)
    )
    assert schema, "no table read from the schema"
    assert sorted((r["table"], r["column"]) for r in _rows()) == schema


def test_every_row_says_what_the_column_holds_and_where_it_comes_from() -> None:
    """Each row has its words, a source of a kind the dictionary names, and nothing empty."""
    bad = [
        r
        for r in _rows()
        if not r["holds"].strip()
        or any(
            o.partition(":")[0] not in KINDS or not o.partition(":")[2]
            for o in origins(r["source"])
        )
    ]
    assert not bad, bad


@pytest.mark.parametrize("half", ["stored_columns.csv", "served_fields.csv"])
def test_every_schwab_source_is_a_field_on_schwabs_list(half: str) -> None:
    """A `schwab:` source is the exact canonical field of a row of docs/schwab_fields.csv."""
    off = off_schwabs_list(r["source"] for r in dictionary_rows(half))
    assert not off, off


def test_every_writer_is_a_function_the_repository_holds() -> None:
    """Each row's writer names a function or method that exists."""
    gone = sorted({r["writer"] for r in _rows() if not defined(r["writer"])})
    assert not gone, gone


def test_every_derived_source_is_a_producer_the_register_names() -> None:
    """A `derived:` source is a function the repository holds, named in the derived register."""
    register = (ROOT / "docs" / "derived_register.md").read_text(encoding="utf-8")
    named = set(re.findall(r"`([^`]+)`", register))
    producers = {
        o.removeprefix("derived:")
        for r in _rows()
        for o in origins(r["source"])
        if o.startswith("derived:")
    }
    off = sorted(p for p in producers if p not in named or not defined(p))
    assert not off, off
