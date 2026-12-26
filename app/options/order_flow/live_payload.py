"""ONE UI-ready options/order-flow product payload.

One option contract's book microstructure (calc.order_flow.compute_book_microstructure) and its
tape flow (OrderFlowEngine.compute), each from its one producer; nothing here re-walks the book.
Tape/CVD fields are PROXY reconstructions — Schwab L1 has no native aggressor.
"""

from __future__ import annotations

from typing import TypedDict

import live_market_plane as lmp
from app.options.order_flow.state import newest_book, option_top, prints
from calc.l1_trade_observation import TAPE_NOTE, KeptPrint
from calc.option_window import customer_net, customer_unsigned, tape_seen_share
from calc.order_flow import (
    BookMicrostructure,
    EngineFlow,
    FlowInput,
    OrderFlowEngine,
    compute_book_microstructure,
)


class FlowBlock(EngineFlow):
    """The labeled tape flow of one symbol (flow_block).

    The engine's flow numbers, then each number's kind (PROXY: estimated from the tape; DERIVED:
    computed from Schwab's sizes) and the note that says what the estimate is.
    """

    classification: dict[str, str]
    estimate_note: str


class CustomerFlow(TypedDict):
    """The customer's side of one option contract's tape (customer_flow).

    Beside the cumulative delta, which reads the side that crossed the spread: the contracts the
    customers bought less those they sold over the same prints, the share of their size with no
    such side, and the share of the contracts traded over them that came as a trade of their
    own. Numbers alone: the page's one formatter writes their text (static/js/ed-format.js).
    """

    customer_net: float | None
    customer_unsigned: float | None
    tape_seen_share: float | None


def customer_flow(tape: list[KeptPrint]) -> CustomerFlow:
    """Return the customer's side of one contract's `tape`, each from its one producer."""
    return {
        "customer_net": customer_net(tape),
        "customer_unsigned": customer_unsigned(tape),
        "tape_seen_share": tape_seen_share(tape),
    }


class ContractFlow(BookMicrostructure):
    """One option contract's book and flow (options_live_payload).

    The engine's microstructure of its OPTIONS_BOOK, then its flow block, the customer's side of
    the same tape (customer_flow) and the page's words
    for the state of its top of book.
    """

    tape_flow: FlowBlock
    customer_flow: CustomerFlow
    top_outage: str | None
    top_feed_label: str


def flow_block(of: EngineFlow) -> FlowBlock:
    """Return the labeled PROXY tape flow of one OrderFlowEngine.compute result.

    Every flow number the engine computed, each with its text, and the window the cumulative
    delta sums; then each number's kind and what the estimate is.
    """
    return {
        **of,
        "classification": {
            "tape_pressure_30s": "PROXY",
            "tape_pressure_2m": "PROXY",
            "tape_pressure_5m": "PROXY",
            "cum_delta_proxy": "PROXY",
            "cum_delta_slope": "PROXY",
            "top_book_pressure": "DERIVED",
        },
        "estimate_note": TAPE_NOTE,
    }


def options_live_payload(contract: str, now: float) -> ContractFlow:
    """Book microstructure + labeled PROXY flow for one option contract at `now`."""
    # the contract's top of book stands when it is not live; top_outage says why and
    # top_feed_label is the page's word for it. book_live is whether the book feed delivers now
    # (docs/DATA_FLOW.md §2 D5).
    # QUOTE_TIME_MILLIS stays on the top, served as the quote's exchange time; the book ages from
    # its own BOOK_TIME (calc.order_flow.book_age_sec).
    top = option_top(contract)
    top_label, top_outage = lmp.live_state(contract, "LEVELONE_OPTIONS", now)
    tape = prints(contract)
    data = FlowInput(
        newest_book=newest_book(contract, "OPTIONS_BOOK"),
        top_of_book=top,
        tape_prints=tape,
        book_live=lmp.feed_live_for(contract, "OPTIONS_BOOK", now),
        QUOTE_TIME_MILLIS=top.QUOTE_TIME_MILLIS,
    )
    return {
        **compute_book_microstructure(data, now_ts=now),
        "tape_flow": flow_block(OrderFlowEngine().compute(data, now=now)),
        "customer_flow": customer_flow(tape),
        "top_outage": top_outage,
        "top_feed_label": top_label,
    }
