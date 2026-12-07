"""The field inventory reads Schwab's answer as sent.

On a real /chains answer every contract field is one path under its side, the expiry and strike
keys are `*`, and every value's JSON type is named (null included).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import option_contract
from feed import connection
from stream_spine import CaptureWriter, writer_connection
from tools import schwab_field_inventory as inventory
from tools.check_one_reader import fields_read
from tools.schwab_field_inventory import chain_paths

pytestmark = pytest.mark.rail

ANSWER = json.loads(
    (Path(__file__).parent / "fixtures" / "real_schwab_chain_tsla_2026_10_09.json").read_text(
        encoding="utf-8"
    )
)["answer"]


#: RFC 8259's value types, by the Python type json.loads gives each
JSON_TYPE = {
    type(None): "null",
    bool: "bool",
    int: "number",
    float: "number",
    str: "string",
    dict: "object",
    list: "array",
}


def _json_type(v) -> str:
    return JSON_TYPE[type(v)]


def test_every_contract_field_of_a_real_chain_is_one_path_under_its_side():
    """A /chains answer's fields are named once under each side, never by expiry or strike."""
    found: dict[str, str] = {}
    chain_paths(ANSWER, found)
    for side in ("callExpDateMap", "putExpDateMap"):
        contracts = [c for strikes in ANSWER[side].values() for cs in strikes.values() for c in cs]
        assert contracts, f"the real answer lists {side} contracts"
        fields = {k for c in contracts for k in c}
        on_side = {p for p in found if p.startswith(f"chains.{side}.*.")}
        assert {p.split(".", 3)[3].split(".")[0] for p in on_side} == fields
        for k in fields:
            sent = {_json_type(c[k]) for c in contracts if k in c}
            assert found[f"chains.{side}.*.{k}"] in sent
    # no expiry date or strike is a field name
    expiry = next(iter(ANSWER["callExpDateMap"]))
    assert not any(expiry in p for p in found)
    for k, v in ANSWER.items():
        if not k.endswith("ExpDateMap"):
            assert f"chains.{k}" in found
            if not isinstance(v, (dict, list)):
                assert found[f"chains.{k}"] == _json_type(v)


#: Schwab's /instruments answers of 2026-12-03: projection SEARCH for SPY, and
#: DESCRIPTION_REGEX for "Apple.*", which matches nothing (descriptions are upper case)
INSTRUMENTS_SPY = {
    "instruments": [
        {
            "cusip": "78462F103",
            "symbol": "SPY",
            "description": "State Street SPDR S&P 500 ETF Trust",
            "exchange": "NYSE Arca",
            "assetType": "ETF",
        }
    ]
}
INSTRUMENTS_NONE: dict[str, object] = {}


def test_an_instruments_search_that_matches_nothing_names_no_field():
    """Schwab's {} for a search that matches nothing names no field; a match names each."""
    assert inventory.answer_paths("instruments", INSTRUMENTS_NONE) == {}
    assert inventory.answer_paths("instruments", INSTRUMENTS_SPY) == {
        "instruments": "array",
        "instruments.*": "object",
        "instruments.*.cusip": "string",
        "instruments.*.symbol": "string",
        "instruments.*.description": "string",
        "instruments.*.exchange": "string",
        "instruments.*.assetType": "string",
    }


def test_a_field_sent_as_two_types_keeps_both():
    """A run that sees a field as one JSON type keeps the types listed before it.

    LEVELONE_EQUITIES HTB_RATE: listed "number" through 2026-12-02; the run of 2026-12-03 18:00 CT
    saw it null, and wrote "null" alone over "number" before this fix.
    """
    assert inventory.joined("number", {"null"}) == "null;number"
    assert inventory.joined("null;number", {"number"}) == "null;number"
    assert inventory.joined("", {"number"}) == "number"


#: Schwab's LEVELONE_OPTIONS items of 2026-12-03 as recorded: one at 11:00 ET carrying 56-60
#: (sent in regular hours only), one at 07:00 ET carrying 61-62 (sent outside them)
BY_SESSION = json.loads(
    (
        Path(__file__).parent / "fixtures" / "real_schwab_option_items_by_session_2026_12_03.json"
    ).read_text(encoding="utf-8")
)


def test_a_field_sent_in_one_session_is_found_under_any_number_of_newer_messages(tmp_path):
    """A field Schwab sends in regular hours only is found after a night of other messages.

    The newest 20,000 messages alone, as the inventory read them before, left out 56-60.
    """
    regular, before_open = BY_SESSION["regular_hours"], BY_SESSION["before_the_open"]
    # INDUCED: the 07:00 item received again 20,000 times, 20 hours after the 11:00 one
    later = [
        {**before_open, "ts_recv": regular["ts_recv"] + 20 * 3600 + n * 0.1} for n in range(20000)
    ]
    writer = CaptureWriter(tmp_path / "ed.db")
    own = writer_connection(writer.db_path, writer.timeout_sec)
    try:
        with own:
            writer.stored_all(
                own,
                [
                    connection.bus_message(
                        "LEVELONE_OPTIONS", m["key"], m["content"], m["timestamp"], m["ts_recv"]
                    )
                    for m in [regular, *later]
                ],
            )
    finally:
        own.close()
    now = later[-1]["ts_recv"] + 1
    found = {p for p, _t in inventory.captured_stream_paths(writer.db_path, now)}
    sent = {*regular["content"], *before_open["content"]} - {"key"}
    assert {f"streaming.content.*.{k}" for k in sent} <= found
    assert {"56", "57", "58", "59", "60"} <= set(regular["content"])
    assert {"61", "62"} <= set(before_open["content"])
    # the week before `now` is read, nothing older
    week_after = later[-1]["ts_recv"] + inventory.HOURS_READ * 3600 + 1
    assert inventory.captured_stream_paths(writer.db_path, week_after) == {}


def test_the_expiration_list_is_read_by_the_programs_one_reader():
    """The inventory reads Schwab's expiration list through the program's one reader."""
    listing = {"expirationDate", "expirationList"}
    root = Path(__file__).parent.parent
    tool = (root / "tools" / "schwab_field_inventory.py").read_text(encoding="utf-8")
    reader = (root / "option_contract.py").read_text(encoding="utf-8")
    assert fields_read(tool, listing) == set()
    assert fields_read(reader, listing) == listing
    assert inventory.listed_expiries is option_contract.listed_expiries
