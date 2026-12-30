"""The option chains (DATA_FLOW decisions 1 and 7): Feed's chain sweep, run by the capture daemon.

While a watchlist ticker's options trade -- the regular session Schwab's /markets sends for its
option market (EQO for stock and ETF options, IND for index options) -- the daemon fetches its
full chain (every expiry, every strike) in turn with every other such ticker of the watchlist
(the daemon's one list, capture.Daemon.watchlist), without end (ChainSweep); once that session
closes, once more (the close values), and then nothing until the next one. Each chain is handed
to the console for the levels. The first chain of each ticker begun at or after its own option
close each day (capture_slot) holds the day's close values, the one capture the levels read; it
is stored first: the Recorder (stream_spine.CaptureWriter.store_capture) commits it to the
capture table (calibration/complete_chain_capture.py) before the console hears of it as one. A
capture the Recorder holds past CAPTURE_WAIT_SEC goes to the console as no capture, and again as
the capture once the Recorder commits it (ChainSweep.publish_held). Nothing else is stored as a
capture (weekend chains blank open interest); every /chains and /quotes answer is recorded as
received beside it (rest_chains_raw, rest_quotes_raw).
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import Any

from schwab.client import Client

import time_et
from calc.leveraged_funds import Fund, fund_symbols
from calibration.complete_chain_capture import capture_message
from db import each_stored_block
from feed.schwab_client import (
    REQUESTS_AT_ONCE,
    Answer,
    FeedClient,
    get_fund_quotes,
    get_market_hours,
    get_price_history,
    option_expiries,
    quotes_batch,
    safe_get_chain,
    safe_get_quotes,
)
from instrument_identity import INDEX_FUTURES
from json_blob_codec import decode_json_blob, decode_text_blob
from live_price_rows import PriceRow, price_row
from numeric_contract import schwab_number
from option_contract import (
    GREEK_FIELDS,
    OptionContract,
    contract_symbol,
    flatten_chain_contracts,
    listed_expiries,
    read_chain,
    streamed_greek_set,
    streamed_quote,
)
from state import capture_store
from stream_spine import (
    CAPTURE_HELD,
    CAPTURE_REFUSED,
    CAPTURE_STORED,
    BusMessage,
    CaptureWriter,
    ChainAnswerMessage,
    ExpirationsAnswerMessage,
    LevelOneRecord,
    MarketsMessage,
    PriceHistoryMessage,
    QuotesAnswerMessage,
    StoredFirst,
    streamed_record,
)
from time_et import (
    CLOSED,
    ET,
    ct_label,
    et_date,
    option_close_product,
    options_closed_at,
    options_open,
    record_markets,
    session,
    session_label,
    set_within_at_least,
)

log = logging.getLogger("chain_history")

#: seconds a chain waits for the Recorder to commit its capture before the console hears of it
#: (store first); a capture not committed by then is held by the Recorder and written later, the
#: chain going to the console as no capture until it is (ChainSweep.publish_held). The Recorder
#: commits every 0.25 s (CaptureWriter.batch_sec), so only a database refusing writes reaches it.
CAPTURE_WAIT_SEC = 10.0


def capture_slot(now_ts: float, ticker: str) -> float | None:
    """Return the close a chain of `ticker` begun at `now_ts` is the capture of; None if none.

    The ticker's own option close today (time_et.option_close_product: the equity options' close,
    or the index options' for an index), as Schwab's /markets sent it (time_et.session): a chain
    begun at or after it, that ET day, holds the day's close values, the one capture a day the
    levels read (a closed market's balance, the next day's prior day and its forces). None before
    it, and on a day with no regular option session or no answer: nothing is written.
    """
    today = session(et_date(now_ts).isoformat())
    if today is None:
        return None
    product = option_close_product(ticker)
    windows = [w for p, ws in today.options if p == product for w in ws]
    if not windows:
        return None
    close = max(e for _s, e in windows).timestamp()
    return close if now_ts >= close else None


#: seconds a request Schwab answered 429 waits before each time it is sent again. At once first:
#: Schwab answers nine in ten of the /chains requests it refused when they are sent again at
#: once (measured). Then spaced: its 429 names no time to wait (no Retry-After; an empty body).
REFUSED_WAITS_SEC = (0.0, 1.0, 2.0)

#: why the sweep holds no Schwab sign-in to ask with (ChainSweep.waits): Schwab refused it, no
#: client could be built from the token file, or another program holds the token file past the
#: lock's wait
SIGN_IN_REFUSED, SIGN_IN_NOT_BUILT, TOKEN_FILE_HELD = "refused", "not built", "token file held"
WAIT_CAUSES = (SIGN_IN_REFUSED, SIGN_IN_NOT_BUILT, TOKEN_FILE_HELD)
#: what the operator does, said after why the client is not held: a new sign-in when none could
#: be built, nothing when another program holds the token file (it is read again on the next ask)
_WAIT_TODO = {
    False: "; a new one is saved by python reauth_schwab.py",
    True: "; another program holds its token file, read again on the next ask",
}


def _refused(resp: Answer) -> bool:
    return resp.status_code == HTTPStatus.TOO_MANY_REQUESTS


def asked_again_if_refused(
    ask: Callable[[], Answer], stop: threading.Event, again: Callable[[Answer], bool] = _refused
) -> Answer:
    """Return Schwab's answer to the request `ask` sends, sent again while it is a 429.

    It is sent again after each of REFUSED_WAITS_SEC, at least that long by the one stopwatch
    (time_et.set_within_at_least); a 429 after the last is the answer, and a stop ends the wait.
    A waiting request keeps its place among the REQUESTS_AT_ONCE, so the more Schwab refuses the
    fewer requests are sent: the rate settles at what Schwab takes, and a refused request does
    not cost its ticker a round. `again`: which answers are sent again (the watchlist's check:
    a server error too, schwab_client.not_answered, its endpoint's wait the client's own).
    """
    resp = ask()
    for wait in REFUSED_WAITS_SEC:
        if not again(resp) or set_within_at_least(stop, wait):
            break
        resp = ask()
    return resp


#: what Schwab's /chains answer says of itself that makes it no chain to price, by Schwab's
#: name of each: its values delayed, or contracts left out. Both false in each of the 1,923
#: answers of an hour of 2026-12-29; an answer marked so is refused, and the last chain stands
#: with its age and why (AGENTS.md rule 5)
CHAIN_MARKS = {"isDelayed": "delayed", "isChainTruncated": "truncated"}

#: how a chain is read: Schwab's contracts as sent -> each as its record
type ChainRead = Callable[[list[dict[str, Any]]], list[OptionContract]]

#: contracts per chain message to the console: one message is encoded and decoded whole, so a
#: whole chain in one ($SPX, 29,394 contracts: 40.7 MB, 924 ms to encode, measured)
#: would hold the daemon's event loop; 500 contracts take tens of milliseconds
CHAIN_PART_CONTRACTS = 500


def chain_messages(
    ticker: str,
    contracts: list[dict[str, Any]],
    fetched_ts: float,
    spot: float | None,
    spot_ts: float | None,
    capture: bool,
    read: ChainRead = read_chain,
) -> list[tuple[str, dict[str, Any]]]:
    """Return a fetched chain as its bus messages.

    Part i of n, CHAIN_PART_CONTRACTS contracts each, all with the time the chain began, the
    chain's one spot with its trade time, and whether it is its day's stored close capture
    (`capture`: the console keeps it, state.capture_store). Each contract is read here, once
    (`read`, the chain whole: read_chain, or the sweep's own reader, ChainSweep.read): the
    console's pricing and the daemon's option rule both take that read. The console assembles
    the parts; a chain missing a part is never priced.
    """
    records = read(contracts)
    parts = [
        records[i : i + CHAIN_PART_CONTRACTS] for i in range(0, len(records), CHAIN_PART_CONTRACTS)
    ] or [[]]
    return [
        (
            f"chain.{ticker}",
            {
                "src": "schwab_chain",
                "ticker": ticker,
                "ts_recv": fetched_ts,
                "spot": spot,
                "spot_ts": spot_ts,
                "part": i,
                "parts": len(parts),
                "capture": capture,
                "contracts": part,
            },
        )
        for i, part in enumerate(parts)
    ]


#: Schwab's price history of every ticker (GET /pricehistory,
#: docs/schwab/schwab_market_data_parameters_pricehistory_markets.txt): series -> (periodType,
#: period, frequencyType, frequency). Each request ends now (endDate; without it Schwab ends at the
#: previous business day's close), extended hours included. The 1-minute bars once per ET date
#: (the stream's CHART_EQUITY bars carry them on from there); the 5-, 15- and 30-minute bars each
#: time one of theirs completes in a session (BAR_MINUTES); two years of daily, weekly and monthly
#: candles, each as Schwab sends it, once per ET date and again after the regular close, for that
#: day's (ATR(14) needs 15 candles).
PRICE_HISTORY: dict[str, tuple[str, int | None, str, int]] = {
    "1m": ("day", 10, "minute", 1),
    "1m60": ("day", None, "minute", 1),
    "5m": ("day", 10, "minute", 5),
    "15m": ("day", 10, "minute", 15),
    "30m": ("day", 10, "minute", 30),
    "1d": ("year", 2, "daily", 1),
    "1w": ("year", 2, "weekly", 1),
    "1mo": ("year", 2, "monthly", 1),
    "5m365": ("day", None, "minute", 5),
    "5m365r": ("day", None, "minute", 5),
}
#: the minute series asked again as each of their bars completes, by the bar's minutes
BAR_MINUTES = {"5m": 5, "15m": 15, "30m": 30}
#: the series asked from a start date instead of a period, by calendar days back, the regular
#: session's bars only: 1-minute bars for the levels' hold rates
#: (calc.liquidity_value_engine.hold_counts). Schwab documents startDate for every frequency but
#: not how far back it answers minute bars; it answers 1-minute bars back about 48 days and 5-minute
#: bars about 260, whatever start is asked
HISTORY_DAYS_BACK = {"1m60": 90, "5m365": 365, "5m365r": 365}
#: the series asked from a start date with extended hours, the pre-market's bars among them: the
#: 5-minute bars as far back as Schwab answers, for the open-gap record (open_gap.py).
#: Its twin 5m365r, the regular session's bars alone, is Schwab's own mark of each past day's
#: session (its first bar the open), which /markets answers only 7 days back
EXTENDED_FROM_START = ("5m365",)
#: the one series asked of an index future (ChainSweep.fetch_futures): its 1-minute bars
FUTURES_SERIES = "1m"
#: the series asked once per ET date
DAILY_ONCE = ("1m", "1m60", "5m365", "5m365r")


def price_history_message(
    ticker: str, series: str, answer: dict[str, Any], fetched_ts: float
) -> tuple[str, PriceHistoryMessage]:
    """One series of a ticker's price history as its bus message.

    It is Schwab's whole answer as sent (its candles and every other field), recorded by the
    daemon's writer like every stream message.
    """
    return f"pricehistory.{ticker}.{series}", {
        "src": "schwab_pricehistory",
        "ticker": ticker,
        "history_series": series,
        "ts_recv": fetched_ts,
        "pricehistory": answer,
    }


#: Schwab answers GET /markets for a date as far as 7 days back ("Date cannot be more than 7 days
#: in the past.", its 400 for a date 8 days back; 1 day back answered 200)
MARKETS_DAYS_BACK = 7
#: the days after today whose sessions are asked too: with the market closed, the next regular
#: close is found by reading each date to it from Schwab's own answer, never taking one for
#: closed (calc.obligations.next_close), and a weekend's dates are no chain's expiry. A week,
#: as back: a closure longer than that has no next close held, and the page says so
MARKETS_DAYS_AHEAD = 7
#: Schwab answers GET /markets for a date as far as a year ahead ("Valid date range is from
#: currentdate to 1 year from today",
#: docs/schwab/schwab_market_data_parameters_pricehistory_markets.txt line 17; its 400 "Date
#: cannot be beyond 1 year from today."): a later expiry is not asked until it is within that,
#: and its sessions stay unknown. The year is the calendar's: the same date next year (from
#: 29 February, 1 March), so a span that holds a 29 February is 366 days.


def markets_last_day(today: date) -> date:
    """Return the last date Schwab answers GET /markets for on ET date `today`: a year from it."""
    return date(today.year + 1, today.month, 1) + timedelta(days=today.day - 1)


#: Schwab's answer for a date, asked once per ET date: its sessions (200), or why it has none
#: (400). Any other answer is asked again.
MARKETS_ANSWERED = (200, 400)


def markets_message(
    day: str, status: int, answer: dict[str, Any], fetched_ts: float
) -> tuple[str, MarketsMessage]:
    """Schwab's /markets answer for `day` as its bus message, as sent, with its status."""
    return f"markets.{day}", {
        "src": "schwab_markets",
        "market_date": day,
        "ts_recv": fetched_ts,
        "status_code": status,
        "market_hours": answer,
    }


def chain_answer_message(
    ticker: str, expiry: date, resp: Answer, fetched_ts: float
) -> tuple[str, ChainAnswerMessage]:
    """One expiry's /chains answer as its bus message: the body exactly as received, its status.

    Recorded by the daemon's writer (rest_chains_raw); no screen reads it.
    """
    return f"chainanswer.{ticker}", {
        "src": "schwab_chains",
        "ticker": ticker,
        "expiry": expiry.isoformat(),
        "ts_recv": fetched_ts,
        "status_code": resp.status_code,
        "chains": resp.text,
    }


def expirations_answer_message(
    ticker: str, resp: Answer, fetched_ts: float
) -> tuple[str, ExpirationsAnswerMessage]:
    """One /expirationchain answer as its bus message: the body exactly as received, its status.

    Recorded by the daemon's writer (rest_expirations_raw); no screen reads it.
    """
    return f"expirationsanswer.{ticker}", {
        "src": "schwab_expirations",
        "ticker": ticker,
        "ts_recv": fetched_ts,
        "status_code": resp.status_code,
        "expirationchain": resp.text,
    }


def quotes_answer_message(resp: Answer, fetched_ts: float) -> tuple[str, QuotesAnswerMessage]:
    """One /quotes answer as its bus message: the body exactly as received, its status.

    Recorded by the daemon's writer (rest_quotes_raw); the console takes the quotes from
    `optquotes`.
    """
    return "quotesanswer", {
        "src": "schwab_quotes",
        "ts_recv": fetched_ts,
        "status_code": resp.status_code,
        "quotes": resp.text,
    }


def funds_sent(answer: dict[str, Any]) -> tuple[list[Fund], dict[str, tuple[str, ...]]]:
    """Return (each listed fund of a /quotes answer as Schwab sent it, what the others lack).

    A fund's three fields are read as sent. One Schwab sent no number for a field of is no
    fund: it is in the second answer, by symbol, with Schwab's names of the fields that are
    no number. One Schwab left out, or sent without its fundamental or quote block, is in
    neither. Each is said in the log.
    """
    funds: list[Fund] = []
    lacking: dict[str, tuple[str, ...]] = {}
    for symbol in fund_symbols():
        entry = answer.get(symbol)
        if entry is None or "fundamental" not in entry or "quote" not in entry:
            log.warning("/quotes sent no fundamental and quote for fund %s", symbol)
            continue
        factor = schwab_number(entry["fundamental"].get("fundLeverageFactor"))
        shares = schwab_number(entry["fundamental"].get("sharesOutstanding"))
        close = schwab_number(entry["quote"].get("closePrice"))
        if factor is None or shares is None or close is None:
            sent = (
                ("fundLeverageFactor", factor),
                ("sharesOutstanding", shares),
                ("closePrice", close),
            )
            lacking[symbol] = tuple(name for name, value in sent if value is None)
            log.warning("/quotes sent fund %s without %s", symbol, ", ".join(lacking[symbol]))
            continue
        funds.append(Fund(symbol, factor, shares, close))
    return funds, lacking


def chain_failure_message(ticker: str, reason: str, ts: float) -> tuple[str, dict[str, Any]]:
    """Return a failed fetch as its one bus message: part 0 of 1, with Schwab's answer or error."""
    return f"chain.{ticker}", {
        "src": "schwab_chain",
        "ticker": ticker,
        "ts_recv": ts,
        "part": 0,
        "parts": 1,
        "failed": reason,
    }


#: Schwab's answers as the Recorder kept them, a start's read of them (ChainSweep.take_recorded):
#: a block's rows as one JSON array, each body's stored bytes as hex (db.each_stored_block)
RECORDED_EXPIRATIONS = (
    "SELECT json_group_array(json_array(ts_recv, ticker, status_code, hex(expirationchain))) "
    "FROM (SELECT ts_recv, ticker, status_code, expirationchain FROM rest_expirations_raw "
    "WHERE ts_recv >= ? AND ts_recv < ? ORDER BY ts_recv)"
)
RECORDED_CHAINS = (
    "SELECT json_group_array(json_array(expiry, status_code, hex(chains))) "
    "FROM (SELECT expiry, status_code, chains FROM rest_chains_raw "
    "WHERE ts_recv >= ? AND ts_recv < ? ORDER BY ts_recv)"
)
RECORDED_QUOTES = (
    "SELECT json_group_array(json_array(status_code, hex(quotes))) "
    "FROM (SELECT status_code, quotes FROM rest_quotes_raw "
    "WHERE ts_recv >= ? AND ts_recv < ? ORDER BY ts_recv)"
)
#: the seconds of the record a start reads a step: a day's expiration chains an hour a step, and
#: a minute of the others' answers (about 10 chains or 60 quotes requests, 2026-12-30)
EXPIRATIONS_BLOCK_SEC = 3600.0
ANSWERS_BLOCK_SEC = 60.0


@dataclass(eq=False)
class _Chain:
    """A ticker's chain from its first request until its last quote is in."""

    ticker: str
    chain_began_ts: float  # its first request
    underlying_by_expiry: dict[str, float | None] = field(
        default_factory=dict[str, float | None]
    )  # expiry -> Schwab's underlyingPrice in its answer
    chain_spot: float | None = None  # the chain's one spot: LAST_PRICE when complete
    chain_spot_ts: float | None = None  # that price's trade time
    contracts_by_expiry: dict[str, list[dict[str, Any]]] = field(
        default_factory=dict[str, list[dict[str, Any]]]
    )
    unquoted_symbols: set[str] = field(default_factory=set[str])  # contracts whose quote is not in
    # contracts Schwab's quotes named invalid
    invalid_symbols: set[str] = field(default_factory=set[str])
    pushed_count: int = 0  # contracts whose Greeks the stream pushed (LEVELONE_OPTIONS)
    asked_count: int = 0  # contracts asked for on /quotes for their Greeks
    # contracts Schwab sent with no symbol: no stream record or quote can be had for one
    unnamed_count: int = 0
    # expiry -> Schwab's /chains answer body, the text exactly as received
    chains_by_expiry: dict[str, str] = field(default_factory=dict[str, str])

    def contracts(self) -> list[dict[str, Any]]:
        return [ct for cts in self.contracts_by_expiry.values() for ct in cts]


@dataclass(frozen=True, eq=False)
class _Capture:
    """A chain handed to the Recorder as its window's close capture (ChainSweep._write_window)."""

    swept_chain: _Chain
    capture_slot: float  # the close it is the capture of (capture_slot)
    capture_before_ts: float | None  # the ticker's newest capture before this one claimed it
    stored_first: StoredFirst  # the Recorder's answer, told once it is committed


def _quotes_sent(answer: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (each symbol's quote of a /quotes answer as sent, the answer's `errors` entry)."""
    errors: dict[str, Any] = answer.pop("errors") if "errors" in answer else {}
    return {s: e["quote"] for s, e in answer.items()}, errors


#: a contract of a chain whose quote is not in, with its chain and its symbol (contract_symbol)
type _Queued = tuple[_Chain, dict[str, Any], str]
#: the daemon's Schwab client, built on each ask (capture.OneSchwabClient), on Feed's session
type _SchwabClient = Callable[[], FeedClient]


class ChainSweep:
    """The one fetcher of option chains.

    One thread on the daemon's one Schwab client, REQUESTS_AT_ONCE of its /chains and /quotes
    requests with Schwab at a time (each ticker's expiries; the queued quotes), in one rotation
    (sorted, a ticker a page has selected before each other one, `rotation`): every watchlist
    ticker (`watchlist`, which the daemon replaces on
    each add or removal: an added ticker is in the next rotation, a removed one is asked for no
    more). For each ticker and each chain, Schwab's expiration chain, then one chain request per
    expiry (strike_range=ALL), as Schwab says to break up a large chain (fetch_chain): an
    exchange may list a series, or an expiry, while the options trade. The chain's own Greeks
    (GREEK_FIELDS, rounded by Schwab) are never kept. A contract Schwab streams (its
    LEVELONE_OPTIONS record on the bus, `streamed`) with
    every Greek sent takes the stream's, each with its field's Schwab time (`greeksTime`,
    {field: ms}), and is not asked for again. Every other contract is asked for on the quotes
    endpoint, as many symbols to a request as its measured URL holds (quotes_batch) across
    tickers, and takes its quote as Schwab
    sent it (`quote`; its `greeksTime` is None). Each /quotes answer goes to the console at once
    with the time it was received (topic `optquotes`). A Greek Schwab does not send is absent
    (None).

    The price history (candles, fetch_price_history): each watchlist ticker's series of
    PRICE_HISTORY, each when it is due (series_due).

    The market's sessions (fetch_markets): Schwab's /markets answer for today, the
    MARKETS_DAYS_BACK days before it and the MARKETS_DAYS_AHEAD after it, and for each expiry
    date of the chains, each date asked once per ET date, whatever the number of tickers.

    A ticker's chain is asked for (chain_due) inside the option windows of Schwab's answer for
    today, pre-market included, to the last close (16:15 ET, when the options on the exchanges'
    4:15 p.m. list stop too),
    while that answer is not known yet, and once more after the newest close it has not been
    fetched since (its close values; a failed one again in the next pass); otherwise not, until
    the next session. A ticker whose expiration chain lists no option (or none asked yet) has
    its chain asked once per ET date, to learn whether options are listed. A chain is published
    to the console in parts (chain_messages) once all its quotes are in; a ticker whose request
    fails (an answer other than 200, or none) is published as failed with the reason, and the
    rotation goes on. The first chain of a ticker begun at or after its option close each day
    (capture_slot) is also written to the chain history, its close capture; a history
    write that fails is a write failure, never the chain's: the chain as delivered is handed to
    `failures` (the daemon's writer) to keep. A capture the writer does not commit within
    `capture_wait_sec` (CAPTURE_WAIT_SEC) is held here until it does (publish_held).
    """

    def __init__(
        self,
        db_path: Path | str,
        watchlist: list[str],
        publish: Callable[[str, BusMessage], object],
        clock: Callable[[], float] = time_et.now,
        *,
        failures: CaptureWriter,
        streamed: Callable[[str], LevelOneRecord | None],
        shown: Callable[[], list[str]] = list,
        read: ChainRead = read_chain,
        capture_wait_sec: float = CAPTURE_WAIT_SEC,
    ) -> None:
        self.db_path = db_path
        #: reads a delivered chain (chain_messages): the program gives one that takes its
        #: turn in the levels' pricing queue (capture.read_in_turn)
        self.read = read
        self.shown = shown  # the watchlist tickers a page has selected, read before each chain
        self.watchlist = list(watchlist)  # the daemon's list, replaced whole on each change
        self.publish = publish  # (topic, msg) -> None, safe from any thread
        self.clock = clock  # when a request begins, and when a chain is delivered
        self.failures = failures  # the daemon's writer: keeps a failed history write
        self.streamed = streamed  # option symbol -> its stream record on the bus, or None
        self.began: float | None = None  # this run's first rotation began: a chain since is ours
        self.round_sec: float | None = None
        #: why no chain is asked for and which of WAIT_CAUSES that is (waits), else None: one
        #: value, so the daemon's status never reads a reason beside another's cause
        self.wait: tuple[str, str] | None = None
        self._recorded_taken = False  # take_recorded is a start's one read of the record
        self._markets_day: dict[str, date] = {}  # market date -> the ET date Schwab answered it
        self._funds_day: date | None = None  # the ET date Schwab answered the leveraged funds
        self._optioned: set[str] = set()  # tickers Schwab has answered a chain for
        self._fetched: dict[str, float] = {}  # ticker -> when its newest delivered chain began
        # (ticker, series) -> when its newest answered request began
        self._candled: dict[tuple[str, str], float] = {}
        self._queue: list[_Queued] = []  # contracts whose quote is not asked for
        self._delivered: set[str] = set()  # the tickers this rotation delivered
        self._written: dict[str, float | None] = {}  # ticker -> its newest history capture
        self.capture_wait_sec = capture_wait_sec  # a capture's wait for its commit, then held
        self._held: list[_Capture] = []  # captures not committed in their wait, oldest first
        self._asking = ThreadPoolExecutor(REQUESTS_AT_ONCE, thread_name_prefix="asking")

    def work(self, schwab_client: _SchwabClient, stop: threading.Event) -> None:
        """Run the thread's life, until `stop`.

        On the daemon's client (`schwab_client()`), the market's sessions for today and the days
        before it, then a rotation of the watchlist tickers whose chain is due, with their due
        price history (the ticker on a page first: its own candles, then its chain, before the
        other tickers' candles), and the price history of those whose chain is not due, a
        ticker on a page before each other one; with none due, it looks again each second. With
        the watchlist empty, or no sign-in held (waits), it asks Schwab for nothing and looks
        again each second: a sign-in Schwab refused fails every request at once, and a round of
        them would only log each failure. Each pass first takes the Recorder's answers for the
        held captures (publish_held), which need no sign-in.
        """
        while not stop.is_set():
            self.publish_held()
            if not self.step(schwab_client, stop):
                stop.wait(1.0)

    def step(self, schwab_client: _SchwabClient, stop: threading.Event) -> bool:
        """One pass of `work`: whether it asked for any price history or chain."""
        if self.waits(schwab_client) is not None or not self.watchlist:
            return False
        today = et_date(self.clock())
        self.fetch_markets(
            schwab_client,
            [
                (today + timedelta(days=n)).isoformat()
                for n in range(-MARKETS_DAYS_BACK, MARKETS_DAYS_AHEAD + 1)
            ],
            stop,
        )
        if not self._recorded_taken:
            self._recorded_taken = True
            self.take_recorded(schwab_client, stop)
        now = datetime.fromtimestamp(self.clock(), ET)
        chains = [t for t in sorted(self.watchlist) if self.chain_due(t, now)]
        candles = {t: due for t in sorted(self.watchlist) if (due := self.candles_due(t, now))}
        asked = bool(chains or candles)
        if chains:
            self.rotation(schwab_client, chains, stop, candles)
        self.candles(schwab_client, candles, stop)  # of the tickers whose chain is not due
        self.fetch_funds(schwab_client, stop)  # last: no chain or candle waits for the funds
        self.fetch_futures(schwab_client, stop)
        return asked

    def take_recorded(self, schwab_client: _SchwabClient, stop: threading.Event) -> None:
        """At a start, deliver each ticker's newest chain of the day from Schwab's recorded answers.

        A round of the watchlist takes minutes, and until a ticker's turn its levels would be the
        last close's: 2.5 to 5.5 minutes after the start of 2026-12-30 11:11 CT, against 13 s to
        read all five tickers' back alone (AGENTS.md rule 6). The day's fetches are its expiration
        chains, each asked first (fetch_chain); the last one is left out, for the stop may have cut
        it. A ticker's newest other one is taken as its answers were: the listed expiries' /chains,
        received before the next fetch began, and the /quotes received by the end of that next one,
        which carries the rest of the quotes (send_quotes). A contract with no recorded quote (the
        stream had its Greeks) takes the stream's or is asked for, as in any chain. Its time is
        when it was asked for, so its age says how old it is; the round the levels are judged by
        (`round_sec`) is the record's own, from the oldest of these fetches to the last. A ticker
        on a page first. One whose fetch the record holds no whole chain of waits for the round.
        """
        now = self.clock()
        midnight = datetime.combine(et_date(now), datetime.min.time(), ET).timestamp()
        fetches = list(
            each_stored_block(
                self.db_path,
                "rest_expirations_raw",
                RECORDED_EXPIRATIONS,
                (midnight, now),
                EXPIRATIONS_BLOCK_SEC,
            )
        )
        starts = [*(began for began, *_ in fetches), now]
        # each ticker's newest but the last of all, with when it, the next and the one after began
        newest = {
            ticker: (status, listed, starts[i : i + 3])
            for i, (_began, ticker, status, listed) in enumerate(fetches[:-1])
        }
        taken: list[float] = []
        for ticker in dict.fromkeys([*self.shown(), *sorted(self.watchlist)]):
            if ticker not in newest or stop.is_set():
                continue
            status, listed, span = newest[ticker]
            try:
                if status == HTTPStatus.OK and self._recorded(ticker, listed, span):
                    taken.append(span[0])
                    self.send_quotes(schwab_client, stop, part_full=True)
            except Exception as e:  # logged: that ticker's chain comes with the round
                log.warning(
                    "recorded chain of %s not taken: %s: %s",
                    ticker,
                    type(e).__name__,
                    e,
                    exc_info=True,
                )
        if taken and len(taken) == len(self.watchlist):
            self.round_sec = fetches[-1][0] - min(taken)
        log.info(
            "recorded chains: %d of %d tickers taken in %.1f s",
            len(taken),
            len(self.watchlist),
            self.clock() - now,
        )

    def _recorded(self, ticker: str, listed: str, span: list[float]) -> bool:
        """Take `ticker`'s recorded fetch (take_recorded); whether the record held it whole.

        `listed`: its expiration chain, its stored bytes as hex. `span`: when it began, when the
        next fetch began, and when its quotes were all received.
        """
        began, then, quotes_to = span
        expirations = decode_json_blob(bytes.fromhex(listed))
        chain = _Chain(ticker, began)
        answers = {
            expiry: (status, chains)
            for expiry, status, chains in each_stored_block(
                self.db_path, "rest_chains_raw", RECORDED_CHAINS, (began, then), ANSWERS_BLOCK_SEC
            )
        }
        for expiry in listed_expiries(expirations, et_date(began)):
            status, chains = answers.get(expiry.isoformat(), (None, ""))
            if status != HTTPStatus.OK or self._take_expiry(
                chain, expiry, decode_text_blob(bytes.fromhex(chains))
            ):
                return False
        quoted: dict[str, Any] = {}
        for status, quotes in each_stored_block(
            self.db_path, "rest_quotes_raw", RECORDED_QUOTES, (began, quotes_to), ANSWERS_BLOCK_SEC
        ):
            if status == HTTPStatus.OK:
                quoted |= _quotes_sent(decode_json_blob(bytes.fromhex(quotes)))[0]
        self.take_greeks(chain, quoted)
        return True

    def fetch_futures(self, schwab_client: _SchwabClient, stop: threading.Event) -> None:
        """Fetch each index future's 1-minute price history, once per ET date (operator 2026-12-25).

        What a future normally trades in a session's last minutes is read from it
        (calc.obligations.closing_dollars), the size the leveraged funds' trade is said
        against. One request a future: the series FUTURES_SERIES of PRICE_HISTORY, asked as a
        watchlist ticker's is (series_due, fetch_price_history).
        """
        now = datetime.fromtimestamp(self.clock(), ET)
        for future in INDEX_FUTURES:
            if not stop.is_set() and self.series_due(future, FUTURES_SERIES, now):
                self.fetch_price_history(schwab_client, future, [FUTURES_SERIES])

    def waits(self, schwab_client: _SchwabClient) -> str | None:
        """Why the daemon holds no Schwab sign-in to ask with, kept as `waiting` for its status.

        Else None. Schwab having refused it (schwab_client.OneRefreshSession.refusal), its client
        not built (capture.OneSchwabClient: built again on each ask until a build succeeds), or
        its token file held by another program past the lock's wait; kept with which one it is
        (`wait`, WAIT_CAUSES). A build that fails, or a token file held, is logged once, until it
        passes.
        """
        try:
            refused = schwab_client().feed_session.refusal()
            self.wait = None if refused is None else (refused, SIGN_IN_REFUSED)
        except (ConnectionError, TimeoutError) as e:
            held = isinstance(e, TimeoutError) or isinstance(e.__cause__, TimeoutError)
            why = f"the daemon holds no Schwab sign-in to ask with ({e}){_WAIT_TODO[held]}"
            if why != self.waiting:
                log.warning(
                    "chain sweep waits for the daemon's Schwab client: %s", e, exc_info=True
                )
            self.wait = (why, TOKEN_FILE_HELD if held else SIGN_IN_NOT_BUILT)
        return self.waiting

    @property
    def waiting(self) -> str | None:
        """Why no chain is asked for (waits), else None."""
        return None if self.wait is None else self.wait[0]

    def candles_due(self, ticker: str, now: datetime) -> list[str]:
        """Return the series of `ticker`'s price history asked for at `now` (series_due)."""
        return [s for s in PRICE_HISTORY if self.series_due(ticker, s, now)]

    def series_due(self, ticker: str, series: str, now: datetime) -> bool:
        """Whether one series of `ticker`'s price history is asked for at `now`.

        Never answered yet: due. A minute series of BAR_MINUTES: once one of its bars has
        completed since it was asked, unless Schwab's sessions (time_et.session_label) were
        closed both then and now: the bar that ends a session is asked once after it, and a
        session not known (Schwab's /markets answer not held) is asked as an open one, as the
        chain is (chain_due). The daily, weekly and monthly
        candles: once per ET date, and once after today's regular window Schwab sent has ended.
        The 1-minute bars (DAILY_ONCE): once per ET date.
        """
        if (ticker, series) not in self._candled:
            return True
        asked = self._candled[(ticker, series)]
        if series in BAR_MINUTES:
            span = BAR_MINUTES[series] * 60
            in_session = (session_label(now), session_label(datetime.fromtimestamp(asked, ET))) != (
                CLOSED,
                CLOSED,
            )
            return now.timestamp() // span > asked // span and in_session
        if et_date(asked) < now.date():
            return True
        if series in DAILY_ONCE:
            return False
        today = session(now.date().isoformat())
        if today is None or not today.regular_hours:
            return False
        return asked < today.regular_hours[-1][1].timestamp() <= now.timestamp()

    def chain_due(self, ticker: str, now: datetime) -> bool:
        """Whether `ticker`'s chain is asked for at `now`.

        It is inside an option window Schwab sent
        (time_et.options_open), or today's session not known (Schwab's /markets answer
        for today not held), or closed with the newest close after the ticker's newest delivered
        chain began. A ticker with no chain answer yet (none asked, or no option listed) is asked
        once per ET date.
        """
        if ticker not in self._optioned:
            return ticker not in self._fetched or et_date(self._fetched[ticker]) < now.date()
        if options_open(now) is not False:
            return True
        closed = options_closed_at(now)
        return closed is not None and (
            ticker not in self._fetched or self._fetched[ticker] < closed.timestamp()
        )

    def fetch_markets(
        self, schwab_client: _SchwabClient, days: list[str], stop: threading.Event
    ) -> None:
        """Schwab's GET /markets?markets=equity,option answer for each of `days` (YYYY-MM-DD).

        Each day not answered on this ET date and inside the year Schwab answers
        (markets_last_day), one request each, sent again while Schwab answers 429
        (asked_again_if_refused): a 200 is that date's sessions from here on
        (time_et.record_markets), and every answer is published as sent (markets_message), for
        the daemon's writer to record and the console to take. An answer not in MARKETS_ANSWERED
        (log_request has it), or none, is asked again the next time.
        """
        today = et_date(self.clock())
        for day in days:
            if self._markets_day.get(day) == today:
                continue
            if date.fromisoformat(day) > markets_last_day(today):
                continue
            try:
                resp = asked_again_if_refused(
                    partial(get_market_hours, schwab_client(), date.fromisoformat(day)), stop
                )
                answer = resp.json()
            except Exception as e:  # that date's answer is the failure; it is asked again
                log.warning(
                    "market hours for %s failed: %s: %s", day, type(e).__name__, e, exc_info=True
                )
                continue
            if resp.status_code == HTTPStatus.OK:
                record_markets(answer)
            if resp.status_code in MARKETS_ANSWERED:
                self._markets_day[day] = today
            self.publish(*markets_message(day, resp.status_code, answer, self.clock()))

    def fetch_funds(self, schwab_client: _SchwabClient, stop: threading.Event) -> None:
        """Schwab's /quotes answer for the leveraged funds, once each ET date.

        One request for every listed fund (calc.leveraged_funds.fund_symbols), its quote and
        fundamental fields, sent again while Schwab answers 429: the answer is published as
        sent for the daemon's writer (quotes_answer_message) and, a 200, to the console (topic
        `fundquotes`). Any other answer, or none, is asked again the next time.
        """
        today = et_date(self.clock())
        if self._funds_day == today:
            return
        try:
            resp = asked_again_if_refused(
                partial(get_fund_quotes, schwab_client(), fund_symbols()), stop
            )
            self.publish(*quotes_answer_message(resp, self.clock()))
            if resp.status_code != HTTPStatus.OK:
                return
            answer = resp.json()
        except Exception as e:  # the answer is the failure; it is asked again
            log.warning("leveraged fund quotes failed: %s: %s", type(e).__name__, e, exc_info=True)
            return
        self._funds_day = today
        funds, lacking = funds_sent(answer)
        self.publish(
            "fundquotes",
            {
                "src": "schwab_fund_quotes",
                "ts_recv": self.clock(),
                "funds": funds,
                "lacking": lacking,
            },
        )

    def rotation(
        self,
        schwab_client: _SchwabClient,
        tickers: list[str],
        stop: threading.Event,
        candles: dict[str, list[str]] | None = None,
    ) -> set[str]:
        """Each ticker's chain in turn, a ticker on a page before each other one.

        The due price history (`candles`, taken from it as asked): a ticker on a page has its
        own just before its chain, so its levels do not wait for another's candles; every other
        ticker's is asked before the first other chain (the price-built levels wait for it, a
        rotation takes minutes).

        Before each ticker's chain, the chain of every ticker a page has selected (`shown`, read
        then: the ticker on the screen first, AGENTS.md rule 7) with all its quotes, so it is
        delivered before the next ticker is asked for; never the same ticker twice in a row. A
        chain is asked for only while it is due (chain_due), so one delivered after the close is
        not asked again. One removed from the watchlist since the rotation began is not asked
        for; the other queued quotes asked for whenever a full request's worth is waiting and
        the rest at the end; the tickers delivered. Its time is the round's (`round_sec`) only
        when it asked for every watchlist ticker's chain, none passed over as no longer due:
        the console judges a ticker's chain overdue by the round, and a round of a few tickers
        is shorter than the watchlist's. Before each
        ticker, the Recorder's answers for the held captures (publish_held): a round after the
        close takes minutes, and a capture the Recorder commits during it reaches the console
        then.
        """
        started = self.clock()
        if self.began is None:
            self.began = started
        self._delivered = set()
        sought: set[str] = set()
        last = None
        for ticker in tickers:
            self.publish_held()
            shown = self.shown()
            for asked in (*shown, ticker):
                if stop.is_set() or asked == last or asked not in self.watchlist:
                    continue
                if not self.chain_due(asked, datetime.fromtimestamp(self.clock(), ET)):
                    continue
                if candles:
                    mine = [asked] if asked in shown else list(candles)
                    due = {t: candles.pop(t) for t in mine if t in candles}
                    self.candles(schwab_client, due, stop)
                self.fetch_chain(schwab_client, asked, stop)
                sought.add(asked)
                last = asked
                self.send_quotes(schwab_client, stop, part_full=asked in shown)
        self.send_quotes(schwab_client, stop, part_full=True)
        took = self.clock() - started
        if set(self.watchlist) <= sought:
            self.round_sec = took
        log.info(
            "chain rotation: %d of %d tickers delivered in %.0f s",
            len(self._delivered),
            len(tickers),
            took,
        )
        return self._delivered

    def candles(
        self, schwab_client: _SchwabClient, due: dict[str, list[str]], stop: threading.Event
    ) -> None:
        """Each ticker's due series of its price history (`due`), ticker by ticker.

        A ticker a page has selected (`shown`, read before each ticker: the ticker on the screen
        first, AGENTS.md rule 7) has its own next, the others in `due`'s order. One removed from
        the watchlist meanwhile is not asked for.
        """
        while due and not stop.is_set():
            ticker = next((t for t in self.shown() if t in due), next(iter(due)))
            series = due.pop(ticker)
            if ticker in self.watchlist:
                self.fetch_price_history(schwab_client, ticker, series)

    def fetch_price_history(
        self, schwab_client: _SchwabClient, ticker: str, due: list[str]
    ) -> None:
        """Fetch the `due` series of `ticker`'s price history (PRICE_HISTORY).

        Each is published as Schwab sent its candles; one Schwab does not answer 200 is not
        published (log_request has the answer) and is asked again the next time (series_due).
        """
        for series in due:
            now = self.clock()
            end = datetime.fromtimestamp(now, UTC)
            start = (
                end - timedelta(days=HISTORY_DAYS_BACK[series])
                if series in HISTORY_DAYS_BACK
                else None
            )
            try:
                resp = get_price_history(
                    schwab_client(),
                    ticker,
                    PRICE_HISTORY[series],
                    end,
                    start,
                    extended=start is None or series in EXTENDED_FROM_START,
                )
                if resp.status_code != HTTPStatus.OK:
                    continue
                answer = resp.json()
            except Exception as e:  # that series' answer is the failure; the next series is asked
                log.warning(
                    "price history %s %s failed: %s: %s",
                    ticker,
                    series,
                    type(e).__name__,
                    e,
                    exc_info=True,
                )
                continue
            self.publish(*price_history_message(ticker, series, answer, self.clock()))
            self._candled[(ticker, series)] = now

    def fetch_chain(self, schwab_client: _SchwabClient, ticker: str, stop: threading.Event) -> None:
        """Fetch `ticker`'s chain, every expiry.

        Each contract's Greeks from the stream, or the contract queued for its quote; delivered
        at once when none is queued. A stop asked between two
        expiries ends it there: no expiry more is asked for, and the part fetched is not a chain.

        Every chain asks Schwab's expiration chain again, then its /chains answers: the listed
        contracts, their terms and open interest. The list can change inside a session, an
        exchange adding series during it (docs/SOURCES.md, sec-34-60365, cboe-rules-4-5-4-7), so
        a series listed at 11:00 is in the next chain; the open interest Schwab sends is the prior
        trading day's (docs/schwab/schwab_support_emails_2026_10_12.txt, item 5), the same figure
        each time.
        """
        chain = _Chain(ticker, self.clock())
        try:
            client = schwab_client()
            today = et_date(chain.chain_began_ts)
            listed, resp = option_expiries(client, ticker, today)
            self.publish(*expirations_answer_message(ticker, resp, self.clock()))
            if listed is None:
                return self.fail([chain], f"expiration chain returned HTTP {resp.status_code}")
            self.fetch_markets(schwab_client, [expiry.isoformat() for expiry in listed], stop)
            # REQUESTS_AT_ONCE expiries asked together, their answers taken in expiry order
            answers = list(
                self._asking.map(partial(self.ask_expiry, client, ticker, stop=stop), listed)
            )
            for expiry, resp in zip(listed, answers, strict=True):
                if resp is None:
                    return None
                self.publish(*chain_answer_message(ticker, expiry, resp, self.clock()))
                if resp.status_code != HTTPStatus.OK:
                    return self.fail(
                        [chain], f"chain for {expiry} returned HTTP {resp.status_code}"
                    )
                marked = self._take_expiry(chain, expiry, resp.text)
                if marked:
                    return self.fail([chain], marked)
        except Exception as e:  # that ticker's answer is the failure; the rotation goes on
            log.warning("chain %s failed: %s: %s", ticker, type(e).__name__, e, exc_info=True)
            return self.fail([chain], f"{type(e).__name__}: {e}")
        return self.take_greeks(chain, {})

    def _take_expiry(self, chain: _Chain, expiry: date, chains: str) -> str | None:
        """Take one expiry's /chains answer (`chains`, the text as received) into `chain`.

        None, or why it is refused: Schwab's own marks on it (CHAIN_MARKS), or a count of
        contracts (its numberOfContracts) that is not the contracts in it: the two were equal in
        each of 1,101 answers of 2026-12-28 to 12-30.
        """
        payload = json.loads(chains)
        marked = [said for mark, said in CHAIN_MARKS.items() if payload.get(mark) is True]
        if marked:
            return f"Schwab marks the chain for {expiry} {' and '.join(marked)}"
        contracts = flatten_chain_contracts(payload)
        counted = payload.get("numberOfContracts")
        if schwab_number(counted) not in {None, len(contracts)}:
            return f"Schwab counts {counted} contracts for {expiry} and sent {len(contracts)}"
        self._optioned.add(chain.ticker)
        of = expiry.isoformat()
        chain.underlying_by_expiry[of] = schwab_number(payload.get("underlyingPrice"))
        chain.contracts_by_expiry[of] = contracts
        chain.chains_by_expiry[of] = chains
        return None

    @staticmethod
    def ask_quotes(
        schwab_client: _SchwabClient, symbols: list[str], stop: threading.Event
    ) -> Answer:
        """One /quotes answer for `symbols` (send_quotes), the client built on the asking thread."""
        return asked_again_if_refused(partial(safe_get_quotes, schwab_client(), symbols), stop)

    @staticmethod
    def ask_expiry(
        client: Client, ticker: str, expiry: date, stop: threading.Event
    ) -> Answer | None:
        """One expiry's /chains answer (fetch_chain); None when a stop came before it was asked."""
        if stop.is_set():
            return None
        return asked_again_if_refused(
            partial(
                safe_get_chain, client, ticker, strike_range="ALL", from_date=expiry, to_date=expiry
            ),
            stop,
        )

    def take_greeks(self, chain: _Chain, recorded: Mapping[str, Any]) -> None:
        """Each contract of a fetched chain takes its Greeks from the stream, or queues for them.

        A contract Schwab streams takes each Greek the stream has sent a value for, with that
        field's Schwab time (`greeksTime`), and the stream's bid, ask and volume as the stream
        holds them now (`streamed`), so the chain as delivered and as stored carries a streamed
        contract's quote as it carries a quoted one's. A contract with any Greek the stream has
        given no value is queued for its quote, which gives those Greeks alone
        (option_contract.read_contract); the chain is delivered at once when none is queued.
        /chains' own volume stays until the stream's or the quote's replaces it. A contract Schwab
        sent with no symbol can be neither streamed nor asked for: it stays in the chain with
        /chains' values, its Greeks absent, counted (`unnamed`) and said when the chain is
        delivered. `recorded`: the quotes the record holds by symbol (a start's, take_recorded),
        each its contract's, which is then not asked for.
        """
        for ct in chain.contracts():
            symbol = contract_symbol(ct)
            entry = None if symbol is None else self.streamed(symbol)
            sent = streamed_record(entry)
            greeks = streamed_greek_set(sent.greeks_sent)
            ct.update(dict.fromkeys(GREEK_FIELDS))  # the chain's own, rounded, are never kept
            ct.update(greeks)
            ct["greeksTime"] = (
                {g: entry[1]["field_ts"][g.upper()][0] for g in greeks}
                if entry is not None and greeks
                else None
            )
            if entry is not None:
                ct["streamed_quote"] = streamed_quote(sent)
            if len(greeks) == len(GREEK_FIELDS):
                chain.pushed_count += 1
            elif symbol is None:
                chain.unnamed_count += 1
            elif symbol in recorded:
                ct["quote"] = recorded[symbol]
            else:
                chain.unquoted_symbols.add(symbol)
                chain.asked_count += 1
                self._queue.append((chain, ct, symbol))
        if not chain.unquoted_symbols:
            self.deliver(chain)

    def send_quotes(
        self, schwab_client: _SchwabClient, stop: threading.Event, *, part_full: bool
    ) -> None:
        """Ask for the queued contracts' quotes, REQUESTS_AT_ONCE requests with Schwab at a time.

        Each request is for as many contracts as its URL holds within the measured limit
        (quotes_batch), and the answers are taken in the order asked (take_quotes). As one
        answer is taken the next request is sent, so REQUESTS_AT_ONCE stay with Schwab while
        contracts wait: none of them waits for the others' answers to be read. With `part_full`
        every queued contract is asked for, the last request part-full (after a ticker a page
        shows, and at a rotation's end); without it only full requests, the rest asked with the
        next chain's. A stop sends no request more, and the answers already asked for are taken.
        """
        asked: deque[tuple[list[_Queued], Future[Answer]]] = deque()
        while True:
            self._queue = [
                queued for queued in self._queue if queued[0].ticker in self.watchlist
            ]  # removed: not asked
            while len(asked) < REQUESTS_AT_ONCE and self._queue and not stop.is_set():
                fits = quotes_batch(symbol for _chain, _ct, symbol in self._queue)
                if fits == len(self._queue) and not part_full:
                    break  # not a full request: asked with the next chain's
                batch, self._queue = self._queue[:fits], self._queue[fits:]
                symbols = [symbol for _chain, _ct, symbol in batch]
                ask = self._asking.submit(self.ask_quotes, schwab_client, symbols, stop)
                asked.append((batch, ask))
            if not asked:
                return
            self.take_quotes(*asked.popleft())

    def take_quotes(self, batch: list[_Queued], ask: Future[Answer]) -> None:
        """Take Schwab's answer to one quotes request (`ask`) for the contracts of `batch`.

        They take their quote's Greeks; each chain it completes is delivered. A request that
        fails fails every ticker in it. Schwab's answer carries a quote per symbol it knows and,
        beside them, an `errors` entry naming the symbols it does not (`invalidSymbols`;
        measured: 8 SPY contracts its own chain lists, every one never quoted or traded): those
        contracts get no Greeks, logged once with their count, and the rest of the request is
        delivered.
        """
        chains = list({id(chain): chain for chain, _ct, _symbol in batch}.values())
        try:
            resp = ask.result()
            self.publish(*quotes_answer_message(resp, self.clock()))
            if resp.status_code != HTTPStatus.OK:
                self.fail(
                    chains, f"quotes for {len(batch)} contracts returned HTTP {resp.status_code}"
                )
                return
            quoted, errors = _quotes_sent(resp.json())
            named: set[str] = set(errors["invalidSymbols"]) if "invalidSymbols" in errors else set()
            # Schwab's quote per symbol as sent, to the console at once with its receive time
            self.publish(
                "optquotes", {"src": "schwab_quotes", "ts_recv": self.clock(), "answer": quoted}
            )
        except Exception as e:  # those tickers' answer is the failure; the rotation goes on
            log.warning(
                "quotes for %d contracts failed: %s: %s",
                len(batch),
                type(e).__name__,
                e,
                exc_info=True,
            )
            self.fail(chains, f"{type(e).__name__}: {e}")
            return
        if errors:
            log.warning(
                "quotes for %d contracts: Schwab named %d invalid, which have no Greeks: %s",
                len(batch),
                len(named),
                json.dumps(errors),
            )
        for chain, ct, symbol in batch:
            quote = quoted.get(symbol)
            if quote is not None:
                # Schwab's /quotes answer for the contract, as sent: its values are read from it
                ct["quote"] = quote
            elif symbol in named:
                chain.invalid_symbols.add(symbol)
            chain.unquoted_symbols.discard(symbol)
        for chain in chains:
            if not chain.unquoted_symbols:
                self.deliver(chain)

    def fail(self, chains: list[_Chain], reason: str) -> None:
        """Each chain's ticker is published as failed with `reason`; its contracts leave the queue.

        The log has the cause already: Schwab's answer (schwab_client.log_request) or the error.
        """
        now = self.clock()
        self._queue = [queued for queued in self._queue if queued[0] not in chains]
        for chain in chains:
            self.publish(*chain_failure_message(chain.ticker, reason, now))

    def deliver(self, chain: _Chain) -> None:
        """Deliver the chain to the chain history when it is the window's first, then the console.

        Ordered so a read on its arrival finds that capture, both carrying the time the chain
        began (its as-of everywhere: a chain begun before the close is not the close values,
        whenever it is delivered) and its one spot: Schwab's LAST_PRICE with its trade time, as the
        daemon's price row holds it now that the chain is complete.
        """
        now = self.clock()
        row: PriceRow = price_row(chain.ticker, now)
        traded = row["TRADE_TIME_MILLIS"]
        if row["LAST_PRICE"] is not None:  # a trade time without its price is no spot
            chain.chain_spot = row["LAST_PRICE"]
            chain.chain_spot_ts = None if traded is None else traded / 1000.0
        contracts = chain.contracts()
        captured = False  # a chain whose history is not stored is no capture
        try:
            captured = self._write_history(chain)
        except Exception as e:  # the chain still goes to the console; the failure is kept and shown
            log.warning(
                "chain history for %s not written, kept as delivered: %s: %s",
                chain.ticker,
                type(e).__name__,
                e,
                exc_info=True,
            )
            self.failures.keep_failure(
                f"chain_history.{chain.ticker}",
                {
                    "chain_began_ts": chain.chain_began_ts,
                    "underlying_by_expiry": chain.underlying_by_expiry,
                    "chain_spot": chain.chain_spot,
                    "chain_spot_ts": chain.chain_spot_ts,
                    "contracts": contracts,
                },
                e,
                now,
            )
        for topic, msg in chain_messages(
            chain.ticker,
            contracts,
            chain.chain_began_ts,
            chain.chain_spot,
            chain.chain_spot_ts,
            captured,
            self.read,
        ):
            self.publish(topic, msg)
        self._delivered.add(chain.ticker)
        self._fetched[chain.ticker] = chain.chain_began_ts
        log.info(
            "CHAIN %s: %d contracts in %d expiries | Greeks: %d "
            "pushed by LEVELONE_OPTIONS, %d requested on /quotes, %d Schwab named invalid | "
            "%.1f s from the first request",
            chain.ticker,
            len(contracts),
            len(chain.contracts_by_expiry),
            chain.pushed_count,
            chain.asked_count,
            len(chain.invalid_symbols),
            now - chain.chain_began_ts,
        )
        missing = sum(
            1
            for ct in contracts
            if "quote" not in ct
            and ct["greeksTime"] is None
            and contract_symbol(ct) is not None
            and contract_symbol(ct) not in chain.invalid_symbols
        )
        if missing:
            log.warning(
                "quotes for %s: no quote came back for %d of %d contracts; their Greeks are absent",
                chain.ticker,
                missing,
                len(contracts),
            )
        if chain.unnamed_count:
            log.warning(
                "chain %s: %d of %d contracts came with no symbol, so neither the stream nor "
                "/quotes can give their Greeks; they are absent",
                chain.ticker,
                chain.unnamed_count,
                len(contracts),
            )

    def _write_history(self, chain: _Chain) -> bool:
        """Write the chain history; whether the chain was stored as its day's close capture.

        A chain begun at or after the ticker's option close, the first one that day for this
        ticker (a chain begun before the close is not the close capture, whenever it ends), one
        row per expiry with the underlying price of that expiry's answer, at the time the chain
        began, every row in one transaction. Stored when at least one of its expiries' rows was
        written.
        """
        slot = capture_slot(chain.chain_began_ts, chain.ticker)
        return slot is not None and self._write_window(chain, slot)

    def _write_window(self, chain: _Chain, slot: float) -> bool:
        """Store the chain as window `slot`'s capture if it is the window's first for its ticker.

        Whether it was stored (_write_history): committed within `capture_wait_sec`. One not
        committed by then is held, logged, until the Recorder answers (publish_held).
        """
        ticker = chain.ticker
        if ticker not in self._written:
            self._written[ticker] = capture_store.newest_ts(self.db_path, ticker)
        before = self._written[ticker]
        if before is not None and before >= slot:
            return False
        self._written[ticker] = slot  # claim the window for this ticker
        capture = capture_message(
            ticker,
            chain.chain_began_ts,
            (chain.chain_spot, chain.chain_spot_ts),
            [
                {
                    "expiry": expiry,
                    "underlyingPrice": chain.underlying_by_expiry[expiry],
                    "expiry_contracts": cts,
                    "chains": chain.chains_by_expiry.get(expiry),  # absent: not recorded
                }
                for expiry, cts in chain.contracts_by_expiry.items()
            ],
        )
        handed = _Capture(chain, slot, before, self.failures.store_capture(capture))
        outcome = self._settled(handed, self.capture_wait_sec)
        if outcome == CAPTURE_HELD:
            log.warning(
                "close capture of %s for the close at %s not committed by the Recorder in %g s: "
                "held until it is, its chain going to the console as no capture meanwhile",
                ticker,
                ct_label(slot),
                self.capture_wait_sec,
            )
            self._held.append(handed)
        return outcome == CAPTURE_STORED

    def _settled(self, handed: _Capture, wait_sec: float) -> str:
        """Return the Recorder's answer for a capture, waiting up to `wait_sec` (outcome).

        One refused (none of its rows written) gives its window back while the window is still
        its own, so the window's next chain, if any, tries again.
        """
        outcome = handed.stored_first.outcome(wait_sec)
        ticker = handed.swept_chain.ticker
        if outcome == CAPTURE_REFUSED and self._written[ticker] == handed.capture_slot:
            self._written[ticker] = handed.capture_before_ts
        return outcome

    def publish_held(self) -> None:
        """Take the Recorder's answer for each held capture; one still unanswered stays held.

        One committed is published again, the same chain as its window's capture
        (chain_messages, captured), so the console keeps it as it keeps one committed in its
        wait (server._on_chain); one refused gives its window back (_settled). Each is logged.
        """
        for handed in list(self._held):
            outcome = self._settled(handed, 0.0)
            if outcome == CAPTURE_HELD:
                continue
            self._held.remove(handed)
            chain = handed.swept_chain
            if outcome == CAPTURE_REFUSED:
                log.warning(
                    "close capture of %s for the close at %s refused by the Recorder after its "
                    "wait, none of its rows written: the window's next chain, if any, tries again",
                    chain.ticker,
                    ct_label(handed.capture_slot),
                )
                continue
            log.warning(
                "close capture of %s for the close at %s committed by the Recorder %.0f s after "
                "its chain began: published to the console as the day's capture",
                chain.ticker,
                ct_label(handed.capture_slot),
                self.clock() - chain.chain_began_ts,
            )
            for topic, msg in chain_messages(
                chain.ticker,
                chain.contracts(),
                chain.chain_began_ts,
                chain.chain_spot,
                chain.chain_spot_ts,
                True,
                self.read,
            ):
                self.publish(topic, msg)
