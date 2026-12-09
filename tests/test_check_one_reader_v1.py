"""tools/check_one_reader.py (ENF-23) on real git repositories.

With the repository's own Schwab field list (docs/schwab_fields.csv): a pull request may not add
a module that reads a Schwab field raw. The refused shape is the daemon's option rule reading
LAST_PRICE itself (app/market_data/schwab/streaming/capture.py), beside the price plane's reader.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tools import check_one_reader as cor

pytestmark = pytest.mark.rail

FIELDS = (Path(__file__).resolve().parent.parent / "docs" / "schwab_fields.csv").read_text(
    encoding="utf-8"
)
PLANE = 'def spot(item):\n    return item.get("LAST_PRICE")\n'
BASE = {
    "docs/schwab_fields.csv": FIELDS,
    "plane.py": PLANE,
    "tests/test_plane.py": 'def test_it():\n    assert {"LAST_PRICE": 1}["LAST_PRICE"] == 1\n',
}


def _git(root: Path, *a: str) -> None:
    subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)


def _pr(tmp_path: Path, files: dict[str, str | None]) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    for name, text in BASE.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    _git(root, "add", *BASE)
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "pr")
    for name, text in files.items():
        if text is None:
            _git(root, "rm", "-q", name)
            continue
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
        _git(root, "add", name)
    _git(root, "commit", "-q", "-m", "pr")
    return root


def test_a_tool_reading_a_schwab_field_another_module_reads_is_refused(tmp_path):
    """One reader per field across all code, tools included.

    Only the tests read Schwab's captured answers on their own, to check the code independently.
    """
    root = _pr(tmp_path, {"tools/inventory.py": 'def last(q):\n    return q["LAST_PRICE"]\n'})
    assert cor.violations(root, "main") == [
        "LAST_PRICE: read raw by 2 modules, 1 before (added tools/inventory.py); "
        "one module reads a Schwab field"
    ]


def test_a_second_module_reading_a_schwab_field_raw_is_refused(tmp_path):
    root = _pr(
        tmp_path,
        {
            "capture.py": (
                'def took_price(record):\n    native = record["native"]\n'
                '    return native["LAST_PRICE"] if "LAST_PRICE" in native else None\n'
            )
        },
    )
    assert cor.violations(root, "main") == [
        "LAST_PRICE: read raw by 2 modules, 1 before (added capture.py); "
        "one module reads a Schwab field"
    ]


def test_a_one_word_streamer_field_is_judged(tmp_path):
    """DELTA is Schwab's LEVELONE_OPTIONS field; our own records name it `delta`."""
    root = _pr(
        tmp_path,
        {
            "greeks.py": 'def d(item):\n    return item.get("DELTA")\n',
            "tape.py": 'def d(item):\n    return item["DELTA"]\n',
        },
    )
    assert cor.violations(root, "main") == [
        "DELTA: read raw by 2 modules, 0 before (added greeks.py, tape.py); "
        "one module reads a Schwab field"
    ]


def test_a_read_through_a_module_constant_is_a_read(tmp_path):
    root = _pr(
        tmp_path,
        {
            "trades.py": 'VENDOR_LAST_PRICE = "LAST_PRICE"\n\n\n'
            "def price(item):\n    return item.get(VENDOR_LAST_PRICE)\n"
        },
    )
    assert cor.violations(root, "main") == [
        "LAST_PRICE: read raw by 2 modules, 1 before (added trades.py); "
        "one module reads a Schwab field"
    ]


def test_a_read_through_an_annotated_module_constant_is_a_read():
    """`K: Final = "LAST_PRICE"` names the field as `K = "LAST_PRICE"` does: each read is seen."""
    source = (
        "from typing import Final\n"
        'VENDOR_LAST_PRICE: Final = "LAST_PRICE"\n\n\n'
        "def price(item):\n    return item[VENDOR_LAST_PRICE]\n"
    )
    assert cor.fields_read(source, {"LAST_PRICE", "LAST_SIZE"}) == {"LAST_PRICE"}


def test_a_read_in_a_loop_over_names_or_by_an_imported_constant_is_a_read():
    """INDUCED: push/book.py's side loop and a constant imported from a module of ours.

    A loop or a comprehension over a tuple, list or set of texts, written out or a constant,
    reads each text; a constant imported by name from the module of the repository that binds it
    reads its text. A tuple used whole as one key reads none of its texts, and a name imported
    from a module the repository does not hold is not seen.
    """
    fields = {"BID_PRICE", "ASK_PRICE", "LAST_PRICE"}
    written = 'def sides(m):\n    return [m[k] for k in ("BID_PRICE", "ASK_PRICE")]\n'
    assert cor.fields_read(written, fields) == {"BID_PRICE", "ASK_PRICE"}
    constant = (
        'SIDES = ("BID_PRICE", "ASK_PRICE")\n\n\n'
        "def sides(m):\n    out = []\n    for k in SIDES:\n        out.append(m.get(k))\n"
        "    return out\n"
    )
    assert cor.fields_read(constant, fields) == {"BID_PRICE", "ASK_PRICE"}
    whole = 'SIDES = ("BID_PRICE", "ASK_PRICE")\n\n\ndef pair(m):\n    return m[SIDES]\n'
    assert cor.fields_read(whole, fields) == set()
    constants = cor.declared_constants({"feed/names.py": 'LAST = "LAST_PRICE"\n'})
    assert constants == {"feed.names": {"LAST": frozenset({"LAST_PRICE"})}}
    imported = "from feed.names import LAST as L\n\n\ndef spot(m):\n    return m[L]\n"
    assert cor.fields_read(imported, fields, cor.NO_MODULES, constants) == {"LAST_PRICE"}
    assert cor.fields_read(imported, fields) == set()


def test_a_read_of_a_record_the_module_declares_is_no_read_of_schwabs_field():
    """INDUCED: stream_spine's Gamma Total row, its record's price in Schwab's name LAST_PRICE.

    Read from a parameter typed as the module's own TypedDict (its base written `TypedDict` or
    `typing.TypedDict`), it is our record, not Schwab's message. The same key read untyped (a
    lambda), from a record another module declares, or from an untyped parameter beside a typed
    one, is still a read.
    """
    record = (
        "from typing import TypedDict\n\n\n"
        "class Move(TypedDict):\n    LAST_PRICE: float | None\n\n\n"
        'def row(m: Move):\n    return (m["LAST_PRICE"],)\n'
    )
    assert cor.fields_read(record, {"LAST_PRICE"}) == set()
    dotted = record.replace("from typing import TypedDict", "import typing").replace(
        "(TypedDict)", "(typing.TypedDict)"
    )
    assert cor.fields_read(dotted, {"LAST_PRICE"}) == set()
    untyped = record + '\n\nROW = lambda m: (m["LAST_PRICE"],)\n'
    assert cor.fields_read(untyped, {"LAST_PRICE"}) == {"LAST_PRICE"}
    imported = 'from elsewhere import Move\n\n\ndef row(m: Move):\n    return (m["LAST_PRICE"],)\n'
    assert cor.fields_read(imported, {"LAST_PRICE"}) == {"LAST_PRICE"}
    other = record + '\n\ndef spot(item, m: Move):\n    return item["LAST_PRICE"]\n'
    assert cor.fields_read(other, {"LAST_PRICE"}) == {"LAST_PRICE"}


def test_a_get_pop_or_in_on_a_record_is_no_read_and_on_an_untyped_name_still_one():
    """INDUCED: the page's expiry choice, our record PanelAsk, asked whether it names a key.

    `"expirationDate" in params`, `params.get(...)` and `params.pop(...)` on a parameter typed as
    the module's record read our record, as `params["expirationDate"]` does (operator, message
    113); each on an untyped parameter, or on a typed one with the key on the other side of
    `in`, is still a read.
    """
    record = (
        "from typing import TypedDict\n\n\n"
        "class Ask(TypedDict, total=False):\n    expirationDate: str | None\n\n\n"
    )
    for read in (
        '"expirationDate" in params',
        '"expirationDate" not in params',
        'params.get("expirationDate")',
        'params.pop("expirationDate")',
    ):
        typed = f"{record}def chosen(params: Ask):\n    return {read}\n"
        assert cor.fields_read(typed, {"expirationDate"}) == set(), read
        untyped = f"{record}def chosen(params):\n    return {read}\n"
        assert cor.fields_read(untyped, {"expirationDate"}) == {"expirationDate"}, read
    other = f'{record}def chosen(params: Ask, m):\n    return "expirationDate" in m\n'
    assert cor.fields_read(other, {"expirationDate"}) == {"expirationDate"}


def test_a_read_of_a_record_imported_from_the_module_that_declares_it_is_no_read():
    """INDUCED: a bus message's consumer, its parameter typed as stream_spine's record.

    Imported by name from the repository's module that declares it, the record is ours; the same
    name from a module that declares no such record, or a record of the module's not imported, is
    still a read.
    """
    declared = cor.declared_records(
        {
            "stream_spine.py": (
                "from typing import TypedDict\n\n\n"
                "class Quote(TypedDict):\n    key: str\n\n\n"
                "class Other(TypedDict):\n    key: str\n"
            ),
            "push/__init__.py": "",
        }
    )
    assert declared == {"stream_spine": {"Quote", "Other"}, "push": set()}
    consumer = 'from stream_spine import Quote as Q\n\n\ndef take(m: Q):\n    return m["key"]\n'
    assert cor.fields_read(consumer, {"key"}, declared) == set()
    elsewhere = consumer.replace("stream_spine", "push")
    assert cor.fields_read(elsewhere, {"key"}, declared) == {"key"}
    not_imported = 'import stream_spine\n\n\ndef take(m: Quote):\n    return m["key"]\n'
    assert cor.fields_read(not_imported, {"key"}, declared) == {"key"}


def test_a_record_built_on_a_record_is_a_record():
    """INDUCED: stream_spine's BookMessage, built on its VerbatimMessage, read where it is declared.

    A subclass of the module's record is a TypedDict too, and so is a subclass of a record imported
    from the module that declares it; one built on a class that is no record is not.
    """
    module = (
        "from typing import TypedDict\n\n\n"
        "class Verbatim(TypedDict):\n    key: str\n\n\n"
        "class Book(Verbatim):\n    content: list\n\n\n"
        'def row(m: Book):\n    return m["key"]\n'
    )
    assert cor.fields_read(module, {"key"}) == set()
    declared = cor.declared_records({"stream_spine.py": module})
    assert declared == {"stream_spine": {"Verbatim", "Book"}}
    built = (
        "from stream_spine import Verbatim\n\n\n"
        "class News(Verbatim):\n    content: dict\n\n\n"
        'def take(m: News):\n    return m["key"]\n'
    )
    assert cor.fields_read(built, {"key"}, declared) == set()
    plain = built.replace("from stream_spine import Verbatim", "class Verbatim:\n    pass")
    assert cor.fields_read(plain, {"key"}, declared) == {"key"}


def test_a_name_typed_as_a_union_of_records_or_annotated_in_the_function_is_a_record():
    """INDUCED: the bus's stream items, `type StreamItem = Bar | Quote`, and a held version.

    A parameter typed as a union of records (None among them), as a `type` alias of one, or a
    name annotated as a record in the function, reads our record; a union with a plain mapping,
    or an alias of one, does not.
    """
    module = (
        "from typing import Any, TypedDict\n\n\n"
        "class Bar(TypedDict):\n    timestamp: int\n\n\n"
        "class Quote(TypedDict):\n    timestamp: int\n\n\n"
        "type Item = Bar | Quote\n"
        "type Message = Item | dict[str, Any]\n\n\n"
    )
    for read in (
        'def held(m: Bar | Quote | None):\n    return m["timestamp"]\n',
        'def held(m: Item):\n    return m["timestamp"]\n',
        'def held(record):\n    rec: Quote = record[1]\n    return rec["timestamp"]\n',
    ):
        assert cor.fields_read(module + read, {"timestamp"}) == set(), read
    for read in (
        'def held(m: Bar | dict[str, Any]):\n    return m["timestamp"]\n',
        'def held(m: Message):\n    return m["timestamp"]\n',
        'def held(m: None):\n    return m["timestamp"]\n',
    ):
        assert cor.fields_read(module + read, {"timestamp"}) == {"timestamp"}, read
    assert cor.declared_records({"stream_spine.py": module}) == {
        "stream_spine": {"Bar", "Quote", "Item"}
    }


def test_a_generic_record_given_its_type_arguments_is_a_record():
    """INDUCED: the chain ladder's row, `class LadderRow[L](TypedDict)`, read as LadderRow[Leg].

    A generic record with its type arguments, as a base or an annotation, is the record: a name
    typed so reads our record, and a class built on it is a record. A container of records
    (`list[Row]`) is not one: a name typed so reads no record.
    """
    module = (
        "from typing import TypedDict\n\n\n"
        "class Row[L](TypedDict):\n    strikePrice: float\n    call: L | None\n\n\n"
        "class Served(Row[str]):\n    strikePrice_text: str\n\n\n"
    )
    for read in (
        'def take(r: Row[str]):\n    return r["strikePrice"]\n',
        'def take(rows):\n    r: Row[str] = rows[0]\n    return r["strikePrice"]\n',
        'def take(r: Served):\n    return r["strikePrice"]\n',
    ):
        assert cor.fields_read(module + read, {"strikePrice"}) == set(), read
    whole = 'def take(rows: list[Row[str]]):\n    return rows["strikePrice"]\n'
    assert cor.fields_read(module + whole, {"strikePrice"}) == {"strikePrice"}
    assert cor.declared_records({"calc/terrain_engine.py": module}) == {
        "calc.terrain_engine": {"Row", "Served"}
    }


def test_a_name_that_runs_over_a_list_of_records_is_a_record():
    """INDUCED: the matrix's strikes, `[row["strikePrice"] for row in rows]`, rows a list of rows.

    A name a comprehension or a loop binds from a name typed as a list, sequence or iterable of
    records (a parameter or a name annotated in the function) is the record: it reads our row,
    as Python's own typing reads it (PEP 484). One bound from a list of plain mappings, from a
    name typed as no container, or from an expression the judge cannot type is not.
    """
    module = (
        "from collections.abc import Iterable, Sequence\n"
        "from typing import Any, TypedDict\n\n\n"
        "class Row(TypedDict):\n    strikePrice: float\n\n\n"
    )
    for read in (
        'def take(rows: list[Row]):\n    return [r["strikePrice"] for r in rows]\n',
        'def take(rows: Sequence[Row]):\n    return {r["strikePrice"] for r in rows}\n',
        'def take(rows: Iterable[Row]):\n    for r in rows:\n        print(r["strikePrice"])\n',
        'def take(got):\n    rows: list[Row] = got\n    return [r["strikePrice"] for r in rows]\n',
    ):
        assert cor.fields_read(module + read, {"strikePrice"}) == set(), read
    for read in (
        'def take(rows: list[dict[str, Any]]):\n    return [r["strikePrice"] for r in rows]\n',
        'def take(rows):\n    return [r["strikePrice"] for r in rows]\n',
        'def take(rows: Row):\n    return [r["strikePrice"] for r in rows]\n',
        'def take(rows: list[Row]):\n    return [r["strikePrice"] for r in reversed(rows)]\n',
    ):
        assert cor.fields_read(module + read, {"strikePrice"}) == {"strikePrice"}, read


def test_a_literal_type_is_no_read():
    """push/desk.py's lookback is `int | Literal["session"]`: a type's value, not a mapping's."""
    source = (
        "import typing\n"
        "from typing import Literal\n"
        'LOOKBACK: dict[str, int | Literal["session"]] = {"5": "session"}\n'
        'KIND: typing.Literal["type"] = "type"\n\n\n'
        'def word(msg):\n    return msg["status"]\n'
    )
    assert cor.fields_read(source, {"session", "type", "status"}) == {"status"}


def test_moving_the_one_reader_and_a_test_reading_it_are_not_refused(tmp_path):
    root = _pr(
        tmp_path,
        {
            "plane.py": None,
            "parse.py": PLANE,
            "tests/test_more.py": "def test_it():\n"
            '    assert {"LAST_PRICE": 2}.get("LAST_PRICE")\n',
        },
    )
    assert cor.violations(root, "main") == []


def test_a_rest_field_in_camel_case_is_read_from_any_mapping(tmp_path):
    root = _pr(
        tmp_path,
        {
            "levels.py": 'def oi(ct):\n    return ct["openInterest"]\n',
            "book.py": 'def oi(ct):\n    return ct.pop("openInterest")\n',
        },
    )
    assert cor.violations(root, "main") == [
        "openInterest: read raw by 2 modules, 0 before (added book.py, levels.py); "
        "one module reads a Schwab field"
    ]


def test_a_plain_lowercase_schwab_field_is_judged(tmp_path):
    """`bid`, `gamma` and `status` are on Schwab's field list, as a chain's contract sends them.

    Each is judged as `LAST_PRICE` is: one reader passes, a second is refused.
    """
    root = _pr(
        tmp_path,
        {
            "feed.py": '_feed = {"status": None}\n\n\ndef state():\n    return _feed["status"]\n',
            "book.py": 'def top(ct):\n    return ct["bid"], ct.get("gamma")\n',
            "exposure.py": 'def top(ct):\n    return ct["bid"], ct.get("gamma")\n',
        },
    )
    assert cor.violations(root, "main") == [
        "bid: read raw by 2 modules, 0 before (added book.py, exposure.py); "
        "one module reads a Schwab field",
        "gamma: read raw by 2 modules, 0 before (added book.py, exposure.py); "
        "one module reads a Schwab field",
    ]


def test_removing_a_field_from_the_list_does_not_take_it_out_of_the_check(tmp_path):
    kept = "\n".join(line for line in FIELDS.splitlines() if ".LAST_PRICE," not in line) + "\n"
    assert "LAST_PRICE" not in cor.schwab_fields(kept) and "LAST_PRICE" in cor.schwab_fields(FIELDS)
    root = _pr(
        tmp_path,
        {
            "docs/schwab_fields.csv": kept,
            "capture.py": 'def took(n):\n    return n["LAST_PRICE"]\n',
        },
    )
    assert cor.violations(root, "main") == [
        "LAST_PRICE: read raw by 2 modules, 1 before (added capture.py); "
        "one module reads a Schwab field"
    ]


def test_a_membership_test_is_a_read(tmp_path):
    root = _pr(tmp_path, {"has.py": 'def has(item):\n    return "LAST_PRICE" not in item\n'})
    assert cor.violations(root, "main") == [
        "LAST_PRICE: read raw by 2 modules, 1 before (added has.py); "
        "one module reads a Schwab field"
    ]


def test_a_write_in_schwabs_spelling_is_not_a_read(tmp_path):
    root = _pr(tmp_path, {"build.py": 'def build(d):\n    d["LAST_PRICE"] = 1\n    return d\n'})
    assert cor.violations(root, "main") == []


def test_a_new_reader_beside_another_is_refused_even_when_one_stops_reading(tmp_path):
    root = _pr(
        tmp_path,
        {
            "plane.py": 'def spot(item):\n    return item.get("LAST_PRICE")\n',
            "first.py": 'def a(item):\n    return item["BID_PRICE"]\n',
        },
    )
    _git(root, "checkout", "-q", "main")
    (root / "first.py").write_text('def a(item):\n    return item["BID_PRICE"]\n', encoding="utf-8")
    (root / "second.py").write_text(
        'def b(item):\n    return item["BID_PRICE"]\n', encoding="utf-8"
    )
    _git(root, "add", "first.py", "second.py")
    _git(root, "commit", "-q", "-m", "two readers")
    _git(root, "checkout", "-q", "-b", "swap")
    (root / "second.py").write_text("def b(item):\n    return item\n", encoding="utf-8")
    (root / "third.py").write_text(
        'def c(item):\n    return item.get("BID_PRICE")\n', encoding="utf-8"
    )
    _git(root, "add", "second.py", "third.py")
    _git(root, "commit", "-q", "-m", "swap a reader")
    assert cor.violations(root, "main") == [
        "BID_PRICE: read raw by 2 modules, 2 before (added third.py); "
        "one module reads a Schwab field"
    ]


def test_the_check_exits_2_when_it_cannot_read_the_code(tmp_path, capsys):
    root = _pr(tmp_path, {"broken.py": "def f(:\n"})
    here = Path.cwd()
    try:
        os.chdir(root)
        assert cor.main(["--base", "main"]) == 2
    finally:
        os.chdir(here)
    assert "does not parse" in capsys.readouterr().err


def test_a_module_that_does_not_parse_fails_the_check_closed(tmp_path):
    root = _pr(tmp_path, {"broken.py": "def f(:\n"})
    try:
        cor.violations(root, "main")
    except cor.ToolError as e:
        assert "broken.py does not parse" in str(e)
    else:
        raise AssertionError("an unparseable module was left out of the count")
