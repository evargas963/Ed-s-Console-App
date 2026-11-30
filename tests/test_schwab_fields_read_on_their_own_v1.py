"""AGENTS.md rule 2, over every captured message: each Schwab field is read on its own, as sent.

Every option contract, /quotes answer and LEVELONE_OPTIONS record Schwab sent that tests/fixtures
holds goes through its one reader, and each field the reader returns is that field as Schwab sent
it (numeric_contract.schwab_number, schwab_count for a count): no other field's value voids,
drops or replaces it (operator 2026-11-29: "we don't limit because of another issue, we take
everything scwhab gives us"). The readers: a /chains contract (option_contract.read_contract), a
/quotes answer (option_contract.quote_values) and a stream record's top of book
(option_contract.streamed_top). Each expected value is worked from the captured field alone.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from functools import cache
from pathlib import Path
from typing import Any

from numeric_contract import schwab_count, schwab_number, schwab_time_ms
from option_contract import GREEK_FIELDS, quote_values, read_contract, streamed_top

FX = Path(__file__).resolve().parent / "fixtures"
#: /quotes' own names for the fields quote_values reads, each a number but the volume
QUOTE_NUMBERS = {
    "bid": "bidPrice",
    "ask": "askPrice",
    "money_intrinsic": "moneyIntrinsicValue",
    "volatility": "volatility",
    "gamma": "gamma",
    "delta": "delta",
    "theta": "theta",
    "vega": "vega",
    "rho": "rho",
}
#: the stream's names for the top of book, each with the reading rule 2 gives that field alone
STREAM_TOP = {
    "bid": ("BID_PRICE", schwab_number),
    "ask": ("ASK_PRICE", schwab_number),
    "bid_size": ("BID_SIZE", schwab_count),
    "ask_size": ("ASK_SIZE", schwab_count),
    "mark": ("MARK", schwab_number),
    "quote_time_ms": ("QUOTE_TIME_MILLIS", schwab_time_ms),
    "money_intrinsic": ("MONEY_INTRINSIC_VALUE", schwab_number),
}


def _walk(node: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(node, Mapping):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


@cache
def _captured() -> tuple[Mapping[str, Any], ...]:
    """Every JSON object of every captured fixture file."""
    found: list[Mapping[str, Any]] = []
    for f in sorted(FX.rglob("*.json")):
        found.extend(_walk(json.loads(f.read_text(encoding="utf-8"))))
    return tuple(found)


def _sent_greek(c: Mapping[str, Any], g: str) -> float | None:
    """The Greek `g` as Schwab sent it for chain contract `c`, from the one message that sent it.

    The stream's, as the sweep wrote it, where the sweep stamped the field (`greeksTime`); else
    the contract's /quotes answer's (`quote`); else the field the contract carries.
    """
    stamped = c.get("greeksTime")
    if not (isinstance(stamped, Mapping) and g in stamped) and isinstance(c.get("quote"), Mapping):
        return schwab_number(c["quote"].get(g))
    return schwab_number(c.get(g))


def _sent_volume(c: Mapping[str, Any]) -> float | None:
    """The volume Schwab sent for chain contract `c`: the stream's or the quote's, else /chains'."""
    if isinstance(c.get("streamed"), Mapping):
        newer = c["streamed"].get("volume")
    elif isinstance(c.get("quote"), Mapping):
        newer = schwab_count(c["quote"].get("totalVolume"))
    else:
        newer = None
    return newer if newer is not None else schwab_count(c.get("totalVolume"))


def test_every_captured_chain_contracts_greeks_are_each_its_own_field():
    contracts = [o for o in _captured() if "putCall" in o and "strikePrice" in o]
    beside_no_volatility = [
        c for c in contracts if c.get("volatility") == -999 and _sent_greek(c, "gamma") is not None
    ]
    assert contracts and beside_no_volatility
    for c in contracts:
        got = read_contract(c)
        for g in GREEK_FIELDS:
            assert getattr(got, g) == _sent_greek(c, g), (c.get("symbol"), g)
        assert got.open_interest == schwab_count(c.get("openInterest")), c.get("symbol")
        assert got.volume == _sent_volume(c), c.get("symbol")


def test_every_captured_quote_answers_fields_are_each_its_own_field():
    quotes = [
        o["quote"]
        for o in _captured()
        if isinstance(o.get("quote"), Mapping) and "gamma" in o["quote"]
    ]
    assert quotes
    for q in quotes:
        got = quote_values(q)
        for name, field in QUOTE_NUMBERS.items():
            assert got[name] == schwab_number(q.get(field)), (name, q.get("symbol"))
        assert got["volume"] == schwab_count(q.get("totalVolume"))


def test_every_captured_stream_records_top_of_book_is_each_its_own_field():
    records = [o for o in _captured() if "BID_PRICE" in o and "GAMMA" in o]
    untimed = {**records[0], "QUOTE_TIME_MILLIS": 0}  # INDUCED: an index's quote time of 0
    assert records
    for r in [*records, untimed]:
        top = streamed_top(r)
        for name, (field, read) in STREAM_TOP.items():
            expected = read(r[field]) if field in r else None
            assert getattr(top, name) == expected, (name, r.get("key"))
