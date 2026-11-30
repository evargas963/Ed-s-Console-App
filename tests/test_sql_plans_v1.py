"""Every SQL statement the program and its tools hold is planned by SQLite on the Recorder's schema.

SQLite's own planner answers how each statement reads (EXPLAIN QUERY PLAN, docs/SOURCES.md
sqlite-eqp): none reading a table the Recorder keeps sorts or groups its rows in a temporary
B-tree, so each order is an index's, and none compares a column with a bound value by scanning
one, so each such read is a SEARCH of an index or the rowid (docs/SOURCES.md sqlite-queryplanner:
a lookup is logarithmic, a scan reads every row). SQLite's own schema table, which it gives no
index, is read by a scan. The statements are found in the code: each SQL statement written whole
in a tracked Python file outside the tests, and the keep's statement of each table it keeps
(stream_spine.KEEP_DELETE, ARCHIVE_TAKE, ARCHIVE_DELETE). A statement built at run time from names
is ruff S608's, judged line by line in the census and counted in locks.
"""

from __future__ import annotations

import ast
import re
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

import stream_spine
from stream_spine import CaptureWriter, writer_connection

pytestmark = pytest.mark.no_schwab_value

ROOT = Path(__file__).resolve().parent.parent
#: a statement SQLite plans: a read, a change or an insert (a schema statement, a pragma or a
#: savepoint has no plan of rows)
PLANNED = re.compile(r"\s*(SELECT|INSERT|UPDATE|DELETE|REPLACE|WITH)\s")
#: an insert that names the columns it writes (sqlite.org lang_insert: without the list, the
#: values fill the table's columns in their order, whatever the table holds then)
NAMES_ITS_COLUMNS = re.compile(r"\s*INSERT (OR \w+ )?INTO \w+\s*\(")
#: a plan step that sorts or groups the rows it reads; one that reads a table it names, by a scan
#: or a search
SORTS = "USE TEMP B-TREE"
READS = re.compile(r"(SCAN|SEARCH) (\w+)")


def _kept(plan: list[str], how: tuple[str, ...]) -> set[str]:
    """Return the tables the Recorder keeps that `plan` reads `how` (SCAN, SEARCH).

    Never SQLite's own (sqlite_*), which it gives no index.
    """
    return {
        m.group(2)
        for step in plan
        if (m := READS.match(step)) and m.group(1) in how and not m.group(2).startswith("sqlite_")
    }


def _statements() -> list[tuple[str, str]]:
    """Return each SQL statement written whole in a tracked Python file outside the tests.

    Each with where it is written (file:line). A piece of an f-string, a sum or a .format() is
    part of a statement built at run time, not a statement.
    """
    files = subprocess.run(
        ["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    found: list[tuple[str, str]] = []
    for name in files:
        if name.startswith("tests/"):
            continue
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        pieces = {
            id(child)
            for node in ast.walk(tree)
            if isinstance(node, ast.JoinedStr | ast.BinOp | ast.Attribute)
            for child in ast.iter_child_nodes(node)
        }
        found += [
            (f"{name}:{node.lineno}", node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and PLANNED.match(node.value)
            and id(node) not in pieces
        ]
    return found


def _keep_statements() -> list[tuple[str, str]]:
    return [
        (f"stream_spine.{name}[{table}]", sql)
        for name in ("KEEP_DELETE", "ARCHIVE_TAKE", "ARCHIVE_DELETE")
        for table, sql in getattr(stream_spine, name).items()
    ]


def _plans(db: Path) -> dict[str, tuple[str, list[str]]]:
    """Each statement's plan on the database at `db`, every bound value None.

    Asked on the Recorder's own connection (writer_connection).
    """
    with closing(writer_connection(db)) as conn:
        return {
            where: (
                sql,
                [
                    row[3]
                    for row in conn.execute(
                        "EXPLAIN QUERY PLAN " + sql, [None] * sql.count("?")
                    ).fetchall()
                ],
            )
            for where, sql in _statements() + _keep_statements()
        }


def test_the_statements_are_found_where_the_program_writes_them():
    """The finder reads the program's statements: the start's reads, the keep's, the writer's."""
    found = dict(_statements())
    texts = " ".join(found.values())
    assert "FROM stream_markets_raw" in texts  # the start's read of Schwab's /markets answers
    assert "INSERT INTO stream_quotes_raw" in texts  # the Recorder's insert of a quote
    assert "FROM level_crosses" in texts  # the console's read of the stored crosses
    assert set(stream_spine.KEEP_DELETE) == {t for t, _c in stream_spine.KEPT_BY_TIME}
    assert set(stream_spine.ARCHIVE_TAKE) == set(stream_spine.ARCHIVED)
    assert set(stream_spine.ARCHIVE_DELETE) == set(stream_spine.ARCHIVED)


def test_every_insert_names_the_columns_it_writes():
    """Each insert the program holds names its columns, so a value never lands in another's."""
    inserts = {where: sql for where, sql in _statements() if sql.lstrip().startswith("INSERT")}
    assert len(inserts) >= len(stream_spine.KEPT_BY_TIME)  # the Recorder's, at least one a table
    assert {where: sql for where, sql in inserts.items() if not NAMES_ITS_COLUMNS.match(sql)} == {}


def test_no_statement_sorts_in_a_temporary_b_tree(tmp_path):
    """Each order a statement reads the Recorder's rows in is an index's, never a sort of them."""
    db = tmp_path / "ed.db"
    CaptureWriter(db)
    sorted_ = {
        where: (sql, plan)
        for where, (sql, plan) in _plans(db).items()
        if any(SORTS in step for step in plan) and _kept(plan, ("SCAN", "SEARCH"))
    }
    assert sorted_ == {}


def test_each_comparison_with_a_bound_value_is_a_search_of_an_index(tmp_path):
    """A statement that compares a column with a bound value reads through an index or the rowid.

    Never by a scan of a table the Recorder keeps; SQLite's own schema table, which has no index,
    is read by its scan.
    """
    db = tmp_path / "ed.db"
    CaptureWriter(db)
    scanned = {
        where: (sql, plan)
        for where, (sql, plan) in _plans(db).items()
        if "?" in sql and _kept(plan, ("SCAN",))
    }
    assert scanned == {}
