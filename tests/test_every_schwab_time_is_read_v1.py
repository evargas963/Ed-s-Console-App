"""Every time Schwab sends with the program's market data is read, or why not is written here.

The operator, message 587: "how do we lock this to make sure it is enforced that we use schwab
data, schwab is the single source of truth". Schwab's /chains carried `quoteTimeInLong` and
`tradeTimeInLong` on every contract and no module read them: the levels were dated by our fetch.
Schwab's field list (docs/schwab_fields.csv) names every field Schwab has sent: each time field
of the endpoints and streamed services the program asks for is named in product code, or is in
NOT_READ with the reason its values reach no screen. A time Schwab begins to send fails this test
until it is wired or decided; a decided time that product code begins to read fails it too.
"""

import csv
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
#: the program's market data: Schwab's REST answers it asks for and its stream
ENDPOINTS = {"chains", "quotes", "pricehistory", "streaming"}
#: a field list row of a streamed service the program does not subscribe (schwab-py's names only)
NOT_SUBSCRIBED = "schwab-py list"
#: Schwab's names of a time: quoteTime, tradeTimeInLong, BOOK_TIME, QUOTE_TIME_MILLIS,
#: REGULAR_MARKET_TRADE_MILLIS, a candle's datetime, a frame's timestamp
TIME = re.compile(r"(Time|TimeInLong|_TIME|_MILLIS)$|^(datetime|timestamp)$")
#: each time Schwab sends that no product code reads, and why its values reach no screen
NOT_READ = {
    "ASK_TIME_MILLIS": (
        "the price row shows the bid and the ask as one quote, timed by QUOTE_TIME_MILLIS, Schwab's"
        " 'last time a bid or ask updated' (Streamer API, LEVELONE_EQUITIES field 34), the newer"
        " of the two"
    ),
    "BID_TIME_MILLIS": "as ASK_TIME_MILLIS",
    "INDICATIVE_QUOTE_TIME": (
        "times the indicative bid and ask of index options (LEVELONE_OPTIONS field 54), which the"
        " program does not read"
    ),
    "askTime": (
        "sent on EQUITY and FUTURE quotes only; the program's one equity /quotes request checks"
        " that a ticker exists (capture.py, the watchlist) and reads no value of it"
    ),
    "bidTime": "as askTime",
    "indQuoteTime": "as INDICATIVE_QUOTE_TIME, on /quotes",
    "regularMarketTradeTime": (
        "in the 'regular' group of /quotes, which the program does not ask for"
        " (feed.schwab_client.safe_get_quotes asks fields=['quote'])"
    ),
    "settleTime": "sent on FUTURE and FUTURE_OPTION quotes only; the program asks for neither",
}


def sent_times() -> set[str]:
    """Each time field's own name Schwab has sent on the program's market data."""
    with (ROOT / "docs" / "schwab_fields.csv").open(encoding="utf-8") as f:
        return {
            row["canonical_field"].split(".")[-1]
            for row in csv.DictReader(f)
            if row["endpoint"] in ENDPOINTS
            and row["variants"] != NOT_SUBSCRIBED
            and TIME.search(row["canonical_field"].split(".")[-1])
        }


def named_in_product(tracked_files: list[str], name: str) -> bool:
    """Whether a product Python file (outside tests/ and tools/) names `name` as a whole word."""
    word = re.compile(rf"\b{re.escape(name)}\b")
    return any(
        word.search((ROOT / path).read_text(encoding="utf-8"))
        for path in tracked_files
        if path.endswith(".py") and not path.startswith(("tests/", "tools/"))
    )


def test_every_time_schwab_sends_is_read_or_decided(tracked_files):
    times = sent_times()
    assert {"quoteTimeInLong", "tradeTimeInLong", "QUOTE_TIME_MILLIS", "BOOK_TIME"} <= times
    unread = sorted(
        name for name in times - NOT_READ.keys() if not named_in_product(tracked_files, name)
    )
    assert unread == [], f"Schwab sends these times and nothing reads them: {unread}"


def test_a_time_decided_unread_is_one_schwab_sends_and_none_reads(tracked_files):
    assert NOT_READ.keys() <= sent_times()
    read = sorted(name for name in NOT_READ if named_in_product(tracked_files, name))
    assert read == [], f"read now: wire it, and take it out of NOT_READ: {read}"
