"""The option-contract rule, Schwab to the screen, through the real code.

The capture daemon's connection (capture.Daemon.run) on the real schwab-py StreamClient, logged
in to Schwab's streamer played locally with Schwab's limits (tests/schwab_stream_standin.py:
LEVELONE_OPTIONS 3,000 and OPTIONS_BOOK 100, measured live 2026-10-07); the rule's inputs on the
daemon's bus as the chain sweep and the stream publish them (follow_market); the console bound to
the daemon it runs in and its route (server.post_flow_contract). The question each test answers:
did Schwab get exactly what the rule asks for, and hold all of it.

Real data: MRVL's full chain as Schwab sent it (2,432 contracts, 21 expirations, captured
2026-09-25 12:27 ET, tests/fixtures/real_mrvl_full_chain_vs_strike_window.json), with the
underlying `last` (263.51) and `close` (258.95) Schwab sent in the same answer; SPY's 2026-11-20
contracts (442) with their stored underlying price (766.31), tests/fixtures/
real_spy_2026_11_20_chain_and_quotes.json; SPY's 2026-10-14 contracts as the console served them
(302, 242 of them with Schwab's -999 gamma and volatility), tests/fixtures/
real_spy_2026_10_14_chain_oi_zero.json. STAND-INS (named): each price reaches the daemon as a
LEVELONE_EQUITIES LAST_PRICE carrying the chain answer's price; the rule is applied at each
chain's capture time (the daemon's clock).
"""

from __future__ import annotations

import asyncio
import json
import math
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from itertools import zip_longest
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse

import live_market_plane as lmp
import live_price_rows
import server
import time_et
from app.market_data.schwab.streaming import capture
from app.options.order_flow import streaming as ofs
from calc.terrain_engine import strike_window
from calibration.complete_chain_capture import CAPTURE_BASIS
from feed.chain_sweep import chain_messages
from feed.connection import SERVICES, SymbolLimit
from feed.schwab_client import flatten_chain_contracts
from option_contract import OptionContract, read_chain
from state import level_store
from stream_spine import LOG, CaptureWriter, HealthRegistry, MessageBus, held_key, verbatim_msg
from tests.capture_store import store_capture
from tests.feed_live_helper import on_the_bus
from tests.real_chains import CRWD, MRVL, SPY_FULL, TSLA, strike_of, symbol_of
from tests.schwab_rest_standin import LocalSchwab
from tests.schwab_stream_standin import LocalStreamer
from tests.shared_helpers import expiration_of, until
from time_et import ET

_FX = Path(__file__).parent / "fixtures"
_MRVL = json.loads((_FX / "real_mrvl_full_chain_vs_strike_window.json").read_text(encoding="utf-8"))
_SPY = json.loads((_FX / "real_spy_2026_11_20_chain_and_quotes.json").read_text(encoding="utf-8"))
_SPY_NO_GAMMA = json.loads(
    (_FX / "real_spy_2026_10_14_chain_oi_zero.json").read_text(encoding="utf-8")
)
CHAINS = {"MRVL": flatten_chain_contracts(_MRVL["full"]), "SPY": _SPY["chain"]}
PRICES = {"MRVL": _MRVL["full"]["underlying"]["last"], "SPY": _SPY["spot"]}
MRVL_CLOSE = _MRVL["full"]["underlying"]["close"]
CAPTURED = _MRVL["captured_utc"]
L1, BOOK = "LEVELONE_OPTIONS", "OPTIONS_BOOK"
_MARK = "ZZTAKEN"  # a ticker no test streams: its price marks what the follower has taken


def _expires(ct: dict) -> float:
    return datetime.fromisoformat(ct["expirationDate"]).timestamp()


def _order(ct: dict, price: float) -> tuple:
    """Ed's order among contracts equally near the heatmap's corner: the highest Schwab gamma first.

    Absent, -999, or a -999 volatility is no gamma, last; of equal gammas the nearest
    expiration, then the strike nearest the price (the lower of two), calls before puts.
    """
    rest = (
        _expires(ct),
        abs(ct["strikePrice"] - price),
        ct["strikePrice"],
        ct["putCall"],
        ct["symbol"],
    )
    gamma = ct.get("gamma")
    if isinstance(gamma, (int, float)) and gamma != -999 and ct.get("volatility") != -999:
        return (0, -gamma, *rest)
    return (1, *rest)


#: Schwab's limit on each option service, as its own code-19 answers on the daemon's connection
#: stated it (2026-10-07: "(LEVELONE_OPTIONS=3000, DISCARDED=1)", "(OPTIONS_BOOK=100, ...)"):
#: the stand-in streamer's, never the daemon's
SCHWAB_LIMITS = {L1: 3000, BOOK: 100}
#: INDUCED statement times: one that has not aged, whatever the wall clock reads (a limit that
#: stands), and one from long ago (a limit a day old: asked past once, connection.LIMIT_STANDS_SEC)
NOT_AGED, LONG_AGO = math.inf, 0.0


def by_definition(contracts: list[dict], price: float, now: float) -> list[str]:
    """Return the rule's order of a chain, from its definition.

    Its contracts not expired at `now` (Schwab's expirationDate), the ones the heatmap shows
    first (operator 2026-11-10: "it is our code"): by the larger of the expiration's place among
    the chain's expirations and twice the strike's count of listed strikes from the one nearest
    the price (the lower of two equally near), then in Ed's order.
    """
    live = [c for c in contracts if _expires(c) > now]
    expirations = sorted({_expires(c) for c in live})
    strikes = sorted({c["strikePrice"] for c in live})
    centre = min(range(len(strikes)), key=lambda i: (abs(strikes[i] - price), strikes[i]))

    def distance(c: dict) -> int:
        return max(
            expirations.index(_expires(c)), 2 * abs(strikes.index(c["strikePrice"]) - centre)
        )

    return [c["symbol"] for c in sorted(live, key=lambda c: (distance(c), *_order(c, price)))]


def recorded_by_definition(contracts: list[dict], now: float) -> set[str]:
    """Return a chain's recorded contracts, from their definition.

    Every contract of its soonest expiration not passed at `now`.
    """
    live = [c for c in contracts if _expires(c) > now]
    soonest = min(_expires(c) for c in live)
    return {c["symbol"] for c in live if _expires(c) == soonest}


def _dealt(rows: list[list[str]]) -> list[str]:
    """Each row's first, then each row's second, ..."""
    return [s for row in zip_longest(*rows) for s in row if s is not None]


def _rule(
    chains: dict,
    prices: dict,
    now: float,
    watchlist: list[str],
    flow: str | None = None,
    shown: tuple[str, ...] = (),
    limits: Mapping[str, int | None] = SCHWAB_LIMITS,
    picked: tuple[tuple[str, str], ...] = (),
) -> dict[str, set[str]]:
    """Return what Schwab holds, in the rule's order.

    The Flow contract; every contract of each (ticker, expirationDate) a page picked
    (`picked`); every ticker's recorded contracts; every contract of the tickers a page shows
    (`shown`); every other ticker's. Each group dealt across its tickers: each ticker's first,
    each one's second, ... Up to the limit Schwab stated on each service (`limits`): asked for
    more, Schwab states its limit and the daemon asks once more, for the first that many.
    """
    ranked = {tk: by_definition(chains[tk], prices[tk], now) for tk in watchlist}
    on_expiry = [
        {c["symbol"] for c in chains[tk] if c["expirationDate"] == expiration}
        for tk, expiration in sorted(picked)
    ]
    chosen = [
        [s for s in ranked[tk] if s in symbols]
        for (tk, _e), symbols in zip(sorted(picked), on_expiry, strict=True)
    ]
    windows = {tk: recorded_by_definition(chains[tk], now) for tk in watchlist}
    recorded = [[s for s in ranked[tk] if s in windows[tk]] for tk in watchlist]
    on_page = [ranked[tk] for tk in watchlist if tk in shown]
    order = list(
        dict.fromkeys(
            [
                *([flow] if flow else ()),
                *_dealt(chosen),
                *_dealt(recorded),
                *_dealt(on_page),
                *_dealt(list(ranked.values())),
            ]
        )
    )
    return {svc: set(order[: limits[svc]]) for svc in (L1, BOOK)}


class _Market:
    """Schwab's streamer (with its limits) and REST host played locally, the daemon on them.

    Its bus is fed as the chain sweep and the stream feed it. `stated`: the limits Schwab stated
    before this daemon started, as its start reads them (capture.stored_limits); `lag`: how late
    Schwab's answers reach it; `db`: the database its writer records every message in.
    """

    def __init__(
        self,
        tmp_path,
        watchlist: list[str],
        clock,
        keeps_what_fits: bool = True,
        *,
        stated=(),
        lag: float = 0.0,
        db: Path | None = None,
    ):
        self.streamer = LocalStreamer(SCHWAB_LIMITS, {}, lag, keeps_what_fits=keeps_what_fits)
        self.rest = LocalSchwab(self.streamer.url)
        tmp_path.mkdir(exist_ok=True)  # a market of its own in a test that runs two
        self.client = self.rest.client(tmp_path)
        self.bus = MessageBus()
        self.daemon = capture.Daemon(
            self.bus, HealthRegistry(), watchlist, limits=stated, clock=clock
        )
        self.db = db
        self.marks = 0  # the prices taken() has published

    def chain(self, tk: str, ts: float = CAPTURED, contracts: list[dict] | None = None) -> None:
        for topic, msg in chain_messages(
            tk, CHAINS[tk] if contracts is None else contracts, ts, None, None, False
        ):
            self.bus.publish(topic, msg)

    def price(self, tk: str, last: float) -> None:
        self.bus.publish(
            f"quote.{tk}",
            verbatim_msg(
                key=tk,
                src="schwab_l1",
                ts_recv=self.daemon.clock(),
                content={"key": tk, "LAST_PRICE": last},
            ),
        )

    async def taken(self) -> None:
        """Wait until the daemon's market follower has taken every message published before.

        A price for a ticker no test uses goes on the bus after them, and is taken in turn: the
        follower takes each topic's messages in order, and a chain published before it woke its
        own reader first.
        """
        self.marks += 1
        self.price(_MARK, self.marks)
        await until(lambda: live_price_rows.spot(_MARK) == self.marks)

    def holds(self, want: dict[str, set[str]]) -> bool:
        return all(
            set(self.daemon.connection.held[s]) == want[s] == set(self.streamer.held[s])
            for s in (L1, BOOK)
        )

    def run(self, steps) -> None:
        async def go():
            stop = asyncio.Event()
            tasks = [
                asyncio.create_task(self.daemon.run(lambda: self.client, stop)),
                asyncio.create_task(self.daemon.follow_market(stop)),
            ]
            if self.db is not None:  # the Recorder, as capture.run starts it
                record = CaptureWriter(self.db, batch_rows=1, batch_sec=0.01)
                every = self.bus.subscribe("", policy=LOG)
                tasks.append(asyncio.create_task(record.run(every, stop=stop)))
            try:
                await steps(self)
            finally:
                stop.set()
                await asyncio.wait_for(asyncio.gather(*tasks), 10)

        try:
            asyncio.run(go())
        finally:
            self.streamer.close()
            self.rest.close()
            for tk in [*CHAINS, _MARK]:  # the plane rows these prices wrote
                lmp._by_ticker.pop(tk, None)


def _answers(streamer, service: str) -> list[int]:
    return [
        a["response"][0]["content"]["code"]
        for a in streamer.answers
        if a["response"][0]["service"] == service
    ]


def _both_arrive(want):
    """Give a market its steps: MRVL's and SPY's chains and prices arrive; Schwab holds `want`."""

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.holds(want))

    return steps


async def _in_turn(m, alone: dict[str, set[str]], both: dict[str, set[str]]) -> None:
    """MRVL's chain and price arrive and Schwab holds `alone`; then SPY's, and it holds `both`.

    One request is answered before the next change is asked, so what Schwab is asked and what
    it answers are the same on every run.
    """
    for tk, want in (("MRVL", alone), ("SPY", both)):
        m.chain(tk)
        m.price(tk, PRICES[tk])
        await until(lambda want=want: m.holds(want))


@pytest.mark.parametrize("keeps_what_fits", [True, False])
def test_each_ticker_streams_its_highest_gamma_contracts_within_schwabs_limits(
    tmp_path, keeps_what_fits
):
    """MRVL and SPY on the watchlist: Schwab is asked for every contract of both, on each service.

    LEVELONE_OPTIONS holds them all (MRVL's 2,432 and the 442 of SPY's 2026-11-20, under its
    3,000) and refuses nothing. OPTIONS_BOOK refuses, stating its limit of 100, and is asked
    once more, a SUBS of the first 100 of the rule's order (each ticker's highest gamma, dealt in
    turn), which it holds: whichever symbols of the refused request Schwab kept, the first that
    fit (its second answer then that the command succeeded) or none (induced: Schwab's recorded
    refusals of a request with room left all kept as many as fit; then that it failed).
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED, keeps_what_fits)
    market.run(_both_arrive(want))
    assert (len(want[L1]), len(want[BOOK])) == (2432 + 442, 100)
    book, second = _answers(market.streamer, BOOK), 0 if keeps_what_fits else 24
    assert set(_answers(market.streamer, L1)) == {0} and book[:2] == [19, second] and book[-1] == 0
    subs = [len(keys) for command, keys in market.streamer.asked(BOOK) if command == "SUBS"]
    assert subs[0] > 100 and subs[1:] == [100], "asked again once, within the limit Schwab stated"


def test_a_contract_without_gamma_streams_after_the_ones_with_it_that_are_equally_near(tmp_path):
    """SPY's 2026-10-14 chain as the console served it: 60 contracts with Schwab's gamma.

    And 242 with -999, one expiration. OPTIONS_BOOK's 100 are every contract nearer the price
    than the last strike count it reaches, and of the contracts that far, the ones with gamma
    before any without.
    """
    contracts, price, ts = (
        _SPY_NO_GAMMA["contracts"],
        _SPY_NO_GAMMA["priced_at_spot"],
        _SPY_NO_GAMMA["chain_as_of_ts_utc"],
    )
    with_gamma = {c["symbol"] for c in contracts if c["gamma"] != -999}
    want = _rule({"SPY": contracts}, {"SPY": price}, ts, ["SPY"])
    market = _Market(tmp_path, ["SPY"], lambda: ts)

    async def steps(m):
        m.chain("SPY", ts, contracts)
        m.price("SPY", price)
        await until(lambda: m.holds(want))

    market.run(steps)
    strikes = sorted({c["strikePrice"] for c in contracts})
    centre = strikes.index(min(strikes, key=lambda k: (abs(k - price), k)))
    far = {c["symbol"]: abs(strikes.index(c["strikePrice"]) - centre) for c in contracts}
    edge = max(far[s] for s in want[BOOK])
    at_edge = {s for s in far if far[s] == edge}
    assert len(with_gamma) == 60 and len(want[BOOK]) == 100
    assert {s for s in far if far[s] < edge} < want[BOOK]
    assert not (at_edge - want[BOOK]) & with_gamma or (at_edge & want[BOOK]) <= with_gamma
    assert len(want[L1]) == len(contracts)


def test_a_price_tick_asks_schwab_for_nothing_and_the_next_chain_only_the_difference(tmp_path):
    """MRVL moves from Schwab's last (263.51) to its close (258.95): nothing is asked.

    Its next chain, after its 2026-09-25 contracts expire at 20:00 UTC (Schwab still lists
    them), is ordered at the close price: on each option service one UNSUBS of the contracts
    that left and one ADD of those that came (none on LEVELONE_OPTIONS, which held every
    contract), and no 2026-09-25 contract streams anywhere.
    """
    clock = [CAPTURED]
    expired = {c["symbol"] for c in CHAINS["MRVL"] if c["expirationDate"].startswith("2026-09-25")}
    after = _expires(next(c for c in CHAINS["MRVL"] if c["symbol"] in expired)) + 60
    before = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    then = _rule(CHAINS, {**PRICES, "MRVL": MRVL_CLOSE}, after, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: clock[0])
    sent: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.holds(before))
        sent.update({s: len(m.streamer.asked(s)) for s in (L1, BOOK)})
        m.price("MRVL", MRVL_CLOSE)
        await m.taken()
        sent["after_tick"] = {s: len(m.streamer.asked(s)) for s in (L1, BOOK)}
        clock[0] = after
        m.chain("MRVL", after)
        await until(lambda: m.holds(then))

    market.run(steps)
    assert sent["after_tick"] == {s: sent[s] for s in (L1, BOOK)}, (
        "a price tick asks Schwab for nothing"
    )
    for svc in (L1, BOOK):
        moved = [(c, sorted(k)) for c, k in market.streamer.asked(svc)[sent[svc] :]]
        left, came = sorted(before[svc] - then[svc]), sorted(then[svc] - before[svc])
        assert moved == [(c, k) for c, k in (("UNSUBS", left), ("ADD", came)) if k], svc
        assert before[svc] != then[svc] and not expired & then[svc]
    assert expired & before[BOOK]
    assert then[L1] < before[L1] and then[BOOK] - before[BOOK]  # nothing to add, and an ADD


def test_a_chain_that_arrives_later_is_fitted_within_the_limit_schwab_stated(tmp_path):
    """MRVL's chain arrives alone, and SPY's once Schwab holds MRVL's contracts.

    OPTIONS_BOOK holds MRVL's first 100 of the rule's order, and has stated its limit. SPY's
    chain is fitted within it: one UNSUBS of MRVL's that give way and one ADD of as many of
    SPY's (its recorded contracts, dealt in turn with MRVL's: half the books each).
    LEVELONE_OPTIONS, which refused nothing, is asked for SPY's 442 on top. Schwab refuses
    nothing more: no contract past a limit it stated is asked for.
    """
    alone = _rule(CHAINS, PRICES, CAPTURED, ["MRVL"])
    both = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    sent: dict = {}

    async def steps(m):
        m.chain("MRVL")
        m.price("MRVL", PRICES["MRVL"])
        await until(lambda: m.holds(alone))
        sent.update({s: len(m.streamer.asked(s)) for s in (L1, BOOK)})
        sent["answers"] = len(m.streamer.answers)
        m.chain("SPY")
        m.price("SPY", PRICES["SPY"])
        await until(lambda: m.holds(both))

    market.run(steps)
    for svc in (L1, BOOK):
        moved = [(c, sorted(k)) for c, k in market.streamer.asked(svc)[sent[svc] :]]
        left, came = sorted(alone[svc] - both[svc]), sorted(both[svc] - alone[svc])
        assert moved == [(c, k) for c, k in (("UNSUBS", left), ("ADD", came)) if k], svc
    spys = {c["symbol"] for c in CHAINS["SPY"]} & both[BOOK]
    recorded = recorded_by_definition(CHAINS["SPY"], CAPTURED)
    assert both[BOOK] - alone[BOOK] == spys and spys < recorded, "SPY's books: recorded ones"
    assert len(alone[BOOK] - both[BOOK]) == len(spys) == 50
    assert alone[L1] < both[L1] and len(both[L1] - alone[L1]) == 442
    later = [
        a["response"][0]["content"]["code"] for a in market.streamer.answers[sent["answers"] :]
    ]
    assert later and set(later) == {0}, "Schwab refused nothing after it stated its limit"


def _logins(m) -> int:
    return len([r for r in m.streamer.requests if r["command"] == "LOGIN"])


def _codes(streamer, since: int = 0) -> set[int]:
    """Return the codes of the answers Schwab gave from its `since`-th on, on every service."""
    return {a["response"][0]["content"]["code"] for a in streamer.answers[since:]}


def _keys(asked: list[tuple[str, list[str]]]) -> list[tuple[str, set[str]]]:
    return [(command, set(keys)) for command, keys in asked]


def test_a_new_connection_is_asked_within_the_limit_schwab_stated(tmp_path):
    """Schwab drops the socket once it holds the rule's contracts.

    A limit Schwab stated is the service's, not the connection's. The next connection, a session
    that holds nothing, is asked for every contract again on LEVELONE_OPTIONS (under its 3,000,
    which Schwab never had to state) and once for the first 100 on OPTIONS_BOOK: Schwab refuses
    nothing on it, and holds the rule's contracts as before.
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    sent: dict = {}

    async def steps(m):
        await _in_turn(m, _rule(CHAINS, PRICES, CAPTURED, ["MRVL"]), want)
        sent.update({s: len(m.streamer.asked(s)) for s in (L1, BOOK)})
        sent["answers"] = len(m.streamer.answers)
        await m.daemon.connection.stream._socket.close()  # the socket is gone
        await until(lambda: _logins(m) == 2 and m.holds(want))

    market.run(steps)
    again = {s: market.streamer.asked(s)[sent[s] :] for s in (L1, BOOK)}
    assert {k for _c, keys in again[L1] for k in keys} == want[L1], "every contract, once again"
    assert _keys(again[BOOK]) == [("SUBS", want[BOOK])], "the first 100, asked once"
    assert _codes(market.streamer, sent["answers"]) == {0}, "the new connection is refused nothing"
    refused = _answers(market.streamer, BOOK).count(19)
    assert refused == 1, "the first connection's one request past the limit, in one message"


def test_a_start_given_schwabs_limits_asks_within_them_and_holds_the_same_contracts(tmp_path):
    """Two starts on the same chains: one that knows no limit, one given the limits Schwab stated.

    MRVL and SPY's whole chain of 2026-11-09 (more contracts than LEVELONE_OPTIONS' 3,000), at
    SPY's capture time. The first start asks past both limits, is refused, and asks once more
    within what Schwab stated. The second is given those limits, as a start reads them from the
    record (capture.stored_limits): no request of its own goes past one, Schwab refuses nothing,
    and it holds the same contracts as the first, the rule's first 3,000 and first 100.
    """
    now = SPY_FULL.now.timestamp()
    chains = {"MRVL": CHAINS["MRVL"], "SPY": SPY_FULL.chain}
    prices = {"MRVL": PRICES["MRVL"], "SPY": SPY_FULL.spot}
    want = _rule(chains, prices, now, ["MRVL", "SPY"])
    held: list[dict[str, set[str]]] = []

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk, now, chains[tk])
            m.price(tk, prices[tk])
        await until(lambda: m.holds(want))
        held.append({s: set(m.streamer.held[s]) for s in (L1, BOOK)})

    untold = _Market(tmp_path / "untold", ["MRVL", "SPY"], lambda: now)
    untold.run(steps)
    stated = [SymbolLimit(svc, limit, NOT_AGED) for svc, limit in SCHWAB_LIMITS.items()]
    told = _Market(tmp_path / "told", ["MRVL", "SPY"], lambda: now, stated=stated)
    told.run(steps)
    assert held[0] == held[1] == want, "the same contracts, with and without the limits"
    assert (len(want[L1]), len(want[BOOK])) == (3000, 100)
    assert {19} < _codes(untold.streamer), "untold, it was refused on its way there"
    assert _codes(told.streamer) == {0}, "told, it is refused nothing"
    for svc in (L1, BOOK):
        now_held: set[str] = set()
        for command, keys in told.streamer.asked(svc):
            now_held = now_held - set(keys) if command == "UNSUBS" else now_held | set(keys)
            assert len(now_held) <= SCHWAB_LIMITS[svc], "no request of its own goes past a limit"


@pytest.mark.parametrize(
    ("remembered", "first_request", "holds"),
    [
        (150, [150, 100], 100),  # Schwab's limit is lower: its refusal replaces what was held
        (50, [50], 50),  # Schwab would take more: it states nothing, and the 50 stand
    ],
)
def test_a_limit_from_an_older_statement_stands_until_schwab_states_another(
    tmp_path, remembered, first_request, holds
):
    """A start given a limit for OPTIONS_BOOK that is not the 100 Schwab holds it to.

    INDUCED: Schwab has stated 100 in every refusal recorded; the daemon is given `remembered`.
    Over Schwab's limit, its first request is refused, the refusal states 100, and it asks once
    more for the first 100 (the refusal's two answers are one statement). Under it, Schwab has
    nothing to refuse and states nothing, so the limit it was given stands: no number of ours
    is put in its place.
    """
    limits = {L1: 3000, BOOK: holds}
    alone = _rule(CHAINS, PRICES, CAPTURED, ["MRVL"], limits=limits)
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"], limits=limits)
    stated = [SymbolLimit(BOOK, remembered, NOT_AGED)]
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED, stated=stated)
    market.run(lambda m: _in_turn(m, alone, want))
    subs = [len(keys) for command, keys in market.streamer.asked(BOOK) if command == "SUBS"]
    assert subs == first_request
    assert _limits(market) == {**dict.fromkeys(SERVICES), BOOK: holds}
    assert _answers(market.streamer, BOOK).count(19) == len(first_request) - 1


def test_a_limit_schwab_states_anew_replaces_the_one_held_on_this_and_the_next_connection(tmp_path):
    """Schwab holds OPTIONS_BOOK's 100, then refuses the next change stating a limit of 60.

    INDUCED: Schwab has never stated another limit than 100; here its limit falls to 60 while
    the connection holds 100. SPY is removed from the watchlist: the ADD of MRVL's contracts
    that take its place is refused with the new number, and the daemon asks once more, a SUBS of
    the first 60. The socket then drops: the next connection is asked for those 60, once.
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL"], limits={L1: 3000, BOOK: 60})
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    sent: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.holds(_rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])))
        m.streamer.limits[BOOK] = 60
        m.daemon.console_frame({"op": "watchlist", "action": "remove", "ticker": "SPY", "id": 1})
        await until(lambda: m.holds(want))
        sent["asked"] = len(m.streamer.asked(BOOK))
        sent["answers"] = len(m.streamer.answers)
        await m.daemon.connection.stream._socket.close()  # the socket is gone
        await until(lambda: _logins(m) == 2 and m.holds(want))

    market.run(steps)
    before = market.streamer.asked(BOOK)[: sent["asked"]]
    assert _keys(before[-1:]) == [("SUBS", want[BOOK])], "asked once more, for the first 60"
    assert len(want[BOOK]) == 60 and _limits(market)[BOOK] == 60
    assert _keys(market.streamer.asked(BOOK)[sent["asked"] :]) == [("SUBS", want[BOOK])]
    assert _codes(market.streamer, sent["answers"]) == {0}, "the next connection is refused nothing"


def test_a_connection_lost_before_schwabs_refusal_arrives_learns_the_limit_on_the_next(tmp_path):
    """Schwab's answers arrive a second late, and the socket drops before the refusal does.

    INDUCED: the lag, and the drop. The first connection asked OPTIONS_BOOK past its limit and
    ended with no answer to that request: nothing was stated to it, so nothing is held as a
    limit. The next connection asks in full again, hears the refusal, asks once more for the
    first 100 and holds the rule's contracts: an answer that never came teaches nothing.
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED, lag=1.0)
    seen: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.streamer.asked(BOOK))  # Schwab has the request past its limit
        seen["limit"] = m.daemon.connection.limit[BOOK]  # and its refusal is still on its way
        seen["asked"] = len(m.streamer.asked(BOOK))
        await m.daemon.connection.stream._socket.close()  # the socket is gone
        await until(lambda: _logins(m) == 2 and m.holds(want))

    market.run(steps)
    assert seen["limit"] is None, "the first connection ended before Schwab's refusal arrived"
    subs = [
        len(keys)
        for command, keys in market.streamer.asked(BOOK)[seen["asked"] :]
        if command == "SUBS"
    ]
    assert subs[0] > 100 and subs[-1] == 100, "asked in full again, then within the limit stated"
    assert _limits(market)[BOOK] == 100


def _limits(market) -> dict[str, int | None]:
    """Return the connection's limit per service, the number Schwab stated (None: none held)."""
    return {
        s: None if v is None else v.symbol_limit for s, v in market.daemon.connection.limit.items()
    }


def test_a_limit_stated_a_day_ago_is_asked_past_once_and_stated_again(tmp_path):
    """Operator 2026-11-28: ask past each stated limit once a day, so a raise is found.

    OPTIONS_BOOK's 100, stated long ago (INDUCED: LONG_AGO). The first request asks for the
    whole order past it; Schwab refuses, stating 100 again, and the daemon asks once more for
    the first 100. The limit is the new statement; the contracts held are the same as a start
    told 100 holds.
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    stated = [SymbolLimit(BOOK, 100, LONG_AGO)]
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED, stated=stated)
    market.run(_both_arrive(want))
    subs = [len(keys) for command, keys in market.streamer.asked(BOOK) if command == "SUBS"]
    assert subs[0] > 100 and subs[-1] == 100, "asked past it once, then within today's statement"
    assert 19 in _answers(market.streamer, BOOK)
    assert _limits(market)[BOOK] == 100
    stated_now = market.daemon.connection.limit[BOOK]
    assert stated_now is not None and stated_now.limit_stated_ts > LONG_AGO, "stated again, now"


def test_a_limit_schwab_has_raised_is_found_by_the_days_ask_and_no_longer_held(tmp_path):
    """INDUCED: Schwab now takes every contract the rule wants on OPTIONS_BOOK.

    The 100 it stated long ago is asked past once; Schwab takes the whole order and refuses
    nothing. The old limit no longer holds: none is held, and every contract is.
    """
    stated = [SymbolLimit(BOOK, 100, LONG_AGO)]
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED, stated=stated)
    market.streamer.limits[BOOK] = 1_000_000
    unlimited = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"], limits={L1: 3000, BOOK: None})
    market.run(_both_arrive(unlimited))
    assert len(unlimited[BOOK]) > 100
    assert _limits(market)[BOOK] is None
    assert 19 not in _answers(market.streamer, BOOK)
    assert set(market.streamer.held[BOOK]) == unlimited[BOOK]


def test_a_restart_reads_schwabs_limit_from_the_record_and_asks_within_it(tmp_path):
    """The program runs, stops and starts again on the same database (ed.db's stream tables).

    The first run knows no limit: OPTIONS_BOOK refuses its request, stating 100, and the Recorder
    writes that answer as sent (stream_subscriptions). LEVELONE_OPTIONS holds every contract and
    states nothing. The next start reads the record (capture.stored_limits): OPTIONS_BOOK's 100,
    and none for LEVELONE_OPTIONS, the half Schwab never stated. It asks OPTIONS_BOOK once, for
    the first 100; Schwab refuses nothing and holds the same contracts as before the stop.
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    db = tmp_path / "ed.db"
    assert capture.stored_limits(db) == [], "a first start: no database yet, no limit stated"
    first = _Market(tmp_path / "first", ["MRVL", "SPY"], lambda: CAPTURED, db=db)
    first.run(lambda m: _in_turn(m, _rule(CHAINS, PRICES, CAPTURED, ["MRVL"]), want))
    stated = capture.stored_limits(db)
    assert [(s.service, s.symbol_limit) for s in stated] == [(BOOK, 100)], (
        "its stated limit, and none where it stated none"
    )
    again = _Market(tmp_path / "again", ["MRVL", "SPY"], lambda: CAPTURED, stated=stated, db=db)
    again.run(_both_arrive(want))
    # the first run's one request past the limit went in one message, refused
    assert _answers(first.streamer, BOOK).count(19) == 1 and _codes(again.streamer) == {0}
    first_asked = [len(keys) for _command, keys in again.streamer.asked(BOOK)[:1]]
    assert first_asked == [len(want[BOOK])] == [100], (
        "asked within the limit from its first request"
    )
    assert capture.stored_limits(db) == stated, "the statement stands in the record"


def _stored(db: Path, tk: str, ts: float, contracts: list[dict]) -> None:
    """INDUCED: `tk`'s chain stored as the capture taken at `ts`, every expiry of it.

    As the sweep stores a day's close capture (stream_spine.persist_complete_chain_capture), one
    row per expiry, each at the chain's one spot and time.
    """
    for expiry in sorted({c["expirationDate"][:10] for c in contracts}):
        assert store_capture(
            db,
            ticker=tk,
            expiry=expiry,
            contracts=[c for c in contracts if c["expirationDate"][:10] == expiry],
            spot=PRICES[tk],
            chain_spot=PRICES[tk],
            chain_spot_ts=ts,
            completeness_basis=CAPTURE_BASIS,
            ts_utc=ts,
        )


def test_a_start_asks_for_a_tickers_contracts_from_its_stored_chain_as_its_price_arrives(
    tmp_path,
):
    """A start: MRVL's chain was stored before the stop, and the sweep has read none since.

    INDUCED: MRVL's real chain stored as its capture (state.capture_store reads it back from the
    record once), and no chain on the bus. The start takes it into the option rule as the
    connection starts (Daemon.take_stored_chains, as capture.run starts it): its recorded window
    is placed at once, before any price, and nothing is asked without one; its price arrives and
    Schwab holds the rule's contracts, as it does once the sweep delivers the same chain. Without
    it nothing was asked until the sweep reached the ticker, minutes into a start (3.5 to 8
    minutes of no option stream after each start of 2026-11-20).
    """
    db = tmp_path / "ed.db"
    _stored(db, "MRVL", CAPTURED, CHAINS["MRVL"])
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL"])
    market = _Market(tmp_path, ["MRVL"], lambda: CAPTURED)
    seen: dict = {}

    async def steps(m):
        await m.daemon.take_stored_chains(db)
        seen["window"] = m.daemon.saved_options
        seen["held"] = {s: set(m.daemon.connection.held[s]) for s in (L1, BOOK)}
        m.price("MRVL", PRICES["MRVL"])
        await until(lambda: m.holds(want))

    market.run(steps)
    assert seen["window"] == recorded_by_definition(CHAINS["MRVL"], CAPTURED), (
        "its recorded window is placed at once, so its quotes are recorded as they stream"
    )
    assert seen["held"] == {L1: set(), BOOK: set()}, "nothing is asked before its price"


def test_a_stored_chain_taken_after_the_sweeps_newer_one_changes_nothing(tmp_path):
    """The sweep's chain arrives before the start has taken the ticker's stored one.

    INDUCED: MRVL's stored capture is its whole chain at CAPTURED; the sweep's chain a minute
    later lists only its two soonest expirations. The stored one is taken after it, older: the
    window and the order that stand are the sweep's, whichever was laid out first.
    """
    db = tmp_path / "ed.db"
    _stored(db, "MRVL", CAPTURED, CHAINS["MRVL"])
    soonest = sorted({c["expirationDate"] for c in CHAINS["MRVL"]})[:2]
    fresh = [c for c in CHAINS["MRVL"] if c["expirationDate"] in soonest]
    want = _rule({"MRVL": fresh}, PRICES, CAPTURED, ["MRVL"])
    whole = _rule(CHAINS, PRICES, CAPTURED, ["MRVL"])
    assert want[L1] < whole[L1], "the two chains ask Schwab for different contracts"
    market = _Market(tmp_path, ["MRVL"], lambda: CAPTURED)
    seen: dict = {}

    async def steps(m):
        m.chain("MRVL", CAPTURED + 60, fresh)
        m.price("MRVL", PRICES["MRVL"])
        await until(lambda: m.holds(want))
        await m.daemon.take_stored_chains(db)
        await m.taken()
        seen["held"] = {s: set(m.daemon.connection.held[s]) for s in (L1, BOOK)}

    market.run(steps)
    assert seen["held"] == {s: want[s] for s in (L1, BOOK)}, "the sweep's chain's contracts stand"
    assert market.daemon._chain_ts["MRVL"] == CAPTURED + 60, "the sweep's newer chain stands"


def test_the_rule_orders_a_chain_at_the_price_rows_price_and_waits_while_it_has_none(tmp_path):
    """The option rule's price is the price row's (live_price_rows.price_row).

    Not a second read of LAST_PRICE. Induced condition: after MRVL's last (263.51), Schwab marks
    LAST_PRICE invalid (-999), so the row has no price. MRVL's next chain, after its 2026-09-25
    contracts expire, is not ordered at the last price: the contracts held stay as they were.
    It is ordered at the next price Schwab sends (its close, 258.95). The contracts recorded
    read no price: they move to the next expiration as soon as the 2026-09-25 contracts' time
    has run out, and the price changes nothing of them.
    """
    clock = [CAPTURED]
    expired = {c["symbol"] for c in CHAINS["MRVL"] if c["expirationDate"].startswith("2026-09-25")}
    after = _expires(next(c for c in CHAINS["MRVL"] if c["symbol"] in expired)) + 60
    before = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    then = _rule(CHAINS, {**PRICES, "MRVL": MRVL_CLOSE}, after, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: clock[0])
    held: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.holds(before))
        recorded = m.daemon.saved_options
        m.price("MRVL", -999)
        clock[0] = after
        m.chain("MRVL", after)
        await m.taken()
        held.update(
            {s: set(m.daemon.connection.held[s]) for s in (L1, BOOK)},
            recorded=(recorded, m.daemon.saved_options),
        )
        m.price("MRVL", MRVL_CLOSE)
        await until(lambda: m.holds(then))
        held["then_recorded"] = m.daemon.saved_options

    market.run(steps)
    assert {s: held[s] for s in (L1, BOOK)} == {s: before[s] for s in (L1, BOOK)}, (
        "no chain is ordered at a price the row does not hold"
    )
    assert held["recorded"][1] != held["recorded"][0], (
        "the recorded window moves with the expiration, the row's price or not"
    )
    assert held["then_recorded"] == held["recorded"][1]  # the next price changes nothing of it
    assert expired & before[L1] and not expired & then[L1]  # the next chain moved what is held


def test_a_chains_contracts_are_asked_while_the_levels_are_being_priced(tmp_path):
    """MRVL's and SPY's chains arrive while the levels' pricing thread is busy.

    INDUCED: the pricing thread (server.chain_pricing) is held by the test's own job, as it is
    behind every ticker's pricing after a start. Schwab is asked for the rule's contracts and
    holds them all the same: the rule's order waits for no pricing.
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    gate = threading.Event()
    pricing = server.chain_pricing.submit(gate.wait, 60)
    try:
        market.run(_both_arrive(want))
        assert not pricing.done(), "the pricing thread was held throughout"
    finally:
        gate.set()
        server.chain_pricing.submit(lambda: None).result(timeout=60)


def test_a_chain_ordered_at_its_first_price_holds_no_price_row_back(tmp_path):
    """MRVL's chain arrives before its price, and its price while the pricing thread is busy.

    INDUCED: the pricing thread held by the test's own job, from the moment the chain waits for
    its price. The price orders the chain, Schwab holds the rule's contracts, and the next price
    row (the mark's) is taken: the follower that takes every ticker's price row waits for no
    pricing.
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    gate = threading.Event()
    pricing: list = []

    async def steps(m):
        m.chain("MRVL")
        await until(lambda: "MRVL" in m.daemon._chains)  # it waits for its price
        pricing.append(server.chain_pricing.submit(gate.wait, 60))
        m.price("MRVL", PRICES["MRVL"])
        await m.taken()
        await until(lambda: m.holds(want))

    try:
        market.run(steps)
        assert not pricing[0].done(), "the pricing thread was held throughout"
    finally:
        gate.set()
        server.chain_pricing.submit(lambda: None).result(timeout=60)


def _read_clock(at: list[float]) -> tuple[list[float], Callable[[], float]]:
    """Return a daemon's clock that reads `at[0]`, and the list of every time it was read."""
    reads: list[float] = []

    def clock() -> float:
        reads.append(at[0])
        return at[0]

    return reads, clock


async def _order_waits(m: _Market, gate: threading.Event) -> None:
    """MRVL's chain waits for its price; the price comes and asks the ordering thread its order.

    INDUCED: the ordering thread (capture.chain_ordering) is held by the test's own job until
    `gate` is set, as while another ticker's chain is ordered, so the order waits its turn.
    """
    m.chain("MRVL")
    await until(lambda: "MRVL" in m.daemon._chains)  # it waits for its price
    capture.chain_ordering.submit(gate.wait, 60)
    m.price("MRVL", PRICES["MRVL"])
    await until(lambda: "MRVL" not in m.daemon._chains)  # the price asked for its order


def test_a_tickers_newest_chain_is_ordered_last_and_its_order_stands(tmp_path):
    """MRVL's chain waits for its price; the price comes, and MRVL's next chain right behind it.

    INDUCED: the ordering thread (capture.chain_ordering) is held by the test's own job, as while
    another ticker's chain is ordered, until both are asked of it: the first chain's order, by
    the price row's follower, and the next chain's layout, by the chain's follower (its read of
    the clock shows it took the chain). Released, the thread takes them in the order asked, so
    the order that stands is the newer chain's at the newer time: Schwab holds none of the
    2026-09-25 contracts, expired by then.
    """
    at = [CAPTURED]
    reads, clock = _read_clock(at)
    expired = {c["symbol"] for c in CHAINS["MRVL"] if c["expirationDate"].startswith("2026-09-25")}
    after = _expires(next(c for c in CHAINS["MRVL"] if c["symbol"] in expired)) + 60
    then = _rule(CHAINS, PRICES, after, ["MRVL"])
    market = _Market(tmp_path, ["MRVL", "SPY"], clock)
    gate = threading.Event()
    seen: dict = {}

    async def steps(m):
        await _order_waits(m, gate)
        at[0] = after
        m.chain("MRVL", after)
        await until(lambda: after in reads)  # the next chain is taken: its layout is asked
        seen["held"] = {s: set(m.daemon.connection.held[s]) for s in (L1, BOOK)}
        gate.set()
        await until(lambda: m.holds(then))
        await m.taken()
        seen["stands"] = m.holds(then)

    try:
        market.run(steps)
    finally:
        gate.set()
        capture.chain_ordering.submit(lambda: None).result(timeout=60)
    assert seen["held"] == {L1: set(), BOOK: set()}, "nothing is asked before a chain is ordered"
    assert seen["stands"], "the newer chain's order stands"
    assert expired and not expired & then[L1]


def test_a_chain_delivered_twice_is_ordered_again_and_asks_schwab_for_nothing(tmp_path):
    """MRVL's chain is delivered a second time: the same contracts, price and time.

    It is ordered again, to the same order, and Schwab is asked for nothing: no contract left
    the order and none came.
    """
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    seen: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.holds(want))
        first = m.daemon._ranked["MRVL"]
        seen["asked"] = {s: len(m.streamer.asked(s)) for s in (L1, BOOK)}
        m.chain("MRVL")
        await until(lambda: m.daemon._ranked["MRVL"] is not first)
        await m.taken()
        seen["again"] = (m.daemon._ranked["MRVL"] == first, m.holds(want))
        seen["asked_again"] = {s: len(m.streamer.asked(s)) for s in (L1, BOOK)}

    market.run(steps)
    assert seen["again"] == (True, True), "the same order, and Schwab holds the same contracts"
    assert seen["asked_again"] == seen["asked"], "a chain delivered twice asks Schwab for nothing"


def test_a_stop_while_a_chain_waits_to_be_ordered_ends_the_follower(tmp_path):
    """The program stops while MRVL's chain waits its turn on the ordering thread.

    INDUCED: the ordering thread held by the test's own job, as while another ticker's chain is
    ordered, from before the chain arrives until after the stop. While it waits, the price rows
    that follow are taken (SPY's, the mark's). At the stop the market follower ends without its
    turn (the harness gives it 10 s), and nothing of the chain is laid out or ordered after.
    """
    at = [CAPTURED]
    reads, clock = _read_clock(at)
    market = _Market(tmp_path, ["MRVL", "SPY"], clock)
    gate = threading.Event()

    async def steps(m):
        m.price("MRVL", PRICES["MRVL"])
        await m.taken()
        capture.chain_ordering.submit(gate.wait, 60)
        at[0] = CAPTURED + 1
        m.chain("MRVL", CAPTURED + 1)
        await until(lambda: CAPTURED + 1 in reads)  # the chain is taken: its layout is asked
        m.price("SPY", PRICES["SPY"])
        await m.taken()

    try:
        market.run(steps)  # the stop
    finally:
        gate.set()
        capture.chain_ordering.submit(lambda: None).result(timeout=60)
    daemon = market.daemon
    assert (daemon._ladders, daemon._ranked, daemon.option_order) == ({}, {}, ())


def test_a_ticker_removed_while_its_chain_is_laid_out_keeps_none_of_it(tmp_path):
    """MRVL is removed from the watchlist while its chain waits its turn on the ordering thread.

    INDUCED: the ordering thread held by the test's own job, as while another ticker's chain is
    laid out, from before MRVL's chain arrives until after its removal. Released, the layout
    finds MRVL gone: none of its chain is kept to order, so no contract of a ticker off the list
    is asked of Schwab.
    """
    at = [CAPTURED]
    reads, clock = _read_clock(at)
    market = _Market(tmp_path, ["MRVL", "SPY"], clock)
    gate = threading.Event()
    seen: dict = {}

    async def steps(m):
        capture.chain_ordering.submit(gate.wait, 60)
        at[0] = CAPTURED + 1
        m.chain("MRVL", CAPTURED + 1)
        await until(lambda: CAPTURED + 1 in reads)  # the chain is taken: its layout is asked
        m.daemon.console_frame({"op": "watchlist", "action": "remove", "ticker": "MRVL", "id": 1})
        await until(lambda: "MRVL" not in m.daemon.watchlist)
        gate.set()
        await asyncio.to_thread(capture.chain_ordering.submit(lambda: None).result, 60)
        await m.taken()
        seen["kept"] = ("MRVL" in m.daemon._chains, "MRVL" in m.daemon._ladders)

    try:
        market.run(steps)
    finally:
        gate.set()
        capture.chain_ordering.submit(lambda: None).result(timeout=60)
    assert seen["kept"] == (False, False)


def test_a_ticker_removed_while_its_chain_is_ordered_keeps_no_order(tmp_path):
    """MRVL is removed from the watchlist while its chain's order waits on the ordering thread.

    INDUCED: MRVL's chain waits for its price; the ordering thread is held by the test's own
    job, as while another ticker's chain is ordered, from before the price comes until after
    MRVL's removal. Released, the order finds MRVL gone: none is kept, and no contract of a
    ticker off the list is asked of Schwab.
    """
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    gate = threading.Event()
    seen: dict = {}

    async def steps(m):
        await _order_waits(m, gate)
        m.daemon.console_frame({"op": "watchlist", "action": "remove", "ticker": "MRVL", "id": 1})
        await until(lambda: "MRVL" not in m.daemon.watchlist)
        gate.set()
        await asyncio.to_thread(capture.chain_ordering.submit(lambda: None).result, 60)
        await m.taken()
        seen["kept"] = ("MRVL" in m.daemon._ranked, m.daemon.option_order)

    try:
        market.run(steps)
    finally:
        gate.set()
        capture.chain_ordering.submit(lambda: None).result(timeout=60)
    assert seen["kept"] == (False, ())


def test_a_watchlist_change_splits_schwabs_limits_again(tmp_path):
    """SPY removed from the watchlist: its contracts are released.

    MRVL's share is all of 3,000 (its 2,432 contracts) and all of 100 on OPTIONS_BOOK, its
    highest gamma.
    """
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL"])

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.holds(_rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])))
        m.daemon.console_frame({"op": "watchlist", "action": "remove", "ticker": "SPY", "id": 1})
        await until(lambda: m.holds(want))

    market.run(steps)
    assert len(want[L1]) == len(CHAINS["MRVL"]) and len(want[BOOK]) == 100


#: one contract's LEVELONE_OPTIONS messages as Schwab streamed them (SPY 2026-09-04 772 call),
#: published below under a contract of SPY's 2026-11-20 chain, as the REST connection's tests do
_STREAMED = next(
    c
    for c in json.loads(
        (_FX / "real_options_stream_history_samples.json").read_text(encoding="utf-8")
    )["contracts"]
    if c["symbol"] == "SPY   260904C00772000"
)
_HELD = "SPY   261120C00875000"


def test_a_released_contracts_record_stands_and_a_new_hold_takes_none_of_it(tmp_path):
    """SPY removed from the watchlist, then added again and its next chain arrives.

    While Schwab holds _HELD, its record on the bus is the sweep's. Released, its record stands
    on the bus (its last values, D5), and the sweep takes it no more. Held again, the record
    still stands for the screen, but Schwab has sent nothing of the new hold (the stand-in sends
    no data), so the sweep takes none of the ended hold's Greeks and asks /quotes instead.
    """
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    both = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    key = held_key(L1, _HELD)
    seen: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.holds(both))
        for e in _STREAMED["events"]:
            if e["kind"] == "l1":  # received now, in this hold, as the daemon's handler stamps it
                sent = {**e["content"], "key": _HELD}
                on_the_bus(m.bus, L1, sent, time_et.now(), int(e["ts_recv"] * 1000))
        seen["held"] = m.daemon.option_record(_HELD)
        m.daemon.console_frame({"op": "watchlist", "action": "remove", "ticker": "SPY", "id": 1})
        await until(lambda: m.holds(_rule(CHAINS, PRICES, CAPTURED, ["MRVL"])))
        seen["released"] = (m.bus.current.get(key), m.daemon.option_record(_HELD))
        m.daemon.console_frame({"op": "watchlist", "action": "add", "ticker": "SPY", "id": 2})
        await until(lambda: "SPY" in m.daemon.watchlist)
        m.chain("SPY")
        await until(lambda: m.holds(both))
        seen["held_again"] = (m.bus.current.get(key), m.daemon.option_record(_HELD))

    market.run(steps)
    assert _HELD in both[L1]
    assert seen["held"] is not None and seen["held"][1]["content"]["key"] == _HELD
    record, taken = seen["released"]
    assert record == seen["held"] and taken is None, "the last values stand; the sweep takes none"
    assert seen["held_again"] == (record, None), "the record stands; the new hold takes none of it"


def test_a_ticker_removed_and_added_again_records_nothing_until_its_next_chain(tmp_path):
    """SPY removed from the watchlist and added again, then a SPY price.

    Its check is answered by Schwab's /quotes, as captured. No SPY contract is recorded from the
    window it had before it was removed, and its price row's price orders nothing, until its
    next chain arrives.
    """
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    spy = {c["symbol"] for c in CHAINS["SPY"]}
    seen: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.holds(_rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])))
        seen["before"] = m.daemon.saved_options & spy
        m.daemon.console_frame({"op": "watchlist", "action": "remove", "ticker": "SPY", "id": 1})
        await until(lambda: "SPY" not in m.daemon.watchlist)
        m.daemon.console_frame({"op": "watchlist", "action": "add", "ticker": "SPY", "id": 2})
        await until(lambda: "SPY" in m.daemon.watchlist)
        m.price("SPY", PRICES["SPY"])
        await m.taken()
        seen["re_added"] = m.daemon.saved_options & spy
        m.chain("SPY")
        await until(lambda: m.daemon.saved_options & spy)
        seen["next_chain"] = m.daemon.saved_options & spy

    market.run(steps)
    assert seen["before"] and seen["re_added"] == set(), "no window from before the removal"
    assert seen["next_chain"] == seen["before"]  # the same chain at the same price


def test_a_chain_that_arrives_after_its_ticker_is_removed_records_nothing(tmp_path):
    """SPY removed, then its chain sweep's last chain of it arrives.

    The sweep's batch was taken before the removal: no SPY contract is recorded.
    """
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    spy = {c["symbol"] for c in CHAINS["SPY"]}
    seen: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        await until(lambda: m.daemon.saved_options & spy)
        m.daemon.console_frame({"op": "watchlist", "action": "remove", "ticker": "SPY", "id": 1})
        await until(lambda: "SPY" not in m.daemon.watchlist)
        m.chain("SPY")
        m.price("SPY", PRICES["SPY"])
        await m.taken()
        seen["after"] = m.daemon.saved_options & spy

    market.run(steps)
    assert seen["after"] == set()


def test_the_flow_panels_contract_streams_on_both_services_on_top_of_the_rule(tmp_path):
    """Ed selects MRVL's last contract in the rule's order on the Flow panel.

    Through the console's route to the daemon it runs in: Schwab streams it on LEVELONE_OPTIONS,
    which held every contract already, and on OPTIONS_BOOK, where it is the first of the 100 and
    the rule's first 99 follow. Ed's selection cleared, Schwab holds the rule's contracts alone
    again.
    """
    far = max(CHAINS["MRVL"], key=lambda c: _order(c, PRICES["MRVL"]))["symbol"]
    want = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"], flow=far)
    rule_alone = _rule(CHAINS, PRICES, CAPTURED, ["MRVL", "SPY"])
    market = _Market(tmp_path, ["MRVL", "SPY"], lambda: CAPTURED)
    # the console holds MRVL's chain, published by the one producer at its capture
    server._publish_levels(
        "MRVL",
        read_chain(CHAINS["MRVL"]),
        CAPTURED,
        chain_spot=(PRICES["MRVL"], CAPTURED),
        now=datetime.fromtimestamp(CAPTURED, ET),
    )
    held: dict = {}

    async def steps(m):
        for tk in ("MRVL", "SPY"):
            m.chain(tk)
            m.price(tk, PRICES[tk])
        ofs.bind_daemon(m.daemon)  # the console runs in this daemon's program
        answer = await server.post_flow_contract(server.FlowContract(contract=far))
        await until(lambda: m.holds(want))
        held.update({s: set(m.daemon.connection.held[s]) for s in (L1, BOOK)})
        cleared = server.FlowContract(contract=None)  # Ed's selection cleared
        assert await server.post_flow_contract(cleared) == {"ok": True, "contract": None}
        await until(lambda: m.daemon.flow_contract is None and m.holds(rule_alone))
        assert answer == {"ok": True, "contract": far}

    try:
        market.run(steps)
    finally:
        ofs.bind_daemon(None)
        with level_store._lock:
            level_store._levels.pop("MRVL", None)
    assert far in held[L1] and far in held[BOOK]
    # the rule alone streams it on LEVELONE_OPTIONS and not on OPTIONS_BOOK: the selection did
    assert far in rule_alone[L1] and far not in rule_alone[BOOK]


def test_the_ticker_a_page_shows_takes_schwabs_slots_and_a_switch_moves_them(tmp_path):
    """Operator 2026-11-11: the ticker on the screen first, and the others may lag.

    MRVL (2026-09-25's chain) and SPY's whole chain of 2026-11-09 (more contracts than
    LEVELONE_OPTIONS' 3,000) on the watchlist, at SPY's capture time. No page: Schwab's slots
    are dealt across both. A page selects SPY: every slot is SPY's but the recorded contracts
    of MRVL, which stay streamed so the writer still records them. The page switches to MRVL:
    every MRVL contract not expired streams, and SPY keeps the rest. On OPTIONS_BOOK (100) the
    recorded contracts of both (every contract of each one's soonest expiration, more than
    100) take every book, whichever ticker a page shows.
    """
    now = SPY_FULL.now.timestamp()
    chains = {"MRVL": CHAINS["MRVL"], "SPY": SPY_FULL.chain}
    prices = {"MRVL": PRICES["MRVL"], "SPY": SPY_FULL.spot}
    both = ["MRVL", "SPY"]
    dealt = _rule(chains, prices, now, both)
    spy_shown = _rule(chains, prices, now, both, shown=("SPY",))
    mrvl_shown = _rule(chains, prices, now, both, shown=("MRVL",))
    on_page: set[str] = set()
    market = _Market(tmp_path, both, lambda: now)
    market.daemon.on_page = lambda: on_page

    async def steps(m):
        for tk in both:
            m.chain(tk, now, chains[tk])
            m.price(tk, prices[tk])
        await until(lambda: m.holds(dealt))
        on_page.add("SPY")
        m.daemon.page_selected("SPY")
        await until(lambda: m.holds(spy_shown))
        on_page.clear()
        on_page.add("MRVL")
        m.daemon.page_selected("MRVL")
        await until(lambda: m.holds(mrvl_shown))

    try:
        market.run(steps)
    finally:
        server.stop_terrain_loop()  # the reprices the selections queued
    spy = {c["symbol"] for c in chains["SPY"]}
    mrvl_live = {c["symbol"] for c in chains["MRVL"] if _expires(c) > now}
    mrvl_recorded = recorded_by_definition(chains["MRVL"], now)
    spy_recorded = recorded_by_definition(chains["SPY"], now)
    assert len(spy) > 3000 > len(mrvl_live) > 1500, "SPY alone is past Schwab's limit"
    assert all(len(held[L1]) == 3000 for held in (dealt, spy_shown, mrvl_shown))
    recorded = mrvl_recorded | spy_recorded
    rest = dealt[L1] - recorded
    # the rest is dealt in turns; a turn on a contract already taken is skipped, which can move
    # the split by no more than the recorded contracts
    assert recorded < dealt[L1] and abs(len(rest & spy) - len(rest - spy)) <= len(recorded), (
        "no page: each one's recorded contracts, then the rest dealt in turn"
    )
    assert spy_shown[L1] - spy == mrvl_recorded, "SPY on a page: every slot but MRVL's recorded"
    assert mrvl_live < mrvl_shown[L1] and spy_recorded < mrvl_shown[L1]
    assert mrvl_shown[L1] - mrvl_live < spy, "MRVL on a page: all of it, and SPY the rest"
    for held in (spy_shown, mrvl_shown):
        assert held[BOOK] < mrvl_recorded | spy_recorded, "the books: recorded contracts"
        assert held[BOOK] == dealt[BOOK], "the books do not follow the page: the record's"


def test_the_expiry_a_page_picks_streams_first_on_both_services_and_a_new_pick_moves_it(
    tmp_path,
):
    """Every contract of the expiry a page picks streams first, whatever expiry it is.

    SPY's whole chain of 2026-11-09 (more contracts than LEVELONE_OPTIONS' 3,000) and MRVL's on
    the watchlist, a page on SPY. The page picks SPY's third expiration, which neither the
    recorded window (the soonest) nor the heatmap's order reaches first: each of its contracts
    not expired streams on LEVELONE_OPTIONS, and OPTIONS_BOOK's 100 are all of it, its strikes
    nearest the price first. A pick of no one expiry gives the slots back to the rule (operator,
    message 111: "if i pick an expiry from the drop down" it is live, on every page).
    """
    now = SPY_FULL.now.timestamp()
    chains = {"MRVL": CHAINS["MRVL"], "SPY": SPY_FULL.chain}
    prices = {"MRVL": PRICES["MRVL"], "SPY": SPY_FULL.spot}
    both = ["MRVL", "SPY"]
    expirations = sorted(
        {c["expirationDate"] for c in chains["SPY"] if _expires(c) > now}, key=_instant
    )
    third = expirations[2]
    spy_shown = _rule(chains, prices, now, both, shown=("SPY",))
    third_picked = _rule(chains, prices, now, both, shown=("SPY",), picked=(("SPY", third),))
    picks: set[tuple[str, str]] = set()
    market = _Market(tmp_path, both, lambda: now)
    market.daemon.on_page = lambda: {"SPY"}
    market.daemon.picked = lambda: picks

    async def steps(m):
        for tk in both:
            m.chain(tk, now, chains[tk])
            m.price(tk, prices[tk])
        m.daemon.page_selected("SPY")
        await until(lambda: m.holds(spy_shown))
        picks.add(("SPY", third))
        m.daemon.page_selected("SPY")
        await until(lambda: m.holds(third_picked))
        picks.clear()
        m.daemon.page_selected("SPY")
        await until(lambda: m.holds(spy_shown))

    try:
        market.run(steps)
    finally:
        server.stop_terrain_loop()  # the reprices the selections queued
    on_third = {c["symbol"] for c in chains["SPY"] if c["expirationDate"] == third}
    assert on_third.isdisjoint(recorded_by_definition(chains["SPY"], now)), "not the recorded"
    assert not on_third <= spy_shown[BOOK], "without the pick, its book is not streamed"
    assert on_third <= third_picked[L1], "picked: every contract of it on LEVELONE_OPTIONS"
    assert len(on_third) > 100 and third_picked[BOOK] < on_third, "and every book slot is its"


def _instant(expiration: str) -> float:
    """Return Schwab's expirationDate as its instant, to order expirations by."""
    return datetime.fromisoformat(expiration).timestamp()


def test_a_contract_no_chain_the_console_holds_lists_is_not_taken():
    """The route takes only a contract Schwab listed in a chain the console holds."""
    selected = server.FlowContract(contract="ZZZZ  261120C00100000")
    daemon = capture.Daemon(MessageBus(), HealthRegistry())
    ofs.bind_daemon(daemon)
    try:
        answer = asyncio.run(server.post_flow_contract(selected))
    finally:
        ofs.bind_daemon(None)
    assert isinstance(answer, JSONResponse), answer  # refused: the route's answer in words
    assert answer.status_code == 409 and daemon.flow_contract is None


def _ends(c: OptionContract) -> float:
    """Return when a captured contract ends, its settlement known (each of these chains')."""
    assert c.expires_at is not None, c.symbol
    return c.expires_at


@pytest.mark.parametrize("real", [SPY_FULL, CRWD, TSLA, MRVL], ids=lambda real: real.ticker)
def test_every_contract_the_heatmap_shows_is_in_the_tickers_share_of_schwabs_limit(real):
    """The heatmap's Auto window: strike_window's rows by as many of the nearest expirations.

    Production streams eight tickers, so each has an eighth of LEVELONE_OPTIONS' 3000. Every
    contract of the window comes within it (on 2026-11-10, under the highest gamma first, 20 to
    78 of each ticker's 121 cells were not streamed).
    """
    now = real.now.timestamp()
    listed = [c for c in read_chain(real.chain) if _ends(c) > now]
    strikes = sorted({strike_of(c) for c in listed})
    first, last, _centre = strike_window(strikes, real.spot, "auto")
    rows = set(strikes[first : last + 1])
    columns = set(sorted({_ends(c) for c in listed})[: len(rows)])
    shown = {symbol_of(c) for c in listed if c.strikePrice in rows and c.expires_at in columns}
    product = time_et.option_close_product(real.ticker)
    ranked = capture.shown_first(listed, real.spot, now, product, time_et.sessions())
    share = set(ranked[: SCHWAB_LIMITS[L1] // 8])
    assert len(shown) > len(rows) and shown <= share


def test_an_expiration_whose_settlement_is_not_yet_known_has_no_end():
    """$SPX's 2026-10-16 contracts of both roots, laid out before Schwab's /markets has answered.

    tests/fixtures/real_spx_chain_contracts_2026_09_28.json, at its capture, with no /markets
    answer held (as at a start, before the first). The AM-settled monthly settles at that day's
    open, not known until /markets answers for it (time_et.settles_at): its expiration alone has
    no end. With SPXW's PM contracts beside it, the expiration ends when theirs do, at Schwab's
    expirationDate as sent; every contract is laid out either way.
    """
    fx = json.loads((_FX / "real_spx_chain_contracts_2026_09_28.json").read_text(encoding="utf-8"))
    chain = read_chain(fx["contracts"])
    monthly = [c for c in chain if c.settlementType == time_et.SETTLEMENT_AM]
    product = time_et.option_close_product(fx["ticker"])
    assert monthly and len(monthly) < len(chain)
    ((_expires, alone, _strikes),) = capture.strike_ladders(monthly, fx["ts_utc"], product, {})
    ((_expires, both, strikes),) = capture.strike_ladders(chain, fx["ts_utc"], product, {})
    assert alone is None
    assert both == datetime.fromisoformat("2026-10-16T20:00:00+00:00").timestamp()
    assert sorted(s for symbols in strikes.values() for s in symbols) == sorted(
        symbol_of(c) for c in chain
    )


@pytest.mark.parametrize(
    ("ticker", "fixture"),
    [
        ("SPY", "real_spy_full_chain_2026_11_09.json"),
        ("AMZN", "real_amzn_full_chain_2026_10_29.json"),
    ],
)
def test_an_expiring_contract_streams_and_is_recorded_until_its_option_day_ends(ticker, fixture):
    """Schwab's /markets answer of 2026-11-11: SPY's and AMZN's options trade to 16:15 ET.

    Expiring SPY contracts (index-close options) and the large stocks' (stock options, in their
    post-market) trade until 16:14:59 ET on their expiry day, as Schwab's close captures show,
    while Schwab's expirationDate says 16:00. The contracts expiring 2026-11-11 stay in the
    option rule's order and in the recorded window at 16:10, and leave both at 16:15.
    """
    fx = json.loads((_FX / "real_schwab_markets_2026_11_11.json").read_text(encoding="utf-8"))
    time_et.record_markets(fx["body"])
    raw = json.loads((_FX / fixture).read_text(encoding="utf-8"))
    chain, spot = read_chain(raw["chain"]), float(raw["spot"])
    sent = expiration_of(chain, "2026-11-11")  # the one instant Schwab sent for that ET day
    assert sent == "2026-11-11T21:00:00.000+00:00"
    expiring = {c.symbol for c in chain if c.expirationDate == sent}
    assert expiring
    product, held = time_et.option_close_product(ticker), time_et.sessions()

    def at(t: str) -> float:
        return datetime.fromisoformat(f"2026-11-11 {t}").replace(tzinfo=ET).timestamp()

    ladders = capture.strike_ladders(chain, at("16:10"), product, held)
    order = {
        t: set(capture.shown_first(chain, spot, at(t), product, held)) for t in ("16:10", "16:15")
    }
    window = {t: capture.saved_window(ladders, at(t)) for t in ("16:10", "16:15")}
    assert expiring <= order["16:10"] and window["16:10"] and window["16:10"] == expiring
    assert not expiring & order["16:15"] and window["16:15"] and not window["16:15"] & expiring
    # past the last listed expiry's option day no contract of the chain is recorded
    ends = [end for _expires, end, _symbols in ladders if end is not None]
    assert ends and capture.saved_window(ladders, max(ends) + 1) == frozenset()
