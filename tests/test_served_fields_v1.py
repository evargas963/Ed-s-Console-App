"""Every field the program serves is in the dictionary, tied to its source.

`docs/served_fields.csv` is the served half of the data dictionary (operator 2026-12-06: "go ahead
with the served side"; BCBS 239 Principle 2, `docs/SOURCES.md` bcbs-239), beside the database's
(`docs/stored_columns.csv`): one row per field of every typed record the program serves, saying what
it holds and where its value comes from:

- `schwab:<field>`: Schwab's value: that exact row of `docs/schwab_fields.csv`;
- `derived:<producer>`: computed by that producer, which `docs/derived_register.md` names;
- `text:<field>`: the same record's `<field>` as the screen shows it;
- `clock:<event>`: our clock's reading at that event (AGENTS.md rule 8);
- `asked:<what>`: what the page asked for;
- `ours:<function>`: the program's own state, made by that function, which the repository
  holds;
- `untraced`: not traced to its source yet. UNTRACED counts them, and the count only falls.

A value that is one of several origins names each, joined by `|` (`tests.shared_helpers.origins`):
a contract's delta is the stream's, a /quotes answer's or the chain's, whichever Schwab timed
newest.

What the program serves is read from the code itself: what the page is sent (each panel's producer
in `server.PAGE_PANELS`, the price row, the status beat with its news line) and its two HTTP answers
(/api/health and /api/build, which the launcher, the command guards and a deploy read; no page
script does); from each, every typed record it reaches. A field added to a record without its row,
a row whose field is gone and a producer the register does not name each fail here; a Schwab field
the list does not hold fails `tests/test_stored_columns_v1.py`, which reads both halves. A name
alone ties nothing, so the price row's Schwab fields are proven by
value too: each is served equal to the field of the captured message it came from.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import sys
import types
import typing
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
import live_price_rows
import server
from push import bars as push_bars
from push import book as push_book
from push import book_heatmap as push_book_heatmap
from push import chain as push_chain
from push import confluence as push_confluence
from push import contract as push_contract
from push import expiries as push_expiries
from push import levels as push_levels
from push import liquidity as push_liquidity
from push import option_book as push_option_book
from push import strike_bars as push_strike_bars
from push import strikes as push_strikes
from push import surface as push_surface
from push import tape as push_tape
from push import terrain as push_terrain
from push.news import NewsLine
from stream_spine import book_msg, verbatim_msg
from tests import feed_live_helper
from tests import test_option_book_v1 as option_book
from tests.feed_live_helper import (
    daemon_bars,
    daemon_status,
    forget_bars,
    forget_listing,
    forget_streamed,
    hold_schwab_daily,
    mark_feed_down,
    on_the_bus,
    price_history,
    publish_capture,
    pushed,
    quote_on_the_bus,
    stream_daemon_bars,
)
from tests.real_chains import MRVL, TSLA
from tests.shared_helpers import counted, decimals, defined, dictionary_rows, fixture_json, origins
from time_et import CT, ET, et_date

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
KINDS = ("schwab", "derived", "text", "clock", "asked", "ours")
#: the fields not traced to their source yet: none, so a field served with no source fails
UNTRACED = 0
#: served fields holding a plain dict, whose keys no row checks (measured 2026-12-08); only falls
PLAIN_MAPS = 32
PRICE_ROW = "live_price_rows.PriceRow"
LEG = "push.chain.ChainLeg"
PANEL = "push.contract.ContractPanel"
EQUITY = "schwab:streaming.LevelOneEquity."
FUTURES = "schwab:streaming.LevelOneFutures."
#: /chains' two maps of contracts, each with the side its contracts are
SIDES = {"schwab:chains.callExpDateMap.*.": "CALL", "schwab:chains.putExpDateMap.*.": "PUT"}
#: Schwab's other answers for a contract: its /quotes answer, its LEVELONE_OPTIONS record and its
#: OPTIONS_BOOK messages
QUOTES = "schwab:quotes.quote."
OPTION = "schwab:streaming.LevelOneOption."
BOOK = "schwab:streaming.Book."
#: the Book panel of a ticker, and the records of a book's microstructure it and a contract's Flow
#: panel both carry: the top of book, a level of the depth ladder, and Schwab's two clocks
BOOK_PANEL = "push.book.BookPanel"
TOP = "calc.order_flow.TopOfBook"
#: a depth-pressure level of each side, under Schwab's book names
LEVEL = {"bid": "calc.order_flow.BidLevel", "ask": "calc.order_flow.AskLevel"}
CLOCKS = "calc.order_flow.BookProvenance"
#: a venue of the Liquidity card: one of Schwab's two books of a ticker, or their aggregate
VENUE = "push.book.ServedVenue"
#: a print of the option tape
TAPE = "app.options.order_flow.history.TapeRow"
#: a row of Options Level II and one contract's cells in it
BOOK_ROW = "push.option_book.ServedBookRow"
BOOK_LEG = "push.option_book.ServedLeg"
#: the book heatmap and one cell of its grid
HEATMAP = "app.options.order_flow.history.BookHeatmap"
CELL = "app.options.order_flow.history.Cell"
#: the levels panel and one of its session levels
LEVELS_PANEL = "push.levels.LevelsPanel"
BARS_PANEL = "push.bars.BarsPanel"
TAGGED_ROW = "push.confluence.TaggedRow"
KEY_LEVEL = "push.confluence.Level"
LAST_BAR = "push.bars.LastBar"
SESSION = "push.levels.SessionLevelRow"
#: the terrain panel with levels published, and before a ticker's first
TERRAIN = "push.terrain.TerrainPanel"
NOT_READY = "push.terrain.TerrainNotReady"
#: a per-strike row as the page draws it: a GEX row, a bar's row, and a GEX row with its change
STRIKE_ROW = "push.strike_rows.ServedRow"
STRIKE_VALUE = "push.strike_rows.ServedValue"
GEX_ROW = "push.strikes.GexRow"
#: a row of the gamma heatmap and one of its expiration columns
SHOWN_CELL = "push.surface.ShownCell"
COLUMN = "push.surface.StampedColumn"
#: Schwab's daily candle on the field list, and the prior day's levels with the field each is
CANDLE = "schwab:pricehistory.candles.*."
PRIOR_DAY = {"PDH": "high", "PDL": "low", "PDC": "close"}
#: the time of a 1-minute bar as Schwab sends it: streamed, and in a /pricehistory answer
BAR_TIMES = {"schwab:streaming.ChartEquity.CHART_TIME_MILLIS", CANDLE + "datetime"}
#: a chart bar's key as served, Schwab's CHART_EQUITY field -> the daemon's name for it
CHART_BAR = {
    "OPEN_PRICE": "open",
    "HIGH_PRICE": "high",
    "LOW_PRICE": "low",
    "CLOSE_PRICE": "close",
    "VOLUME": "volume",
}
#: SPY's and TSLA's streamed bars of 2026-10-01 and 10-02, as the daemon received them
LEVEL_BARS = daemon_bars("real_daemon_bars_spy_tsla_2026_10_01_02.json")
#: a book message's two sides on Schwab's field list, each with the side of the ladder it draws
LEVELS = {"schwab:streaming.content.*.BIDS.*.": "bid", "schwab:streaming.content.*.ASKS.*.": "ask"}


def _ct(ms: float) -> str:
    """Return a time Schwab sent (epoch milliseconds) as the screen shows it, in Central Time."""
    return datetime.fromtimestamp(ms / 1000, CT).strftime("%a %m/%d %I:%M %p CT")


#: a Schwab field served as text, and the text's definition: open interest and volume whole, with
#: separators (operator 2026-11-16); an IV, a bid and an ask to two decimals, each a half rounded
#: up (operator, message 28); a time, to the minute in Central Time (AGENTS.md rule 8). Schwab's
#: expirationDate is served as sent (operator, message 102)
AS_TEXT: dict[str, Callable[[Any], str]] = {
    "openInterest_text": counted,
    "TOTAL_VOLUME_text": counted,
    "VOLATILITY_text": lambda sent: decimals(sent, 2),
    "BID_PRICE_text": lambda sent: decimals(sent, 2),
    "ASK_PRICE_text": lambda sent: decimals(sent, 2),
    "QUOTE_TIME_MILLIS_text": _ct,
    "BOOK_TIME_text": _ct,
    # a trade's time, to the millisecond (time_et.ct_clock)
    "TRADE_TIME_MILLIS_text": lambda ms: (
        f"{datetime.fromtimestamp(ms // 1000, CT):%H:%M:%S}.{ms % 1000:03d} CT"
    ),
}
#: SPY's 442 contracts of 2026-11-20 as /chains sent them on 2026-09-30, with Schwab's /quotes
#: answer for every one: each contract's answer, the chain as the sweep delivers it (each contract
#: with its answer laid on it, `quote`) and the instant it was captured; and the 45
#: LEVELONE_OPTIONS messages of one of them, SPY 261120P00703000, from 12:00:00 ET on 2026-11-20
NOV20 = fixture_json("real_spy_2026_11_20_chain_and_quotes.json")
ANSWERS = {s: e["quote"] for q in NOV20["quotes"] for s, e in q["reply"].items()}
SWEPT = [dict(c, quote=ANSWERS[c["symbol"]]) for c in NOV20["chain"]]
CAPTURED = datetime.fromtimestamp(NOV20["capture_ts_utc"], ET)
PUT_MESSAGES = fixture_json("real_spy_option_levelone_2026_11_20_1200et.json")["option"]["rows"]


def _publish_nov20() -> None:
    """Publish SWEPT as the stored capture it is, at the price Schwab sent in it."""
    at = CAPTURED
    publish_capture("SPY", SWEPT, at.timestamp(), NOV20["spot"], at.date().isoformat(), at)


def _rows() -> list[dict[str, str]]:
    return dictionary_rows("served_fields.csv")


def _named(kind: str) -> set[str]:
    """Return each name the rows give after `kind:`, among every origin of each source."""
    return {
        o.partition(":")[2]
        for r in _rows()
        for o in origins(r["source"])
        if o.startswith(f"{kind}:")
    }


def _panel_producers() -> dict[str, object]:
    """Each panel of `server.PAGE_PANELS` with the function its entry calls."""
    for node in ast.parse(inspect.getsource(server)).body:
        if isinstance(node, ast.AnnAssign) and ast.unparse(node.target) == "PAGE_PANELS":
            assert isinstance(node.value, ast.Dict)
            found: dict[str, object] = {}
            for key, entry in zip(node.value.keys, node.value.values, strict=True):
                assert isinstance(key, ast.Constant) and isinstance(entry, ast.Lambda), key
                call = entry.body
                assert isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute), key
                module = getattr(server, ast.unparse(call.func.value))
                found[str(key.value)] = getattr(module, call.func.attr)
            return found
    raise AssertionError("server.PAGE_PANELS not found")


def _roots() -> dict[str, object]:
    """Each thing the page is sent, with the typed record its producer declares."""
    panels = _panel_producers()
    assert set(panels) == set(server.PAGE_PANELS), "a panel's producer was not read"
    roots: dict[str, object] = {
        f"panel:{name}": typing.get_type_hints(producer)["return"]
        for name, producer in panels.items()
    }
    return roots | {
        "row:price": live_price_rows.PriceRow,
        "beat:feed": lmp.Beat,
        "line:news": NewsLine,
        "http:health": server.HealthAnswer,
        "http:build": server.BuildAnswer,
    }


def _checking_only(module: types.ModuleType) -> dict[str, object]:
    """Return the names `module` imports for the type checker alone, for a field's type to use.

    Each from a module the program has loaded (`server` imports the program whole).
    """
    names: dict[str, object] = {}
    for node in ast.parse(inspect.getsource(module)).body:
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING":
            for imported in node.body:
                if isinstance(imported, ast.ImportFrom) and imported.module is not None:
                    source = sys.modules[imported.module]
                    names.update(
                        {a.asname or a.name: getattr(source, a.name) for a in imported.names}
                    )
    return names


def _record_fields(record: type, given: dict[str, object]) -> dict[str, object]:
    """Return a typed record's fields with their types; `given`: a generic record's parameters."""
    names = _checking_only(sys.modules[record.__module__]) | given
    for base in types.get_original_bases(record):  # a record that extends a generic one
        generic = typing.get_origin(base)
        if generic is not None and typing.is_typeddict(generic):
            names |= _parameters(generic, base)
    return typing.get_type_hints(record, localns=names)


def _parameters(generic: type, used: object) -> dict[str, object]:
    """Return a generic record's parameter names with the types `used` gives them."""
    return dict(
        zip((p.__name__ for p in generic.__type_params__), typing.get_args(used), strict=True)
    )


def _reached(kind: object, out: set[tuple[str, str]], seen: set[object]) -> None:
    """Add to `out` each (record, field) of the typed records `kind` holds, at every depth."""
    generic = typing.get_origin(kind)
    of_generic = generic is not None and typing.is_typeddict(generic)
    record = generic if of_generic else kind
    if isinstance(kind, typing.TypeAliasType):
        _reached(kind.__value__, out, seen)
    elif isinstance(record, type) and typing.is_typeddict(record):
        if kind not in seen:
            seen.add(kind)
            name = f"{record.__module__}.{record.__qualname__}"
            given = _parameters(record, kind) if of_generic else {}
            for field, held in _record_fields(record, given).items():
                out.add((name, field))
                _reached(held, out, seen)
    else:
        for part in typing.get_args(kind):
            _reached(part, out, seen)


def _served() -> set[tuple[str, str]]:
    """Every (record, field) the page can be sent."""
    out: set[tuple[str, str]] = set()
    for kind in _roots().values():
        _reached(kind, out, set())
    return out


def test_the_dictionary_holds_every_field_the_page_is_sent_and_no_other() -> None:
    """Each field of each typed record the page is sent has one row, and each row is one."""
    served = sorted(_served())
    assert served, "no record read from the producers"
    assert sorted((r["record"], r["field"]) for r in _rows()) == served


def test_every_traced_row_says_what_the_field_holds_and_where_it_comes_from() -> None:
    """A traced row has its words and a source of a kind the dictionary names."""
    bad = [
        r
        for r in _rows()
        if r["source"] != "untraced"
        and (
            not r["holds"].strip()
            or any(
                o.partition(":")[0] not in KINDS or not o.partition(":")[2]
                for o in origins(r["source"])
            )
        )
    ]
    assert not bad, bad


def test_the_untraced_fields_only_fall() -> None:
    """The fields with no source yet number UNTRACED: tracing a record lowers it there too."""
    assert sum(r["source"] == "untraced" for r in _rows()) == UNTRACED


def _holds_a_plain_map(kind: object) -> bool:
    """Whether `kind` holds a dict or a Mapping at any depth outside a typed record."""
    origin = typing.get_origin(kind)
    if kind is dict or origin in (dict, Mapping):
        return True
    if isinstance(kind, typing.TypeAliasType):
        return _holds_a_plain_map(kind.__value__)
    if typing.is_typeddict(origin or kind):
        return False
    return any(_holds_a_plain_map(part) for part in typing.get_args(kind))


def _plain_maps(kind: object, out: set[tuple[str, str]], seen: set[object]) -> None:
    """Add to `out` each (record, field) reached from `kind` whose value holds a plain map."""
    generic = typing.get_origin(kind)
    of_generic = generic is not None and typing.is_typeddict(generic)
    record = generic if of_generic else kind
    if isinstance(kind, typing.TypeAliasType):
        _plain_maps(kind.__value__, out, seen)
    elif isinstance(record, type) and typing.is_typeddict(record):
        if kind not in seen:
            seen.add(kind)
            given = _parameters(record, kind) if of_generic else {}
            for field, held in _record_fields(record, given).items():
                if _holds_a_plain_map(held):
                    out.add((f"{record.__module__}.{record.__qualname__}", field))
                _plain_maps(held, out, seen)
    else:
        for part in typing.get_args(kind):
            _plain_maps(part, out, seen)


def test_the_served_fields_holding_a_plain_map_only_fall() -> None:
    """A served field holding a dict has keys no row of the dictionary checks: PLAIN_MAPS of them.

    Keyed by names (a bar's `o`, `h`, `l`, `c`), its keys are fields reaching the page untyped
    (AGENTS.md rule 12: a value crossing a boundary is a typed record), and typing it as a record
    gives each its row. Keyed by data (an expiry, a venue), its key type says so (a `type` alias
    the dictionary names). Either way the count falls.
    """
    out: set[tuple[str, str]] = set()
    for kind in _roots().values():
        _plain_maps(kind, out, set())
    assert len(out) == PLAIN_MAPS, sorted(out)


def test_every_derived_source_is_a_producer_the_register_names() -> None:
    """A `derived:` source is a function the repository holds, named in the derived register."""
    register = (ROOT / "docs" / "derived_register.md").read_text(encoding="utf-8")
    named = set(re.findall(r"`([^`]+)`", register))
    off = sorted(p for p in _named("derived") if p not in named or not defined(p))
    assert not off, off


def test_every_ours_source_is_a_function_the_repository_holds() -> None:
    """An `ours:` source names the function that makes the program's own value."""
    off = sorted(m for m in _named("ours") if not defined(m))
    assert not off, off


def test_every_text_source_is_a_field_of_its_record() -> None:
    """A `text:` source names a field the same record serves."""
    fields = {(r["record"], r["field"]) for r in _rows()}
    off = [
        (r["record"], r["field"], o)
        for r in _rows()
        for o in origins(r["source"])
        if o.startswith("text:") and (r["record"], o[5:]) not in fields
    ]
    assert not off, off


def _schwabs(schwab: str, sent: float) -> float | None:
    """Return the value of `sent`, a number in Schwab's field `schwab`, as Schwab sent it (rule 2).

    The number itself, a time in milliseconds; a time of 0 is none: Schwab sends 0 where no event
    has occurred, as an index's quote time (numeric_contract.schwab_time_ms).
    """
    if schwab.endswith("_MILLIS"):
        return sent if sent > 0 else None
    return sent


def _price_row_ties(service: str) -> dict[str, str]:
    """Return the price row's fields that are a field of `service` as sent: field -> its name."""
    return {
        r["field"]: origin.removeprefix(service)
        for r in _rows()
        if r["record"] == PRICE_ROW
        for origin in origins(r["source"])
        if origin.startswith(service)
    }


def test_the_price_rows_schwab_fields_are_served_as_schwab_sent_them() -> None:
    """Each `schwab:` field of the price row is served equal to Schwab's own field.

    Real data (tests/fixtures/real_day_change_2026_12_03_05.json): thirteen LEVELONE_EQUITIES
    messages for SPY, $SPX, $NDX and $VIX, 2026-12-03 to 12-05, each as Schwab sent it. After each
    message the symbol's row is built by the program's own code, and every field the message
    carries is served as sent (_schwabs); each tied field is met with a value at least once.
    """
    tied = _price_row_ties(EQUITY)
    assert tied, "the price row names no Schwab field"
    sent = json.loads(
        (ROOT / "tests" / "fixtures" / "real_day_change_2026_12_03_05.json").read_text(
            encoding="utf-8"
        )
    )["messages"]
    proven: set[str] = set()
    try:
        for message in sent:
            item, at = message["content"], message["ts_recv"]
            lmp.record_feed_heartbeat(
                daemon_status(
                    at, schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [item["key"]]}
                )
            )
            quote_on_the_bus(item, at)
            row = live_price_rows.price_row(item["key"], at)
            for field, schwab in tied.items():
                if schwab in item:
                    assert row[field] == _schwabs(schwab, item[schwab]), (
                        item["key"],
                        field,
                        schwab,
                    )
                    if row[field] is not None:
                        proven.add(field)
    finally:
        for message in sent:
            lmp._by_ticker.pop(message["content"]["key"], None)
        mark_feed_down()
    assert proven == set(tied), sorted(set(tied) - proven)


def test_a_futures_price_row_serves_schwabs_futures_fields_as_sent_in_contracts() -> None:
    """Each LEVELONE_FUTURES field of the price row is served equal to Schwab's own field.

    Real data (tests/fixtures/real_es_futures_reopen_2026_12_28.json): /ES's LEVELONE_FUTURES
    messages of 2026-12-28, each as Schwab sent it, merged as the bus merges a symbol's record.
    After each the row is built by the program's own code: every tied field the record holds
    is served as sent, each met with a value at least once, and its volume's unit is Schwab's
    word for a future's TOTAL_VOLUME, "contracts" (docs/SOURCES.md
    schwab-streamer-guide-portal); a stock's is "shares".
    """
    tied = _price_row_ties(FUTURES)
    assert tied, "the price row names no field of a future"
    sent = json.loads(
        (ROOT / "tests" / "fixtures" / "real_es_futures_reopen_2026_12_28.json").read_text(
            encoding="utf-8"
        )
    )["level_one_futures"]
    held: dict[str, float] = {}
    proven: set[str] = set()
    try:
        for message in sent:
            held.update(message["content"])
            at = message["ts_recv"]
            lmp.record_feed_heartbeat(
                daemon_status(
                    at, schwab_socket_open=True, held_symbols={"LEVELONE_FUTURES": ["/ES"]}
                )
            )
            lmp.record_from_level_one_future("/ES", dict(held), received_ts=at)
            row = live_price_rows.price_row("/ES", at)
            assert row["TOTAL_VOLUME_unit"] == "contracts"
            for field, schwab in tied.items():
                if schwab in held:
                    assert row[field] == _schwabs(schwab, held[schwab]), (field, schwab)
                    if row[field] is not None:
                        proven.add(field)
        last = sent[-1]["ts_recv"]
        assert live_price_rows.price_row("SPY", last)["TOTAL_VOLUME_unit"] == "shares"
    finally:
        lmp._by_ticker.pop("/ES", None)
        mark_feed_down()
    assert proven == set(tied), sorted(set(tied) - proven)


def _contract_fields(record: str, *, alone: bool = True) -> dict[str, dict[str, str]]:
    """Return `record`'s fields that are a /chains contract field as sent: field -> side -> name.

    Such a source names the field once in each of /chains' two maps (SIDES): a call's value is the
    call map's field, a put's the put map's. `alone` False: the fields that name it beside
    another of Schwab's answers, whose value it is until that answer has one.
    """
    tied: dict[str, dict[str, str]] = {}
    for r in _rows():
        parts = origins(r["source"])
        named = {
            side: o.removeprefix(prefix)
            for o in parts
            for prefix, side in SIDES.items()
            if o.startswith(prefix)
        }
        if r["record"] == record and named and (len(named) == len(parts)) is alone:
            tied[r["field"]] = named
    return tied


def _answers(record: str, answer: str) -> dict[str, str]:
    """Return `record`'s fields that name a field of Schwab's `answer`: field -> that field.

    A field's text (`text:F`) that AS_TEXT defines names the Schwab field its record's field F
    names, so the text is proved by value against what Schwab sent, by that definition.
    """
    held = {r["field"]: origins(r["source"]) for r in _rows() if r["record"] == record}

    def schwabs(field: str, origin: str) -> list[str]:
        """Return the sources `origin` of `field` stands for: F's for a defined text of F."""
        if not origin.startswith("text:"):
            return [origin]
        # every text: names a field of its record (test_every_text_source_is_a_field_of_its_record)
        return held[origin.removeprefix("text:")] if field in AS_TEXT else []

    return {
        field: s.removeprefix(answer)
        for field, sources in held.items()
        for o in sources
        for s in schwabs(field, o)
        if s.startswith(answer)
    }


def _as_served(field: str, sent: Any) -> object:
    """Return `sent`, a value of Schwab's, as `field` serves it: AS_TEXT's text of it, or itself."""
    return AS_TEXT[field](sent) if field in AS_TEXT else sent


def _legs(ticker: str, now: float) -> dict[str | None, Mapping[str, object]]:
    """Return each leg of `ticker`'s chain panel at `now`, built by the program, by its symbol."""
    ladder = push_chain.chain(ticker, now, {"expirationDate": None})["ladder"]
    return {leg.get("symbol"): leg for row in ladder for leg in (row["call"], row["put"]) if leg}


def _row_value(field: str, sent: set[object]) -> object:
    """Return what a row's Series shows for `field`, its contracts sent `sent`.

    The one value every contract of the row was sent, a last trading day as its date in ET; None
    where they differ: no contract's value stands for another's.
    """
    if len(sent) != 1:
        return None
    (value,) = sent
    if field == "last_trading_day_et" and isinstance(value, int):
        return et_date(value / 1000).isoformat()
    return value


def test_a_chain_rows_contract_fields_are_served_as_schwab_sent_them() -> None:
    """Each /chains contract field of a chain row is served equal to Schwab's own field.

    Real data (tests/real_chains.py TSLA): TSLA's 2026-10-09 expiry, every strike, as Schwab sent
    it on 2026-10-07. The capture is published and the chain panel built by the program's own
    code; a leg's field, and its row's strike, equals the field its source names for that
    contract's side (a leg's text, AS_TEXT's definition of it; a row's Series field, the value its
    contracts share: _row_value), and each tied field is met with a value at least once.
    """
    tied_legs = _contract_fields(LEG)
    legs = {f: names for f, names in tied_legs.items() if f not in AS_TEXT}
    texts = {f: names for f, names in tied_legs.items() if f in AS_TEXT}
    rows = _contract_fields("push.chain.ServedLadderRow")
    series = _contract_fields("push.chain.Series")
    assert legs and rows, "the chain's rows name no /chains contract field"
    assert texts and series, "the chain's rows name no /chains field as text or as a row's own"
    # a leg is a call or a put, and a row holds one of each: a field names both maps
    both = set(SIDES.values())
    one_sided = sorted(
        f for tied in (tied_legs, rows, series) for f, names in tied.items() if set(names) != both
    )
    assert not one_sided, one_sided
    sent = {c["symbol"]: c for c in TSLA.chain}
    at = TSLA.now
    proven: set[str] = set()
    try:
        publish_capture(
            TSLA.ticker, TSLA.chain, at.timestamp(), TSLA.spot, at.date().isoformat(), at
        )
        panel = push_chain.chain(TSLA.ticker, at.timestamp(), {"expirationDate": None})
        assert panel["available"] is True, panel["none_said"]
        for row in panel["ladder"]:
            shown: Mapping[str, object] = row
            shared: Mapping[str, object] = row["series"]
            on_row: list[tuple[str, dict[str, Any]]] = []
            for side, leg in (("CALL", row["call"]), ("PUT", row["put"])):
                if leg is None:
                    continue
                served: Mapping[str, object] = leg
                symbol = leg.get("symbol")
                contract = sent[symbol]
                assert contract["putCall"] == side, symbol
                on_row.append((side, contract))
                for field, names in legs.items():
                    if names[side] in contract:
                        assert served[field] == contract[names[side]], (symbol, field)
                        proven.add(field)
                for field, names in texts.items():
                    if names[side] in contract:
                        text = AS_TEXT[field](contract[names[side]])
                        assert served[field] == text, (symbol, field)
                        proven.add(field)
                for field, names in rows.items():
                    assert shown[field] == contract[names[side]], (symbol, field)
                    proven.add(field)
            for field, names in series.items():
                value = _row_value(field, {c.get(names[side]) for side, c in on_row})
                assert shared[field] == value, (row["strikePrice"], field)
                if value is not None:
                    proven.add(f"series.{field}")
    finally:
        forget_listing(TSLA.ticker)
    tied = set(tied_legs) | set(rows) | {f"series.{f}" for f in series}
    assert proven == tied, sorted(tied - proven)


def test_a_field_a_rows_call_and_put_were_sent_differently_is_served_as_none() -> None:
    """A row's Series field its call and its put differ on is None, and each leg keeps its own.

    INDUCED: Schwab sent every contract of the capture pennyPilot true; one put's is turned.
    """
    turned = next(c for c in TSLA.chain if c["putCall"] == "PUT")
    chain = [dict(c, pennyPilot=False) if c is turned else c for c in TSLA.chain]
    at = TSLA.now
    try:
        publish_capture(TSLA.ticker, chain, at.timestamp(), TSLA.spot, at.date().isoformat(), at)
        ladder = push_chain.chain(TSLA.ticker, at.timestamp(), {"expirationDate": None})["ladder"]
    finally:
        forget_listing(TSLA.ticker)
    at_strike = [r for r in ladder if r["strikePrice"] == turned["strikePrice"]]
    legs = [(leg.get("pennyPilot") for leg in (r["call"], r["put"]) if leg) for r in at_strike]
    assert [tuple(sides) for sides in legs] == [(True, False)]
    assert [r["series"]["pennyPilot"] for r in at_strike] == [None]
    assert {r["series"]["pennyPilot"] for r in ladder if r not in at_strike} == {True}


def test_a_contracts_side_strike_and_expiry_are_its_chain_records() -> None:
    """The Flow panel's side, strike and expiry of a contract are its /chains fields.

    Real data (tests/real_chains.py TSLA), published, and each contract's panel built by the
    program's own code: each tied field equals the field its source names for the contract's side,
    one served as text by AS_TEXT's definition of it.
    """
    tied = _contract_fields(PANEL)
    assert tied, "the contract panel names no /chains contract field"
    assert all(set(names) == set(SIDES.values()) for names in tied.values()), tied
    at = TSLA.now
    proven: set[str] = set()
    try:
        publish_capture(
            TSLA.ticker, TSLA.chain, at.timestamp(), TSLA.spot, at.date().isoformat(), at
        )
        for contract in TSLA.chain:
            symbol = contract["symbol"]
            panel: Mapping[str, object] = push_contract.options_microstructure(
                symbol, at.timestamp()
            )
            for field, names in tied.items():
                sent = contract[names[contract["putCall"]]]
                assert panel[field] == (AS_TEXT[field](sent) if field in AS_TEXT else sent), (
                    symbol,
                    field,
                )
                proven.add(field)
    finally:
        forget_listing(TSLA.ticker)
    assert proven == set(tied), sorted(set(tied) - proven)


def test_the_expiry_list_and_each_expirys_days_are_schwabs() -> None:
    """The expiry list is Schwab's expirationDate as sent, each with its daysToExpiration.

    Real data (tests/real_chains.py MRVL): MRVL's full chain, every expiry, as Schwab sent it on
    2026-10-07, published and the panel built by the program's own code. An expiry's days are the
    one daysToExpiration its contracts were sent, None where they differ (_row_value).
    """
    tied = _contract_fields("push.expiries.Expiries")
    assert set(tied) == {"expiries", "daysToExpiration"}, sorted(tied)
    assert all(set(names) == set(SIDES.values()) for names in tied.values()), tied
    sent: dict[str, set[object]] = {}
    for contract in MRVL.chain:
        side = contract["putCall"]
        expiration = contract[tied["expiries"][side]]
        sent.setdefault(expiration, set()).add(contract.get(tied["daysToExpiration"][side]))
    at = MRVL.now
    try:
        publish_capture(
            MRVL.ticker, MRVL.chain, at.timestamp(), MRVL.spot, at.date().isoformat(), at
        )
        panel = push_expiries.expiries(MRVL.ticker, at.timestamp())
    finally:
        forget_listing(MRVL.ticker)
    assert len(sent) > 1 and panel["expiries"] == sorted(sent)
    assert panel["daysToExpiration"] == {
        expiration: _row_value("daysToExpiration", days) for expiration, days in sent.items()
    }
    assert None not in sent[min(sent)], "the front expiry's contracts carry no daysToExpiration"


def test_a_legs_value_is_the_streams_where_the_stream_sent_it_else_the_chains() -> None:
    """A leg's value is the stream's where the stream sent it, else /chains'; with neither, none.

    Real data (tests/test_option_book_v1.py `held`): SPY's /chains answer for its 2026-11-19
    expiry with the newest LEVELONE_OPTIONS and OPTIONS_BOOK message of each contract Schwab
    streamed, as received by 10:01:50 ET that day, each through the console's own intake; the
    capture holds no /quotes answer. Each tied field of each of the 240 legs equals the stream
    field its source names where the contract's message carries it, else the /chains field it
    names for the contract's side, else None (a bid or an ask is never /chains'). Each field is
    met on both sides with no streamed value, and each one the messages carry with a streamed
    value that differs from /chains' own: the two are told apart.
    """
    streamed, chains = _answers(LEG, OPTION), _contract_fields(LEG, alone=False)
    assert streamed and chains, "a leg names no stream field, or none beside a /chains field"
    assert set(chains) < set(streamed), sorted(set(chains) - set(streamed))
    met: set[tuple[str, str]] = set()
    apart: set[str] = set()
    with option_book.held():
        legs = _legs(option_book.TK, option_book.AT)
        assert len(legs) == len(option_book.LISTED)
        for contract in option_book.LISTED:
            symbol, side = contract["symbol"], contract["putCall"]
            message = option_book.QUOTES.get(symbol)  # None: Schwab streamed none for it
            for field, name in streamed.items():
                sent = contract[chains[field][side]] if field in chains else None
                if message is None or name not in message:
                    met.add((field, side))
                elif message[name] != sent:
                    sent = message[name]
                    apart.add(field)
                served = None if sent is None else _as_served(field, sent)
                assert legs[symbol][field] == served, (symbol, field)
    assert met == {(f, side) for f in streamed for side in SIDES.values()}, sorted(met)
    messages = option_book.QUOTES.values()
    carried = {f for f, name in streamed.items() if any(name in m for m in messages)}
    assert carried and apart == carried, sorted(carried - apart)


def test_a_legs_values_are_its_quotes_answers_where_the_sweep_delivered_one() -> None:
    """Each of a leg's six values is its /quotes answer's, never /chains' beside it.

    Real data (tests/fixtures/real_spy_2026_11_20_chain_and_quotes.json): SPY's 442 contracts of
    2026-11-20 as /chains sent them on 2026-09-30, each with Schwab's /quotes answer for it, laid
    on the contract as the chain sweep lays it (`quote`); published, and the chain panel built by
    the program's own code. /chains sent every one of them another volatility than its answer's.
    """
    tied = _answers(LEG, QUOTES)
    assert tied, "a leg names no /quotes field"
    assert not any(c["volatility"] == c["quote"]["volatility"] for c in SWEPT)
    try:
        _publish_nov20()
        legs = _legs("SPY", CAPTURED.timestamp())
    finally:
        forget_listing("SPY")
    assert len(legs) == len(SWEPT)
    for symbol, leg in legs.items():
        for field, name in tied.items():
            assert leg[field] == _as_served(field, ANSWERS[symbol][name]), (symbol, field)


def test_a_streamed_legs_six_values_are_the_newest_the_stream_sent() -> None:
    """Each of a streamed leg's six values is the newest the stream sent for its field.

    Real data (tests/fixtures/real_spy_option_levelone_2026_11_20_1200et.json): the 45
    LEVELONE_OPTIONS messages of SPY 261120P00703000 from 12:00:00 ET on 2026-11-20, each through
    the daemon's stream handler and the console's intake, over that chain with its /quotes
    answers, which Schwab timed weeks before them. STAND-IN (named): the daemon's status, holding
    the contract. The messages carry every stream field a leg names, its delta, gamma and
    volatility among them, and each differs from the contract's /quotes answer: the stream's value
    is told from the answer's.
    """
    tied, quoted = _answers(LEG, OPTION), _answers(LEG, QUOTES)
    assert tied and set(tied) == set(quoted), sorted(set(tied) ^ set(quoted))
    put, at = PUT_MESSAGES[0]["content"]["key"], PUT_MESSAGES[-1]["ts_recv"]
    newest: dict[str, Any] = {}
    try:
        _publish_nov20()
        lmp.record_feed_heartbeat(
            daemon_status(at, schwab_socket_open=True, held_symbols={"LEVELONE_OPTIONS": [put]})
        )
        for message in PUT_MESSAGES:
            newest.update(message["content"])
            record = on_the_bus(
                feed_live_helper.BUS,
                "LEVELONE_OPTIONS",
                message["content"],
                message["ts_recv"],
                message["timestamp"],
            )
            ofs._ingest_pushed(*record)
        leg = _legs("SPY", at)[put]
    finally:
        forget_listing("SPY")
        ofls.clear_all_live_state()
        forget_streamed()
        mark_feed_down()
    for field, name in tied.items():
        assert leg[field] == _as_served(field, newest[name]), field
        assert leg[field] != _as_served(field, ANSWERS[put][quoted[field]]), field


def test_the_flow_panels_mark_and_clocks_are_the_contracts_newest_streamed() -> None:
    """The Flow panel's mark, quote clock and book clock are the newest Schwab streamed.

    Real data (tests/fixtures/real_options_stream_history_samples.json): the latest 12
    LEVELONE_OPTIONS and 4 OPTIONS_BOOK messages of three contracts (TSLA, QQQ and SPY) as
    observed 2026-09-05, each applied in receive order by the console's own intake, and the
    contract's panel read when its newest was received. Each tied field equals the newest value
    its stream field was sent with, as the field serves it, and is None where the messages never
    carry the field: SPY's carry no MARK, and QQQ's a quote time and no trade time, so the quote
    clock is told from the trade's.
    """
    tied = _answers(PANEL, OPTION) | _answers(PANEL, BOOK)
    assert _answers(PANEL, OPTION) and _answers(PANEL, BOOK), sorted(tied)
    proven: set[str] = set()
    for sample in fixture_json("real_options_stream_history_samples.json")["contracts"]:
        symbol = sample["symbol"]
        events = sorted(sample["events"], key=lambda event: event["ts_recv"])
        newest: dict[str, Any] = {}
        ofls.clear_all_live_state()
        try:
            for event in events:
                newest.update(event["content"])
                sent = {"key": symbol, "content": event["content"], "ts_recv": event["ts_recv"]}
                if event["kind"] == "book":
                    message = book_msg(service="OPTIONS_BOOK", src="schwab_book", **sent)
                    pushed(f"book.{symbol}", message)
                else:
                    pushed(f"optquote.{symbol}", verbatim_msg(src="schwab_options_l1", **sent))
            panel: Mapping[str, object] = push_contract.options_microstructure(
                symbol, events[-1]["ts_recv"]
            )
        finally:
            ofls.clear_all_live_state()
        for field, name in tied.items():
            served = _as_served(field, newest[name]) if name in newest else None
            assert panel[field] == served, (symbol, field)
            if served is not None:
                proven.add(field)
        # the records the panel shares with a ticker's Book panel, from the contract's own stream
        top: Any = panel["top_of_book"]
        for field, name in _answers(TOP, OPTION).items():
            served = _as_served(field, newest[name]) if name in newest else None
            assert top[field] == served, (symbol, field)
        clocks: Any = panel["provenance"]
        for field, name in _answers(CLOCKS, OPTION).items():
            sent_at = _schwabs(name, newest[name]) if name in newest else None
            assert clocks[field] == sent_at, (symbol, field)
        for field, name in _answers(CLOCKS, BOOK).items():
            assert clocks[field] == newest.get(name), (symbol, field)
    assert proven == set(tied), sorted(set(tied) - proven)


def test_a_tickers_book_panel_serves_schwabs_quote_clocks_and_levels_as_sent() -> None:
    """A ticker's Book panel is Schwab's streamed quote, its two clocks and its book's levels.

    Real data: SPY's seven LEVELONE_EQUITIES messages of 2026-12-03 to 12-05
    (tests/fixtures/real_day_change_2026_12_03_05.json), applied in receive order, and its
    NYSE_BOOK and NASDAQ_BOOK messages of 2026-09-25 (real_spy_nyse_nasdaq_books.json), each as
    Schwab sent it; each venue's panel is read when the newest quote was received. The top of
    book, the mark and the quote clock are the newest value their LEVELONE_EQUITIES field was sent
    with (its bid, ask, two sizes, mark and quote time all differ, so each is told from the
    others), the book clock is the venue's BOOK_TIME, and each side's levels, best first, carry
    the price and TOTAL_VOLUME of the levels Schwab sent. Every tied field is met with a value.
    """
    quotes = sorted(
        (
            m
            for m in fixture_json("real_day_change_2026_12_03_05.json")["messages"]
            if m["content"]["key"] == "SPY"
        ),
        key=lambda m: m["ts_recv"],
    )
    books = fixture_json("real_spy_nyse_nasdaq_books.json")["books"]
    at = quotes[-1]["ts_recv"]
    newest: dict[str, Any] = {}
    ofls.clear_all_live_state()
    try:
        lmp.record_feed_heartbeat(
            daemon_status(
                at,
                schwab_socket_open=True,
                held_symbols={"LEVELONE_EQUITIES": ["SPY"]} | {venue: ["SPY"] for venue in books},
            )
        )
        for m in quotes:
            newest.update(m["content"])
            quote_on_the_bus(m["content"], m["ts_recv"])
        for venue, book in books.items():
            sent = {"key": "SPY", "content": book["content"], "ts_recv": book["ts_recv"]}
            pushed("book.SPY", book_msg(service=venue, src="schwab_book", **sent))
        panels: dict[str, Mapping[str, Any]] = {
            venue: push_book.book("SPY", at, {"venue": venue}) for venue in books
        }
    finally:
        lmp._by_ticker.pop("SPY", None)
        mark_feed_down()
        ofls.clear_all_live_state()
    quote, top = _answers(BOOK_PANEL, EQUITY), _answers(TOP, EQUITY)
    clock, book_clock = _answers(CLOCKS, EQUITY), _answers(CLOCKS, BOOK)
    assert quote and top and clock and book_clock and _answers(BOOK_PANEL, BOOK)
    # each Schwab field is told from the others; a field and its text share one
    sent = set((quote | top).values())
    assert len({newest[name] for name in sent}) == len(sent), newest
    for venue, panel in panels.items():
        content = books[venue]["content"]
        for field, name in quote.items():
            assert panel[field] == _as_served(field, newest[name]), (venue, field)
        for field, name in top.items():
            assert panel["top_of_book"][field] == _as_served(field, newest[name]), (venue, field)
        for field, name in clock.items():
            assert panel["provenance"][field] == _schwabs(name, newest[name]), (venue, field)
        for field, name in book_clock.items():
            assert panel["provenance"][field] == content[name], (venue, field)
        for field, name in _answers(BOOK_PANEL, BOOK).items():
            assert panel[field] == _as_served(field, content[name]), (venue, field)
        for prefix, side in LEVELS.items():
            tied = _answers(LEVEL[side], prefix)
            price = f"{side.upper()}_PRICE"
            sizes = ("TOTAL_VOLUME", "TOTAL_VOLUME_text")
            assert set(tied) == {price, f"{price}_text", *sizes}, (prefix, tied)
            best_first = sorted(
                content[prefix.split(".")[-3]], key=lambda level: level[tied[price]]
            )
            if side == "bid":
                best_first.reverse()
            drawn = panel["depth_pressure"][f"{side}_levels"]
            assert len(drawn) > 1, (venue, side)
            for level, was_sent in zip(drawn, best_first, strict=False):
                assert {f: level[f] for f in tied} == {
                    f: _as_served(f, was_sent[n]) for f, n in tied.items()
                }


def test_the_liquidity_cards_book_times_are_schwabs() -> None:
    """Each venue of the Liquidity card carries its book's BOOK_TIME, the aggregate its older's.

    Real data: SPY's NYSE_BOOK and NASDAQ_BOOK messages of 2026-09-25
    (real_spy_nyse_nasdaq_books.json), each as Schwab sent it, through the one intake; the card
    is read when the later of the two was received. The two books' times differ, so each venue's
    is told from the other's, and the aggregate's is the older of the two (its numbers are no
    newer than its older book). Every tied field is met with a value.
    """
    books = fixture_json("real_spy_nyse_nasdaq_books.json")["books"]
    sent = {venue: book["content"] for venue, book in books.items()}
    ofls.clear_all_live_state()
    try:
        for venue, book in books.items():
            message = {"key": "SPY", "content": book["content"], "ts_recv": book["ts_recv"]}
            pushed("book.SPY", book_msg(service=venue, src="schwab_book", **message))
        at = max(book["ts_recv"] for book in books.values())
        venues: Mapping[str, Any] = push_book.liquidity_readout("SPY", at)["venues"]
    finally:
        ofls.clear_all_live_state()
    tied = _answers(VENUE, BOOK)
    assert set(tied) == {"BOOK_TIME", "BOOK_TIME_text"}, tied
    (aggregate,) = set(venues) - set(books)
    for field, name in tied.items():
        times = {venue: content[name] for venue, content in sent.items()}
        assert len(set(times.values())) == len(books), times
        for venue, time in times.items():
            assert venues[venue][field] == _as_served(field, time), (venue, field)
        assert venues[aggregate][field] == _as_served(field, min(times.values())), field


def test_a_tape_rows_schwab_fields_are_its_prints_message_and_its_chain_record() -> None:
    """A row of the option tape is the print's own streamed message and its contract's chain record.

    Real data: Schwab's first four LEVELONE_OPTIONS records of a SPY call and a put of 2026-10-23
    (tests/fixtures/real_spy_option_contract_type_2026_10_23.json), each through the console's own
    intake, over SPY's chain as captured at the 2026-10-22 close, which lists both; the tape panel
    built by the program's own code. STAND-IN (named): the daemon's status, holding the two
    contracts. Each row is matched to its message by Schwab's trade time. Its price, size and time
    are the newest its message's record carried (a size Schwab did not repeat is the record's);
    its volume, volatility and delta the newest sent by then; its bid, ask and their sizes a quote
    Schwab sent by then (which one: tests/test_options_flow_tape_v1.py); its expiry, side, strike
    and open interest its /chains record's, the stream's own OPEN_INTEREST differing from it.
    """
    capture = fixture_json("real_spy_option_contract_type_2026_10_23.json")["contracts"]
    close = fixture_json("real_spy_2026_10_23_expiry_two_closes_2026_10_21_22.json")["newer"]
    listed = {c["symbol"]: c for c in close["chain"] if c["symbol"] in capture}
    assert len(listed) == 2 and {c["putCall"] for c in listed.values()} == set(SIDES.values())
    at = max(r["ts_recv"] for records in capture.values() for r in records)
    at_close = datetime.fromtimestamp(close["ts_utc"], ET)
    try:
        lmp.record_feed_heartbeat(
            daemon_status(
                at, schwab_socket_open=True, held_symbols={"LEVELONE_OPTIONS": list(listed)}
            )
        )
        for symbol in listed:
            for r in capture[symbol]:
                item = {**r["content"], "key": symbol}
                record = on_the_bus(feed_live_helper.BUS, "LEVELONE_OPTIONS", item, r["ts_recv"])
                ofs._ingest_pushed(*record)
        day = at_close.date().isoformat()
        publish_capture("SPY", close["chain"], close["ts_utc"], close["spot"], day, at_close)
        rows: list[Mapping[str, Any]] = list(push_tape.tape("SPY", at)["rows"])
    finally:
        forget_listing("SPY")
        ofls.clear_all_live_state()
        forget_streamed()
        mark_feed_down()
    stream = _answers(TAPE, OPTION)
    in_force = {
        r["field"] for r in _rows() if r["record"] == TAPE and "quote_in_force" in r["source"]
    }
    assert in_force and in_force < set(stream), sorted(in_force)
    assert _answers(TAPE, "schwab:streaming.content.*.") == {"key": "key"}
    assert len(rows) > 2 and {row["key"] for row in rows} == set(listed)
    quoted: set[str] = set()
    for row in rows:
        symbol = row["key"]
        sent = [r["content"] for r in capture[symbol]]
        last = next(
            i for i, m in enumerate(sent) if m.get("TRADE_TIME_MILLIS") == row["TRADE_TIME_MILLIS"]
        )
        newest: dict[str, Any] = {}
        for message in sent[: last + 1]:
            newest.update(message)
        for field, name in stream.items():
            if field in in_force:  # none is in force where every quote sent was timed after it
                before = {m[name] for m in sent[: last + 1] if name in m}
                assert row[field] is None or row[field] in before, (symbol, last, field)
                quoted |= set() if row[field] is None else {field}
            elif field.removesuffix("_text") in in_force:  # the text of the quote in force
                held = row[field.removesuffix("_text")]
                assert row[field] == (None if held is None else _as_served(field, held)), (
                    symbol,
                    last,
                    field,
                )
            else:
                assert row[field] == _as_served(field, newest[name]), (symbol, last, field)
        contract = listed[symbol]
        (prefix,) = (p for p, side in SIDES.items() if side == contract["putCall"])
        tied = _answers(TAPE, prefix)
        assert set(tied) == {
            "expirationDate",
            "putCall",
            "strikePrice",
            "openInterest",
            "openInterest_text",
        }, tied
        for field, name in tied.items():
            assert row[field] == _as_served(field, contract[name]), (symbol, field)
        assert row["openInterest"] != newest["OPEN_INTEREST"], symbol
    assert quoted == in_force, sorted(in_force - quoted)


def test_options_level_ii_serves_each_contracts_strike_symbol_volume_and_book_time() -> None:
    """Options Level II's Schwab fields are the contract's chain record, stream and book.

    Real data (tests/test_option_book_v1.py `held`): SPY's /chains answer for its 2026-11-19
    expiry with the newest LEVELONE_OPTIONS and OPTIONS_BOOK message of each contract Schwab
    streamed by 10:01:50 ET that day, each through the console's own intake; the panel at its
    wider window, built by the program's own code. Each row's strike and each contract's symbol
    are its /chains record's; its volume the stream's where its message carries one, else
    /chains'; its book's time the BOOK_TIME of its OPTIONS_BOOK message, and the panel's oldest
    book the oldest of those. Contracts with a streamed volume and without, and with a book and
    without, are all met.
    """
    with option_book.held():
        panel: Any = push_option_book.option_book(option_book.TK, option_book.AT, option_book.WIDER)
    assert panel["available"] is True
    listed = {c["symbol"]: c for c in option_book.LISTED}
    streamed = _answers(BOOK_LEG, OPTION)
    assert streamed and _answers(BOOK_LEG, BOOK) == {"book_when_text": "BOOK_TIME"}
    met: set[str] = set()
    times: list[int] = []
    for row in panel["rows"]:
        for cells in (row["call"], row["put"]):
            if cells is None:
                continue
            symbol = cells["symbol"]
            contract, message = listed[symbol], option_book.QUOTES.get(symbol)
            (prefix,) = (p for p, side in SIDES.items() if side == contract["putCall"])
            assert _answers(BOOK_ROW, prefix), prefix
            for field, name in _answers(BOOK_ROW, prefix).items():
                assert row[field] == contract[name], (symbol, field)
            for field, name in _answers(BOOK_LEG, prefix).items():
                sent = contract[name]
                if message is not None and streamed.get(field) in message:
                    sent = message[streamed[field]]
                    met.add("streamed" if sent != contract[name] else "the same")
                elif field in streamed:
                    met.add("listed alone")
                assert cells[field] == _as_served(field, sent), (symbol, field)
            book = option_book.BOOKS.get(symbol)
            if book is None:
                assert cells["book_when_text"] is None, symbol
                met.add("no book")
            else:
                assert cells["book_when_text"].startswith(_ct(book["BOOK_TIME"]) + " · "), symbol
                times.append(book["BOOK_TIME"])
                met.add("a book")
    assert met >= {"streamed", "listed alone", "no book", "a book"}, sorted(met)
    assert len(set(times)) > 1 and panel["book_oldest_text"] == f"oldest book {_ct(min(times))}"


def test_the_book_heatmaps_window_and_cells_are_schwabs_book_as_sent() -> None:
    """The book heatmap's window is Schwab's book time and its cells its levels' prices and sizes.

    Real data: SPY's NYSE_BOOK and NASDAQ_BOOK messages of 2026-09-25
    (real_spy_nyse_nasdaq_books.json), each as Schwab sent it, through the console's own intake;
    each venue's heatmap built by the program's own code. With one book of a venue held, the
    window starts and ends at its BOOK_TIME, and the grid holds one cell per price Schwab sent a
    level at: its bid the TOTAL_VOLUME of the bid level there, its ask the ask level's, a side
    with no level there None. The two venues' times and books differ, so each is told apart.
    """
    books = fixture_json("real_spy_nyse_nasdaq_books.json")["books"]
    ofls.clear_all_live_state()
    try:
        for venue, book in books.items():
            message = {"key": "SPY", "content": book["content"], "ts_recv": book["ts_recv"]}
            pushed("book.SPY", book_msg(service=venue, src="schwab_book", **message))
        maps: dict[str, Any] = {
            venue: push_book_heatmap.book_heatmap("SPY", {"venue": venue, "minutes": 60})
            for venue in books
        }
    finally:
        ofls.clear_all_live_state()
    window = _answers(HEATMAP, BOOK)
    assert set(window) == {"since_ts", "until_ts"}, window
    assert len({book["content"]["BOOK_TIME"] for book in books.values()}) == len(books)
    for venue, heatmap in maps.items():
        content = books[venue]["content"]
        for field, name in window.items():
            assert heatmap[field] == content[name] / 1000, (venue, field)
        sent: dict[float, dict[str, object]] = {}
        for prefix, side in LEVELS.items():
            tied = {f: n for f, n in _answers(CELL, prefix).items() if f != "level_price"}
            # a cell holds both sides, each under Schwab's list and field: BIDS_TOTAL_VOLUME
            held = f"{prefix.split('.')[-3]}_TOTAL_VOLUME"
            assert tied == {held: "TOTAL_VOLUME"}, (prefix, tied)
            price, size = _answers(CELL, prefix)["level_price"], tied[held]
            for level in content[prefix.split(".")[-3]]:
                sent.setdefault(level[price], {"bid": None, "ask": None})[side] = level[size]
        drawn = {
            c["level_price"]: {"bid": c["BIDS_TOTAL_VOLUME"], "ask": c["ASKS_TOTAL_VOLUME"]}
            for c in heatmap["cells"]
        }
        assert len(drawn) == len(heatmap["cells"]) > 2 and drawn == sent, venue


def test_the_prior_days_levels_are_schwabs_daily_candle_and_the_snapshots_time_its_bars() -> None:
    """The levels panel's Schwab fields: the prior day's three levels and the snapshot's time.

    Real data: SPY's CHART_EQUITY bars of 2026-10-01 and 10-02 as the daemon received them
    (real_daemon_bars_spy_tsla_2026_10_01_02.json) and Schwab's /pricehistory daily answer of
    2026-10-07 (real_pricehistory_spy_tsla_2026_10_07.json), each through the console's own
    writer; the panel on Saturday 2026-10-03 12:00 ET, built by the program's own code. The prior
    day's high, low and close are the high, low and close of Schwab's daily candle of the prior
    session (Thursday 10-01), as sent; the three differ, so each is told apart. The snapshot's
    time, and each session level's, is the time of the newest bar Schwab sent.
    """
    closed = datetime(2026, 10, 3, 12, 0, tzinfo=ET)
    forget_bars("SPY", "TSLA")
    try:
        stream_daemon_bars(LEVEL_BARS)
        hold_schwab_daily("SPY")
        server._publish_price_levels("SPY", closed)
        panel: Any = push_levels.levels_payload("SPY", "1", closed)
        zones: Any = push_liquidity.liquidity_snapshot("SPY", closed)
    finally:
        forget_bars("SPY", "TSLA")
    (prices,) = (
        r["source"] for r in _rows() if (r["record"], r["field"]) == (SESSION, "key_level_price")
    )
    candle_fields = {o.removeprefix(CANDLE) for o in origins(prices) if o.startswith(CANDLE)}
    assert candle_fields == set(PRIOR_DAY.values()), candle_fields
    rows = {r["id"]: r for r in panel["levels"]}
    (candle,) = (
        c
        for c in price_history("SPY", "1d")["body"]["candles"]
        if rows["PDH"]["provenance"]["window"].startswith(et_date(c["datetime"] / 1000).isoformat())
    )
    assert len({candle[name] for name in PRIOR_DAY.values()}) == len(PRIOR_DAY)
    for level, name in PRIOR_DAY.items():
        assert rows[level]["key_level_price"] == candle[name], level
    newest = max(r["bar_start_ms"] for r in LEVEL_BARS if r["key"] == "SPY")
    (stamp,) = (
        r["source"]
        for r in _rows()
        if (r["record"], r["field"]) == (LEVELS_PANEL, "snapshot_time_ct")
    )
    assert set(origins(stamp)) == BAR_TIMES, stamp
    assert panel["snapshot_time_ct"] == zones["snapshot_time_ct"] == _ct(newest)
    assert zones["zones"], "the liquidity panel is built from the same snapshot"
    assert rows["VWAP"]["staleness"] == {"as_of_time_ct": _ct(newest)}


def test_a_one_minute_chart_bar_is_schwabs_bar_as_sent() -> None:
    """The chart's 1-minute bars are Schwab's CHART_EQUITY bars, and the last bar's time its start.

    Real data: SPY's CHART_EQUITY bars of 2026-10-01 and 10-02 as the daemon received them
    (real_daemon_bars_spy_tsla_2026_10_01_02.json), through the console's own writer; the `bars`
    panel at one minute on Saturday 2026-10-03 12:00 ET, built by the program's own code. Each
    bar served is the newest bar Schwab sent for its minute: its start, open, high, low, close
    and volume as sent. A bar among them has five different values, so each is told apart.
    """
    closed = datetime(2026, 10, 3, 12, 0, tzinfo=ET)
    forget_bars("SPY", "TSLA")
    try:
        stream_daemon_bars(LEVEL_BARS)
        panel: Any = push_bars.bars("SPY", closed.timestamp(), {"tf": "1", "limit": 60})
    finally:
        forget_bars("SPY", "TSLA")
    spy = sorted((r for r in LEVEL_BARS if r["key"] == "SPY"), key=lambda r: r["ts_recv"])
    sent = {r["bar_start_ms"] / 1000: r for r in spy}
    named = {r["field"]: set(origins(r["source"])) for r in _rows() if r["record"] == BARS_PANEL}
    for schwab in CHART_BAR:
        assert f"schwab:streaming.ChartEquity.{schwab}" in named["bars"], schwab
    assert len(panel["bars"]) == 60
    for bar in panel["bars"]:
        for key, ours in CHART_BAR.items():
            assert bar[key] == sent[bar["t"]][ours], (bar["t"], key)
    newest = sent[max(sent)]
    apart = [b for b in panel["bars"] if len({b[key] for key in CHART_BAR}) == len(CHART_BAR)]
    assert apart, "no bar held tells its five values apart"
    (stamp,) = (
        r["source"] for r in _rows() if (r["record"], r["field"]) == (LAST_BAR, "bar_start")
    )
    assert set(origins(stamp)) == BAR_TIMES, stamp
    assert panel["bars"][-1]["t"] == panel["last_bar"]["bar_start"] == max(sent)
    assert panel["last_bar"]["bar_start_text"] == _ct(newest["bar_start_ms"])


def test_the_terrains_expiries_and_max_pains_day_count_are_schwabs() -> None:
    """The terrain panel's expiries are Schwab's expirationDate, max pain's days its count.

    Real data (tests/real_chains.py MRVL): MRVL's full chain, every expiry, as Schwab sent it on
    2026-10-07, published and the panel built by the program's own code. The expiries are the
    chain's expirationDate as sent, in date order; max pain's day count is the
    daysToExpiration Schwab sent the front expiry's contracts, the least of the chain's, and its
    label says that count. Before any chain the panel lists no expiry and no count.
    """
    tied = _contract_fields(TERRAIN)
    assert set(tied) == {"expiries", "max_pain_dte"}, sorted(tied)
    assert all(set(names) == set(SIDES.values()) for names in tied.values()), tied
    assert not _contract_fields(NOT_READY), "before a chain, nothing is Schwab's contract field"
    sent: dict[str, set[int]] = {}
    for contract in MRVL.chain:
        side = contract["putCall"]
        expiration = contract[tied["expiries"][side]]
        sent.setdefault(expiration, set()).add(contract.get(tied["max_pain_dte"][side]))
    at = MRVL.now
    forget_listing(MRVL.ticker)
    before: Any = push_terrain.terrain(MRVL.ticker, at.timestamp())
    try:
        publish_capture(
            MRVL.ticker, MRVL.chain, at.timestamp(), MRVL.spot, at.date().isoformat(), at
        )
        panel: Any = push_terrain.terrain(MRVL.ticker, at.timestamp())
    finally:
        forget_listing(MRVL.ticker)
    assert before["expiries"] == [] and before["max_pain_dte"] is None and before["error"]
    assert len(sent) > 1 and panel["expiries"] == sorted(sent)
    (front,) = sent[min(sent)]
    assert isinstance(front, int) and front == min(d for days in sent.values() for d in days)
    assert panel["max_pain_dte"] == front and panel["max_pain"] is not None
    assert panel["max_pain_dte_text"] == f"Max Pain ({front}DTE)"


def test_a_per_strike_rows_strike_is_schwabs_strike_price() -> None:
    """Every per-strike panel's rows are at the strikes Schwab listed, each as sent.

    Real data (tests/real_chains.py MRVL): MRVL's full chain, every expiry, as Schwab sent it on
    2026-10-07, published and each panel built by the program's own code at its widest window
    (every strike) for every expiry. The GEX rows, the DEX and open interest profiles and the
    Vanna and Charm bars each hold one row per strikePrice the chain lists, in order, and no
    other strike.
    """
    for record in (STRIKE_ROW, STRIKE_VALUE, GEX_ROW):
        tied = _contract_fields(record)
        assert set(tied) == {"strikePrice"}, (record, sorted(tied))
        assert set(tied["strikePrice"].values()) == {"strikePrice"}, tied
    sent = sorted({contract["strikePrice"] for contract in MRVL.chain})
    at = MRVL.now
    try:
        publish_capture(
            MRVL.ticker, MRVL.chain, at.timestamp(), MRVL.spot, at.date().isoformat(), at
        )
        panel: Any = push_strikes.terrain_strikes_payload(
            MRVL.ticker, "all", None, 0, None, at.timestamp()
        )
        bars: dict[str, Any] = {
            key: push_strike_bars.strike_bar_payload(
                MRVL.ticker, key, "all", None, 0, None, at.timestamp()
            )
            for key in push_strike_bars.STRIKE_BAR_METHODS
        }
    finally:
        forget_listing(MRVL.ticker)
    drawn = {
        "gex": panel["today"],
        **{name: window["rows"] for name, window in panel["measures"].items()},
        **{key: bar["rows"] for key, bar in bars.items()},
    }
    assert set(drawn) == {"gex", "dex", "oi", "vanna", "charm"} and len(sent) > 2
    for name, rows in drawn.items():
        assert [row["strikePrice"] for row in rows] == sent, name


def test_a_matrix_rows_strike_is_schwabs_strike_price_of_the_expiry_read() -> None:
    """The Confluence matrix's rows are strikes Schwab listed for the expiry it reads.

    Real data (tests/real_chains.py MRVL): MRVL's full chain, every expiry, as Schwab sent it on
    2026-10-07, published and the matrix built by the program's own code with All Expirations.
    The expiry it reads is one of the chain's expirationDate as sent, and each row's strike a
    strikePrice Schwab sent for a contract of that expiry, highest first, none twice. The matrix
    is read here, never changed (AGENTS.md rule 21).
    """
    tied = _contract_fields(TAGGED_ROW)
    assert set(tied) == {"strikePrice"}, tied
    at = MRVL.now
    try:
        publish_capture(
            MRVL.ticker, MRVL.chain, at.timestamp(), MRVL.spot, at.date().isoformat(), at
        )
        panel: Any = push_confluence.confluence_payload(MRVL.ticker, None, at)
    finally:
        forget_listing(MRVL.ticker)
    assert panel["available"] is True, panel["reason"]
    listed = {
        contract[tied["strikePrice"][contract["putCall"]]]
        for contract in MRVL.chain
        if contract["expirationDate"] == panel["expirationDate"]
    }
    shown = [row["strikePrice"] for row in panel["rows"]]
    assert len(shown) > 2 and shown == sorted(set(shown), reverse=True)
    assert set(shown) <= listed, set(shown) - listed


def test_the_matrixs_prior_close_is_the_close_of_schwabs_daily_candle() -> None:
    """The Confluence matrix's Prior day close level is Schwab's daily candle's close, as sent.

    Real data: TSLA's CHART_EQUITY bars of 2026-10-01 and 10-02, Schwab's /pricehistory daily
    answer of 2026-10-07 and TSLA's chain of 2026-10-07 12:32 ET (tests/real_chains.py TSLA),
    each through the console's own writers; the matrix built by the program's own code at the
    chain's instant. Its PDC level is at the close of the newest daily candle before that day
    (Tuesday 10-06), which differs from the day before's. Read here, never changed (rule 21).
    """
    (prices,) = (
        r["source"] for r in _rows() if (r["record"], r["field"]) == (KEY_LEVEL, "key_level_price")
    )
    assert CANDLE + "close" in origins(prices), prices
    at = TSLA.now
    forget_bars("SPY", "TSLA")
    try:
        stream_daemon_bars(LEVEL_BARS)
        hold_schwab_daily("TSLA")
        server._publish_price_levels("TSLA", at)
        publish_capture(
            TSLA.ticker, TSLA.chain, at.timestamp(), TSLA.spot, at.date().isoformat(), at
        )
        panel: Any = push_confluence.confluence_payload(TSLA.ticker, None, at)
    finally:
        forget_listing(TSLA.ticker)
        forget_bars("SPY", "TSLA")
    assert panel["available"] is True, panel["reason"]
    tagged = [tag for row in panel["rows"] for tag in row["tags"]]
    (level,) = (
        lv for lv in panel["levels_above"] + panel["levels_below"] + tagged if lv["abbrev"] == "PDC"
    )
    before = [
        c["close"]
        for c in price_history("TSLA", "1d")["body"]["candles"]
        if et_date(c["datetime"] / 1000) < at.date()
    ]
    assert before[-1] != before[-2]
    assert level["key_level_price"] == before[-1] and level["lane"] == "session"


def test_the_heatmaps_strikes_columns_and_contracts_are_schwabs_chain() -> None:
    """The gamma heatmap's rows, columns and contracts are the chain's own, each as sent.

    Real data (tests/real_chains.py MRVL): MRVL's full chain, every expiry, as Schwab sent it on
    2026-10-07, published and the heatmap built by the program's own code at its widest window
    with every column. Its strikes are the chain's strikePrice values, its columns the
    expirationDate as sent with the daysToExpiration their contracts were sent, and each cell's
    contracts the symbols Schwab listed at that strike, expiry and side: every contract in one cell.
    """
    tied = {record: _contract_fields(record) for record in (SHOWN_CELL, COLUMN)}
    assert set(tied[SHOWN_CELL]) == {"strikePrice", "contracts"}, tied[SHOWN_CELL]
    assert set(tied[COLUMN]) == {"expirationDate", "daysToExpiration"}, tied[COLUMN]
    listed: dict[tuple[float, str, str], list[str]] = {}
    days: dict[str, set[object]] = {}
    for contract in MRVL.chain:
        side = contract["putCall"]
        day = contract[tied[COLUMN]["expirationDate"][side]]
        days.setdefault(day, set()).add(contract.get(tied[COLUMN]["daysToExpiration"][side]))
        strike = contract[tied[SHOWN_CELL]["strikePrice"][side]]
        symbol = contract[tied[SHOWN_CELL]["contracts"][side]]
        listed.setdefault((strike, day, side.lower()), []).append(symbol)
    at = MRVL.now
    try:
        publish_capture(
            MRVL.ticker, MRVL.chain, at.timestamp(), MRVL.spot, at.date().isoformat(), at
        )
        panel: Any = push_surface.gamma_surface_payload(
            MRVL.ticker, "all", None, 0, None, None, at, requested=True
        )
    finally:
        forget_listing(MRVL.ticker)
    assert panel["available"] is True
    columns = [column["expirationDate"] for column in panel["expirations"]]
    assert len(days) > 1 and columns == sorted(days)
    for column in panel["expirations"]:
        assert column["daysToExpiration"] == _row_value(
            "daysToExpiration", days[column["expirationDate"]]
        ), column["expirationDate"]
    assert panel["strikes"] == sorted({strike for strike, _day, _side in listed})
    drawn: dict[tuple[float, str, str], list[str]] = {}
    for cell in panel["cells"]:
        for day, contracts in zip(columns, cell["contracts"], strict=True):
            for side, symbols in contracts.items():
                if symbols:
                    drawn[cell["strikePrice"], day, side] = sorted(symbols)
    assert drawn == {key: sorted(symbols) for key, symbols in listed.items()}


#: the records the matrix page is served: its answer and every record nested in it
MATRIX_RECORDS = {
    "calc.obligations.FamilyPoints",
    "calc.obligations.LedgerLine",
    "push.confluence.Agrees",
    "push.confluence.Centre",
    "push.confluence.Level",
    "push.confluence.MapSpan",
    "push.confluence.MatrixAnswer",
    "push.confluence.Obligations",
    "push.confluence.Ruler",
    "push.confluence.TaggedRow",
    "push.level_read.ReadLine",
    "push.level_read.ReadPast",
}
TRACED = "traced"
#: the rows beside the served fields, by kind, and what each may say of itself: a Schwab
#: field the matrix reads or does not, and a feature the guidelines name that is not built
OTHER_ROWS = {"schwab input": ("read", "not read"), "candidate": ("not built",)}
#: what every served field's row says, none left empty
SAID = (
    "role",
    "changes",
    "formula",
    "units",
    "window",
    "assumption",
    "reliability",
    "missing",
    "uses",
    "code",
    "example",
    "gap",
)
ROLES = (
    "direct model input",
    "indirect input",
    "forecast output",
    "price, clock or data quality",
    "reading shown, not in the model",
    "display copy",
)


def test_every_field_the_matrix_is_served_has_its_row_of_what_it_does():
    """docs/matrix_fields.csv holds each field the matrix page is served, once, traced whole.

    The operator's order (2026-12-27): one row for each served field of the matrix, kept
    with the code, saying what the field changes, its formula, its units, its window, the
    assumption it rests on, how its reliability is set, what happens when it is missing,
    what reads it, the code that makes it and a worked example; and (2026-12-27, the
    audit) none left untraced: a served row with a column empty fails here. The served
    rows are the matrix's records' rows of docs/served_fields.csv, no more and no fewer,
    each owner that row's source. Beside them the file keeps the Schwab fields the matrix
    reads or does not, and the features named and not built, each of its own kind.
    """
    served = {
        (row["record"], row["field"]): row["source"]
        for row in _rows()
        if row["record"] in MATRIX_RECORDS
    }
    rows = dictionary_rows("matrix_fields.csv")
    mine = [row for row in rows if row["kind"] == "served"]
    assert {(row["record"], row["field"]): row["owner"] for row in mine} == served
    assert len(mine) == len(served), "a field has two rows"
    for row in mine:
        assert row["status"] == TRACED, row
        assert [name for name in SAID if not row[name]] == [], row
        assert row["role"] in ROLES, row
    assert any(row["status"] == TRACED for row in mine)
    others = [row for row in rows if row["kind"] != "served"]
    for row in others:
        assert row["kind"] in OTHER_ROWS, row
        assert row["status"] in OTHER_ROWS[row["kind"]], row
        assert row["field"] and row["code"], row
    named = [(row["kind"], row["field"]) for row in others]
    assert len(named) == len(set(named)), "a Schwab field or a feature has two rows"


#: a reference of docs/matrix_fields.csv to code: the file, then the name defined in it
CODE_NAMED = re.compile(r"((?:\w+/)*[\w\-]+(?:\.spec)?\.(?:py|js))::([A-Za-z_$][\w$]*)")
#: the same file followed by a line number: what an edit above it makes wrong
CODE_LINE = re.compile(
    r"[\w\-]+\.(?:py|js):\d"
    r"|(?<!schwab_fields\.csv )\blines? \d{2,4}\b(?!\.)"
    r"|\b(?:served|text|premium|[A-Z_]{4,}) at \d{3,4}\b(?!\.)"
    r"|\)(?:, \d{3,4}){2,}"
    r"|\(\d{2,4}-\d{2,4}\)"
)
#: a name a page script defines: a function, a variable, or a function-valued key
JS_NAME = re.compile(
    r"^\s*(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"
    r"|^\s*(?:var|let|const)\s+([A-Za-z_$][\w$]*)\s*="
    r"|^\s*([A-Za-z_$][\w$]*)\s*:\s*function",
    re.MULTILINE,
)
#: a Schwab field's row of the field list, as the trace cites it
SCHWAB_LINE = re.compile(r"docs/schwab_fields\.csv lines? (\d+)")


def _names_defined(file: Path) -> set[str]:
    """Return every name `file` defines: its functions, classes, and module-level names."""
    source = file.read_text(encoding="utf-8")
    if file.suffix == ".js":
        return {name for found in JS_NAME.findall(source) for name in found if name}
    tree = ast.parse(source)
    names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.TypeAlias):
            targets = [node.name]
        names |= {target.id for target in targets if isinstance(target, ast.Name)}
    return names


def test_the_trace_names_code_by_its_name_never_by_a_line(tracked_files: list[str]):
    """docs/matrix_fields.csv points at code as `file::name`, and the file defines that name.

    A line number, after the file, as the words "line 218" or "text at 1266", or bare
    after a name ("), 1947, 1959", "(188-244)"), is wrong after the next edit
    above it: by 2026-12-27, three merges after the trace was written, 455 of the 957
    references that named their function no longer pointed inside it. So none is written,
    and a name that is renamed or removed fails
    here. A file is named by its path or its last part, which exactly one tracked file
    ends with. A Schwab field's row of docs/schwab_fields.csv is still cited by its line,
    and that line holds a word of the field the row is about.
    """
    rows = dictionary_rows("matrix_fields.csv")
    cells = [(row["field"], cell) for row in rows for cell in row.values()]
    assert [cell for _field, cell in cells if CODE_LINE.search(cell)] == []
    tracked = [p for p in tracked_files if p.endswith((".py", ".js"))]
    cited = {found for _field, cell in cells for found in CODE_NAMED.findall(cell)}
    assert len(cited) > 500
    defined: dict[str, set[str]] = {}
    lost: list[str] = []
    for short, name in sorted(cited):
        files = [p for p in tracked if p == short or p.endswith("/" + short)]
        if len(files) != 1:
            lost.append(f"{short}: {len(files)} files")
            continue
        if files[0] not in defined:
            defined[files[0]] = _names_defined(ROOT / files[0])
        if name not in defined[files[0]]:
            lost.append(f"{short}::{name}")
    assert lost == []
    listed = (ROOT / "docs" / "schwab_fields.csv").read_text(encoding="utf-8").split("\n")
    astray = [
        (field, line)
        for field, cell in cells
        for line in SCHWAB_LINE.findall(cell)
        if not any(word in listed[int(line) - 1] for word in re.findall(r"[A-Za-z_]{4,}", field))
    ]
    assert astray == []


#: the matrix's two captured answers the trace's worked examples quote, by the ticker of each
PANEL_ANSWERS = {"AMZN": "panels_amzn_two_day.json", "SPY": "panels_spy_two_day.json"}
#: the role of a number the model makes, and the record of its families' points: every change
#: of the model moves them
MODEL_ROLE = "forecast output"
MODEL_RECORD = "calc.obligations.FamilyPoints"
#: a number as an example writes it: its digits, with or without commas, and its decimal part
WRITTEN_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _matrix_answer(name: str) -> dict[str, Any]:
    """Return the matrix's answer the captured panels of `name` hold."""
    held = json.loads((ROOT / "tests" / "e2e" / "fixtures" / name).read_text(encoding="utf-8"))
    return held["confluence"]


def _held(node: object, field: str) -> list[object]:
    """Return every value `node` holds under the key `field`, at any depth."""
    if isinstance(node, dict):
        return [v for k, v in node.items() if k == field] + [
            found for v in node.values() for found in _held(v, field)
        ]
    if isinstance(node, list):
        return [found for v in node for found in _held(v, field)]
    return []


def _quotes(example: str, value: object) -> bool:
    """Whether `example` writes `value`: a text whole, a number to the digits the example gives.

    A number rounded is its quote only with two decimals or more; with fewer it is the number
    itself. None is written null, None or none.
    """
    if value is None:
        return any(word in example for word in ("null", "None", "none"))
    if isinstance(value, bool):
        return str(value) in example or str(value).lower() in example
    if isinstance(value, str):
        return value in example if value else '""' in example
    assert isinstance(value, (int, float)), value
    for written in WRITTEN_NUMBER.findall(example):
        digits = written.replace(",", "")
        places = len(digits.partition(".")[2])
        same = digits == f"{abs(value):.{places}f}"
        if same and (places >= 2 or float(digits) == abs(value)):
            return True
    return False


def model_example(record: str, field: str) -> str:
    """Return the worked example of a number the model makes: what the captured answers hold.

    Of each answer: the close's number (obligations), or the strike's at the row the price
    sits at and the row each side of it; a family's points at both.
    """
    said: list[str] = []
    for ticker, name in PANEL_ANSWERS.items():
        answer = _matrix_answer(name)
        rows = answer["rows"]
        at = [row["strikePrice"] for row in rows].index(answer["view"]["centre"])
        about = [(f"rows, strike {row['strikePrice']:g}", row) for row in rows[at - 1 : at + 2]]
        if record == MODEL_RECORD:
            places = [("obligations.lean_parts", answer["obligations"]["lean_parts"][field])]
            places += [
                (f"{where}, touch_close_parts", row["touch_close_parts"][field])
                for where, row in about
            ]
        elif field in answer["obligations"]:
            places = [("obligations", answer["obligations"][field])]
        else:
            places = [(where, row[field]) for where, row in about]
        values = "; ".join(f"{where}: {json.dumps(value)}" for where, value in places)
        said.append(f"{ticker}, tests/e2e/fixtures/{name}, confluence: {values}.")
    return " ".join(said)


def test_a_worked_example_quotes_what_the_captured_answer_holds():
    """docs/matrix_fields.csv's examples say what the matrix's two captured answers hold now.

    The examples were typed by hand, and each change of the model moved the answers under
    them: on 2026-12-30, 26 rows quoted a number or a sentence neither answer held any more
    (lean_up 52.5 and 61.45 for 52.525 and 59.9; a touch by the close at AMZN's 270 of
    91.075 for 84.8). So an example that names a captured answer quotes a value that answer
    holds for its field, and the example of a number the model makes begins with those
    values as the answers hold them (model_example), written from the answers and never by
    hand; a change of the model that leaves one behind fails here.
    """
    rows = dictionary_rows("matrix_fields.csv")
    made = [row for row in rows if row["role"] == MODEL_ROLE or row["record"] == MODEL_RECORD]
    assert len(made) == 21
    assert [
        row["field"]
        for row in made
        if not row["example"].startswith(model_example(row["record"], row["field"]))
    ] == []
    answers = {name: _matrix_answer(name) for name in PANEL_ANSWERS.values()}
    checked = 0
    stale: list[tuple[str, str, str]] = []
    for row in rows:
        for name, answer in answers.items():
            held = _held(answer, row["field"]) if name in row["example"] else []
            if not held or any(isinstance(value, (dict, list)) for value in held):
                continue
            checked += 1
            if not any(_quotes(row["example"], value) for value in held):
                stale.append((row["record"], row["field"], name))
    assert checked > 350
    assert stale == []
