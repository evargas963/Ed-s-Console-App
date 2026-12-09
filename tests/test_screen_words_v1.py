"""The screen shows values under plain labels, never a field's name (operator, message 71).

"the exact field name should not be on the screen ... we only show the values." Schwab's names
live on the data side (the payload's keys, the database's columns); every sentence the server
writes for the page says what it means in words. The browser tests' payloads are the server's own
output (each written by its writer from captured Schwab data), so every text they hold is text the
page can draw.
"""

import csv
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import override

import live_market_plane as lmp
from app.market_data.schwab.streaming.capture import EQUITY_SERVICES
from calc.order_flow import BOOK_VENUES
from push import book

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "e2e" / "fixtures"
#: a word of a sentence: Schwab's field names are such words (BID_PRICE, netPercentChange)
WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]+")
#: the attributes whose words the page shows: on hover, in an empty box, to a screen reader
SHOWN_ATTRS = ("title", "placeholder", "aria-label")


def _schwab_names() -> frozenset[str]:
    """Return each name on Schwab's list, a field's or a service's, no English word could be.

    A field's name is each part of its dotted path; a service's (NYSE_BOOK) is each of a row's
    variants.
    """
    with (ROOT / "docs" / "schwab_fields.csv").open(encoding="utf-8", newline="") as f:
        names = {
            n
            for r in csv.DictReader(f)
            for n in r["canonical_field"].split(".") + r["variants"].split(";")
        }
    return frozenset(n for n in names if "_" in n or re.search(r"[a-z][A-Z]", n))


def _sentences(value: object) -> list[str]:
    """Return every text in `value` that is a sentence (holds a space), at any depth."""
    if isinstance(value, dict):
        return [s for v in value.values() for s in _sentences(v)]
    if isinstance(value, list):
        return [s for v in value for s in _sentences(v)]
    return [value] if isinstance(value, str) and " " in value else []


def test_no_served_sentence_names_a_schwab_field():
    """Every sentence in every payload the page draws says its meaning in words."""
    names = _schwab_names()
    found = {
        (p.name, w, s[:80])
        for p in sorted(FIXTURES.glob("*.json"))
        for s in _sentences(json.loads(p.read_text(encoding="utf-8")))
        for w in WORD.findall(s)
        if w in names
    }
    assert not found, sorted(found)


class _Text(HTMLParser):
    """Collect the words a page shows: the text between its tags and the words it shows on hover.

    Script and style are left out; a title, a placeholder or an aria-label is shown words.
    """

    def __init__(self) -> None:
        super().__init__()
        self.shown: list[str] = []
        self._skip = 0

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._skip += tag in ("script", "style")
        self.shown += [v for k, v in attrs if k in SHOWN_ATTRS and v]

    @override
    def handle_endtag(self, tag: str) -> None:
        self._skip -= tag in ("script", "style")

    @override
    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self.shown.append(data.strip())


def test_no_label_of_the_page_names_a_schwab_field():
    """Every label the page's HTML shows (a panel's title, its source badge) is in words."""
    names = _schwab_names()
    found = set()
    for p in sorted((ROOT / "static").glob("*.html")):
        page = _Text()
        page.feed(p.read_text(encoding="utf-8"))
        found |= {(p.name, w) for s in page.shown for w in WORD.findall(s) if w in names}
    assert not found, sorted(found)


def test_every_service_the_program_streams_is_named_in_words_by_its_producer():
    """Each Schwab service a sentence can name has its words, and the book's source line uses them.

    The real producer (push.book._source) writes the Liquidity card's line for each venue alone
    and for the composite of the exchange books; none of them holds a name of Schwab's.
    """
    streamed = {*EQUITY_SERVICES, *lmp.OPTION_SERVICES, *BOOK_VENUES}
    assert streamed <= set(lmp.SERVICE_WORDS), streamed - set(lmp.SERVICE_WORDS)
    said = [book._source(v, None) for v in BOOK_VENUES]
    said.append(book._source("COMPOSITE", list(BOOK_VENUES)))
    names = _schwab_names()
    assert [w for s in said for w in WORD.findall(s) if w in names] == [], said
    assert said[0] == "Schwab NYSE book"


def test_the_check_finds_a_schwab_field_or_service_name_in_a_sentence():
    """INDUCED: the heatmap's former method text and the Liquidity card's former books note."""
    said = {
        "method": "binned by Schwab's BID_PRICE rows; the LAST observed TOTAL_VOLUME",
        "books": ["NYSE_BOOK is each exchange's best quote grouped by price"],
    }
    words = {w for s in _sentences(said) for w in WORD.findall(s)} & _schwab_names()
    assert words == {"BID_PRICE", "TOTAL_VOLUME", "NYSE_BOOK"}
    page = _Text()
    page.feed('<span class="prov native">OPTIONS_BOOK</span><script>x("NYSE_BOOK")</script>')
    assert page.shown == ["OPTIONS_BOOK"]
