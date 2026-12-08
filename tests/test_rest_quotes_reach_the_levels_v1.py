"""A /quotes answer reaches the levels: its values, and Schwab's time on it as the levels' time.

Schwab streams part of a ticker's contracts. The others get their bid, ask, volume and Greeks from
/quotes, and the daemon sends the console each answer the moment it arrives (topic `optquotes`).
Each quote carries Schwab's own times (quoteTime, tradeTime): the console keeps each contract's
quote Schwab timed newest, whenever it was received, and of a contract's stream record and its
quote the levels take the one Schwab timed newest (operator, message 586).

Each answer carries its own contracts, so each one reaches the console: the daemon's bus hands its
reader every answer, none replaced by the next before it is taken (docs/DATA_FLOW.md §2 D3).

Through the real code: the console's feed (streaming._ingest_pushed), its tick and the pricing
thread (server._on_stream_tick), the one producer of the levels (server._publish_levels); and for
the hand-over, the daemon's bus and the console's own reader of it (streaming._bus_loop). Real
data: SPY's 2026-11-20 chain captured 2026-09-30 15:31:57 ET and Schwab's two /quotes answers for
its 442 contracts (tests/schwab_rest_standin.SPY), the LEVELONE_OPTIONS messages Schwab pushed
for SPY 260904C00772000 (fixtures/real_options_stream_history_samples.json), and Schwab's /quotes
answers for the same 68 QQQ contracts from two passes of the chain sweep on 2026-11-20
(fixtures/real_qqq_quotes_two_passes_2026_11_20.json).
STAND-INS (named): each answer's receive time (Schwab's answers were captured 2026-10-01 04:52 ET,
with the market closed, when nothing is laid over a chain); the chain as /chains sent it, without
the quotes the sweep puts on a chain it delivers (the one capture of them is the answers under
test); the held contract's stream record, those messages keyed as SPY 261120C00875000 at one
receive time (no captured stream of a 2026-11-20 contract carries its Greeks); the daemon's status.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from datetime import datetime

import pytest

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
import server
import time_et
from calc.terrain_engine import PerStrikeView, compute_terrain
from option_contract import QUOTE_TIMES, newest_time, quote_values, read_chain
from state import level_store
from stream_spine import MessageBus, verbatim_msg
from tests.feed_live_helper import daemon_status, levels_of, pushed
from tests.page_on_socket import pages
from tests.real_chains import greeks_of
from tests.schwab_rest_standin import FX, SPY
from tests.shared_helpers import until
from time_et import ET

TK = server.ticker_storage_key("SPY")
#: the chain as the console reads it, once (option_contract.read_chain)
_CHAIN = read_chain(SPY["chain"])
#: the chain began at its capture, 2026-09-30 15:31:57 ET
_BEGUN = SPY["capture_ts_utc"]
_SPOT = SPY["spot"]
#: Schwab's two /quotes answers, each contract's `quote` as sent: 300 contracts, then the other 142
_FIRST, _SECOND = ({s: e["quote"] for s, e in q["reply"].items()} for q in SPY["quotes"])
#: STAND-IN times: an answer received 30 s after the chain began, a push 10 s after it
_RECEIVED = _BEGUN + 30.0
_PUSHED = _BEGUN + 10.0
#: the contract the stream holds, and every LEVELONE_OPTIONS message it is given, oldest first
HELD = "SPY   261120C00875000"
_L1 = [
    e["content"]
    for c in json.loads(
        (FX / "real_options_stream_history_samples.json").read_text(encoding="utf-8")
    )["contracts"]
    if c["symbol"] == "SPY   260904C00772000"
    for e in c["events"]
    if e["kind"] == "l1"
]
_GREEKS = ("gamma", "delta", "theta", "vega", "rho", "volatility")


def _at(quote: dict) -> float:
    """Return Schwab's time on a quote: the newer of its quoteTime and tradeTime, in seconds."""
    at = newest_time(quote, QUOTE_TIMES)
    assert at is not None, "Schwab times every quote it answers"
    return at


def _newest(*answers: dict) -> float:
    """Return the newest of Schwab's times on the quotes of `answers`."""
    return max(_at(q) for answer in answers for q in answer.values())


def _reset() -> None:
    ofls.clear_all_live_state()
    with ofls._rest_lock:
        ofls._REST_QUOTES.clear()
    lmp._by_ticker.pop(TK, None)
    with level_store._lock:
        level_store._levels.pop(TK, None)
    with server._chains_waiting_lock:
        server._chains_delivered.discard(TK)


@pytest.fixture(autouse=True)
def _clean():
    """Reset to this test's state only."""
    _reset()
    yield
    _reset()


def _daemon(at: float, held=()) -> None:
    """Return the daemon's status at `at`: Schwab's stream up, holding `held` of SPY's contracts."""
    lmp.record_feed_heartbeat(
        daemon_status(
            at,
            schwab_socket_open=True,
            held_symbols={"LEVELONE_EQUITIES": [TK], "LEVELONE_OPTIONS": list(held)},
        )
    )


def _put_chain() -> None:
    """Hand the console the chain, priced at its capture's spot as of when it began."""
    server._publish_levels(
        TK, _CHAIN, _BEGUN, chain_spot=(_SPOT, _BEGUN), now=datetime.fromtimestamp(_BEGUN, ET)
    )


def _answered(answer: dict, received: float) -> None:
    """Take the daemon's message of one /quotes answer (ChainSweep.send_quotes publishes it)."""
    pushed("optquotes", {"src": "schwab_quotes", "ts_recv": received, "answer": answer})


def _repriced(answer: dict, received: float) -> level_store.PublishedLevels:
    """Return the levels once the reprice the ticks of `answer` queued has run, at `received`.

    The pricing job runs at its own instant (server._price_waiting_chain): here, `received`.
    A second answer inside a second of the first is queued when that second ends
    (server._reprice_from_tick), while the page still shows the ticker: waited for here.
    """
    gate = threading.Event()
    server.chain_pricing.submit(gate.wait, 10)  # the job waits, as behind another ticker's
    ofs.FEED.on_tick = server._on_stream_tick  # as start_order_flow_stream sets it
    try:
        with pages() as served:
            served.open(TK)  # a page shows SPY, so its ticks reprice it
            _answered(answer, received)
            asyncio.run(until(lambda: TK in server._chains_waiting, 5 * server.REPRICE_EVERY_SEC))
        with server._chains_waiting_lock:
            job = server._chains_waiting.pop(TK)
    finally:
        ofs.FEED.on_tick = None
        gate.set()
    assert job[0] == server.REPRICE
    server._price_chain(TK, *job, datetime.fromtimestamp(received, ET))
    return levels_of(TK)


def _quoted_chain(answer: dict) -> list:
    """Return the chain, each contract of `answer` with its quote's values as sent."""
    return [
        replace(
            ct,
            contract_bid=answer[ct.symbol]["bidPrice"],
            contract_ask=answer[ct.symbol]["askPrice"],
            contract_intrinsic_value=answer[ct.symbol]["moneyIntrinsicValue"],
            contract_volume=answer[ct.symbol]["totalVolume"],
            **{f"contract_{g}": answer[ct.symbol][g] for g in _GREEKS},
        )
        if ct.symbol in answer
        else ct
        for ct in _CHAIN
    ]


def _levels_of(chain: list, at: float) -> PerStrikeView:
    """Each strike's row of `chain` priced at the capture's spot as of `at`."""
    now = datetime.fromtimestamp(at, ET)
    return compute_terrain(TK, chain, _SPOT, now=now, sessions=time_et.sessions()).per_strike


def test_an_answer_prices_the_levels_at_schwabs_time_on_it():
    """Schwab answered /quotes for 300 of SPY's contracts, timing its quotes after the chain's.

    Each of them carries the answer's bid, ask, volume and Greeks as sent, the 142 not answered
    keep the chain's own, the levels are priced with both, and the levels' time is the newest of
    Schwab's times on the quotes, never our receipt; the chain's time stays the chain's.
    """
    _daemon(_BEGUN)
    _put_chain()
    before = levels_of(TK)
    assert before.levels_ts_utc is not None
    assert before.levels_ts_utc < _newest(_FIRST)  # Schwab timed the chain's quotes earlier
    _daemon(_RECEIVED)
    c = _repriced(_FIRST, _RECEIVED)
    for got, want in zip(c.priced_chain, _quoted_chain(_FIRST), strict=True):
        assert got == want, want.symbol
    assert c.snap.per_strike == _levels_of(_quoted_chain(_FIRST), _RECEIVED)
    assert c.snap.per_strike != before.snap.per_strike
    assert (c.levels_ts_utc, c.computed_ts_utc) == (_newest(_FIRST), _BEGUN)


def test_a_later_answer_moves_the_levels_time_to_schwabs_time_on_it():
    """Schwab's second answer, for the other 142 contracts, arrives 5 s after the first.

    Every contract then carries its quote's values, and the levels' time is the newest of
    Schwab's times on the quotes of both answers.
    """
    _daemon(_BEGUN)
    _put_chain()
    _daemon(_RECEIVED)
    _repriced(_FIRST, _RECEIVED)
    _daemon(_RECEIVED + 5.0)
    c = _repriced(_SECOND, _RECEIVED + 5.0)
    for got, want in zip(c.priced_chain, _quoted_chain({**_FIRST, **_SECOND}), strict=True):
        assert got == want, want.symbol
    assert (c.levels_ts_utc, c.computed_ts_utc) == (_newest(_FIRST, _SECOND), _BEGUN)


def test_an_answer_schwab_timed_after_the_chain_is_laid_over_it_whenever_received():
    """The console holds a /quotes answer received a minute before SPY's newest chain began.

    Schwab timed its quotes after the chain's own (receipt decides nothing): every answered
    contract takes them, the levels are priced with them, and the levels' time is Schwab's.
    """
    _answered(_FIRST, _BEGUN - 60.0)
    _daemon(_BEGUN)
    _put_chain()
    c = levels_of(TK)
    for got, ct in zip(c.priced_chain, _quoted_chain(_FIRST), strict=True):
        assert got == ct, ct.symbol
    assert c.snap.per_strike == _levels_of(_quoted_chain(_FIRST), _BEGUN)
    assert c.levels_ts_utc == _newest(_FIRST) > c.computed_ts_utc == _BEGUN


def _push_held(at: float) -> None:
    """Push every LEVELONE_OPTIONS message of the held contract, Schwab's frame time `at`."""
    for content in _L1:
        pushed(
            f"optquote.{HELD}",
            verbatim_msg(
                key=HELD,
                content={**content, "key": HELD},
                src="schwab_options_l1",
                ts_recv=at,
                timestamp=round(at * 1000),
            ),
        )


def test_a_contract_the_stream_holds_takes_the_streams_values_when_schwab_timed_them_newest():
    """Schwab streams one contract, its pushes timed after its /quotes answer, which arrives later.

    Of the two the levels take the one Schwab timed newest, whatever reached us last: the
    pushes. Its Greeks and volume are the pushed ones, its bid and ask none (the stream sent
    neither), and the levels' time is the push's.
    """
    pushed_at = _at(_FIRST[HELD]) + 10.0
    _daemon(_BEGUN, held=[HELD])
    _put_chain()
    _daemon(_PUSHED, held=[HELD])
    _push_held(pushed_at)
    _daemon(_RECEIVED, held=[HELD])
    c = _repriced({HELD: _FIRST[HELD]}, _RECEIVED)
    newest = {field: value for content in _L1 for field, value in content.items()}
    got = next(ct for ct in c.priced_chain if ct.symbol == HELD)
    assert greeks_of(got) == {g: newest[g.upper()] for g in _GREEKS}
    assert (got.contract_volume, got.contract_bid, got.contract_ask) == (
        newest["TOTAL_VOLUME"],
        None,
        None,
    )
    assert c.levels_ts_utc == pushed_at


def test_a_contract_the_stream_let_go_takes_the_answers_values_and_time_not_its_pushes():
    """A contract the stream let go takes its /quotes answer's values and time, not its pushes'.

    An answer for it, then pushes while the stream held it, then the stream lets it go (the option
    rule's rotation). STAND-IN times: the answer received 10 s after the chain began, the pushes
    20 s after, the contract no longer held 30 s after. It takes the answer's values, the stream
    holding it no more, so the levels' time is the answer's: the newest of Schwab's values in
    them (Schwab's on the answer), never the time of pushes whose values they do not hold.
    """
    answered, pushed_at, let_go = _BEGUN + 10.0, _BEGUN + 20.0, _BEGUN + 30.0
    _daemon(_BEGUN)
    _put_chain()
    _answered({HELD: _FIRST[HELD]}, answered)
    _daemon(pushed_at, held=[HELD])
    _push_held(_at(_FIRST[HELD]) + 10.0)  # timed after the answer, and still not its values
    _daemon(let_go)
    server._publish_levels(TK, now=datetime.fromtimestamp(let_go, ET))
    c = levels_of(TK)
    got = next(ct for ct in c.priced_chain if ct.symbol == HELD)
    assert got == next(ct for ct in _quoted_chain({HELD: _FIRST[HELD]}) if ct.symbol == HELD)
    assert c.levels_ts_utc == _at(_FIRST[HELD])


#: Schwab's /quotes answers for the same 68 QQQ contracts from two passes of the chain sweep on
#: 2026-11-20, 10:35:55 and 10:40:06 ET (fixtures/real_qqq_quotes_two_passes_2026_11_20.json):
#: each contract's `quote` as sent and the answer's own receive time, the older first
_PASSES = [
    ({s: e["quote"] for s, e in a["answer"].items()}, a["ts_recv"])
    for a in json.loads(
        (FX / "real_qqq_quotes_two_passes_2026_11_20.json").read_text(encoding="utf-8")
    )["answers"]
]


def _console_took(*answers: tuple[dict, float]) -> None:
    """Run the console's own bus reader (streaming._bus_loop) over /quotes answers on a bus.

    Each is published as the chain sweep publishes it (`answer`, received at `ts_recv`), in the
    order given. INDUCED: the reader takes nothing until the last is published, as when the
    program's loop runs late or the sweep hands over answers back to back; then it takes its turns.
    """

    async def go():
        bus = MessageBus()
        ofs.FEED.running = True
        reader = asyncio.create_task(ofs._bus_loop(bus))
        try:
            await asyncio.sleep(0)  # the reader has subscribed and waits
            for answer, received in answers:
                bus.publish(
                    "optquotes", {"src": "schwab_quotes", "ts_recv": received, "answer": answer}
                )
            for _turn in range(20):
                await asyncio.sleep(0)
        finally:
            ofs.FEED.running = False
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    failures = ofs.FEED.apply_failures
    asyncio.run(go())
    assert ofs.FEED.apply_failures == failures, "every record applied"


def _held(symbols) -> dict:
    """Return what the console holds of each contract's /quotes answer: (Schwab's time, values)."""
    return ofls.rest_quotes(symbols)


def test_two_answers_for_different_contracts_are_both_applied_when_none_is_taken_in_between():
    """Each /quotes answer carries its own contracts: one never replaces another on the bus.

    Schwab's two answers for SPY's 442 contracts, 300 then the other 142, the second received 4 ms
    after the first (STAND-IN times). Every contract of both reaches the console with its own
    answer's values and Schwab's time on its quote.
    """
    assert len(_FIRST) == 300 and len(_SECOND) == 142 and not set(_FIRST) & set(_SECOND)
    _console_took((_FIRST, _RECEIVED), (_SECOND, _RECEIVED + 0.004))
    assert _held([*_FIRST, *_SECOND]) == {
        **{s: (_at(q), quote_values(q)) for s, q in _FIRST.items()},
        **{s: (_at(q), quote_values(q)) for s, q in _SECOND.items()},
    }


def test_the_same_answer_taken_twice_changes_nothing():
    """An answer that arrives twice leaves each contract as the first left it."""
    _console_took((_FIRST, _RECEIVED))
    once = _held(_FIRST)
    _console_took((_FIRST, _RECEIVED), (_FIRST, _RECEIVED))
    assert _held(_FIRST) == once == {s: (_at(q), quote_values(q)) for s, q in _FIRST.items()}


def test_an_older_answer_that_arrives_late_does_not_replace_a_contracts_newer_value():
    """The newest answer of a contract stands: one received before it never replaces it.

    Schwab's two answers for the same 68 QQQ contracts, four minutes apart, every contract's bid or
    ask changed between them. INDUCED: the older reaches the console after the newer.
    """
    (older, at_older), (newer, at_newer) = _PASSES
    assert at_older < at_newer and set(older) == set(newer) and len(older) == 68
    assert all(quote_values(older[s]) != quote_values(newer[s]) for s in older)
    _console_took((newer, at_newer), (older, at_older))
    assert all(_at(newer[s]) > _at(older[s]) for s in older)  # Schwab timed the newer later
    assert _held(newer) == {s: (_at(q), quote_values(q)) for s, q in newer.items()}


def test_a_console_that_takes_nothing_through_two_passes_ends_with_each_contracts_newest_value():
    """Answers wait in the order received; taken at last, each contract ends at its newest.

    A pass's answer for the 68 QQQ contracts, an answer for other contracts (SPY's 300), then the
    next pass's answer for the same 68. INDUCED: the console takes none of them until all three
    are on the bus. No answer is dropped and no older value is left standing.
    """
    (older, at_older), (newer, at_newer) = _PASSES
    between = (at_older + at_newer) / 2
    _console_took((older, at_older), (_FIRST, between), (newer, at_newer))
    assert _held([*newer, *_FIRST]) == {
        **{s: (_at(q), quote_values(q)) for s, q in newer.items()},
        **{s: (_at(q), quote_values(q)) for s, q in _FIRST.items()},
    }
