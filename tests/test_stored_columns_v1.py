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
- `ours:<what>`: made by the program, by the row's writer.

A name alone ties nothing: `day` is a field of Schwab's /chains answer and the Eastern Time day of
our own checkpoint. So each column names its source outright, and a column added to the schema
without its row, a row whose column is gone, a Schwab field the list does not hold and a writer
that does not exist each fail here.
"""

from __future__ import annotations

import ast
import csv
import re
from pathlib import Path

import pytest

import stream_spine

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
KINDS = ("schwab", "unlisted", "http", "asked", "watchlist", "clock", "ours")
TABLE = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", re.DOTALL)
COLUMN = re.compile(r"^\s+(\w+)\s+(?:TEXT|REAL|INTEGER|BLOB)\b", re.MULTILINE)


def _rows() -> list[dict[str, str]]:
    with (ROOT / "docs" / "stored_columns.csv").open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _defined(writer: str) -> bool:
    """Whether `module.function` or `module.Class.method` names a function the repository holds."""
    parts = writer.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        path = ROOT.joinpath(*parts[:cut]).with_suffix(".py")
        if path.is_file():
            body: list[ast.stmt] = ast.parse(path.read_text(encoding="utf-8")).body
            for name in parts[cut:]:
                found = [
                    n
                    for n in body
                    if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
                    and n.name == name
                ]
                if not found:
                    return False
                body = found[0].body
            return True
    return False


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
        or r["source"].partition(":")[0] not in KINDS
        or not r["source"].partition(":")[2]
    ]
    assert not bad, bad


def test_every_schwab_source_is_a_field_on_schwabs_list() -> None:
    """A `schwab:` source is the exact canonical field of a row of docs/schwab_fields.csv."""
    with (ROOT / "docs" / "schwab_fields.csv").open(encoding="utf-8", newline="") as f:
        listed = {r["canonical_field"] for r in csv.DictReader(f)}
    off = sorted(
        {r["source"] for r in _rows() if r["source"].startswith("schwab:")}
        - {f"schwab:{field}" for field in listed}
    )
    assert not off, off


def test_every_writer_is_a_function_the_repository_holds() -> None:
    """Each row's writer names a function or method that exists."""
    gone = sorted({r["writer"] for r in _rows() if not _defined(r["writer"])})
    assert not gone, gone
