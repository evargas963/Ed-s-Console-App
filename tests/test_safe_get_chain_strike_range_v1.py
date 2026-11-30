"""schwab_client.safe_get_chain: every strike, by `strike_range`, as Schwab receives the request.

A count of strikes round the price leaves strikes out: strike_count=250 alone missed 69 SPY
strikes strike_range="ALL" returned
(tests/fixtures/real_spy_strike_count_vs_strike_range_all_evidence.json). The requests go
through the daemon's own schwab-py client to the local Schwab
(tests/schwab_rest_standin.LocalSchwab): the range is sent, and no strike count with it.
"""

from __future__ import annotations

from datetime import date

import pytest

from feed.schwab_client import safe_get_chain
from tests.schwab_rest_standin import CHAIN, LocalSchwab


@pytest.fixture
def asked(tmp_path):
    """Send safe_get_chain's requests to the local Schwab; return each /chains query it took."""
    schwab = LocalSchwab("ws://127.0.0.1:1")  # REST only: no stream connection is opened
    client = schwab.client(tmp_path)
    try:
        yield lambda *a, **k: (safe_get_chain(client, *a, **k), schwab.asked(CHAIN)[-1])[1]
    finally:
        schwab.close()


def test_strike_range_omits_strike_count_entirely(asked):
    """The request the chain sweep sends: strike_range='ALL' alone, one expiry.

    strike_count is never sent.
    """
    d = date(2026, 10, 9)
    q = asked("TSLA", strike_range="ALL", from_date=d, to_date=d)
    assert q["symbol"] == "TSLA"
    assert q["range"] == "ALL"
    assert "strikeCount" not in q
    assert q["fromDate"] == "2026-10-09"
    assert q["toDate"] == "2026-10-09"


def test_the_stock_quote_the_stream_pushes_is_not_asked_of_chains(asked):
    """A chain request does not ask for the underlying's quote: LEVELONE_EQUITIES pushes it.

    A request with no dates and one for an expiry both leave `includeUnderlyingQuote` out.
    """
    d = date(2026, 10, 9)
    shapes = [asked("SPY", strike_range="ALL"), asked("TSLA", strike_range="ALL", from_date=d)]
    assert ["includeUnderlyingQuote" in q for q in shapes] == [False, False]
