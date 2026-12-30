"""Every name the repository stores, serves or declares is Schwab's own or a registered one.

The operator's order (2026-12-06, message 23): "we need to use the proper schwab field names or
those derived field names that are canonical. all field names throughout the repo including db,
test, code, etc. etc. must all tie together", and "we can only have one producer periods". A data
dictionary gives each element one name and one definition (ISO/IEC 11179; BCBS 239 Principle 2,
`docs/SOURCES.md` bcbs-239). So a field of a database table (`docs/stored_columns.csv`), of a
record the page is served (`docs/served_fields.csv`) or of a record the program keeps in memory
(`docs/record_fields.csv`) is named its one right way (unnamed_why):

- Schwab's value: every origin is a Schwab field, and its name is that field's own name, the last
  part of its row of `docs/schwab_fields.csv` (`schwab:chains.underlyingPrice` is
  `underlyingPrice`); one value Schwab sends in several places takes one of Schwab's names for it;
- its text: `<field>_text` (`text:BOOK_TIME` is `BOOK_TIME_text`);
- ours: its name is a row of `docs/derived_fields.csv` that names no Schwab value and one producer,
  and each of its origins is one that row lists (a ticker the operator listed or one the page asked
  for: `watchlist:ticker|asked:ticker`).

A Schwab value never passes under a name of ours, whatever row registers that name: the audit of
the operator's message 66 found 77 rows that did, by naming a function of ours beside Schwab's
field. No name of ours is spelled as a Schwab field's own name, so a reader tells Schwab's value
from ours by its name. Each count of what breaks this, measured 2026-12-08, only falls; so does the
count of the typed records' fields no dictionary holds yet. Each count at 0 becomes a failure.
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
#: an origin that names the function making the value: one per registered name
PRODUCERS = ("derived:", "ours:")
#: the database's columns not named their one right way (unnamed_why), measured 2026-12-08 when
#: the rule stopped passing a Schwab value under a name of ours (operator, message 66)
STORED_UNNAMED = 11
#: the served fields not named their one right way; a name of one meaning is registered once, as
#: AIP-140 asks (docs/SOURCES.md google-aip-field-names)
SERVED_UNNAMED = 336
#: the kept records' fields not named their one right way
RECORD_FIELDS_UNNAMED = 200
#: the registered rows that name a Schwab value (schwab:, text:) under a name of ours
REGISTERED_SCHWAB_VALUES = 189
#: the registered rows that name more than one producer
REGISTERED_SEVERAL_PRODUCERS = 124
#: the producers named by the register or by a dictionary but not by both
REGISTER_DRIFT = 116
#: the dictionaries that name a value's source
DICTIONARY_HALVES = (
    "derived_fields.csv",
    "served_fields.csv",
    "stored_columns.csv",
    "record_fields.csv",
)
#: Schwab's fields sent in milliseconds since the epoch (docs/schwab/): the streamer's *_MILLIS,
#: BOOK_TIME and the frame's timestamp; /pricehistory's datetime; the chain's lastTradingDay
MILLISECOND_FIELDS = ("MILLIS", "BOOK_TIME", "timestamp", "datetime", "lastTradingDay")
#: the dictionary rows whose Schwab millisecond time is held in seconds
SCHWAB_MILLISECONDS_IN_SECONDS = 18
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
    return not unnamed_why(name, source, registered)


def unnamed_why(name: str, source: str, registered: dict[str, str]) -> str:
    """Return why a field `name` with `source` is not named its one right way, or '' when it is.

    Schwab's value carries Schwab's own name; its text, `<name>_text`; ours, the one row that
    registers it, a row that names no Schwab value and one producer (operator, message 66).
    """
    held = origins(source)
    if len(held) == 1 and held[0].startswith("retired:"):
        # a column nothing writes since the day its row names, kept as history under the name it
        # was recorded with (tests/test_stored_columns_v1.py): no row of ours registers it
        return ""
    schwab = [o for o in held if o.startswith("schwab:")]
    texts = [o.removeprefix("text:") for o in held if o.startswith("text:")]
    if schwab:
        # one value Schwab sends in several places (a contract's delta on the stream, in a /quotes
        # answer and in the chain) is still Schwab's: it takes one of Schwab's own names for it
        if len(schwab) < len(held):
            return "a Schwab value and ours under one name"
        return "" if name in {_schwab_name(o) for o in schwab} else "a Schwab value under our name"
    if texts:
        if len(texts) < len(held):
            return "a text and another value under one name"
        return "" if name in {f"{t}_text" for t in texts} else "a text not named <field>_text"
    if name not in registered:
        return "no row registers the name"
    row = origins(registered[name])
    if any(o.startswith(("schwab:", "text:")) for o in row):
        return "its row registers a Schwab value under our name"
    if len([o for o in row if o.startswith(PRODUCERS)]) > 1:
        return "its row names more than one producer"
    # a registered element lists every origin it has (a ticker the operator listed or one the page
    # asked for), so a field is named by the row whose origins hold all of its own
    return "" if set(held) <= set(row) else "an origin its row does not list"


def _unnamed(half: str, column: str) -> list[tuple[str, str, str]]:
    """Return each (record, field, why) of a dictionary half not named its one right way."""
    registered = _registered()
    rows = dictionary_rows(half)
    first = next(iter(rows[0]))
    return [
        (r[first], r[column], why)
        for r in rows
        if (why := unnamed_why(r[column], r["source"], registered))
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
    assert len(unnamed) <= most, (len(unnamed), unnamed[:20])


def _registered_with(kinds: tuple[str, ...], more_than: int) -> list[str]:
    """Return each registered name whose row has more than `more_than` origins of `kinds`."""
    return [
        r["name"]
        for r in dictionary_rows("derived_fields.csv")
        if sum(o.startswith(kinds) for o in origins(r["source"])) > more_than
    ]


def _register_producers() -> set[str]:
    """Return each producer docs/derived_register.md names in its Producer column, as written."""
    rows = [
        line.strip("|").split("|")
        for line in (ROOT / "docs" / "derived_register.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("|")
    ]
    return {name for cells in rows[2:] for name in re.findall(r"`([^`]+)`", cells[1])}


def test_the_register_and_the_dictionaries_name_the_same_producers() -> None:
    """Each producer a dictionary names is in the register's Producer column, by its full name,
    and each the register names makes a field some dictionary lists; the drift only falls.

    A producer named only in a row's words, or by a short name, ties to nothing (operator, message
    66). One list of producers is the register; the dictionaries' `derived:` sources are its uses.
    """
    used = {
        o.removeprefix("derived:")
        for half in DICTIONARY_HALVES
        for r in dictionary_rows(half)
        for o in origins(r["source"])
        if o.startswith("derived:")
    }
    register = _register_producers()
    drift = sorted(used ^ register)
    assert len(drift) <= REGISTER_DRIFT, (len(drift), drift[:20])


def test_the_rows_that_hold_a_schwab_millisecond_time_in_seconds_only_fall() -> None:
    """Schwab's value as sent, its unit too (the first rule): a time Schwab sends in milliseconds
    held in seconds is a second form of it. Each row of the four dictionaries whose source is such
    a time and whose words say seconds is counted; the count falls (operator, message 66).
    """
    found = [
        (half, r[next(iter(r))], r.get("field") or r.get("column") or r["name"])
        for half in DICTIONARY_HALVES
        for r in dictionary_rows(half)
        if any(
            o.startswith("schwab:") and _schwab_name(o).endswith(MILLISECOND_FIELDS)
            for o in origins(r["source"])
        )
        and re.search(r"(?<!milli)seconds\b", r["holds"].lower())
    ]
    assert len(found) <= SCHWAB_MILLISECONDS_IN_SECONDS, (len(found), found[:20])


def test_the_registered_rows_that_name_a_schwab_value_only_fall() -> None:
    """A registered name is ours: a row naming a Schwab field or its text is another name for it.

    The first rule: Schwab's value as sent, under its own name. The count falls (operator, message
    66).
    """
    found = _registered_with(("schwab:", "text:"), 0)
    assert len(found) <= REGISTERED_SCHWAB_VALUES, (len(found), found[:20])


def test_the_registered_rows_that_name_more_than_one_producer_only_fall() -> None:
    """One producer per value (rule 3): a row naming two is two values under one name, or one made
    twice. The count falls (operator, message 66).
    """
    found = _registered_with(PRODUCERS, 1)
    assert len(found) <= REGISTERED_SEVERAL_PRODUCERS, (len(found), found[:20])


def test_each_kept_records_row_is_a_field_of_a_record_named_its_own_way() -> None:
    """Each row of the kept records' half is one field of a typed record, listed once, and named.

    Its Schwab origins are fields of Schwab's list, and its name is Schwab's or its registered
    row's (named): the half lists a field only once its name ties.
    """
    rows = dictionary_rows("record_fields.csv")
    keys = [(r["record"], r["field"]) for r in rows]
    assert keys == sorted(keys) and len(set(keys)) == len(keys), "sorted, each field once"
    assert set(keys) <= _records(), sorted(set(keys) - _records())
    off = off_schwabs_list(r["source"] for r in rows)
    assert not off, off
    registered = _registered()
    unnamed = []
    for r in rows:
        assert r["holds"], r
        if why := unnamed_why(r["field"], r["source"], registered):
            unnamed.append((r["record"], r["field"], why))
    assert len(unnamed) <= RECORD_FIELDS_UNNAMED, (len(unnamed), unnamed[:20])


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

    StrikeRows is built on MeasureRows (a TypedDict); ShownCell on GridCell, itself built on
    ProjectedCell (a TypedDict): the fields each adds are a typed record's, counted and named like
    any other.
    """
    assert {
        ("calc.terrain_engine.StrikeRows", "gex"),
        ("push.surface.ShownCell", "at_spot"),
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
    assert named("DELTA", two, registered), "one value Schwab sends twice: one of its names"
    assert named("delta", two, registered)
    picked = {"contract_delta": f"{two}|derived:option_contract.read_contract"}
    assert not named("contract_delta", two, picked), "Schwab's value under a name of ours"
    assert not named("contract_delta", "derived:option_contract.read_contract", picked), (
        "a row that registers Schwab's value names nothing"
    )
    both = {"charm": "derived:calc.a.charm|derived:calc.b.charm"}
    assert not named("charm", "derived:calc.a.charm", both), "a row with two producers"
    mixed = "schwab:streaming.LevelOneEquity.LAST_PRICE|ours:feed.chain_sweep.ChainSweep.deliver"
    spot = {"chain_spot": mixed}
    assert not named("chain_spot", mixed, spot), "Schwab's value and ours under one name"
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
    assert not named("expiry", day, expiry), "Schwab's expirationDate under a name of ours"
    assert named("expirationDate", day, registered), "Schwab's, under its own name"
    assert not named("expiry", "asked:expiry", expiry), "a row that registers Schwab's value too"
    assert not named("spot", "schwab:chains.underlyingPrice", expiry), "Schwab's field renamed"
    shown = {"book_time_ct": "text:BOOK_TIME"}
    assert named("BOOK_TIME_text", "text:BOOK_TIME", registered), "a field's text: <field>_text"
    assert not named("book_time_ct", "text:BOOK_TIME", shown), "a text under another name"
    assert not named("book_time_ct", "schwab:streaming.Book.BOOK_TIME", shown), (
        "Schwab's field under a name its text registers"
    )
    assert not named("BOOK_TIME_text", "text:QUOTE_TIME_MILLIS", shown), "another field's text"
    assert named("ts_et", "retired:2026-12-08", registered), "a retired column: its history"
    assert not named("ts_et", "retired:2026-12-08|ours:server.x", registered)
