"""Every field Schwab has sent us: docs/schwab_fields.csv, one row per field path, cumulative.

Each run calls every REST market-data and account endpoint (several asset types and request
variants), reads the key names the capture daemon received on the stream (read-only from
the one database) and schwab-py's field list for every streaming service. Rows already in the
CSV and not seen this run are kept with their last_seen date; nothing is dropped. A run writes
field names and JSON types, never values; it keeps the schwab_doc and sample columns, which are
written from a probe's raw replies. Opens no streaming socket (Schwab allows one per user: the
daemon's).

Paths: `endpoint.key.key`; a list item and an option chain's expiry and strike keys are `*`;
market-hours products are kept (market_hours.future.GC.isOpen). Containers are rows too.

    python -m tools.schwab_field_inventory
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import logging
import sqlite3
import sys
import threading
from collections import Counter
from http import HTTPStatus
from pathlib import Path
from typing import Any

import time_et
from app.market_data.schwab.streaming.capture import stored_watchlist
from config import build_config, load_dotenv_file
from db_authority import canonical_db_path
from feed.chain_sweep import asked_again_if_refused
from feed.schwab_client import build_client_from_token
from feed.stream import streaming_fields
from option_contract import contract_symbol, listed_expiries
from runtime_layout import runtime_root

REPO = Path(__file__).resolve().parent.parent
log = logging.getLogger(__name__)

OUT = REPO / "docs" / "schwab_fields.csv"
#: json_types: every JSON type Schwab has sent the field as ("null;number"), a name no Schwab field
#: has (tools/check_one_reader.py reads a column named as a Schwab field as that field);
#: schwab_doc: where Schwab's docs define the field, or "not in Schwab's doc"; sample: values
#: Schwab sent. Both are written by hand from a probe's raw replies; this tool keeps them.
COLUMNS = [
    "canonical_field",
    "endpoint",
    "json_types",
    "variants",
    "first_seen",
    "last_seen",
    "schwab_doc",
    "sample",
]
#: every asset type Schwab quotes, beside the roster: index, future, forex, mutual fund, a
#: hard-to-borrow stock (its borrow fields)
EXTRA_QUOTES = [
    "$SPX",
    "$VIX",
    "$NDX",
    "$DJI",
    "/ES",
    "/CL",
    "EUR/USD",
    "VFIAX",
    "GME",
    "BRK.B",
    "TOITF",
    "CNSWF",
    "./ESZ26C6800",
]
#: underlyings whose full chains are read: ETF, index, stock, adjusted-deliverable candidates
CHAIN_SYMBOLS = ["SPY", "$SPX", "AAPL", "GME", "TSLA"]
#: the JSON types json.loads returns
TYPES = {
    bool: "bool",
    int: "number",
    float: "number",
    str: "string",
    dict: "object",
    list: "array",
    type(None): "null",
}


def paths(obj, prefix: str, out: dict[str, str]) -> None:
    """Every path in `obj`, containers included, as {path: json type}; a list item is *."""
    out[prefix] = TYPES[type(obj)]
    if isinstance(obj, dict):
        for k, v in obj.items():
            paths(v, f"{prefix}.{k}", out)
    elif isinstance(obj, list):
        for v in obj:
            paths(v, prefix if prefix.endswith(".*") else f"{prefix}.*", out)


def _sides(body: dict) -> dict[str, dict]:
    """Each side's map of a chain answer by Schwab's name of it; a spread strategy sends none."""
    return {k: v for k, v in body.items() if k.endswith("ExpDateMap")}


def chain_paths(body: dict, out: dict[str, str]) -> None:
    """Add a chain's paths to `out`, its expiry and strike keys read as data.

    The form is chains.callExpDateMap.*.<contract field>.
    """
    sides = _sides(body)
    paths({k: v for k, v in body.items() if k not in sides}, "chains", out)
    for side, expiries in sides.items():
        out[f"chains.{side}"] = "object"
        out[f"chains.{side}.*"] = "object"
        for strikes in expiries.values():
            for contracts in strikes.values():
                for contract in contracts:
                    paths(contract, f"chains.{side}.*", out)


def _option_symbols(c) -> list[str]:
    """One call and one put contract per chain underlying, for their quotes.

    A contract Schwab sent with no symbol cannot be asked for: it is said, and passed over.
    """
    out = []
    for sym in CHAIN_SYMBOLS:
        body = c.get_option_chain(sym, strike_count=1).json()
        for side, expiries in _sides(body).items():
            for strikes in expiries.values():
                symbol = contract_symbol(next(iter(strikes.values()))[0])
                if symbol is None:
                    log.warning("%s's %s came with no symbol: its quote is not asked", sym, side)
                else:
                    out.append(symbol)
                break
    return out


def rest_rows(
    c, roster: list[str]
) -> tuple[dict[tuple[str, str], set[str]], dict[str, str], dict[str, object]]:
    """Return ({(path, type): variants}, {path: endpoint}, {call: status}).

    Every endpoint is called, with every option it takes; the widest date range each accepts.
    """
    # an instant carries its zone: schwab-py 1.x sends a naive one to /orders and /transactions
    # as if it were UTC (schwab-py "Announcing v2.0", dates and datetimes)
    clock = time_et.now()
    now = dt.datetime.fromtimestamp(clock, dt.UTC)
    today = dt.datetime.fromtimestamp(clock).date()
    projection, movers = c.Instrument.Projection, c.Movers
    hashes = [a["hashValue"] for a in c.get_account_numbers().json()]
    calls = [  # (endpoint, variant, call)
        ("quotes", "", lambda: c.get_quotes(roster + EXTRA_QUOTES + _option_symbols(c))),
        # a whole SPY or $SPX chain is too large for one response (502): one call per expiration,
        # every strike, every expiration
        *[
            (
                "chains",
                f"{s} {d}",
                lambda s=s, d=d: c.get_option_chain(
                    s,
                    include_underlying_quote=True,
                    strike_range=c.Options.StrikeRange.ALL,
                    from_date=d,
                    to_date=d,
                ),
            )
            for s in CHAIN_SYMBOLS
            for d in listed_expiries(c.get_option_expiration_chain(s).json(), today)
        ],
        *[
            (
                "chains",
                f"SPY analytical {d}",
                lambda d=d: c.get_option_chain(
                    "SPY",
                    strategy=c.Options.Strategy.ANALYTICAL,
                    include_underlying_quote=True,
                    strike_range=c.Options.StrikeRange.ALL,
                    from_date=d,
                    to_date=d,
                ),
            )
            for d in listed_expiries(c.get_option_expiration_chain("SPY").json(), today)
        ],
        # the spread strategies answer with monthlyStrategyList instead of the expiry maps
        *[
            (
                "chains",
                f"SPY {st.value}",
                lambda st=st: c.get_option_chain(
                    "SPY",
                    strategy=st,
                    interval=5,
                    strike_count=2,
                    include_underlying_quote=True,
                    from_date=today,
                    to_date=today + dt.timedelta(days=45),
                ),
            )
            for st in c.Options.Strategy
            if st.name not in ("SINGLE", "ANALYTICAL")
        ],
        *[
            ("expirationchain", s, lambda s=s: c.get_option_expiration_chain(s))
            for s in CHAIN_SYMBOLS
        ],
        *[
            (
                "pricehistory",
                f.__name__,
                # a window, as the program asks (chain_sweep.fetch_price_history): asked without
                # one, Schwab leaves out previousClose and previousCloseDate (2026-12-03)
                lambda f=f: f(
                    "SPY",
                    start_datetime=now - dt.timedelta(days=5),
                    end_datetime=now,
                    need_extended_hours_data=True,
                    need_previous_close=True,
                ),
            )
            for f in (
                c.get_price_history_every_minute,
                c.get_price_history_every_five_minutes,
                c.get_price_history_every_ten_minutes,
                c.get_price_history_every_fifteen_minutes,
                c.get_price_history_every_thirty_minutes,
                c.get_price_history_every_day,
                c.get_price_history_every_week,
            )
        ],
        *[
            (
                "movers",
                f"{i.value} {s.value} {f.value}",
                lambda i=i, s=s, f=f: c.get_movers(i, sort_order=s, frequency=f),
            )
            for i in movers.Index
            for s in movers.SortOrder
            for f in (movers.Frequency.ZERO, movers.Frequency.TEN)
        ],
        *[
            (
                "market_hours",
                str(d),
                lambda d=d: c.get_market_hours(list(c.MarketHours.Market), date=d),
            )
            for d in (today, today + dt.timedelta(days=1), today + dt.timedelta(days=5))
        ],
        (
            "instruments",
            "fundamental",
            lambda: c.get_instruments(roster + EXTRA_QUOTES, projection.FUNDAMENTAL),
        ),
        (
            "instruments",
            "symbol_search",
            lambda: c.get_instruments(roster, projection.SYMBOL_SEARCH),
        ),
        (
            "instruments",
            "symbol_regex",
            lambda: c.get_instruments(["AAP.*"], projection.SYMBOL_REGEX),
        ),
        (
            "instruments",
            "description_search",
            lambda: c.get_instruments(["Apple"], projection.DESCRIPTION_SEARCH),
        ),
        (
            "instruments",
            "description_regex",
            # Schwab's descriptions are upper case ("APPLESEED INVESTOR")
            lambda: c.get_instruments(["APPLE.*"], projection.DESCRIPTION_REGEX),
        ),
        ("instruments", "search", lambda: c.get_instruments(["SPY"], projection.SEARCH)),
        ("accountnumbers", "", lambda: c.get_account_numbers()),
        ("accounts", "positions", lambda: c.get_accounts(fields=[c.Account.Fields.POSITIONS])),
        *[
            (
                "accounts",
                "one account",
                lambda h=h: c.get_account(h, fields=[c.Account.Fields.POSITIONS]),
            )
            for h in hashes
        ],
        (
            "orders",
            "all accounts",
            lambda: c.get_orders_for_all_linked_accounts(
                from_entered_datetime=now - dt.timedelta(days=364), to_entered_datetime=now
            ),
        ),
        *[
            (
                "transactions",
                "one year",
                lambda h=h: c.get_transactions(
                    h, start_date=now - dt.timedelta(days=364), end_date=now
                ),
            )
            for h in hashes
        ],
        ("userpreference", "", lambda: c.get_user_preferences()),
    ]
    rows: dict[tuple[str, str], set[str]] = {}
    endpoint_of: dict[str, str] = {}
    status: dict[str, object] = {}
    for endpoint, variant, call in calls:
        name = f"{endpoint} {variant}".strip()
        try:
            # each sent as the last is answered, no pace of ours; one Schwab refuses (429) sent
            # again as the program sends its own (chain_sweep.asked_again_if_refused)
            r = asked_again_if_refused(call, threading.Event())
            status[name] = r.status_code
            if r.status_code != HTTPStatus.OK:
                continue
            body = r.json()
        except Exception as e:  # an endpoint that fails is reported with its error
            log.warning("%s failed", name, exc_info=True)
            status[name] = f"error: {type(e).__name__}"
            continue
        if (
            endpoint == "quotes"
        ):  # keyed by symbol: the symbol level is dropped, the asset type kept
            for q in body.values():
                one: dict[str, str] = {}
                paths(q, "quotes", one)
                for p, t in one.items():
                    # an entry Schwab sent with no asset type (its errors) names no variant
                    rows.setdefault((p, t), set()).add(q.get("assetMainType"))
                    endpoint_of[p] = endpoint
            continue
        for p, t in answer_paths(endpoint, body).items():
            rows.setdefault((p, t), set()).add(variant)
            endpoint_of[p] = endpoint
    return rows, endpoint_of, status


def answer_paths(endpoint: str, body: Any) -> dict[str, str]:
    """Return {path: type} of one answer of `endpoint` (any but /quotes, read by symbol).

    /instruments wraps its list, {"instruments": [...]}, and the wrapper key is not a field; a
    search that matches nothing is answered {} (DESCRIPTION_REGEX "Apple.*", 2026-12-03), no
    instrument to read.
    """
    found: dict[str, str] = {}
    if endpoint == "chains":
        chain_paths(body, found)
    elif endpoint == "instruments":
        for instruments in body.values():
            paths(instruments, endpoint, found)
    else:
        paths(body, endpoint, found)
    return found


#: Schwab sends some fields in one session only: the options' 56-60 in regular hours, their 61-62
#: outside them (the record of 2026-12-02 and 12-03). The stream is read hour by hour, a week of
#: hours, so every session is read whenever the inventory runs.
HOURS_READ = 7 * 24
MESSAGES_PER_HOUR = 2000


def captured_stream_paths(db: Path, now: float) -> dict[tuple[str, str], set[str]]:
    """Return every path the daemon received in the week before `now`.

    Read: the first MESSAGES_PER_HOUR messages of each table in each of the HOURS_READ hours, each
    an index search on the receive time. Each is written as streaming.content.*.<path>, the form
    the stream's content items take.
    """
    tables = {
        "stream_quotes_raw": "LEVELONE_EQUITIES",
        "stream_options_quotes_raw": "LEVELONE_OPTIONS",
        "stream_book_raw": "BOOK",
        "stream_news_raw": "NEWS",
        "stream_bars_raw": "CHART_EQUITY",
    }
    rows: dict[tuple[str, str], set[str]] = {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for table, service in tables.items():
            for hour in range(1, HOURS_READ + 1):
                start = now - hour * 3600
                for (raw,) in con.execute(
                    f"SELECT content FROM {table} WHERE ts_recv >= ? AND ts_recv < ? "
                    "AND content IS NOT NULL LIMIT ?",
                    (start, start + 3600, MESSAGES_PER_HOUR),
                ):
                    found: dict[str, str] = {}
                    paths(json.loads(raw), "streaming.content.*", found)
                    for p, t in found.items():
                        rows.setdefault((p, t), set()).add(service)
    finally:
        con.close()
    return rows


def joined(cell: str, more: set[str]) -> str:
    """Return a list cell ("a;b") with `more` added, each once, sorted: nothing listed is dropped.

    A field Schwab sends as two JSON types (HTB_RATE: a number, or null) keeps both.
    """
    return ";".join(sorted(set(filter(None, cell.split(";"))) | more))


def _read(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8", newline="") as f:
        return {r["canonical_field"]: r for r in csv.DictReader(f)}


def main() -> int:
    """Call every endpoint, read the stream's record, and rewrite docs/schwab_fields.csv."""
    argparse.ArgumentParser(description=__doc__).parse_args()
    load_dotenv_file(runtime_root() / ".env")
    cfg = build_config()
    state = build_client_from_token(cfg.token_path, cfg.api_key, cfg.app_secret)
    if not state.ok:
        print(state.message)
        return 1
    clock = time_et.now()
    today = dt.datetime.fromtimestamp(clock).date().isoformat()
    roster = [t for t in stored_watchlist(canonical_db_path()) if not t.startswith("$")]
    rest, endpoint_of, status = rest_rows(state.client, roster)
    stream_seen = captured_stream_paths(canonical_db_path(), clock)
    documented = streaming_fields()

    rows = _read(OUT)

    def seen(field: str, endpoint: str, typ: str, variants: set[str]) -> None:
        r = rows.setdefault(
            field,
            {
                "canonical_field": field,
                "endpoint": endpoint,
                "json_types": typ,
                "variants": "",
                "first_seen": today,
                "last_seen": today,
            },
        )
        r.update(
            endpoint=endpoint,
            json_types=joined(r["json_types"], {typ}),
            last_seen=today,
            first_seen=r["first_seen"] or today,  # never seen before: first seen today
            variants=joined(r["variants"], variants),
        )

    for (field, typ), variants in rest.items():
        seen(field, endpoint_of[field], typ, {v for v in variants if v})
    for (field, typ), services in stream_seen.items():
        seen(field, "streaming", typ, services)
    received = {f.rsplit(".", 1)[-1] for f, _ in stream_seen}
    for service, fields in documented.items():
        for name in fields:
            field = f"streaming.{service}.{name}"
            r = rows.setdefault(
                field,
                {
                    "canonical_field": field,
                    "endpoint": "streaming",
                    "json_types": "",
                    "variants": "schwab-py list",
                    "first_seen": today,
                    "last_seen": "",
                },
            )
            if name in received:
                r.update(last_seen=today, first_seen=r["first_seen"] or today)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        # a field this run added has no schwab_doc or sample yet: written empty
        w.writerows(rows[field] for field in sorted(rows))

    n_today = sum(1 for r in rows.values() if r["last_seen"] == today)
    print(f"fields {len(rows)} (seen today {n_today})")
    for e, n in Counter(r["endpoint"] for r in rows.values()).most_common():
        print(f"  {e}: {n}")
    print("calls:", status)
    return 0


if __name__ == "__main__":
    sys.exit(main())
