"""THE displayed price row -- one producer for every price the operator sees.

Built only from live_market_plane (the per-field state of Schwab's LEVELONE_EQUITIES, or of
its LEVELONE_FUTURES for a future: live_market_plane.quote_service) and its live
rule (live_state). Imported by the capture daemon, which pushes these rows straight to
the browser (app/market_data/schwab/streaming/live_ui.py) and orders and records its option
contracts at their price (`spot`, capture.Daemon's option rule), and by the console, whose
analytics read the same function -- so a price on screen and a price in a calculation can
never come from two different rules.

Nothing here computes a market value: every number is a Schwab field or its receive time, with
Schwab's own trade time; the only derivations are the trade age and its label, and the trade's
state as every surface says it (`trade_said`, AGENTS.md rule 4), and the unit its volume
and sizes count (`TOTAL_VOLUME_unit`: a future's contracts, a stock's shares). Whether the
values are live now, the word for that (`feed_label`) and why not (`outage`) are stated beside
them; the last values Schwab sent stay (docs/DATA_FLOW.md §2 D5).
"""

from __future__ import annotations

from typing import TypedDict

import live_market_plane as lmp
from instrument_identity import is_future, ticker_storage_key
from numeric_contract import change_percent_text, count_text, price_text, signed_text
from time_et import age_text, ct_label

SPOT_SOURCE = "streaming_plane"
#: what the trade's state reads when Schwab has sent no trade time (`trade_said`)
NO_TRADE = "no trade sent"
#: what a symbol's volume and sizes count (`TOTAL_VOLUME_unit`), in Schwab's own words of
#: TOTAL_VOLUME: LEVELONE_FUTURES' "contracts traded", LEVELONE_EQUITIES' "shares traded"
#: (docs/SOURCES.md schwab-streamer-guide-portal)
CONTRACTS = "contracts"
SHARES = "shares"


class BarChange(TypedDict):
    """A bar's change over the bar, that change as a percent of its open, and the screen's text."""

    chg: float
    chg_pct: float | None
    chg_text: str


class PriceRow(TypedDict):
    """The finished row the screen paints for one symbol (price_row), each key as served.

    Each Schwab field under Schwab's own name (Streamer API §3.1), as sent, the times in
    milliseconds since the epoch; `<name>_text` that field as the screen shows it. A value is
    None until Schwab sends it, and when the one it sent is not a number; a text is None with
    its value. `ts_recv` is epoch seconds.
    """

    ticker: str
    LAST_PRICE: float | None
    LAST_PRICE_text: str | None
    spot_source: str | None
    feed_live: bool
    feed_label: str
    outage: str | None
    BID_PRICE: float | None
    ASK_PRICE: float | None
    BID_PRICE_text: str | None
    ASK_PRICE_text: str | None
    BID_SIZE: float | None
    ASK_SIZE: float | None
    MARK: float | None
    QUOTE_TIME_MILLIS: float | None
    QUOTE_TIME_MILLIS_text: str | None
    LAST_SIZE: float | None
    TOTAL_VOLUME: float | None
    LAST_SIZE_text: str | None
    TOTAL_VOLUME_text: str | None
    TOTAL_VOLUME_unit: str
    REGULAR_MARKET_CHANGE_PERCENT: float | None
    NET_CHANGE_PERCENT: float | None
    FUTURE_CHANGE_PERCENT: float | None
    REGULAR_MARKET_CHANGE_PERCENT_text: str | None
    NET_CHANGE_PERCENT_text: str | None
    NET_CHANGE: float | None
    OPEN_PRICE: float | None
    HIGH_PRICE: float | None
    LOW_PRICE: float | None
    TRADE_TIME_MILLIS: float | None
    TRADE_TIME_MILLIS_text: str | None
    trade_age_text: str | None
    trade_said: str
    ts_recv: float | None


def bar_change(bar_open: float, bar_close: float) -> BarChange:
    """Return a bar's change over the bar (close - open) and that change as a percent of its open.

    THE bar-change computation for every bar served, with its text as the screen shows it
    (`chg_text`: signed, two decimals, the percent beside it, "+1.25 (+0.18%)"). Every bar holds
    its open and close (a Candle's); a percent of an open of 0 is not a number: None, and the
    text shows the change alone.
    """
    chg = bar_close - bar_open
    pct = chg / bar_open * 100 if bar_open else None
    text = signed_text(chg, 2)
    if pct is not None:  # its percent beside it, when it is a number
        text += f" ({change_percent_text(pct)})"
    return {"chg": chg, "chg_pct": pct, "chg_text": text}


def spot(ticker: str) -> float | None:
    """`ticker`'s live price, the price row's own (price_row's LAST_PRICE), as Schwab sent it.

    For a reader that needs only the price: the capture daemon's option rule. None while the
    row has none (never received, or sent as not a number).
    """
    return lmp.get_quote(ticker_storage_key(ticker)).LAST_PRICE


def price_row(ticker: str, now: float) -> PriceRow:
    """Return the finished row the screen paints for one symbol, as it is at `now`.

    Each field is the last value Schwab sent. Not live, it sets `feed_live` false, `feed_label`
    and `outage`; the fields stay (docs/DATA_FLOW.md §2 D5).
    """
    tk = ticker_storage_key(ticker)
    label, outage = lmp.live_state(tk, lmp.quote_service(tk), now)
    row = lmp.get_quote(tk)
    traded = row.TRADE_TIME_MILLIS
    quoted = row.QUOTE_TIME_MILLIS
    trade_ct = None if traded is None else ct_label(traded / 1000.0)
    return {
        "ticker": tk,
        "LAST_PRICE": row.LAST_PRICE,
        "LAST_PRICE_text": price_text(row.LAST_PRICE),
        "spot_source": SPOT_SOURCE if row.LAST_PRICE is not None else None,
        # whether the values are updating now (the feed delivering them, their market trading),
        # the word for that state, and why they are not
        "feed_live": label == lmp.LIVE,
        "feed_label": label,
        "outage": outage,
        "BID_PRICE": row.BID_PRICE,
        "ASK_PRICE": row.ASK_PRICE,
        "BID_PRICE_text": price_text(row.BID_PRICE),
        "ASK_PRICE_text": price_text(row.ASK_PRICE),
        "BID_SIZE": row.BID_SIZE,
        "ASK_SIZE": row.ASK_SIZE,
        "MARK": row.MARK,
        "QUOTE_TIME_MILLIS": quoted,
        "QUOTE_TIME_MILLIS_text": None if quoted is None else ct_label(quoted / 1000.0),
        "LAST_SIZE": row.LAST_SIZE,
        "TOTAL_VOLUME": row.TOTAL_VOLUME,
        "LAST_SIZE_text": count_text(row.LAST_SIZE),
        "TOTAL_VOLUME_text": count_text(row.TOTAL_VOLUME),
        # what the volume and the sizes count, as every surface says it (AGENTS.md rule 4)
        "TOTAL_VOLUME_unit": CONTRACTS if is_future(tk) else SHARES,
        # Schwab's own percent changes vs the prior close: the day's change, every screen's, is
        # REGULAR_MARKET_CHANGE_PERCENT; the last price's, extended hours included, is
        # NET_CHANGE_PERCENT, a future's FUTURE_CHANGE_PERCENT, whose text the page writes
        "REGULAR_MARKET_CHANGE_PERCENT": row.REGULAR_MARKET_CHANGE_PERCENT,
        "NET_CHANGE_PERCENT": row.NET_CHANGE_PERCENT,
        "FUTURE_CHANGE_PERCENT": row.FUTURE_CHANGE_PERCENT,
        # each as the screen shows it, signed with two decimals
        "REGULAR_MARKET_CHANGE_PERCENT_text": change_percent_text(
            row.REGULAR_MARKET_CHANGE_PERCENT
        ),
        "NET_CHANGE_PERCENT_text": change_percent_text(row.NET_CHANGE_PERCENT),
        "NET_CHANGE": row.NET_CHANGE,
        "OPEN_PRICE": row.OPEN_PRICE,
        "HIGH_PRICE": row.HIGH_PRICE,
        "LOW_PRICE": row.LOW_PRICE,
        "TRADE_TIME_MILLIS": traded,
        "TRADE_TIME_MILLIS_text": trade_ct,
        # the age of Schwab's trade time at `now` as the screen shows it; None with no trade
        "trade_age_text": None if traded is None else age_text(now - traded / 1000.0),
        # the trade's state as every surface says it, one whole phrase (AGENTS.md rule 4)
        "trade_said": f"last trade {trade_ct}" if trade_ct is not None else NO_TRADE,
        "ts_recv": row.ts_recv,
    }
