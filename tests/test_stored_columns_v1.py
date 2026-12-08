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
- `ours:<what>`: made by the program, by the row's writer;
- `retired:<date>`: written by nothing since that day (the operator's decision), its rows kept as
  history; its writer is `none`, and no INSERT of the Recorder writes it.

A name alone ties nothing: `day` is a field of Schwab's /chains answer and the Eastern Time day of
our own checkpoint. So each column names its source outright, and a column added to the schema
without its row, a row whose column is gone, a Schwab field the list does not hold (in this half or
the served one, `docs/served_fields.csv`) and a writer that does not exist each fail here.
"""

from __future__ import annotations

import ast
import re
from datetime import date
from pathlib import Path

import pytest

import stream_spine
from tests.shared_helpers import defined, dictionary_rows, off_schwabs_list, origins

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
KINDS = ("schwab", "unlisted", "http", "asked", "watchlist", "clock", "derived", "ours", "retired")
#: the writer of a retired column: nothing writes it
RETIRED_WRITER = "none"
INSERT = re.compile(r"INSERT (?:OR \w+ )?INTO (\w+)\s*\(([^)]*)\)")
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
    """Each row's writer names a function or method that exists; a retired column's is none."""
    gone = sorted({r["writer"] for r in _rows() if not defined(r["writer"]) and not _retired(r)})
    assert not gone, gone


def _retired(row: dict[str, str]) -> bool:
    """Whether a row is a retired column's: its one source `retired:<date>`, its writer none."""
    return origins(row["source"])[0].startswith("retired:") and row["writer"] == RETIRED_WRITER


def test_a_retired_column_is_written_by_no_insert_and_names_its_day() -> None:
    """A retired column has one source, the day it was retired, and no INSERT writes it.

    Its rows recorded before that day are kept as history (operator, messages 58, 59 and 62 to
    64); a column the Recorder still writes is not retired, whatever its row says.
    """
    # every statement of the Recorder, the only writer (AGENTS.md: Recorder): each string of its
    # source, and the two it builds when loaded (the crosses' and the chain captures')
    source = ast.parse(Path(stream_spine.__file__).read_text(encoding="utf-8"))
    statements = [
        n.value
        for n in ast.walk(source)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ] + [stream_spine._CROSS_INSERT, stream_spine.CAPTURE_INSERT_SQL]
    written = {
        (m[1], column.strip())
        for sql in statements
        for m in INSERT.finditer(sql)
        for column in m[2].split(",")
    }
    assert written, "no INSERT read from the Recorder"
    retired = [r for r in _rows() if any(o.startswith("retired:") for o in origins(r["source"]))]
    assert retired, "no retired column: this test then guards nothing"
    for r in retired:
        assert len(origins(r["source"])) == 1, r
        assert _retired(r), r
        assert date.fromisoformat(r["source"].removeprefix("retired:")), r
        assert (r["table"], r["column"]) not in written, r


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
