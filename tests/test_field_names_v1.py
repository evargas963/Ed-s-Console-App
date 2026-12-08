"""Every name the repository stores, serves or declares is Schwab's own or a registered one.

The operator's order (2026-12-06, message 23): "we need to use the proper schwab field names or
those derived field names that are canonical. all field names throughout the repo including db,
test, code, etc. etc. must all tie together", and "we can only have one producer periods". A data
dictionary gives each element one name and one definition (ISO/IEC 11179; BCBS 239 Principle 2,
`docs/SOURCES.md` bcbs-239). So a field of a database table (`docs/stored_columns.csv`), of a
record the page is served (`docs/served_fields.csv`) or of a record the program keeps in memory
(`docs/record_fields.csv`) is named one of two ways:

- Schwab's: its source is one Schwab field and its name is that field's own name, the last part of
  its row of `docs/schwab_fields.csv` (`schwab:chains.underlyingPrice` is `underlyingPrice`), or
  the name a row registers as that field's text (`book_time_ct`, `text:BOOK_TIME`);
- ours: its name is a row of `docs/derived_fields.csv`, and each of its origins is one that row
  lists (a ticker the operator listed or one the page asked for: `watchlist:ticker|asked:ticker`).
  A name has one row, so one list of origins: a producer the row does not list cannot pass.

No name of ours is spelled as a Schwab field's own name, so a reader tells Schwab's value from ours
by its name. The fields named neither way are counted, and each count only falls; so does the count
of the typed records' fields no dictionary holds yet. Each count at 0 becomes a failure.
"""

from __future__ import annotations

import ast
import inspect
import re
import subprocess
import types
from pathlib import Path
from typing import get_type_hints, is_typeddict

import pytest

import stream_spine
from tests.shared_helpers import defined, dictionary_rows, off_schwabs_list, origins

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
#: the database's columns named neither Schwab's way nor by a registered name
STORED_UNNAMED = 2
#: the served fields named neither way; a name of one meaning is registered once, as AIP-140 asks
#: (docs/SOURCES.md google-aip-field-names)
SERVED_UNNAMED = 1
#: the fields of the product's typed records in neither dictionary
RECORD_FIELDS_UNLISTED = 1
#: a typed record: a class made a dataclass, or built on TypedDict or NamedTuple
RECORD_BASES = {"TypedDict", "NamedTuple"}


def _schwab_name(origin: str) -> str:
    """Return the own name of the Schwab field `origin` names (schwab:a.*.b -> b)."""
    return [p for p in origin.removeprefix("schwab:").split(".") if p != "*"][-1]


def _registered() -> dict[str, str]:
    """Return each registered name of ours with its one source."""
    return {r["name"]: r["source"] for r in dictionary_rows("derived_fields.csv")}


def _schwab_names() -> set[str]:
    """Return every Schwab field's own name on Schwab's list.

    A row with no dot is an endpoint's whole answer under the inventory's label for the endpoint
    (market_hours for /markets), a name of ours that Schwab never sends, so it names no field.
    """
    return {
        _schwab_name("schwab:" + r["canonical_field"])
        for r in dictionary_rows("schwab_fields.csv")
        if "." in r["canonical_field"]
    }


def named(name: str, source: str, registered: dict[str, str]) -> bool:
    """Whether a field `name` with `source` is named Schwab's way or by its registered row."""
    # one name of Schwab's in each place Schwab sends it (a contract's field in the chain's call map
    # and its put map; a ticker's on LEVELONE_EQUITIES and a contract's on LEVELONE_OPTIONS) is one
    # field of Schwab's, named its own way
    held = origins(source)
    if len(held) == 1 and held[0].startswith("retired:"):
        # a column nothing writes since the day its row names, kept as history under the name it
        # was recorded with (tests/test_stored_columns_v1.py): no row of ours registers it
        return True
    own = {_schwab_name(o) for o in held}
    if all(o.startswith("schwab:") for o in held) and len(own) == 1:
        # a field served as the screen shows Schwab's (tests/test_served_fields_v1.py AS_TEXT) is
        # named by the row that registers it as that field's text
        field = own.pop()
        if name == field or registered.get(name) == f"text:{field}":
            return True
    # a registered element lists every origin it has (a ticker the operator listed or one the page
    # asked for; an expiry asked for, the front one or the day of Schwab's expirationDate), so a
    # field is named by the row whose origins hold all of its own; a row of Schwab's origins alone
    # would be another name for Schwab's field, so it names none
    if name not in registered:
        return False
    row = origins(registered[name])
    return set(held) <= set(row) and not all(o.startswith("schwab:") for o in row)


def _unnamed(half: str, column: str) -> list[tuple[str, str, str]]:
    """Return each (record, field, source) of a dictionary half named neither way."""
    registered = _registered()
    rows = dictionary_rows(half)
    first = next(iter(rows[0]))
    return [
        (r[first], r[column], r["source"])
        for r in rows
        if not named(r[column], r["source"], registered)
    ]


def _classes() -> dict[str, ast.ClassDef]:
    """Return every class of the product's tracked files by its module.Class name."""
    files = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "*.py"], capture_output=True, text=True, check=True
    ).stdout.split()
    out: dict[str, ast.ClassDef] = {}
    for f in files:
        if f.startswith(("tests/", "tools/", "checks/")):
            continue
        module = f.removesuffix(".py").replace("/", ".")
        for node in ast.walk(ast.parse((ROOT / f).read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                out[f"{module}.{node.name}"] = node
    return out


def _records() -> set[tuple[str, str]]:
    """Return each (module.Class, field) of every typed record in the product's tracked files.

    A class built on a typed record, directly or through others, is a typed record too: its kind
    is its base's (StrikeRows on MeasureRows, a TypedDict).
    """
    classes, heirs = _classes(), _heirs()
    kinds = {name for name, node in classes.items() if _is_record(node)}
    return {
        (name, item.target.id)
        for name in kinds.union(*(heirs.get(kind, set()) for kind in kinds))
        for item in classes[name].body
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
    }


def _base_name(base: ast.expr) -> str:
    """Return a base's class name as written: `Name`, `module.Name` or `Name[T]` all give `Name`."""
    match base:
        case ast.Name(id=name) | ast.Attribute(attr=name):
            return name
        case ast.Subscript(value=value):
            return _base_name(value)
        case _:
            return ast.unparse(base)


def _heirs() -> dict[str, set[str]]:
    """Return each class with every class built on it, directly or through others.

    A base is written as a name: the class of that name in the same module, else the one class of
    that name in the product (an imported one).
    """
    classes = _classes()
    parents: dict[str, set[str]] = {name: set() for name in classes}
    for name, node in classes.items():
        module = name.rsplit(".", 1)[0]
        for base in node.bases:
            short = _base_name(base)
            found = [c for c in classes if c == f"{module}.{short}"] or [
                c for c in classes if c.rsplit(".", 1)[1] == short
            ]
            if len(found) == 1:
                parents[name].add(found[0])
    heirs: dict[str, set[str]] = {}
    for name in classes:
        todo = list(parents[name])
        while todo:
            parent = todo.pop()
            if name not in heirs.setdefault(parent, set()):
                heirs[parent].add(name)
                todo += parents[parent]
    return heirs


def _stored() -> set[tuple[str, str]]:
    """Return each (module.Class, field) the stored half holds: a message's field its table keeps.

    The Recorder writes each message of a kind as one row of its table (stream_spine._INSERTS),
    the row built from the message's typed record; a field of that record, or of a record it is
    built on, is held when its name is a column the row is written to and docs/stored_columns.csv
    lists that column of that table.
    """
    listed = {(r["table"], r["column"]) for r in dictionary_rows("stored_columns.csv")}
    out: set[tuple[str, str]] = set()
    for sql, row in stream_spine._INSERTS.values():
        insert = re.match(r"INSERT (?:OR \w+ )?INTO (\w+)\(([^)]*)\)", sql)
        assert insert, sql
        table, columns = insert[1], set(insert[2].split(","))
        message = next(iter(inspect.signature(row).parameters))
        records = [get_type_hints(row).get(message)]  # None: a row built by a lambda, untyped
        while records:
            record = records.pop()
            if record is None or not is_typeddict(record):
                continue
            out |= {
                (f"{record.__module__}.{record.__qualname__}", f)
                for f in record.__annotations__
                if f in columns and (table, f) in listed
            }
            records += types.get_original_bases(record)
    return out


def _is_record(node: ast.ClassDef) -> bool:
    """Whether the class `node` is a typed record: a dataclass, a TypedDict or a NamedTuple."""
    for mark in [*node.decorator_list, *node.bases]:
        target = mark.func if isinstance(mark, ast.Call) else mark
        if isinstance(target, ast.Attribute):
            name = target.attr
        elif isinstance(target, ast.Name):
            name = target.id
        else:  # a subscripted base, such as Generic[T], names no record kind
            continue
        if name == "dataclass" or name in RECORD_BASES:
            return True
    return False


def test_each_registered_name_has_its_words_and_a_source_that_exists() -> None:
    """Each row of docs/derived_fields.csv says what the name holds and names one real source."""
    bad = [
        r
        for r in dictionary_rows("derived_fields.csv")
        if not r["holds"].strip()
        or not r["source"].strip()
        or any(
            o.startswith(("derived:", "ours:")) and not defined(o.partition(":")[2])
            for o in origins(r["source"])
        )
    ]
    assert not bad, bad


def test_a_registered_name_is_listed_once_and_never_spelled_as_a_schwab_field() -> None:
    """One name, one row; and no name of ours reads as Schwab's own."""
    names = [r["name"] for r in dictionary_rows("derived_fields.csv")]
    assert len(names) == len(set(names)), sorted({n for n in names if names.count(n) > 1})
    assert not set(names) & _schwab_names(), sorted(set(names) & _schwab_names())


@pytest.mark.parametrize(
    ("half", "column", "most"),
    [
        ("stored_columns.csv", "column", STORED_UNNAMED),
        ("served_fields.csv", "field", SERVED_UNNAMED),
    ],
)
def test_the_fields_named_neither_way_only_fall(half: str, column: str, most: int) -> None:
    """The count of a half's fields named neither Schwab's way nor by a registered row falls."""
    unnamed = _unnamed(half, column)
    assert len(unnamed) <= most, unnamed[:20]


def test_each_kept_records_row_is_a_field_of_a_record_named_its_own_way() -> None:
    """Each row of the kept records' half is one field of a typed record, listed once, and named.

    Its Schwab origins are fields of Schwab's list, and its name is Schwab's or its registered
    row's (named): the half lists a field only once its name ties.
    """
    rows = dictionary_rows("record_fields.csv")
    keys = [(r["record"], r["field"]) for r in rows]
    assert keys == sorted(keys) and len(set(keys)) == len(keys), "sorted, each field once"
    assert set(keys) <= _records(), sorted(set(keys) - _records())
    registered = _registered()
    for r in rows:
        assert r["holds"], r
        assert not off_schwabs_list(origins(r["source"])), r
        assert named(r["field"], r["source"], registered), r


def test_the_typed_records_fields_no_dictionary_holds_only_fall() -> None:
    """The count of typed-record fields that neither dictionary half holds only falls.

    A field a record takes from the record it is built on is one element (ISO/IEC 11179), held
    when a half lists it under either: DaemonStatus's fields are the served Beat's.
    """
    held = {
        (r["record"], r["field"])
        for half in ("served_fields.csv", "record_fields.csv")
        for r in dictionary_rows(half)
    } | _stored()
    heirs = _heirs()
    unlisted = sorted(
        (record, field)
        for record, field in _records()
        if not any((r, field) in held for r in {record} | heirs.get(record, set()))
    )
    assert len(unlisted) <= RECORD_FIELDS_UNLISTED, (len(unlisted), unlisted[:20])


def test_a_record_built_on_a_record_is_counted_with_its_own_fields() -> None:
    """A class whose base is a typed record is one too, through any number of others.

    StrikeRows is built on MeasureRows (a TypedDict) and PerStrikeView on StrikeRows: the fields
    each adds are a typed record's, counted and named like any other.
    """
    assert {
        ("calc.terrain_engine.StrikeRows", "gex"),
        ("calc.terrain_engine.PerStrikeView", "strike_rows_by_expiry"),
    } <= _records()


def test_a_schwab_field_named_its_own_way_passes_and_any_other_name_does_not() -> None:
    """INDUCED: the rule on hand-made rows, each way it can pass or fail."""
    registered = {"vwap": "derived:calc.liquidity_value_engine.compute_session_vwap_series"}
    assert named("underlyingPrice", "schwab:chains.underlyingPrice", registered)
    assert not named("spot", "schwab:chains.underlyingPrice", registered)
    assert named(
        "vwap", "derived:calc.liquidity_value_engine.compute_session_vwap_series", registered
    )
    assert not named("vwap", "derived:calc.other.vwap", registered), "a second producer"
    assert not named("ts", "clock:received", registered), "a name no row registers"
    two = "schwab:streaming.LevelOneOption.DELTA|schwab:chains.callExpDateMap.*.*.*.delta"
    assert not named("DELTA", two, registered), "one of several fields is chosen: ours"
    sides = "schwab:chains.callExpDateMap.*.multiplier|schwab:chains.putExpDateMap.*.multiplier"
    assert named("multiplier", sides, registered), "a contract's field, whichever side"
    assert not named("size", sides, registered)
    services = "schwab:streaming.LevelOneEquity.BID_PRICE|schwab:streaming.LevelOneOption.BID_PRICE"
    assert named("BID_PRICE", services, registered), "a ticker's or a contract's, one field"
    assert not named("bid", services, registered)
    lineages = {"ticker": "watchlist:ticker|asked:ticker"}
    assert named("ticker", "asked:ticker", lineages), "one of the element's registered origins"
    assert named("ticker", "watchlist:ticker|asked:ticker", lineages)
    assert not named("ticker", "asked:symbol", lineages), "an origin the row does not list"
    assert not named("ticker", "asked:ticker|clock:received", lineages), "one origin unlisted"
    day = "schwab:chains.callExpDateMap.*.expirationDate"
    day += "|schwab:chains.putExpDateMap.*.expirationDate"
    expiry = {"expiry": f"asked:expiry|{day}", "spot": "schwab:chains.underlyingPrice"}
    assert named("expiry", day, expiry), "one of the element's registered origins: Schwab's"
    assert not named("expiry", day, registered), "no row"
    assert not named("spot", "schwab:chains.underlyingPrice", expiry), "Schwab's field renamed"
    shown = {"book_time_ct": "text:BOOK_TIME"}
    assert named("book_time_ct", "schwab:streaming.Book.BOOK_TIME", shown), "its registered text"
    assert not named("book_time_ct", "schwab:streaming.Book.BOOK_TIME", registered), "no row"
    assert not named("book_time_ct", "schwab:streaming.LevelOneOption.QUOTE_TIME_MILLIS", shown), (
        "the text of another field"
    )
