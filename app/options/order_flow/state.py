"""The live order flow state, in memory, from Schwab's stream.

Keeps recent book snapshots and tape prints, and each option contract's look-back record of the
day (checkpointed once a minute, restored at a start); each symbol's top of book, Greeks and
volume are its record's on the daemon's bus, read once when the record changed
(stream_spine.streamed_record), never kept here.
Feeds OrderFlowEngine (its books, imbalances and the cumulative delta of the prints).
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import math
import threading
from array import array
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import astuple
from datetime import date
from typing import Any

import numpy as np

from app.options.order_flow import history
from calc.l1_trade_observation import (
    PRINT_FIELDS,
    KeptPrint,
    TradePrint,
    extract_vendor_print,
    is_adjacent_restatement,
    quote_in_force,
)
from calc.level_read import (
    AWAY_TOLERANCES,
    CONTESTED,
    LEVEL_GRID,
    READ_VERSION,
    STEP_SEC,
    USUAL_SEC,
    LevelNow,
    LevelRead,
    ReadChange,
    ReadFollowed,
    Seen,
    followed,
    fresh,
    levels_within,
    on_grid,
    seen_at,
    settled,
    step,
    tolerance,
)
from calc.leveraged_funds import Fund
from calc.matrix_report import NO_TRADES, DayTrades
from calc.option_window import (
    MOVES,
    MOVES_SQUARED,
    MOVES_SUM,
    TOTALS,
    LookBack,
    StepQuotes,
    step_totals,
)
from calc.order_flow import Book
from calc.quote_flow import (
    NOW_WINDOW_SEC,
    FlowInterval,
    QuoteStep,
    flow_dollars,
    imbalance_now,
    interval_at,
    interval_with,
    middle,
    no_order,
    quote_step,
)
from instrument_identity import ticker_storage_key
from json_blob_codec import decode_headed_blob
from option_contract import (
    NO_TOP,
    QUOTE_FIELDS,
    QUOTE_TIMES,
    QuoteValues,
    Received,
    Streamed,
    StreamedTop,
    newest_time,
    quote_values,
)
from stream_spine import (
    NOT_STREAMED,
    LevelOneRecord,
    LevelOneVersion,
    LevelReadChangeMessage,
    LookBackCheckpoint,
    brought,
    held_key,
    look_back_seed,
    quotes_at_trade,
    read_book,
    seeded,
    streamed_record,
    topic_key,
    whole_seed,
)
from time_et import et_date

#: the seconds between the stocks' state kept whole with a look-back checkpoint
#: (OrderFlowState.checkpoint): a start replays that long of their recorded quotes at most,
#: and those of the time the program was stopped
STOCKS_KEPT_SEC = 300.0
# Limits to prevent unbounded growth
MAX_TAPE_PRINTS = 500
#: the fields a contract's look-back record takes: a message bringing neither only marks its minute
_LOOK_FIELDS = ("TOTAL_VOLUME", "VOLATILITY")
#: the services whose versions a start holds while it replays the day's record of them (hold): a
#: stock's quote steps and an option contract's look-back record, each taken after its own replay
HELD_SERVICES = ("LEVELONE_EQUITIES", "LEVELONE_OPTIONS")

log = logging.getLogger(__name__)


def _held(value: float | None) -> float:
    return math.nan if value is None else value


def _value(held: float) -> float | None:
    return None if math.isnan(held) else held


#: a contract's quote and its stock's price at its last version that brought a trade (_mark)
type Mark = tuple[float | None, float | None, float | None, float | None, float | None]


def _mark(now: StreamedTop, underlying: float | None) -> Mark:
    """Return a trade's version as the next one's step is read against: its quote and the stock."""
    return (now.BID_PRICE, now.ASK_PRICE, now.BID_SIZE, now.ASK_SIZE, underlying)


def _step_quotes(mark: Mark | None, now: StreamedTop, totals: list[float]) -> StepQuotes | None:
    """Return a contract's quote over a volume step: at its trade before this one, and now.

    `mark`: its quote and the stock's price at its last version that brought a trade (_mark),
    None with none this day; `now`: this version's quote as it stood when its trade came
    (stream_spine.quotes_at_trade); with the contract's record of its moves before this step
    (`totals`, by calc.option_window.TOTALS). From one trade's version to the next, each handed
    over on its own, so a console that fell behind and a start's replay read the same steps.
    """
    if mark is None:
        return None
    bid, ask, bid_size, ask_size, underlying_before = mark
    return StepQuotes(
        top_before=StreamedTop(BID_PRICE=bid, ASK_PRICE=ask, BID_SIZE=bid_size, ASK_SIZE=ask_size),
        underlying_before=underlying_before,
        top=now,
        moves=totals[MOVES],
        moves_sum=totals[MOVES_SUM],
        moves_squared=totals[MOVES_SQUARED],
    )


class _Record:
    """One contract's look-back record of one ET market day (OrderFlowState.look_back).

    At the first message of each minute: the minute, and the contract's volume, volatility and
    running totals (calc.option_window.TOTALS) in force at its start, before that message; and
    the newest of each. A value not yet received is NaN in the arrays, None outside them.
    """

    __slots__ = (
        "day",
        "iv",
        "iv_at",
        "mark",
        "minute",
        "minutes",
        "totals",
        "totals_at",
        "volume",
        "volume_at",
        "written",
    )

    def __init__(self, day: str) -> None:
        self.day = day
        self.minutes = array("q")
        self.volume_at = array("d")
        self.iv_at = array("d")
        self.totals_at = [array("d") for _ in TOTALS]
        self.minute = -1
        #: its quote and stock price at its last version that brought a trade (_mark)
        self.mark: Mark | None = None
        self.volume: float | None = None
        self.iv: float | None = None
        self.totals = [0.0] * len(TOTALS)
        #: how many of its minutes a checkpoint holds (OrderFlowState.checkpoint)
        self.written = 0

    def take(self, minute: int, volume: float | None, iv: float | None, adds: list[float]) -> None:
        """Take one message's values at `minute`: a new minute keeps the values before it.

        A message Schwab sent in an earlier minute than one taken is taken in the minute held.
        """
        if minute > self.minute:
            self.minutes.append(minute)
            self.volume_at.append(_held(self.volume))
            self.iv_at.append(_held(self.iv))
            for held, total in zip(self.totals_at, self.totals, strict=True):
                held.append(total)
            self.minute = minute
        for k, add in enumerate(adds):
            self.totals[k] += add
        if volume is not None:
            self.volume = volume
        if iv is not None:
            self.iv = iv

    def look_back(self, start: int) -> LookBack | None:
        """Return the record over the window from minute `start` to now.

        None when the record began at or after `start` (its values then are not known). The values
        in force at `start` are those at the first minute recorded from it on, no message having
        come between; with none, they are the newest.
        """
        if not self.minutes or self.minutes[0] >= start:
            return None
        j = bisect_left(self.minutes, start)
        if j == len(self.minutes):
            volume, iv, totals = self.volume, self.iv, list(self.totals)
        else:
            volume, iv = _value(self.volume_at[j]), _value(self.iv_at[j])
            totals = [held[j] for held in self.totals_at]
        return LookBack(
            volume_ends=(volume, self.volume),
            iv_ends=(iv, self.iv),
            window_totals=tuple(now - then for now, then in zip(self.totals, totals, strict=True)),
        )


#: a contract's newest values as a checkpoint's columns hold them, a row each: its volume and
#: volatility, its running totals, then whether it has a mark and the mark's five values
MARK_WIDTH = 6
NEWEST_WIDTH = 2 + len(TOTALS) + MARK_WIDTH


def _columns(records: Mapping[str, _Record]) -> dict[str, Any]:
    """Return what a checkpoint keeps of `records`, the contracts changed since the last one.

    As columns, so a start reads a day of checkpoints in bulk (_restored). `symbols` in order
    and each one's `days` entry; `totals`, the count of running totals a contract keeps; and
    `values`, base64 of the bytes of these arrays one after another, 8 bytes a value in this
    computer's byte order. A value each contract: the count of minutes it adds, and its newest
    minute. Then every added minute, the contracts in order. Then a row each contract
    (NEWEST_WIDTH): its newest volume and volatility, its running totals, 1 and its mark's five
    values. Then a column of each added minute's volume, of its volatility and of each running
    total, in force at the minute's start. A value not known is NaN. Each record's minutes are
    counted as written (_Record.written).
    """
    symbols = list(records)
    counts, minute, minutes, newest = array("q"), array("q"), array("q"), array("d")
    at = [array("d") for _ in range(2 + len(TOTALS))]
    for r in records.values():
        w = r.written
        r.written = len(r.minutes)
        counts.append(r.written - w)
        minute.append(r.minute)
        minutes.extend(r.minutes[w:])
        mark = (math.nan,) * MARK_WIDTH if r.mark is None else (1.0, *map(_held, r.mark))
        newest.extend((_held(r.volume), _held(r.iv), *r.totals, *mark))
        for held, column in zip(at, (r.volume_at, r.iv_at, *r.totals_at), strict=True):
            held.extend(column[w:])
    values = b"".join(a.tobytes() for a in (counts, minute, minutes, newest, *at))
    return {
        "symbols": symbols,
        "days": [r.day for r in records.values()],
        "totals": len(TOTALS),
        "values": base64.b64encode(values).decode("ascii"),
    }


type Ints = np.ndarray[tuple[int, ...], np.dtype[np.int64]]
type Floats = np.ndarray[tuple[int, ...], np.dtype[np.float64]]


#: a checkpoint's columns read back (_columns): its contracts and each one's day, each contract's
#: count of kept minutes and its newest minute, the kept minutes, each contract's row of newest
#: values, and a column of each value at each kept minute
type _Kept = tuple[list[str], list[str], Ints, Ints, Ints, Floats, Floats]


def _kept(stored: bytes) -> _Kept | None:
    """Return a stored checkpoint's changes as its arrays; None for one written in another form.

    As the Recorder stored them (stream_spine.look_back_changes_blob). Another form: not
    columns (a program before this one kept each contract's own lists, as JSON alone), or
    columns of another count of running totals than calc.option_window.TOTALS.
    """
    headed = decode_headed_blob(stored)
    if headed is None or headed[0]["totals"] != len(TOTALS):
        return None
    changes, values = headed
    n = len(changes["symbols"])
    counts = np.frombuffer(values, np.int64, n)
    m = int(counts.sum())
    floats = 8 * (2 * n + m)
    return (
        changes["symbols"],
        changes["days"],
        counts,
        np.frombuffer(values, np.int64, n, 8 * n),
        np.frombuffer(values, np.int64, m, 16 * n),
        np.frombuffer(values, np.float64, n * NEWEST_WIDTH, floats).reshape(n, NEWEST_WIDTH),
        np.frombuffer(values, np.float64, offset=floats + 8 * n * NEWEST_WIDTH).reshape(
            2 + len(TOTALS), m
        ),
    )


def _restored(chain: list[_Kept], day: str) -> dict[str, _Record]:
    """Return ET day `day`'s look-back records as a chain of checkpoints kept them, oldest first.

    In bulk: every kept minute of the chain is put in its contract's place in one pass (a stable
    sort by contract keeps the minutes in the order kept), then each record takes its own run of
    each column; of a contract's newest values the newest checkpoint's stand. A contract's entry
    of another day is no part of `day`'s record.
    """
    todays = [np.array(days, dtype=np.str_) == day for _symbols, days, *_ in chain]
    symbols = [
        itertools.compress(kept[0], today.tolist())
        for kept, today in zip(chain, todays, strict=True)
    ]
    ids = {sym: i for i, sym in enumerate(dict.fromkeys(itertools.chain.from_iterable(symbols)))}
    if not ids:
        return {}
    minute = np.zeros(len(ids), np.int64)
    newest = np.full((len(ids), NEWEST_WIDTH), np.nan)
    owners: list[Ints] = []
    minutes: list[Ints] = []
    at: list[Floats] = []
    for (syms, _days, counts, its_minute, its_minutes, its_newest, its_at), today in zip(
        chain, todays, strict=True
    ):
        index = np.fromiter(
            map(ids.__getitem__, itertools.compress(syms, today.tolist())), np.int64
        )
        rows = np.repeat(today, counts)
        owners.append(np.repeat(index, counts[today]))
        minutes.append(its_minutes[rows])
        at.append(its_at[:, rows])
        minute[index], newest[index] = its_minute[today], its_newest[today]
    owner = np.concatenate(owners)
    order = np.argsort(owner, kind="stable")
    ends = np.searchsorted(owner[order], np.arange(len(ids) + 1)).tolist()
    minute_of = np.concatenate(minutes)[order]
    at_of = np.ascontiguousarray(np.concatenate(at, axis=1)[:, order])
    records: dict[str, _Record] = {}
    for (sym, i), at_minute, row in zip(ids.items(), minute.tolist(), newest.tolist(), strict=True):
        a, b = ends[i], ends[i + 1]
        r = records[sym] = _Record(day)
        r.minutes.frombytes(minute_of[a:b].tobytes())
        for held, column in zip((r.volume_at, r.iv_at, *r.totals_at), at_of, strict=True):
            held.frombytes(column[a:b].tobytes())
        r.minute, r.volume, r.iv = at_minute, _value(row[0]), _value(row[1])
        r.totals = row[2 : 2 + len(TOTALS)]
        has, bid, ask, bid_size, ask_size, underlying = row[2 + len(TOTALS) :]
        if not math.isnan(has):
            r.mark = (
                _value(bid),
                _value(ask),
                _value(bid_size),
                _value(ask_size),
                _value(underlying),
            )
        r.written = len(r.minutes)
    return records


class _QuoteFlow:
    """A stock's quote steps of one ET day: the last minutes', and each interval's net."""

    def __init__(self, day: str) -> None:
        self.day = day
        self.recent: deque[QuoteStep] = deque()
        self.intervals: list[FlowInterval] = []

    def kept(self) -> list[Any]:
        """Return the day's quote steps as a checkpoint keeps them (restored)."""
        return [self.day, list(self.recent), self.intervals]

    @classmethod
    def restored(cls, kept: list[Any]) -> _QuoteFlow:
        """Return the quote steps a checkpoint kept (kept)."""
        day, recent, intervals = kept
        flow = cls(day)
        flow.recent.extend(QuoteStep(*step) for step in recent)
        flow.intervals = [FlowInterval(*interval) for interval in intervals]
        return flow

    def take(self, step: QuoteStep) -> None:
        """Keep `step`: with the recent ones, those two windows older dropped, in its interval."""
        self.recent.append(step)
        oldest = step.QUOTE_TIME_MILLIS - 2 * NOW_WINDOW_SEC * 1000.0
        while oldest > self.recent[0].QUOTE_TIME_MILLIS:
            self.recent.popleft()
        last = self.intervals[-1] if self.intervals else None
        interval = interval_with(last, step)
        if last is not None and last.flow_interval == interval.flow_interval:
            self.intervals[-1] = interval
        else:
            self.intervals.append(interval)


class _LevelReads:
    """A stock's price levels of one ET day: each one's READ as its messages made it.

    The levels of calc.level_read's grid a message came within reach of, each stepped by every
    message since (calc.level_read.step); a level never in reach is on its side of the price,
    not tested, and is not kept. `changes`: each change of a READ, in the order found.
    """

    def __init__(self, day: str) -> None:
        self.day = day
        #: (step start, the last price in it): the STEP_SEC steps of the USUAL_SEC before now
        self.steps: deque[tuple[float, float]] = deque()
        self.price: float | None = None
        self.mid: float | None = None
        self.tolerance = 0.0
        #: whether a message has come with a quote and a tolerance: the middle was away from
        #: every level out of reach then
        self.quoted = False
        self.levels: dict[int, LevelRead] = {}
        self.contested: set[int] = set()
        self.changes: list[ReadChange] = []

    def kept(self) -> list[Any]:
        """Return the day's levels and their READs as a checkpoint keeps them (restored)."""
        return [
            self.day,
            list(self.steps),
            self.price,
            self.mid,
            self.tolerance,
            self.quoted,
            self.levels,
            [astuple(change) for change in self.changes],
        ]

    @classmethod
    def restored(cls, kept: list[Any]) -> _LevelReads:
        """Return the levels a checkpoint kept (kept), each contested one watched again."""
        day, steps, price, mid, tolerance, quoted, levels, changes = kept
        reads = cls(day)
        reads.steps.extend((start, last) for start, last in steps)
        reads.price, reads.mid, reads.tolerance, reads.quoted = price, mid, tolerance, quoted
        reads.changes = [ReadChange(*change) for change in changes]
        for count, (strict, crossed, phase, verdict, now, opposed, said) in levels.items():
            state = LevelRead(
                strict, tuple(crossed), phase, verdict, now, opposed, said and tuple(said)
            )
            reads._keep(int(count), state, ())
        return reads

    def _state(self, count: int, price: float | None) -> LevelRead:
        """Return the state of grid level `count`: held, or fresh on its side of `price`."""
        held = self.levels.get(count)
        return fresh(count * LEVEL_GRID, price, self.quoted) if held is None else held

    def _keep(self, count: int, state: LevelRead, changes: Iterable[ReadChange]) -> None:
        """Hold a level's state and its changes; a contested one is watched for its window."""
        self.levels[count] = state
        self.changes.extend(changes)
        if state.read_last_said is not None and state.read_last_said[0] == CONTESTED:
            self.contested.add(count)
        else:
            self.contested.discard(count)

    def take(
        self, ts: float, traded: float | None, top: StreamedTop, flow: _QuoteFlow | None
    ) -> None:
        """Take one message: Schwab's time `ts` of it, its trade, the quote held, the flow.

        `traded`: Schwab's LAST_PRICE when the message brought a field of the last trade.
        `flow`: the stock's quote flow, this message's step in it; None before one. Nothing
        is read before the day's first trade. The levels within reach of where the price and
        the middle were and are, by AWAY_TOLERANCES of the wider tolerance, are stepped: no
        other level's state can change by this message; a contested level out of reach is
        looked at for its window alone.
        """
        was_price, was_mid, was_tolerance = self.price, self.mid, self.tolerance
        price = was_price if traded is None else traded
        if price is None:
            return
        # an index's quote has no size on either side and is none: its bid and ask of 0 are
        # no prices, and a middle of 0 put every level under the index within reach
        bid, ask = (None, None) if no_order(top) else (top.BID_PRICE, top.ASK_PRICE)
        mid = None if bid is None or ask is None else middle(bid, ask)
        start = ts - ts % STEP_SEC
        if self.steps and self.steps[-1][0] == start:
            self.steps[-1] = (start, price)
        else:
            self.steps.append((start, price))
        while self.steps[0][0] < start - USUAL_SEC:
            self.steps.popleft()
        spread = None if bid is None or ask is None else ask - bid
        now_tolerance = tolerance([p for _start, p in self.steps], spread)
        around = [x for x in (was_price, price, was_mid, mid) if x is not None]
        reach = AWAY_TOLERANCES * max(was_tolerance, now_tolerance)
        near = levels_within(min(around), max(around), reach)
        for count in [c for c in self.contested if c not in near]:
            self._keep(count, *settled(count * LEVEL_GRID, self.levels[count], ts))
        if near:
            sizes = None if flow is None else imbalance_now(flow.recent, ts * 1000.0)
            dollars = None if sizes is None else flow_dollars(sizes[0], price)
            seen = Seen(ts, traded, mid, now_tolerance, dollars)
            for count in near:
                self._keep(count, *step(count * LEVEL_GRID, self._state(count, was_price), seen))
        self.price, self.mid, self.tolerance = price, mid, now_tolerance
        self.quoted = self.quoted or (mid is not None and now_tolerance > 0)

    def now(self, level: float, now: float) -> LevelNow | None:
        """Return `level`'s READ at `now` with its changes of the day; None off the grid.

        A contest whose window has passed by `now` is ended here as the next message will end
        it, at the same instant: the READ said never waits for a message.
        """
        if not on_grid(level):
            return None
        state, ended = settled(level, self._state(round(level / LEVEL_GRID), self.price), now)
        changes = (*(c for c in self.changes if c.read_level == level), *ended)
        return LevelNow(level, state, changes, self.tolerance, self.mid)


def _read_change(sym: str, change: ReadChange) -> LevelReadChangeMessage:
    """Return a change of `sym`'s READ as the Recorder's message of it, with the rule's version."""
    return {
        "ticker": sym,
        "read_version": READ_VERSION,
        "read_ts": change.read_ts,
        "read_level": change.read_level,
        "read_state": change.read_state,
        "read_side": change.read_side,
        "read_opposed": change.read_opposed,
        "read_trigger": change.read_trigger,
        "LAST_PRICE": change.LAST_PRICE,
        "read_mid": change.read_mid,
        "read_tolerance": change.read_tolerance,
        "read_quote_flow": change.read_quote_flow,
    }


class _DayTrades:
    """A stock's trades of one ET day, each Schwab's time and price of it, in that time's order.

    What a call of the direction is graded by (calc.matrix_report.near_ways): the latest trade
    at or before an instant is found by Schwab's time of it, whenever its message came.
    """

    def __init__(self, day: str) -> None:
        self.day = day
        self.times_ms = array("d")
        self.prices = array("d")

    def kept(self) -> list[Any]:
        """Return the day's trades as a checkpoint keeps them (restored): the arrays' bytes."""
        return [self.day, *(base64.b64encode(a.tobytes()).decode() for a in self._arrays())]

    def _arrays(self) -> tuple[array[float], array[float]]:
        """Return the trades' times and prices, the two arrays a checkpoint keeps."""
        return self.times_ms, self.prices

    @classmethod
    def restored(cls, kept: list[Any]) -> _DayTrades:
        """Return the trades a checkpoint kept (kept)."""
        trades = cls(kept[0])
        for held, stored in zip(trades._arrays(), kept[1:], strict=True):
            held.frombytes(base64.b64decode(stored))
        return trades

    def take(self, trade: TradePrint, at_ms: float) -> None:
        """Keep `trade`, timed `at_ms`, in its place; a trade held already is not kept again."""
        i = bisect_right(self.times_ms, at_ms)
        if i and self.times_ms[i - 1] == at_ms and self.prices[i - 1] == trade.LAST_PRICE:
            return
        self.times_ms.insert(i, at_ms)
        self.prices.insert(i, trade.LAST_PRICE)


class OrderFlowState:
    """The one state-transition owner for live and isolated historical replay."""

    def __init__(self) -> None:
        # RLock: prints holds the lock and calls the tape's accessor.
        self._lock = threading.RLock()
        # each symbol's newest book from each Schwab service, the newest arrival last: a book
        # Schwab has not changed stands, however many the other service sends
        self._book: defaultdict[str, dict[str, Book]] = defaultdict(dict)
        self._tape: dict[str, deque[KeptPrint]] = {}
        #: each stock's best quote as its LEVELONE_EQUITIES record last changed it, with that
        #: version, and its quote steps of the ET day (_take_quote)
        self._tops: dict[str, tuple[LevelOneVersion, StreamedTop]] = {}
        self._quote_flow: dict[str, _QuoteFlow] = {}
        #: each stock's price levels of the ET day and their READs (_take_read)
        self._reads: dict[str, _LevelReads] = {}
        #: each change of a READ not yet handed to the Recorder, in the order found
        #: (read_changes_due)
        self._read_changes: list[LevelReadChangeMessage] = []
        self._day_trades: dict[str, _DayTrades] = {}
        #: each stock's version of its record taken last; whether the stocks' records are the
        #: day's (a start's replay made them so and each version held through it is taken,
        #: take_held: from then one thread alone takes them); the cut they were last kept at
        self._stock_taken: dict[str, LevelOneRecord] = {}
        self._stocks_whole = False
        self._stocks_kept_at: float | None = None
        #: each option contract's look-back record of the market day (_Record), from its first
        #: LEVELONE_OPTIONS message of the day, through the program's restarts (restore)
        self._records: dict[str, _Record] = {}
        #: each contract's version of its LEVELONE_OPTIONS record its look-back last took, the
        #: contracts whose record changed since the last checkpoint, the newest receive time of
        #: the messages applied (the cut), and the last checkpoint's cut (written or restored)
        self._versions: dict[str, LevelOneVersion] = {}
        self._changed: set[str] = set()
        self._cut: float | None = None
        self._checkpointed: float | None = None
        #: while a start replays (hold), each service's versions handed over, in order, each with
        #: the trade it brought; a service not here has each taken as it comes
        self._held: dict[str, list[tuple[str, LevelOneRecord, TradePrint | None]]] = {}
        #: the bus's current records (stream_spine.MessageBus.current, bind): each symbol's top of
        #: book, Greeks and volume are read from them, never kept here
        self.current: dict[str, tuple[str, Any]] = {}

    def streamed(self, service: str, symbol: str) -> Streamed:
        """Return what Schwab `service` last sent of `symbol`, from its record on the bus."""
        return streamed_record(self.current.get(held_key(service, ticker_storage_key(symbol))))

    def _get_tape(self, symbol: str) -> deque[KeptPrint]:
        with self._lock:
            if symbol not in self._tape:
                self._tape[symbol] = deque(maxlen=MAX_TAPE_PRINTS)
            return self._tape[symbol]

    def push_book(self, symbol: str, content_item: dict[str, Any], service: str) -> Book | None:
        """Apply one Schwab book observation to this state instance.

        It comes from `service`: NYSE_BOOK, NASDAQ_BOOK or OPTIONS_BOOK. The book as read once
        (stream_spine.read_book) is returned; None when the message carries no book.
        """
        book = read_book(content_item, service)
        sym = ticker_storage_key(symbol)
        if book is None or not sym:
            return None
        with self._lock:
            books = self._book[sym]
            books.pop(service, None)
            books[service] = book
        return book

    def push_level_one(self, service: str, record: LevelOneRecord) -> None:
        """Take one version of a symbol's Schwab L1 record of `service`, as a live reader takes it.

        `record` is the version the bus handed over (stream_spine.MessageBus), read whole: never
        the bus's newer one. An option contract's version goes to its look-back record
        (_take_record) and a stock's to its quote steps (_take_quote), or each waits, in order,
        while the records are restored and the day's quotes replayed (hold). A version whose
        message brought a field of the last trade
        (`brought_trade`: the trade's own item) is a print, unless it restates the print kept just
        before it, kept with the quote in force when it traded: the newest Schwab timed at or
        before the trade (quote_in_force) of the quotes the version holds
        (stream_spine.quotes_at_trade), since Schwab sends a trade with the quote that followed
        it; and with the version's Greeks, stamped with the newest receive time of its fields.
        """
        topic, rec = record
        sym = ticker_storage_key(topic_key(topic))
        content = rec["content"]
        # the trade this version brought; a version that brought none carries no trade of its own
        trade = extract_vendor_print(content) if rec["brought_trade"] else None
        with self._lock:
            if service in self._held:
                self._held[service].append((sym, record, trade))
            elif service == "LEVELONE_OPTIONS":
                self._take_record(sym, record, trade)
            else:
                self._take_stock(sym, record)
        if trade is None:
            return
        sent = streamed_record(record)
        with self._lock:
            tape = self._get_tape(sym)
            # an adjacent repeat of the same trade is a restatement (l1_trade_observation): a
            # subscription's whole record restating the held trade; never a second print. The
            # trade before it is the tape's last print
            if is_adjacent_restatement(tape[-1] if tape else None, trade):
                return
            tape.append(
                history.quoted(
                    trade,
                    # the daemon's receive time of the message that carried the trade, not the
                    # console's clock: the newest of the print's own fields, since a trade at an
                    # unchanged price carries a new time and size but no LAST_PRICE (Change)
                    float(max(rec["field_ts"][f][1] for f in PRINT_FIELDS if f in content)),
                    # the bid and ask in force when the trade was made, by Schwab's own quote and
                    # trade times (never a quote that followed it), and the version's Greeks
                    quote_in_force(trade.TRADE_TIME_MILLIS, *quotes_at_trade(record)),
                    sent.greeks_sent,
                )
            )

    def _take_quote(self, sym: str, record: LevelOneRecord) -> None:
        """Take a version of a stock's LEVELONE_EQUITIES record into its quote steps.

        A version that brought a field of the best quote since the one taken last is one
        observation of it: its step from the quote held before (calc.quote_flow.quote_step) is
        kept by Schwab's time of the quote, in the ET day of that time; a new day begins anew.
        A version that brought none (a trade alone) changes nothing. The first quote of a stock
        has none before it: no step.
        """
        rec = record[1]
        with self._lock:
            held = self._tops.get(sym)
            if not brought(rec, None if held is None else held[0], QUOTE_FIELDS):
                return
            top = streamed_record(record).top_of_book
            self._tops[sym] = (rec, top)
            step = quote_step(NO_TOP if held is None else held[1], top)
            if step is None:
                return
            flow = self._quote_flow.get(sym)
            if (
                flow is None
                or not flow.intervals
                or flow.intervals[-1].flow_interval != interval_at(step.QUOTE_TIME_MILLIS)
            ):
                # the ET day is read only on a new interval: one interval is one day
                day = et_date(step.QUOTE_TIME_MILLIS / 1000).isoformat()
                if flow is None or flow.day != day:
                    flow = self._quote_flow[sym] = _QuoteFlow(day)
            flow.take(step)

    def _take_stock(self, sym: str, record: LevelOneRecord) -> None:
        """Take a version of a stock's LEVELONE_EQUITIES record: its quote steps, then its READs.

        Live, held through a start, and replayed at one (take_recorded_quote) alike, so a
        level's READ after a restart is the one the day's messages make.
        """
        self._take_quote(sym, record)
        self._take_read(sym, record)
        self._stock_taken[sym] = record

    def _take_read(self, sym: str, record: LevelOneRecord) -> None:
        """Take a version of a stock's record into its price levels' READs (_LevelReads.take).

        At Schwab's time of the record as the version left it (calc.level_read.seen_at), in
        the ET day of that time (read only on a new step of the price: one step is one day); a
        new day begins anew. A version Schwab timed neither the trade nor the quote of cannot
        be placed and is not taken. The trade is the version's when its message brought a
        field of the last trade, and is kept with the day's trades (_take_trade).
        """
        rec = record[1]
        last = extract_vendor_print(rec["content"])
        top = streamed_record(record).top_of_book
        ts = seen_at(None if last is None else last.TRADE_TIME_MILLIS, top.QUOTE_TIME_MILLIS)
        if ts is None:
            return
        trade = last if rec["brought_trade"] else None
        with self._lock:
            self._take_trade(sym, trade)
            reads = self._reads.get(sym)
            if reads is None or not reads.steps or reads.steps[-1][0] != ts - ts % STEP_SEC:
                day = et_date(ts).isoformat()
                if reads is None or reads.day != day:
                    reads = self._reads[sym] = _LevelReads(day)
            said = len(reads.changes)
            reads.take(
                ts,
                None if trade is None else trade.LAST_PRICE,
                top,
                self._quote_flow.get(sym),
            )
            self._read_changes += [_read_change(sym, c) for c in reads.changes[said:]]

    def read_changes_due(self) -> list[LevelReadChangeMessage]:
        """Return each change of a READ found since the last call, in order, for the Recorder.

        Live and at a start's replay of the day alike: a replayed change is the row it was
        written as, once (stream_spine: level_read_changes).
        """
        with self._lock:
            due, self._read_changes = self._read_changes, []
        return due

    def _take_trade(self, sym: str, trade: TradePrint | None) -> None:
        """Keep a stock's trade with its ET day's (_DayTrades), by Schwab's time of it.

        The day is the trade's own, by that time: a newer day's first trade begins the day's
        anew, and one of an earlier day (the last trade of the session before, sent again
        with a subscription's whole record) is none of this day's. One Schwab did not time
        cannot be placed and is not kept. Called with the lock held.
        """
        if trade is None or trade.TRADE_TIME_MILLIS is None:
            return
        at_ms = float(trade.TRADE_TIME_MILLIS)
        day = et_date(at_ms / 1000.0).isoformat()
        held = self._day_trades.get(sym)
        if held is None or held.day < day:
            held = self._day_trades[sym] = _DayTrades(day)
        if held.day == day:
            held.take(trade, at_ms)

    def day_trades(self, symbol: str, day: str) -> DayTrades:
        """Return `symbol`'s trades of the ET date `day`; NO_TRADES when that day's are not held."""
        with self._lock:
            held = self._day_trades.get(ticker_storage_key(symbol))
            if held is None or held.day != day:
                return NO_TRADES
            return DayTrades(tuple(held.times_ms), tuple(held.prices))

    def level_reads(self, symbol: str, levels: Iterable[float], now: float) -> list[LevelNow]:
        """Return each of a stock's `levels` that has a READ at `now`, with it.

        Those on calc.level_read's grid, once the stock has traded in the ET day of `now`: a
        READ is of today's trades, never an earlier day's.
        """
        with self._lock:
            reads = self._reads.get(ticker_storage_key(symbol))
            if reads is None or reads.day != et_date(now).isoformat():
                return []
            said = [reads.now(level, now) for level in levels]
        return [
            level
            for level in said
            if level is not None and level.read_now.read_last_said is not None
        ]

    def reads_followed(self, symbol: str, day: str) -> list[ReadFollowed]:
        """Return each held or failed READ of `symbol` on the ET date `day` with what followed.

        Every level's, in the order they formed, against the day's own trades
        (calc.level_read.followed); none when that day's READs or trades are not held.
        """
        with self._lock:
            sym = ticker_storage_key(symbol)
            reads, trades = self._reads.get(sym), self._day_trades.get(sym)
            if reads is None or trades is None or reads.day != day or trades.day != day:
                return []
            told = [followed(change, trades.times_ms, trades.prices) for change in reads.changes]
        return [read for read in told if read is not None]

    def quote_steps(self, symbol: str) -> tuple[list[QuoteStep], list[FlowInterval]]:
        """Return a stock's quote steps of about the last minute, and its day's intervals."""
        with self._lock:
            flow = self._quote_flow.get(ticker_storage_key(symbol))
            return ([], []) if flow is None else (list(flow.recent), list(flow.intervals))

    def _take_record(self, sym: str, record: LevelOneRecord, trade: TradePrint | None) -> None:
        """Take one version of a LEVELONE_OPTIONS record into the contract's look-back record.

        At Schwab's time of the version (its newest message's), with its fields as the version
        carries them (read once per version, stream_spine.streamed_record): a rise of its
        TOTAL_VOLUME is one step, of which the contracts of the trade the version brought
        (`trade`, None for a version that brought none) are read against the quote in force then
        and the others have no side (calc.option_window.step_totals). A record of an earlier ET
        day is begun anew: Schwab's volume counts from each day's start. A version with no time
        of Schwab's is not taken, and logged: its minute is not known (none came on 2026-12-03,
        of 881,890 messages).
        """
        rec: LevelOneVersion = record[1]
        sent = rec["timestamp"]
        if sent is None:
            log.warning("look-back: %s's version with no time of Schwab's not taken", sym)
            return
        minute = int(sent // 60_000)
        # a version bringing neither since the one taken last (quotes alone) only marks the
        # minute: its values stand
        new = brought(rec, self._versions.get(sym), _LOOK_FIELDS)
        own = streamed_record(record) if new else None
        volume = None if own is None else own.greeks_sent.TOTAL_VOLUME.sent_value
        iv = None if own is None else own.greeks_sent.VOLATILITY.sent_value
        adds = [0.0] * len(TOTALS)
        with self._lock:
            if sym not in self._records or self._records[sym].minute < minute:
                # the ET day is read only on a new minute: one minute is one day
                day = et_date(sent / 1000).isoformat()
                if sym not in self._records or self._records[sym].day != day:
                    self._records[sym] = _Record(day)
            held = self._records[sym]
            tops = None if trade is None else quotes_at_trade(record)
            if (
                own is not None
                and volume is not None
                and held.volume is not None
                and volume > held.volume
            ):
                quote = (
                    NO_TOP
                    if trade is None or tops is None
                    else quote_in_force(trade.TRADE_TIME_MILLIS, *tops)
                )
                adds = list(
                    step_totals(
                        volume - held.volume,
                        None if trade is None else trade.LAST_PRICE,
                        None if trade is None else trade.LAST_SIZE,
                        quote,
                        own.greeks_sent.DELTA.sent_value,
                        own.greeks_sent.UNDERLYING_PRICE.sent_value,
                        None if tops is None else _step_quotes(held.mark, tops[0], held.totals),
                    )
                )
            held.take(minute, volume, iv, adds)
            if tops is not None:
                stock = streamed_record(record).greeks_sent.UNDERLYING_PRICE.sent_value
                held.mark = _mark(tops[0], stock)
            self._versions[sym] = rec
            self._changed.add(sym)
            # the cut is a receive time: a start replays the record in the order it was received
            ts = rec["ts_recv"]
            self._cut = ts if self._cut is None else max(self._cut, ts)

    def taken(self, symbol: str) -> LevelOneVersion | None:
        """Return the version of a contract's LEVELONE_OPTIONS record its look-back took last.

        None when it took none. What a field the next version holds is new against
        (stream_spine.brought).
        """
        return self._versions.get(ticker_storage_key(symbol))

    def take_look_back(self, record: LevelOneRecord) -> None:
        """Take one version of a LEVELONE_OPTIONS record into its contract's look-back alone.

        As push_level_one takes it, with the trade it brought, but no print on the tape: a start's
        replay of the messages recorded since the newest checkpoint (capture.restore_look_back).
        """
        topic, rec = record
        trade = extract_vendor_print(rec["content"]) if rec["brought_trade"] else None
        self._take_record(ticker_storage_key(topic_key(topic)), record, trade)

    def take_recorded_quote(self, record: LevelOneRecord) -> None:
        """Take one version of a stock's LEVELONE_EQUITIES record into its quote steps alone.

        As push_level_one takes it, but no print on the tape: a start's replay of the ET day's
        messages recorded before it (capture.restore_look_back), so the day's minutes a price's
        response is read against (calc.quote_flow.quote_flow) are the day's, not this run's.
        """
        self._take_stock(ticker_storage_key(topic_key(record[0])), record)

    def checkpoint(self) -> LookBackCheckpoint | None:
        """Return what changed of the look-back records since the last checkpoint, once a minute.

        Called by the console's reader of the bus when it has applied every message published, so
        the cut (the newest receive time applied) holds every message received before it and none
        after; a start replays from the cut on (capture.restore_look_back). None in the same
        minute of the cut as the last checkpoint, or with nothing changed. Each changed contract's
        minutes added since and its newest values, as columns (_columns), and apart from them
        the version of its record it last took, as its look-back reads it (look_back_seed): a
        start reads those only for a contract it replays (restore). It adds to the last one
        (`previous_cut_ts`), but for an ET day's first, which adds to none: each day's checkpoints
        are a chain of their own, as a start reads them (restore), and a record begun that day is
        kept from its first minute.
        """
        with self._lock:
            cut = self._cut
            if cut is None or not self._changed:
                return None
            if self._checkpointed is not None and cut // 60 == self._checkpointed // 60:
                return None
            changed = {sym: self._records[sym] for sym in sorted(self._changed)}
            changes = _columns(changed)
            seeds = {sym: look_back_seed(self._versions[sym]) for sym in changed}
            day = et_date(cut).isoformat()
            prev = self._checkpointed
            if prev is not None and et_date(prev).isoformat() != day:
                prev = None
            self._checkpointed = cut
            self._changed.clear()
            stocks = None
            if self._stocks_kept_at is None or (
                cut // STOCKS_KEPT_SEC != self._stocks_kept_at // STOCKS_KEPT_SEC
            ):
                stocks = self.stocks_kept()
                if stocks is not None:
                    self._stocks_kept_at = cut
        return {
            "cut_ts": cut,
            "cut_et_date": day,
            "previous_cut_ts": prev,
            "look_back_changes": changes,
            "look_back_seeds": seeds,
            "look_back_stocks": stocks,
        }

    def stocks_kept(self) -> str | None:
        """Return the stocks' records of the day, whole, as JSON text; None when not the day's.

        Each stock a version was taken of: its topic, the version taken last and the one its
        best quote last changed in, each whole (stream_spine.whole_seed), and its quote
        steps, READs and trades as they stand (their `kept`); and the cut, the newest receive
        time among the versions taken, after which a start replays the quotes recorded
        (capture.replay_quotes): its caller has applied every message published
        (checkpoint), and a frame's items, received at one time, are published in one turn
        (feed.connection._publisher). None until a start's replay has made the records the
        day's and each version held through it is taken (take_held): a part of a day is
        never kept as the day. None while a READ's change waits for the Recorder
        (read_changes_due): a start that begins from here finds no change again, so each
        one it holds is with the Recorder before it.
        """
        with self._lock:
            if not self._stocks_whole or self._read_changes or not self._stock_taken:
                return None
            stocks = {
                sym: [
                    topic,
                    whole_seed(version),
                    whole_seed(self._tops[sym][0]) if sym in self._tops else None,
                    self._quote_flow[sym].kept() if sym in self._quote_flow else None,
                    self._reads[sym].kept() if sym in self._reads else None,
                    self._day_trades[sym].kept() if sym in self._day_trades else None,
                ]
                for sym, (topic, version) in self._stock_taken.items()
            }
            cut = max(version["ts_recv"] for _topic, version in self._stock_taken.values())
            return json.dumps({"cut": cut, "stocks": stocks})

    def restore_stocks(self, kept: str) -> tuple[float, list[LevelOneRecord]]:
        """Begin the stocks' quote steps, READs and trades from a checkpoint's (stocks_kept).

        Returns its cut and each stock's record as of it, which a start's replay of the
        quotes recorded since merges into (capture.replay_quotes).
        """
        whole = json.loads(kept)
        records: list[LevelOneRecord] = []
        with self._lock:
            for sym, (topic, seed, top, flow, reads, trades) in whole["stocks"].items():
                record = (topic, seeded(seed))
                records.append(record)
                self._stock_taken[sym] = record
                if top is not None:
                    quoted = (topic, seeded(top))
                    self._tops[sym] = (quoted[1], streamed_record(quoted).top_of_book)
                if flow is not None:
                    self._quote_flow[sym] = _QuoteFlow.restored(flow)
                if reads is not None:
                    self._reads[sym] = _LevelReads.restored(reads)
                if trades is not None:
                    self._day_trades[sym] = _DayTrades.restored(trades)
        return whole["cut"], records

    def restore(
        self, checkpoints: Iterable[tuple[float, float | None, bytes]], day: str
    ) -> tuple[float, dict[str, float]] | None:
        """Rebuild ET day `day`'s look-back records from its checkpoints, oldest first.

        Each is (cut, the cut of the checkpoint it adds to, its stored changes): a run's first of
        the day adds to none, or to the one its start restored; each later one to the one before it.
        SQLite commits each whole or not at all (docs/SOURCES.md sqlite-atomic-commit), so one a
        crash cut short is not there, and the one before it is the newest. One that adds to a
        checkpoint not in the record (a row the database refused, kept as sent in
        stream_write_failures) is passed over, as is each that adds to it, and said in the log:
        the start replays every message since the last one it adds to, so no minute is missing.
        So is one written in another form (_kept): a program before this one wrote it, and this
        one cannot begin a record from it. The chain's checkpoints are read as arrays and the
        records made of them in one pass (_restored): a day of them is read in seconds (measured
        2026-12-29 on that day's 936 checkpoints, 11,002 contracts and 1.64 million kept minutes,
        beside the live program: each contract's own lists, read and added one by one, 81 to
        91 s; the columns, 7.3 to 7.6 s). Returns the newest such checkpoint's cut, from which a
        start replays the messages recorded since, and for each contract the cut of the checkpoint
        whose seeds column holds its seed as of it (stream_spine.look_back_seed), read by the
        start only for a contract it replays (capture.restore_look_back). None when `day` has
        none.
        """
        chain: list[_Kept] = []
        seeded_at: dict[str, float] = {}
        cut: float | None = None
        passed = 0
        for cut_ts, previous_cut_ts, stored in checkpoints:
            if previous_cut_ts is not None and previous_cut_ts != cut:
                passed += 1
                continue
            kept = _kept(stored)
            if kept is None:
                passed += 1
                continue
            if previous_cut_ts is None:  # a run that began with none: its records from its start
                chain, seeded_at = [], {}
            chain.append(kept)
            seeded_at.update(dict.fromkeys(kept[0], cut_ts))
            cut = cut_ts
        if passed:
            log.warning(
                "look-back: %d checkpoints of %s passed over, each adding to one not in the "
                "record or written in another form; the start replays from the newest one kept, "
                "or with none kept begins the records with its run",
                passed,
                day,
            )
        if cut is None:
            return None
        records = _restored(chain, day)
        with self._lock:
            self._records.update(records)
            self._cut = self._checkpointed = cut
        return cut, seeded_at

    def hold(self) -> None:
        """Hold each version of HELD_SERVICES handed over from now on, in order (take_held).

        A start's, while the messages recorded before it are replayed: a stock's into its quote
        steps (capture.replay_quotes), an option contract's into its look-back record
        (capture.restore_look_back). The console's reader of the bus goes on taking every record
        meanwhile, so none waits behind a replay and none is merged into a newer one; each
        service's versions are taken after its own replay, in order, whatever the other's.
        """
        with self._lock:
            self._held = {service: [] for service in HELD_SERVICES}

    def take_held(self, service: str, restored: bool) -> None:
        """Take `service`'s versions held (hold) in order; then each as it comes.

        Not `restored` (its replay failed): an option contract's look-back records and what the
        next checkpoint adds to, or a stock's quote steps, begin with the first version held, so
        no window reaches past what they hold and no part of a day is read as the day. Taken in
        turns, each turn what was held when it began, so the reader adding to them waits on no
        more than one turn's take.
        """
        with self._lock:
            if not restored and service == "LEVELONE_OPTIONS":
                self._records.clear()
                self._versions.clear()
                self._changed.clear()
                self._cut = self._checkpointed = None
            if not restored and service == "LEVELONE_EQUITIES":
                self._stock_taken.clear()
                self._tops.clear()
                self._quote_flow.clear()
                self._reads.clear()
                self._day_trades.clear()
        while True:
            with self._lock:
                held = self._held[service]
                if not held:
                    del self._held[service]
                    if service == "LEVELONE_EQUITIES":
                        # the stocks' records are the day's from here: kept with a checkpoint
                        self._stocks_whole = restored
                    return
                self._held[service] = []
            for sym, record, trade in held:
                if service == "LEVELONE_OPTIONS":
                    self._take_record(sym, record, trade)
                else:
                    self._take_stock(sym, record)

    def look_back(self, symbols: Iterable[str], day: str, start: int) -> dict[str, LookBack]:
        """Return each of `symbols`' look-back from minute `start` of ET day `day` to now.

        A contract with no record of that day, or one begun at or after `start` (the stream did
        not hold it over the whole window), is left out.
        """
        out: dict[str, LookBack] = {}
        with self._lock:
            for sym in symbols:
                key = ticker_storage_key(sym)
                if key not in self._records or self._records[key].day != day:
                    continue
                look = self._records[key].look_back(start)
                if look is not None:
                    out[sym] = look
        return out

    def traded_today(self, symbols: Iterable[str], day: str) -> dict[str, LookBack]:
        """Return each of `symbols`' record of ET day `day` from its start to now.

        Its newest volume and volatility (the start's are not known: None) and its running
        totals, every step the stream held of the day. A contract with no record of that day is
        left out. `symbols` are Schwab's own, as its chain sends them: the records' keys. The
        records are read, not the symbols: a chain lists four times the contracts the stream
        holds, and the matrix asks with each price row (SPY, 2026-12-24: 12,774 listed).
        """
        asked = set(symbols)
        with self._lock:
            return {
                sym: LookBack((None, r.volume), (None, r.iv), tuple(r.totals))
                for sym, r in self._records.items()
                if r.day == day and sym in asked
            }

    def prints(self, symbol: str) -> list[KeptPrint]:
        """Return the symbol's tape: each print it kept, in receive order."""
        sym = ticker_storage_key(symbol)
        with self._lock:
            return list(self._get_tape(sym))  # a kept print is never changed: no copy of it

    def newest_book(self, symbol: str, venue: str) -> Book | None:
        """Return the newest book held for `symbol` from Schwab service `venue`; None: none held."""
        sym = ticker_storage_key(symbol)
        with self._lock:
            return self._book[sym].get(venue)

    def clear_all(self) -> None:
        """Drop every symbol's tape and books; with a tape goes the trade a restatement repeats."""
        with self._lock:
            self._clear_all_session_state_unlocked()

    def _clear_all_session_state_unlocked(self) -> None:
        """Drop session state, each contract's look-back record with it. Caller holds the lock."""
        for values in self._tape.values():
            values.clear()
        for values in self._book.values():
            values.clear()
        self._tops.clear()
        self._quote_flow.clear()
        self._reads.clear()
        self._read_changes.clear()
        self._day_trades.clear()
        self._stock_taken.clear()
        self._stocks_whole = False
        self._stocks_kept_at = None
        self._records.clear()
        self._versions.clear()
        self._changed.clear()
        self._cut = self._checkpointed = None
        self._held.clear()


_LIVE_STATE = OrderFlowState()


def bind_bus(current: dict[str, tuple[str, Any]]) -> None:
    """Read each symbol's top of book, Greeks and volume from the daemon's bus records."""
    _LIVE_STATE.current = current


#: each option contract's newest /quotes answer: symbol -> (the newest of Schwab's times on it,
#: its quoteTime and tradeTime, in seconds; its values as option_contract.quote_values reads them)
_REST_QUOTES: dict[str, tuple[float, QuoteValues]] = {}
_rest_lock = threading.Lock()


#: each leveraged fund as Schwab's newest /quotes answer for it reads (calc.leveraged_funds)
_FUNDS: dict[str, Fund] = {}
#: the listed funds that answer sent without a number for a field: Schwab's names of them
_FUNDS_LACKING: dict[str, tuple[str, ...]] = {}
#: the ET date Schwab answered them: a fund's shares and close are that day's
_FUNDS_DAY: list[date] = []


def push_funds(
    funds: Iterable[Fund], lacking: Mapping[str, tuple[str, ...]], received: float
) -> None:
    """Keep the leveraged funds of one /quotes answer, as Feed read them (chain_sweep).

    The answer received at `received` is the whole of what is held: a fund an earlier answer
    sent and this one did not is dropped. `lacking`: the funds it sent without a number for
    a field, with Schwab's names of those fields.
    """
    with _rest_lock:
        _FUNDS.clear()
        _FUNDS.update({fund.symbol: fund for fund in funds})
        _FUNDS_LACKING.clear()
        _FUNDS_LACKING.update(lacking)
        _FUNDS_DAY[:] = [et_date(received)]


def funds_lacking(symbols: Iterable[str], day: date) -> dict[str, tuple[str, ...]]:
    """Return, of `symbols`, each fund Schwab sent on ET date `day` without a field: which."""
    with _rest_lock:
        if day not in _FUNDS_DAY:
            return {}
        return {s: _FUNDS_LACKING[s] for s in symbols if s in _FUNDS_LACKING}


def funds_held(symbols: Iterable[str], day: date) -> list[Fund]:
    """Return each of `symbols`' fund as Schwab sent it on ET date `day`.

    One not sent is left out, and so is every fund of an answer of another day: yesterday's
    shares and close are not today's.
    """
    with _rest_lock:
        if day not in _FUNDS_DAY:
            return []
        return [_FUNDS[s] for s in symbols if s in _FUNDS]


def push_rest_quotes(answer: dict[str, Any]) -> None:
    """Keep one /quotes answer (symbol -> Schwab's `quote`), each quote at Schwab's time on it.

    A contract whose held quote Schwab timed later keeps it: an older quote never replaces a newer
    value (operator, message 586). A quote with no time Schwab sent cannot be placed: it is said
    and not kept.
    """
    timed = {sym: (newest_time(quote, QUOTE_TIMES), quote) for sym, quote in answer.items()}
    for sym in sorted(s for s, (at, _quote) in timed.items() if at is None):
        log.warning("/quotes answer for %s carries no quoteTime or tradeTime: not kept", sym)
    read = {sym: (at, quote_values(quote)) for sym, (at, quote) in timed.items() if at is not None}
    with _rest_lock:
        _REST_QUOTES.update(
            {
                sym: kept
                for sym, kept in read.items()
                if sym not in _REST_QUOTES or _REST_QUOTES[sym][0] <= kept[0]
            }
        )


def rest_quotes(symbols: Iterable[str]) -> dict[str, tuple[float, QuoteValues]]:
    """Return each of `symbols`' newest /quotes answer, as (Schwab's time on it, its values)."""
    with _rest_lock:
        return {s: _REST_QUOTES[s] for s in symbols if s in _REST_QUOTES}


def look_back(symbols: Iterable[str], day: str, start: int) -> dict[str, LookBack]:
    """Return the live singleton's look-back of each of `symbols` (OrderFlowState.look_back)."""
    return _LIVE_STATE.look_back(symbols, day, start)


def traded_today(symbols: Iterable[str], day: str) -> dict[str, LookBack]:
    """Return the live singleton's record of the day of each of `symbols` (traded_today)."""
    return _LIVE_STATE.traded_today(symbols, day)


def option_top(symbol: str) -> StreamedTop:
    """Return a contract's top of book as LEVELONE_OPTIONS last sent each field (NO_TOP: none)."""
    return _LIVE_STATE.streamed("LEVELONE_OPTIONS", symbol).top_of_book


def push_book(symbol: str, content_item: dict[str, Any], service: str) -> Book | None:
    """Apply a book observation to the live singleton: the book as read, or None."""
    return _LIVE_STATE.push_book(symbol, content_item, service)


def look_back_checkpoint() -> LookBackCheckpoint | None:
    """Return the live look-back's checkpoint, when one is due (OrderFlowState.checkpoint)."""
    return _LIVE_STATE.checkpoint()


def restore_look_back_records(
    checkpoints: Iterable[tuple[float, float | None, bytes]], day: str
) -> tuple[float, dict[str, float]] | None:
    """Rebuild the live look-back records from `day`'s checkpoints (OrderFlowState.restore)."""
    return _LIVE_STATE.restore(checkpoints, day)


def restore_stock_records(kept: str) -> tuple[float, list[LevelOneRecord]]:
    """Begin the live stocks' records from a checkpoint's (OrderFlowState.restore_stocks)."""
    return _LIVE_STATE.restore_stocks(kept)


def take_look_back(record: LevelOneRecord) -> None:
    """Take a replayed version into the live look-back records (OrderFlowState.take_look_back)."""
    _LIVE_STATE.take_look_back(record)


def take_recorded_quote(record: LevelOneRecord) -> None:
    """Take a replayed stock version into the live quote steps (take_recorded_quote)."""
    _LIVE_STATE.take_recorded_quote(record)


def hold_look_back() -> None:
    """Hold the versions of HELD_SERVICES handed to the live state (OrderFlowState.hold)."""
    _LIVE_STATE.hold()


def take_held_look_back(service: str, restored: bool) -> None:
    """Take `service`'s versions held into the live state (OrderFlowState.take_held)."""
    _LIVE_STATE.take_held(service, restored)


def push_level_one(service: str, record: LevelOneRecord) -> None:
    """Apply one version of an L1 record, as the bus handed it over, to the live singleton."""
    _LIVE_STATE.push_level_one(service, record)


def taken_version(symbol: str) -> LevelOneVersion | None:
    """Return the version of a contract's record the live look-back took last (taken)."""
    return _LIVE_STATE.taken(symbol)


def prints(symbol: str) -> list[KeptPrint]:
    """Return the live singleton's tape of `symbol`: each print it kept, in receive order."""
    return _LIVE_STATE.prints(symbol)


def quote_steps(symbol: str) -> tuple[list[QuoteStep], list[FlowInterval]]:
    """Return the live singleton's quote steps of `symbol`: the last minute's, and its day's."""
    return _LIVE_STATE.quote_steps(symbol)


def day_trades(symbol: str, day: str) -> DayTrades:
    """Return the live singleton's trades of `symbol` on the ET date `day`."""
    return _LIVE_STATE.day_trades(symbol, day)


def read_changes_due() -> list[LevelReadChangeMessage]:
    """Return the live READs' changes not yet handed over (OrderFlowState.read_changes_due)."""
    return _LIVE_STATE.read_changes_due()


def reads_followed(symbol: str, day: str) -> list[ReadFollowed]:
    """Return the live singleton's held and failed READs of `symbol` on `day`, each followed."""
    return _LIVE_STATE.reads_followed(symbol, day)


def level_reads(symbol: str, levels: Iterable[float], now: float) -> list[LevelNow]:
    """Return the live singleton's READ at `now` of each of `symbol`'s `levels` it reads."""
    return _LIVE_STATE.level_reads(symbol, levels, now)


def newest_book(symbol: str, venue: str) -> Book | None:
    """Return the live singleton's newest book of `symbol` from `venue`."""
    return _LIVE_STATE.newest_book(symbol, venue)


def clear_all_live_state() -> None:
    """Drop everything the console's intake kept, when the console stops streaming.

    Every symbol's tape, newest books and look-back records, and the books and imbalance values
    kept for the heatmap and the Liquidity card (history.BOOKS, history.LEAN). Its one caller is
    the console's stop (streaming.stop_order_flow_stream). A reconnect of Schwab's stream keeps
    them: Schwab's counts run on, so a look-back's volume across the gap stays exact, and the
    gap's trades arrive as one rise of volume: its last trade's own contracts have a side and the
    others none, as in any rise Schwab merges.
    """
    _LIVE_STATE.clear_all()
    history.BOOKS.clear()
    history.LEAN.clear()


def prior_close(symbol: str) -> Received:
    """Return a stock's CLOSE_PRICE as LEVELONE_EQUITIES last sent it, at Schwab's time of it.

    Schwab's prior close of the symbol, which it moves to a session's close the next
    morning; NOT_SENT until the stream sends one.
    """
    return _LIVE_STATE.streamed("LEVELONE_EQUITIES", symbol).greeks_sent.CLOSE_PRICE


def streamed_values(symbols: Iterable[str]) -> dict[str, Streamed]:
    """Return what LEVELONE_OPTIONS holds of each of `symbols`; one it sent nothing of: left out."""
    out: dict[str, Streamed] = {}
    for sym in symbols:
        held = _LIVE_STATE.streamed("LEVELONE_OPTIONS", sym)
        if held is not NOT_STREAMED:
            out[sym] = held
    return out
