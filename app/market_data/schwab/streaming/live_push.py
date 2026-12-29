"""Which bus records are Schwab's, and the market context every page asks for.

Ed Console is one program: the console reads the daemon's bus in memory (app.options.order_flow.
streaming._bus_loop), never a copy over a socket. The bus records the console takes -- Schwab only,
by each message's `src` (anything else published on the same topics is refused, is_forwarded):
  quote.SYM    src "schwab_l1"          LEVELONE_EQUITIES
  book.SYM     src "schwab_book"        NASDAQ_BOOK / NYSE_BOOK / OPTIONS_BOOK (by `service`)
  optquote.SYM src "schwab_options_l1"  LEVELONE_OPTIONS
  bar1m.SYM    src "schwab_chart"       CHART_EQUITY
  chain.TK     src "schwab_chain"       the REST option chain, in parts (the daemon's chain sweep)
  pricehistory.TK.SERIES src "schwab_pricehistory"  Schwab's minute bars and its daily, weekly
               and monthly candles of the ticker (the chain sweep's /pricehistory requests)
  markets.DATE src "schwab_markets"     Schwab's /markets answer for the market date (the chain
               sweep's requests), with its status
  watchlist    src "daemon_watchlist"   the watchlist after each add or removal the console asked
               for, with Schwab's /quotes answer to an add's check (capture.watchlist_message)
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The market context: the daemon streams it whatever the watchlist holds, and every page asks
#: for its price rows. The header shows all of it on every page, and so does the Trade Desk's
#: Desk page (the Volatility card, the foot strip).
MARKET_CONTEXT = ("$SPX", "$NDX", "$VIX")
#: the market-context index the header draws first, and the Desk's Volatility card shows
VOLATILITY_INDEX = "$VIX"

#: topic prefix -> the only `src` forwarded for it
_FORWARDED = {
    "quote.": "schwab_l1",
    "book.": "schwab_book",
    "optquote.": "schwab_options_l1",
    "bar1m.": "schwab_chart",
    "futbar1m.": "schwab_futures_chart",
    "chain.": "schwab_chain",
    "optquotes": "schwab_quotes",
    "fundquotes": "schwab_fund_quotes",
    "pricehistory.": "schwab_pricehistory",
    "markets.": "schwab_markets",
    "watchlist": "daemon_watchlist",
}


def is_forwarded(topic: str, msg: Mapping[str, object] | list[dict[str, Any]]) -> bool:
    """Tell whether a record came from Schwab (a chain: its parts, never none)."""
    first = msg[0] if isinstance(msg, list) else msg
    for prefix, src in _FORWARDED.items():
        if topic.startswith(prefix):
            return first.get("src") == src
    return False
