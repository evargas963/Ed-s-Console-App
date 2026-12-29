"""
Canonical ticker key: Schwab's own symbol.

It is the key of every value the console holds and every row the capture daemon records
(the one database, db_authority.canonical_db_path).

Policy (Repair v1):
- Equity-style symbols: uppercase alphanumeric, e.g. `spy` -> `SPY`.
- Index-style symbols with leading `$` (e.g. `$SPX`): **preserve** `$` and uppercase
  the remainder → `$SPX`, as Schwab sends it.

Do **not** strip `$`.

Schwab names **index** symbols with a leading `$` while pages and human input may use the bare
root (`SPX` vs `$SPX`): bare roots listed in ``BROKER_INDEX_BARE_ROOTS`` map to Schwab's form.
"""

from __future__ import annotations

# Index roots an operator types bare, mapped to Schwab's own name for the index ("$" + root).
# Schwab names indexes only with "$" and knows none of these bare (instruments symbol-search and
# quotes, tests/fixtures/real_schwab_index_identity_2026_09_28.json); a root joins
# only with that evidence (test_every_bare_index_root_is_what_schwab_names_an_index_with_dollar).
BROKER_INDEX_BARE_ROOTS: frozenset[str] = frozenset(
    {"SPX", "DJI", "COMPX", "VIX", "VXN", "RVX", "NDX", "RUT", "DJX", "XSP", "OEX"},
)
#: the index futures, each by its root: the S&P 500's, the Nasdaq-100's and the Russell
#: 2000's E-minis, where the leveraged funds and the dealers of index options trade
#: (operator 2026-12-25: "Add the futures"). Schwab's /quotes answers each root with its
#: active contract (2026-12-25: /ESH27, /NQH27, /RTYH27)
INDEX_FUTURES = ("/ES", "/NQ", "/RTY")
#: the index future of each ticker whose leveraged funds are listed
#: (calc.leveraged_funds.FUNDS): the future on the index the ticker follows
INDEX_FUTURE_OF = {"SPY": "/ES", "$SPX": "/ES", "QQQ": "/NQ", "IWM": "/RTY"}


def ticker_storage_key(ticker: str) -> str:
    """
    Normalize user/JSON ticker to Schwab's symbol.

    It is the key the console and the capture daemon's record use.
    """
    t = ticker.strip()
    if not t:
        return ""
    if t.startswith("$"):
        rest = t[1:].strip()
        return "$" + rest.upper() if rest else ""  # a "$" alone names no symbol
    u = t.upper()
    if u in BROKER_INDEX_BARE_ROOTS:
        return "$" + u
    return u


def is_future(key: str) -> bool:
    """Tell whether storage key `key` names a future: Schwab names one with a leading "/"."""
    return key.startswith("/")


def is_index(key: str) -> bool:
    """Tell whether storage key `key` names an index: Schwab names one with a leading "$"."""
    return key.startswith("$")


def display_symbol(key: str) -> str:
    """Return how the screen names the instrument whose storage key is `key` ("$SPX" -> "SPX").

    It is the one display form, served with the key so the page never re-derives either.
    """
    return key[1:] if key.startswith("$") else key


#: an option's OCC OSI symbol as Schwab sends it: a 6-character root padded with spaces, the
#: expiry as YYMMDD, C or P, and the strike in 8 digits
OSI_SYMBOL_LENGTH = 21


def vendor_option_root(symbol: str) -> str:
    """Option root already encoded in a Schwab/OCC OSI vendor symbol.

    Does not construct a symbol. Production Schwab ``symbol`` fields in this repo
    are the 21-character OSI form: 6-char space-padded root + YYMMDD + C/P +
    8-digit strike (see ``tests/fixtures/real_cde_complete_chain_half_dollar.json``).
    """
    raw = symbol.strip().upper()
    if len(raw) != OSI_SYMBOL_LENGTH:
        return ""
    if not raw[6:12].isdigit() or raw[12] not in "CP" or not raw[13:].isdigit():
        return ""
    return raw[:6].rstrip()
