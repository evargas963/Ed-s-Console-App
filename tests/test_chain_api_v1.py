"""The chain panel: one expiry of the full chain the daemon delivered (strike_range=ALL).

Every Schwab field as sent. A streamed volume, and each Greek the stream sends a value for,
replaces the chain's; open interest is the chain's for every contract.

Through the real code: the levels producer holds the chain (server._publish_levels), the daemon's
status and pushed option messages reach the console (live_market_plane.record_feed_heartbeat,
streaming._ingest_pushed), the route. Real data: TSLA's complete 2026-08-31 chain (236 contracts,
tests/fixtures/real_tsla_complete_chain_strike_range_all.json) and MRVL's full chain, 21 expirations
(tests/fixtures/real_mrvl_full_chain_vs_strike_window.json). STAND-INS (named): TSLA's price (the
capture carries none: 330.0) and each streamed value.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
import server as srv
from app.market_data.schwab.streaming.live_ui import Asked
from feed.schwab_client import flatten_chain_contracts
from option_contract import LISTED, read_chain
from push import chain as push_chain
from push.asked import PanelAsk
from state import level_store
from stream_spine import book_msg, verbatim_msg
from tests.call_count import calls
from tests.feed_live_helper import daemon_status, levels_of, pushed, repriced
from tests.page_on_socket import Pages
from tests.shared_helpers import counted, decimals, served_paths
from time_et import ET

_FIXTURES = Path(__file__).parent / "fixtures"
_TSLA = json.loads(
    (_FIXTURES / "real_tsla_complete_chain_strike_range_all.json").read_text(encoding="utf-8")
)
_TSLA_CONTRACTS = _TSLA["chain"]
#: the one expiry the capture asked for, as Schwab's expirationDate its contracts were sent
(_TSLA_EXPIRY,) = {c["expirationDate"] for c in _TSLA_CONTRACTS}
_MRVL = json.loads(
    (_FIXTURES / "real_mrvl_full_chain_vs_strike_window.json").read_text(encoding="utf-8")
)
_MRVL_CONTRACTS = flatten_chain_contracts(_MRVL["full"])
_AT = datetime(2026, 8, 30, 12, 0, tzinfo=ET)  # before every expiry of both chains


@pytest.fixture(autouse=True)
def _clean():
    ofls.clear_all_live_state()
    yield
    ofls.clear_all_live_state()
    ofls._REST_QUOTES.clear()  # a /quotes answer a test held (_answered)
    with level_store._lock:
        for tk in ("TSLA", "MRVL"):
            level_store._levels.pop(tk, None)
            lmp._by_ticker.pop(tk, None)


def _hold(tk, contracts, fetched_ts, price, streamed=()):
    """Hold the daemon's status, push each streamed contract, and publish `tk`'s chain at _AT.

    The status: Schwab's socket open, `tk` and the `streamed` contracts held; each streamed
    (symbol, fields, receive time) pushed, and `tk`'s chain published at _AT; the status beats
    at _AT, the publication's time and the routes' (_get).
    """
    held = {"LEVELONE_EQUITIES": [tk], "LEVELONE_OPTIONS": [s for s, _f, _t in streamed]}
    lmp.record_feed_heartbeat(
        daemon_status(_AT.timestamp(), schwab_socket_open=True, held_symbols=held)
    )
    lmp.record_from_level_one_equity(
        tk,
        {"LAST_PRICE": price, "TRADE_TIME_MILLIS": int(fetched_ts * 1000)},
        received_ts=fetched_ts,
    )
    for sym, fields, ts in streamed:
        pushed(
            f"optquote.{sym}",
            verbatim_msg(
                key=sym, content={"key": sym, **fields}, src="schwab_options_l1", ts_recv=ts
            ),
        )
    srv._publish_levels(
        tk, read_chain(contracts), fetched_ts, chain_spot=(price, fetched_ts), now=_AT
    )


#: the chain fields the screens show, each as Schwab sent it (option_contract.chain_row)
_SHOWN = (
    "symbol",
    "settlementType",
    "multiplier",
    "nonStandard",
    # the two Greeks the Chain ladder draws; theta, vega and rho are on no screen and not served
    "gamma",
    "delta",
    *LISTED,
)
#: the two Greeks are served under the record's names: of the stream's, /quotes' and /chains',
#: the one Schwab timed newest (option_contract.ChainRow)
_SERVED_AS = {"gamma": "GAMMA", "delta": "DELTA"}


def _as_shown(contracts):
    """`contracts` as the screen shows them: the fields it shows as sent, bid and ask the quote's.

    No other /chains field is sent. The chain's own bid and ask are not used (the stream's, or
    /quotes'); these captures carry no /quotes answer, so they show none. Open interest and
    volume are served whole with separators, the IV with two decimals (operator 2026-11-16), and
    delta and gamma with every digit Schwab sent, never in exponent form (operator 2026-11-24),
    worked here by numpy's own positional formatter; each a half rounded up (operator, message 28).
    """

    def text(v, shown):
        return None if v is None else shown(v)

    def greek(v):
        return None if v is None else np.format_float_positional(v, trim="-")

    return [
        {
            **{_SERVED_AS.get(k, k): c[k] for k in _SHOWN if k in c},
            "openInterest_text": text(c.get("openInterest"), counted),
            "TOTAL_VOLUME_text": text(c.get("totalVolume"), counted),
            "VOLATILITY_text": text(c.get("volatility"), lambda v: decimals(v, 2)),
            "BID_PRICE_text": None,
            "ASK_PRICE_text": None,
            "DELTA_text": greek(c.get("delta")),
            "GAMMA_text": greek(c.get("gamma")),
        }
        for c in contracts
    ]


def _get(ticker, expiry=None):
    """Return the chain panel for `ticker` (as typed) at `expiry` (None: the front one), at _AT."""
    return push_chain.chain(
        srv.ticker_storage_key(ticker), _AT.timestamp(), {"expirationDate": expiry}
    )


def _served(body):
    """Each contract the panel serves, once, in its ladder row: symbol -> the contract."""
    return {c["symbol"]: c for r in body["ladder"] for c in (r["call"], r["put"]) if c}


def _by_symbol(rows):
    return {c["symbol"]: c for c in rows}


def test_no_held_chain_is_unavailable_with_its_reason():
    body = _get(ticker="ZZNOCHAIN")
    assert body["available"] is False and "contracts" not in body  # served once: the ladder
    assert body["ladder"] == []  # the page draws the ladder it is sent: no rows, not no key
    assert body["chain_scope"]["reason"]
    assert set(body["chain_scope"]) == {"kind", "reason", "kind_text"}
    # the scope as the chain's badge says it, served: the page picks no words
    assert (body["chain_scope"]["kind"], body["chain_scope"]["kind_text"]) == (
        "unavailable",
        "unavailable",
    )
    # what every chain screen says for it, its reason in it
    assert body["none_said"] == "chain unavailable — " + body["chain_scope"]["reason"]


def test_a_chain_the_levels_could_not_price_says_the_levels_own_reason():
    """TSLA's captured chain published with no price held, then a chain of no contracts.

    The panel's front expiry is one the levels list, and levels that could not be priced list
    none: the panel says their reason (no spot price; no option chain), never that the
    chain lists no expiry. INDUCED: no price held, and the empty chain.
    """
    lmp.record_feed_heartbeat(daemon_status(_AT.timestamp(), schwab_socket_open=True))
    srv._publish_levels(
        "TSLA", read_chain(_TSLA_CONTRACTS), _AT.timestamp(), chain_spot=(None, None), now=_AT
    )
    assert _get(ticker="TSLA")["none_said"] == "chain unavailable — no spot price"
    srv._publish_levels("TSLA", [], _AT.timestamp(), chain_spot=(None, None), now=_AT)
    assert _get(ticker="TSLA")["none_said"] == "chain unavailable — no option chain"


def test_the_levels_of_a_chain_of_no_contract_have_no_time_of_schwabs():
    """INDUCED: Schwab answers TSLA's chain with no contract, after a priced chain.

    The levels hold no value, so no time Schwab put on one: their time is not known ("-"), never
    the answer's receipt by our clock under the name of Schwab's time (AGENTS.md rule 8). No
    strike is known, so Gamma Total's record stands as it was.
    """
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    priced = levels_of("TSLA")
    assert priced is not None and priced.levels_ts_utc is not None
    srv._publish_levels("TSLA", [], _AT.timestamp() + 60, chain_spot=(None, None), now=_AT)
    levels = levels_of("TSLA")
    assert levels is not None
    assert (levels.levels_ts_utc, levels.served()["levels_ts_utc"]) == (None, None)
    assert levels.total_gamma is priced.total_gamma


def test_levels_priced_from_contracts_with_no_expiration_date_list_no_expiry_and_say_so():
    """INDUCED: TSLA's captured contracts sent without expirationDate, published at a price.

    The levels are priced (no reason of their own), but list no expiry, so the panel's front
    expiry is none and it says the chain lists none.
    """
    undated = [{k: v for k, v in c.items() if k != "expirationDate"} for c in _TSLA_CONTRACTS]
    _hold("TSLA", undated, _AT.timestamp(), 330.0)
    assert levels_of("TSLA").snap.error == ""
    assert (
        _get(ticker="TSLA")["none_said"] == "chain unavailable — no listed expiry for this ticker"
    )


def test_every_contract_of_the_expiry_is_served_exactly_as_schwab_sent_it():
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    body = _get(ticker="tsla")
    assert body["available"] is True and body["expirationDate"] == _TSLA_EXPIRY
    assert body["none_said"] is None  # rows to draw: nothing said in their place
    # the expiry is served once (`expirationDate`), and no label of ours rides with the chain
    assert body["chain_scope"] == {
        "kind": "complete_single_expiry",
        "kind_text": "complete (ALL)",
    }
    assert _served(body) == _by_symbol(_as_shown(_TSLA_CONTRACTS))
    fractional = [
        c
        for r in body["ladder"]
        for c in (r["call"], r["put"])
        if c and r["strikePrice"] != int(r["strikePrice"])
    ]
    assert len(fractional) == _TSLA["n_fractional_strikes"]


def test_a_contract_with_no_side_is_logged_and_left_off_the_ladder_with_no_count_served(caplog):
    """Induced condition: one of TSLA's real contracts sent with a putCall that is neither side.

    The ladder cannot place it. The panel serves Schwab's contracts as sent and no count of
    ours; the console's log names the ticker, the expiry and how many were left off.
    """
    odd = dict(_TSLA_CONTRACTS[0], putCall="X")
    _hold("TSLA", [odd, *_TSLA_CONTRACTS[1:]], _AT.timestamp(), 330.0)
    with caplog.at_level("WARNING", logger="ed_server"):
        body = _get(ticker="tsla")
    assert body["available"] is True and "contracts_not_on_ladder" not in body
    on_ladder = set(_served(body))
    assert odd["symbol"] not in on_ladder and len(on_ladder) == len(_TSLA_CONTRACTS) - 1
    said = [r.getMessage() for r in caplog.records if "not on the chain ladder" in r.getMessage()]
    assert len(said) == 1 and said[0].startswith(f"TSLA {_TSLA_EXPIRY}: 1 contract(s)"), said
    # the chain as Schwab sends it: every contract placed, nothing logged
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    caplog.clear()
    with caplog.at_level("WARNING", logger="ed_server"):
        whole = _get(ticker="tsla")
    assert len(_served(whole)) == len(_TSLA_CONTRACTS)
    assert not [r for r in caplog.records if "not on the chain ladder" in r.getMessage()]


def test_only_the_requested_expiry_is_served():
    _hold("MRVL", _MRVL_CONTRACTS, _AT.timestamp(), _MRVL["full"]["underlying"]["last"])
    expiries = sorted({c["expirationDate"] for c in _MRVL_CONTRACTS})
    first, last = _get(ticker="MRVL"), _get(ticker="MRVL", expiry=expiries[-1])
    # INDUCED: an expirationDate the chain does not list, in the form Schwab sends one
    missing = _get(ticker="MRVL", expiry="2031-01-17T21:00:00.000+00:00")
    assert len(expiries) == 21 and first["expirationDate"] == expiries[0]
    for body, expiry in ((first, expiries[0]), (last, expiries[-1])):
        assert _served(body) == _by_symbol(
            _as_shown([c for c in _MRVL_CONTRACTS if c["expirationDate"] == expiry])
        )
    assert missing["available"] is False
    reason = missing["chain_scope"]["reason"]
    assert reason is not None and "01/17/2031" in reason
    assert missing["none_said"] == "chain unavailable — the chain lists no contracts for 01/17/2031"


def test_a_streamed_volume_newer_than_the_chain_is_overlaid():
    fetched = _AT.timestamp() - 20.0
    target = _TSLA_CONTRACTS[0]
    streamed = target["totalVolume"] + 4321
    _hold(
        "TSLA",
        _TSLA_CONTRACTS,
        fetched,
        330.0,
        [(target["symbol"], {"TOTAL_VOLUME": streamed}, _AT.timestamp())],
    )
    body = _get(ticker="TSLA")
    overlaid = _served(body)[target["symbol"]]
    assert repriced(levels_of("TSLA")) == [target["symbol"]]
    assert overlaid["TOTAL_VOLUME_text"] == counted(streamed)  # the streamed volume, as shown
    assert all(
        overlaid[k] == v for k, v in _as_shown([target])[0].items() if k != "TOTAL_VOLUME_text"
    )
    others = {s: c for s, c in _served(body).items() if s != target["symbol"]}
    assert others == _by_symbol(_as_shown(_TSLA_CONTRACTS[1:]))


def test_a_streamed_contracts_bid_and_ask_are_the_streams_never_the_chains():
    """The chain screen's bid and ask of a contract Schwab streams are LEVELONE_OPTIONS's.

    A streamed contract whose bid and ask the stream has not sent shows none (None), never the
    chain's (AGENTS.md rule 3: a pushed field has one producer).
    """
    pushed, silent = _TSLA_CONTRACTS[0], _TSLA_CONTRACTS[1]
    bid, ask = pushed["bid"] + 0.07, pushed["ask"] + 0.11
    _hold(
        "TSLA",
        _TSLA_CONTRACTS,
        _AT.timestamp() - 20.0,
        330.0,
        [
            (pushed["symbol"], {"BID_PRICE": bid, "ASK_PRICE": ask}, _AT.timestamp()),
            (silent["symbol"], {"TOTAL_VOLUME": silent["totalVolume"]}, _AT.timestamp()),
        ],
    )
    shown = _served(_get(ticker="TSLA"))
    sent, quiet = shown[pushed["symbol"]], shown[silent["symbol"]]
    assert (sent["BID_PRICE_text"], sent["ASK_PRICE_text"]) == (decimals(bid, 2), decimals(ask, 2))
    assert (quiet["BID_PRICE_text"], quiet["ASK_PRICE_text"]) == (None, None)


def test_a_later_streamed_gamma_is_the_streams():
    """A streamed contract's volume is the stream's, even one streamed before the chain.

    So is each Greek the stream sends a value for, on its own (rule 3; operator 2026-11-29: "we
    don't limit because of another issue"): a gamma streamed after the chain replaces the
    chain's. Open interest is the chain's.
    """
    now = _AT.timestamp()
    target = _TSLA_CONTRACTS[0]
    volume, gamma = target["totalVolume"] + 4321, target["gamma"] + 0.05
    _hold(
        "TSLA",
        _TSLA_CONTRACTS,
        now,
        330.0,
        [
            (target["symbol"], {"TOTAL_VOLUME": volume}, now - 8),
            (target["symbol"], {"GAMMA": gamma}, now + 1),
        ],
    )
    body = _get(ticker="TSLA")
    overlaid = _served(body)[target["symbol"]]
    assert overlaid["TOTAL_VOLUME_text"] == counted(volume) and overlaid.get("GAMMA") == gamma
    assert "GAMMA" in overlaid and overlaid["GAMMA"] != target["gamma"]
    assert overlaid["openInterest_text"] == counted(target["openInterest"])  # the chain's
    assert repriced(levels_of("TSLA")) == [target["symbol"]]


#: inside a window Schwab sent for the option markets (tests/conftest.MARKETS_ANSWERS: 2026-10-07)
_OPEN = datetime(2026, 10, 7, 11, 0, tzinfo=ET)


def _stream_after_pricing(contract, fields, socket_open=True):
    """Price TSLA's chain with `contract` streamed, then stream `fields` of it at _OPEN.

    No pricing runs after: the panel at _OPEN is all that can show the newer values. The daemon's
    status at _OPEN holds the contract, its socket open or not (`socket_open`).
    """
    sym = contract["symbol"]
    first = {"BID_PRICE": contract["bid"], "ASK_PRICE": contract["ask"], "TOTAL_VOLUME": 1}
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0, [(sym, first, _AT.timestamp())])
    held = {"LEVELONE_EQUITIES": ["TSLA"], "LEVELONE_OPTIONS": [sym]}
    status = daemon_status(_OPEN.timestamp(), schwab_socket_open=socket_open, held_symbols=held)
    lmp.record_feed_heartbeat(status)
    pushed(
        f"optquote.{sym}",
        verbatim_msg(
            key=sym,
            content={"key": sym, **fields},
            src="schwab_options_l1",
            ts_recv=_OPEN.timestamp(),
        ),
    )
    # its own expiry, asked for: at _OPEN it has long settled, so it is no panel's front
    body = push_chain.chain(
        "TSLA", _OPEN.timestamp(), {"expirationDate": contract["expirationDate"]}
    )
    return _served(body)[sym]


def test_a_quote_streamed_after_the_last_pricing_is_shown_when_it_arrives():
    """A live contract's bid, ask and volume on screen are Schwab's newest, not the last pricing's.

    The levels price the chain at most once a second and a pricing takes seconds (measured
    2026-11-18 on SPY: the ladder a median 4.4 s behind Schwab while marked live); the chain
    screens show each value as Schwab sends it (operator 2026-11-19: the screen always live).
    """
    target = _TSLA_CONTRACTS[0]
    bid, ask, volume = target["bid"] + 0.07, target["ask"] + 0.11, target["totalVolume"] + 99
    shown = _stream_after_pricing(
        target, {"BID_PRICE": bid, "ASK_PRICE": ask, "TOTAL_VOLUME": volume}
    )
    assert (shown["BID_PRICE_text"], shown["ASK_PRICE_text"]) == (
        decimals(bid, 2),
        decimals(ask, 2),
    )
    assert shown["TOTAL_VOLUME_text"] == counted(volume)
    assert shown["openInterest_text"] == counted(target["openInterest"])  # the chain's (rule 3)


def test_a_contract_not_live_keeps_the_values_last_priced():
    """Schwab's socket closed: the contract is not live, and the values last priced stand."""
    target = _TSLA_CONTRACTS[0]
    shown = _stream_after_pricing(
        target, {"BID_PRICE": target["bid"] + 0.07, "TOTAL_VOLUME": 5}, socket_open=False
    )
    assert (shown["BID_PRICE_text"], shown["ASK_PRICE_text"], shown["TOTAL_VOLUME_text"]) == (
        decimals(target["bid"], 2),
        decimals(target["ask"], 2),
        "1",
    )


def _answered(contract, sent_at):
    """Hold a /quotes answer for `contract` Schwab timed `sent_at`: its bid and ask a dollar less.

    INDUCED: the captures carry no /quotes answer for this chain.
    """
    quote = {
        "quoteTime": int(sent_at * 1000),
        "bidPrice": contract["bid"] - 1.0,
        "askPrice": contract["ask"] - 1.0,
        "totalVolume": 0,
    }
    ofls.push_rest_quotes({contract["symbol"]: quote})


def _priced_from_its_stream(contract):
    """Price TSLA's chain with `contract` streamed at _AT, its quote timed then by Schwab."""
    at = _AT.timestamp()
    first = {
        "BID_PRICE": contract["bid"],
        "ASK_PRICE": contract["ask"],
        "TOTAL_VOLUME": 1,
        "QUOTE_TIME_MILLIS": int(at * 1000),
    }
    _hold("TSLA", _TSLA_CONTRACTS, at, 330.0, [(contract["symbol"], first, at)])
    assert repriced(levels_of("TSLA")) == [contract["symbol"]]  # from the stream, the newer


#: the same day after the option markets' close, inside Schwab's post-market session
_AFTER = datetime(2026, 10, 7, 17, 0, tzinfo=ET)


def _shown_not_live(contract, when, socket_open):
    """Return `contract` as the chain panel shows it at `when`, held by the daemon and not live."""
    sym, at = contract["symbol"], when.timestamp()
    held = {"LEVELONE_EQUITIES": ["TSLA"], "LEVELONE_OPTIONS": [sym]}
    lmp.record_feed_heartbeat(daemon_status(at, schwab_socket_open=socket_open, held_symbols=held))
    assert lmp.live_state(sym, "LEVELONE_OPTIONS", at)[0] != lmp.LIVE
    asked: PanelAsk = {"expirationDate": contract["expirationDate"]}
    return _served(push_chain.chain("TSLA", at, asked))[sym]


@pytest.mark.parametrize(("when", "socket_open"), [(_OPEN, False), (_AFTER, True)])
def test_a_contract_not_live_keeps_its_streamed_values_over_an_older_quotes_answer(
    when, socket_open
):
    """A contract not live: an older /quotes answer never replaces the newer values priced.

    Not live the live rule's two ways: Schwab's socket closed, and its option market closed.
    INDUCED: the contract holds a /quotes answer Schwab timed ten minutes before its streamed
    quote (the sweep asks /quotes for a contract until the stream sends its Greeks, and the answer
    stays held). Of two values the one Schwab timed newest is used (AGENTS.md rule 8), live or
    not: the levels priced the contract from its stream, and those values stand.
    """
    target = _TSLA_CONTRACTS[0]
    _answered(target, _AT.timestamp() - 600)
    _priced_from_its_stream(target)
    shown = _shown_not_live(target, when, socket_open)
    assert (shown["BID_PRICE_text"], shown["ASK_PRICE_text"], shown["TOTAL_VOLUME_text"]) == (
        decimals(target["bid"], 2),
        decimals(target["ask"], 2),
        "1",
    )


def test_a_contract_not_live_shows_a_quotes_answer_newer_than_its_stream():
    """A contract not live: a /quotes answer Schwab timed after its stream's values is shown.

    INDUCED: the answer arrives after the pricing, timed a minute after the streamed quote. It is
    the newest Schwab sent for the contract, so the screen shows it when it arrives (rule 8).
    """
    target = _TSLA_CONTRACTS[0]
    _priced_from_its_stream(target)
    _answered(target, _AT.timestamp() + 60)
    shown = _shown_not_live(target, _OPEN, socket_open=False)
    assert (shown["BID_PRICE_text"], shown["ASK_PRICE_text"], shown["TOTAL_VOLUME_text"]) == (
        decimals(target["bid"] - 1.0, 2),
        decimals(target["ask"] - 1.0, 2),
        "0",
    )


def test_every_option_quote_sends_the_chain_panel_of_its_ticker():
    """Each LEVELONE_OPTIONS message, Greeks or not, tells the chain screens of its ticker."""
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    sym = _TSLA_CONTRACTS[0]["symbol"]
    told: list[str] = []
    ofs.FEED.on_flow = told.append
    try:
        pushed(
            f"optquote.{sym}",
            verbatim_msg(
                key=sym,
                content={"key": sym, "BID_PRICE": 1.0},
                src="schwab_options_l1",
                ts_recv=_AT.timestamp(),
            ),
        )
    finally:
        ofs.FEED.on_flow = None
    assert told == [sym] and srv._tick_ticker(sym) == "TSLA" and "chain" in srv.OPTION_PANELS


def test_a_quote_taken_on_the_loop_marks_the_pages_at_once_with_no_wake_up_write():
    """The bus intake runs on the loop; each option quote marks the pages there and then.

    Handed to its own loop (call_soon_threadsafe) each quote wrote the loop's wake-up socket, a
    system call per message: measured 2026-11-19 at the open, the option intake fell a minute
    behind Schwab. On the loop's own thread the page's chain panel is marked before the call
    returns; handed to the loop, it was not marked until the loop ran the hand-off. An option's
    quote marks no equity panel: the page's equity book is left alone.
    """
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    sym = _TSLA_CONTRACTS[0]["symbol"]
    pages = Pages()
    page = pages.open("TSLA", "chain:ladder", "book:desk")
    ofs.FEED.on_flow = srv.flow_changed
    try:

        async def take() -> set[str]:
            pushed(
                f"optquote.{sym}",
                verbatim_msg(
                    key=sym,
                    content={"key": sym, "BID_PRICE": _TSLA_CONTRACTS[0]["bid"]},
                    src="schwab_options_l1",
                    ts_recv=_AT.timestamp(),
                ),
            )
            return set(page.panels)  # before the loop runs anything else

        marked = pages.loop.run_until_complete(take())
    finally:
        ofs.FEED.on_flow = None
        pages.stop()
    assert marked == {"chain:ladder"}


def test_every_option_book_sends_the_flow_panel_of_its_ticker():
    """Each OPTIONS_BOOK message tells the Flow panel (`contract`) of the contract's ticker."""
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    # TSLA 2026-08-31 367.5 call's first OPTIONS_BOOK message as Schwab sent it
    history = json.loads(
        (_FIXTURES / "real_options_stream_history_samples.json").read_text(encoding="utf-8")
    )
    sym, book = next(
        (c["symbol"], e["content"])
        for c in history["contracts"]
        for e in c["events"]
        if e["kind"] == "book"
    )
    assert sym in {c["symbol"] for c in _TSLA_CONTRACTS}
    told: list[str] = []
    ofs.FEED.on_flow = told.append
    try:
        pushed(
            f"book.{sym}",
            book_msg(
                key=sym,
                service="OPTIONS_BOOK",
                content=book,
                src="schwab_book",
                ts_recv=_AT.timestamp(),
            ),
        )
    finally:
        ofs.FEED.on_flow = None
    assert told == [sym] and srv._tick_ticker(sym) == "TSLA" and "contract" in srv.OPTION_PANELS


def test_the_panel_is_plain_json_as_the_socket_sends_it_and_no_route_serves_it():
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    body = _get(ticker="TSLA")
    assert json.loads(json.dumps(body)) == body and body["expirationDate"] == _TSLA_EXPIRY
    assert "/api/chain" not in served_paths(srv.app.routes)
    asked = Asked("TSLA", _AT.timestamp(), {"expirationDate": None})
    assert srv.PAGE_PANELS["chain"](asked) == push_chain.chain("TSLA", asked.now, asked.params)


def test_a_build_reads_each_last_trading_day_schwab_sent_once():
    """An expiry's contracts are sent one lastTradingDay: a build reads it as its ET date once.

    TSLA's 236 contracts of 2026-08-31 share one; before, a build read it once a contract, about
    a fifth of the build's time on SPY's front expiry (10.5 -> 6.3 ms a build).
    """
    _hold("TSLA", _TSLA_CONTRACTS, _AT.timestamp(), 330.0)
    assert len({c["lastTradingDay"] for c in _TSLA_CONTRACTS}) == 1

    def build() -> None:
        push_chain.chain("TSLA", _OPEN.timestamp(), {"expirationDate": _TSLA_EXPIRY})

    read = {"read": push_chain._trading_day_et.__code__}
    assert calls(read, build)["read"] == 1
