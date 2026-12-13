"""Numbers as the screen shows them, served, each by its one formatter (AGENTS.md rule 13).

The operator's formats (2026-11-16, "approved, go with your recommendation"): a count (shares,
contracts, open interest, volume) whole with thousands separators, so every unit it moves by
shows; dollars with "$", two decimals in thousands, millions and billions, whole below a
thousand; an estimate in delta-shares (vanna, charm) the same, with no "$"; implied volatility
two decimals; a negative with "-". One server formatter each (numeric_contract.count_text,
dollars_text, compact_text, iv_text); the page draws the text.

Real data: SPY's levels at a stopped price (2026-10-22) and the panels the browser tests draw
(tests/e2e/fixtures), made by the real producers. The expected text is worked here from the
operator's formats, apart from the formatters.
"""

from __future__ import annotations

import ast
import gzip
import json
import re
from pathlib import Path
from typing import overload

import numpy as np

from calc.terrain_engine import OPTION_LEVELS
from numeric_contract import (
    change_percent_text,
    compact_text,
    count_noun_text,
    count_text,
    dollars_text,
    dte_text,
    fixed_text,
    greek_text,
    iv_text,
    percent_text,
    price_text,
    share_text,
    signed_count_text,
    signed_text,
    strike_text,
)
from tests.shared_helpers import counted, decimals, fixture_json, signed

FX = Path(__file__).parent / "fixtures"
E2E = Path(__file__).parent / "e2e" / "fixtures"
REPO = Path(__file__).resolve().parent.parent


def test_every_date_time_and_number_the_program_writes_is_written_by_its_one_formatter(
    tracked_files,
):
    """A date or a time is written by time_et, a set-digit number by numeric_contract (rule 13).

    A number to set digits, as a percent or with thousands, in every file of the program (all
    but tests/ and tools/). A strftime call anywhere else, or an f-string whose format writes a
    date (`%b %d`, as strftime's directives), sets digits (`.0f`), a percent (`.0%`) or
    thousands (`,`), is a second formatter of that format.
    """
    found = []
    for f in tracked_files:
        if not f.endswith(".py") or f.startswith(("tests/", "tools/")):
            continue
        for node in ast.walk(ast.parse((REPO / f).read_text(encoding="utf-8"))):
            spec = (
                ast.unparse(node.format_spec)
                if isinstance(node, ast.FormattedValue) and node.format_spec is not None
                else None
            )
            dated = f != "time_et.py" and (
                (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "strftime"
                )
                or (spec is not None and re.search(r"%[A-Za-z]", spec) is not None)
            )
            numbered = (
                f != "numeric_contract.py"
                and isinstance(node, ast.FormattedValue)
                and node.format_spec is not None
                and re.search(r"\.\d+[fe%]|,", ast.unparse(node.format_spec)) is not None
            )
            if dated or numbered:
                assert isinstance(node, ast.expr), "a call or a formatted value"
                found.append(f"{f}:{node.lineno}: {ast.unparse(node)}")
    assert found == []


def screen_text(value: float, kind: str) -> str:
    """Return a number as the operator's format for `kind` shows it, worked apart from the code.

    kind: "count" (whole, separators), "dollars" or "compact" (two decimals in K, M, B).
    """
    if kind == "count":
        return counted(value)
    a, sign = abs(value), "-" if value < 0 else ""
    unit = next(((p, u) for p, u in ((9, "B"), (6, "M"), (3, "K")) if a >= 10**p), None)
    digits = decimals(a, 0) if unit is None else decimals(a, 2, -unit[0]) + unit[1]
    return sign + ("$" if kind == "dollars" else "") + digits


def test_spys_net_gamma_and_contracts_are_served_by_the_operators_formats():
    terrain = json.loads(
        (FX / "real_spy_terrain_at_a_stopped_price_2026_10_22.json").read_text(encoding="utf-8")
    )
    assert terrain["net_gex_at_spot"] == -2718991225.452607
    assert terrain["net_gex_at_spot_text"] == "-$2.72B"
    assert (terrain["contracts_used"], terrain["contracts_used_text"]) == (292, "292")


def test_every_strike_row_of_both_tickers_carries_its_numbers_as_the_formats_make_them():
    for name in ("spy", "amzn"):
        panels = json.loads((E2E / f"panels_{name}_two_day.json").read_text(encoding="utf-8"))
        strikes = panels["strikes"]
        # every expiry's rows and one expiry's chosen
        rows = [r for key in ("strikes", "strikes_second_expiry") for r in panels[key]["today"]]
        assert rows, name
        for r in rows:
            gex, volume = r["value"], r["strike_volume"]
            assert r["text"] == (None if gex is None else screen_text(gex, "dollars")), name
            shown = None if volume is None else screen_text(volume, "count")
            assert r["strike_volume_text"] == shown
        # the chart's DEX in dollars, its open interest a count
        for m, kind in (("dex", "dollars"), ("oi", "count")):
            for r in strikes["measures"][m]["rows"]:
                assert r["text"] == screen_text(r["value"], kind), (name, m)
    spy = json.loads((E2E / "panels_spy_two_day.json").read_text(encoding="utf-8"))["strikes"]
    assert spy["max_abs_row"] == {
        "strikePrice": 775.0,
        "strikePrice_text": "775",
        "value": 1503567229.88173,
        "strike_volume": 9877.0,
        "text": "$1.50B",
        "strike_volume_text": "9,877",
        # SPY's largest call gamma strike, 775
        "marks": [{"kind": "call", "label": "Gamma Call"}],
    }
    terrain = json.loads((E2E / "panels_spy_two_day.json").read_text(encoding="utf-8"))["terrain"]
    assert terrain["call_wall"] == spy["max_abs_row"]["strikePrice"]
    first = spy["today"][0]
    assert first["text"] == "-$177.45M"
    # every contract shows: two decimals in thousands showed this as 65.58K
    assert (first["strike_volume"], first["strike_volume_text"]) == (65582.0, "65,582")
    for r in spy["today"]:
        change = r["net_gex_change"]
        want = (
            None
            if change is None
            else ("▲" if change >= 0 else "▼") + screen_text(abs(change), "dollars")
        )
        assert r["net_gex_change_text"] == want
        assert (change is None) == (r["value"] is None or r["prior"] is None)


def test_the_chains_counts_are_whole_and_its_iv_two_decimals():
    """The chain screens and Strike Detail draw each contract's served texts (AMZN).

    The open interest is the chain's, as Schwab sent it in the capture the panel was made of
    (_sent). The IV is the contract's quote's, or for a contract Schwab streams the one the sweep
    wrote on its row. The volume is the quote's or the stream's, so its text is read by its form.
    """
    chain = json.loads((E2E / "panels_amzn_two_day.json").read_text(encoding="utf-8"))["chain"]
    sides = [c for r in chain["ladder"] for c in (r["call"], r["put"]) if c is not None]
    assert sides
    sent = _sent("amzn")
    for c in sides:
        row = sent[c["symbol"]]
        assert c["openInterest_text"] == screen_text(row["openInterest"], "count")
        assert re.fullmatch(r"\d{1,3}(,\d{3})*", c["TOTAL_VOLUME_text"]), c["TOTAL_VOLUME_text"]
        assert c["VOLATILITY_text"] == decimals((row.get("quote") or row)["volatility"], 2)


def test_a_greek_is_served_as_a_plain_decimal_with_every_digit_schwab_sent():
    """Delta and gamma as the chain screens draw them (operator 2026-11-24).

    Every digit Schwab sent, never rounded and never in exponent form: SPX's 2027-12-17 400
    call's gamma, 4e-08 as sent, is 0.00000004, which the page drew as "4e-8" while it made the
    text itself. Real data: SPX's chain captured 2026-10-07, every Greek in it; and every
    contract of the AMZN chain the browser tests draw, made by the real producer. The expected
    text is numpy's own positional formatter, apart from ours.
    """
    spx = json.loads((FX / "real_spx_chain_2026_10_07_2027_12_17.json").read_text(encoding="utf-8"))
    greeks = [c[k] for c in spx["chain"] for k in ("delta", "gamma") if c.get(k) is not None]
    assert sum("e" in repr(v) for v in greeks) > 100  # sent in exponent form, as Python reads it
    for v in greeks:
        assert greek_text(v) == np.format_float_positional(v, trim="-"), v
    tiny = next(c for c in spx["chain"] if c["symbol"] == "SPX   271217C00400000")
    assert (tiny["gamma"], greek_text(tiny["gamma"])) == (4e-08, "0.00000004")
    chain = json.loads((E2E / "panels_amzn_two_day.json").read_text(encoding="utf-8"))["chain"]
    sides = [c for r in chain["ladder"] for c in (r["call"], r["put"]) if c is not None]
    assert sides
    for c in sides:
        for k in ("delta", "gamma"):
            held = c[k.upper()]  # the record's: the newest Schwab timed of three sources
            want = None if held is None else np.format_float_positional(held, trim="-")
            assert c[f"{k.upper()}_text"] == want, (c["symbol"], k)


def test_vanna_and_charm_are_compact_with_no_dollar_sign():
    """Vanna and charm are delta-shares (per vol point, per day): estimates, never dollars."""
    panels = json.loads((E2E / "vanna_charm_panels_crwd.json").read_text(encoding="utf-8"))
    for kind in ("vanna", "charm"):
        rows = panels[kind]["rows"]
        assert rows, kind
        for r in rows:
            assert r["text"] == screen_text(r["value"], "compact"), kind


def test_the_books_sizes_are_served_whole():
    """SPY's real books (2026-10-22, offline): its top-5 totals and each level's size.

    Every size the order-flow screens draw is served (the page rounds none).
    """
    book = json.loads((E2E / "order_flow_book_offline_payload.json").read_text(encoding="utf-8"))
    five = book["depth"]["5"]
    assert (five["bid_total"], five["bid_total_text"]) == (800.0, "800")
    assert (five["ask_total"], five["ask_total_text"]) == (2160.0, "2,160")
    levels = book["depth_pressure"]["bid_levels"] + book["depth_pressure"]["ask_levels"]
    assert levels
    for row in levels:
        assert row["TOTAL_VOLUME_text"] == screen_text(row["TOTAL_VOLUME"], "count")


def price(value: float | None) -> str | None:
    """Return a price as the operator's format shows it, two decimals, worked apart from code."""
    return None if value is None else decimals(value, 2)


@overload
def listed(value: float) -> str: ...
@overload
def listed(value: None) -> None: ...
def listed(value: float | None) -> str | None:
    """Return a strike as listed, to the cent with no trailing zeros, worked apart from the code."""
    return None if value is None else decimals(value, 2).rstrip("0").rstrip(".")


def _panels(name: str) -> dict:
    return json.loads((E2E / f"panels_{name}_two_day.json").read_text(encoding="utf-8"))


def _sent(name: str) -> dict:
    """Schwab's contracts by symbol, as sent in the capture the ticker's panels were made of.

    real_<name>_two_day_captures_2026_11_12.json.gz, its second capture: each /chains row, with
    its /quotes answer (`quote`) unless Schwab streams the contract.
    """
    capture = json.loads(
        gzip.decompress((FX / f"real_{name}_two_day_captures_2026_11_12.json.gz").read_bytes())
    )["captures"][-1]
    return {c["symbol"]: c for row in capture["rows"] for c in row["contracts"]}


def test_every_price_the_levels_panels_draw_is_served_with_two_decimals():
    """SPY's and AMZN's levels: each level, each 0DTE pair, the POC and the zones.

    The price itself is the price row's (live_price_rows, its `LAST_PRICE_text`), which the page
    draws: the levels serve no copy of it.
    """
    for name in ("spy", "amzn"):
        p = _panels(name)
        for tf, lv in p["levels"].items():
            assert "spot_text" not in lv, (name, tf)
            assert lv["levels"], (name, tf)
            for r in lv["levels"]:
                assert r["price_text"] == price(r["key_level_price"]), (name, tf, r["id"])
            for r in lv["zero_dte"]:
                assert (r["price_text"], r["whole_book_price_text"]) == (
                    price(r["key_level_price"]),
                    price(r["whole_book_price"]),
                )
            vp = lv["volume_profile"]
            # the profile's POC is the TODAY_POC level, drawn with its served label
            texts = {r["id"]: r["price_text"] for r in lv["levels"]}
            assert vp is None or texts["TODAY_POC"] == price(vp["poc"])
            assert vp is None or vp["poc_text"] == "POC est " + texts["TODAY_POC"]
            # the prior session's value area and the VWAP, in the words their switches show
            pva = lv["prior_value_area"]
            assert pva is None or pva["text"] == (
                f"VA {price(pva['pd_val'])} – {price(pva['pd_vah'])}"
            )
            assert lv["vwap_text"] == texts.get("VWAP")
        zones = p["liquidity"]["zones"]
        assert zones, name
        for z in zones:
            assert (z["zone_low_text"], z["zone_high_text"]) == (
                price(z["zone_low"]),
                price(z["zone_high"]),
            )
            for s in z["source_levels"]:
                assert s["source_price_text"] == price(s["source_price"])


def test_every_option_level_and_ratio_of_the_terrain_is_served():
    """SPY's and AMZN's terrain levels and ratios are served as text.

    Each option level, each on the 0DTE basis, and the put/call ratios (two decimals).
    """
    for name in ("spy", "amzn"):
        t = _panels(name)["terrain"]
        for level, _label in OPTION_LEVELS:
            assert t[f"{level}_text"] == price(t[level]), (name, level)
        assert t["same_day_text"] == {k: price(v) for k, v in t["same_day"].items()}
        assert t["pcr_text"] == price(t["pcr_all"])
        for expiry, changed in _panels(name)["terrain_expiry"].items():
            assert changed["pcr_text"] == price(t["pcr_by_expiry"][expiry]), (name, expiry)
    spy = _panels("spy")["terrain"]
    assert (spy["call_wall_text"], spy["gamma_flip_text"], spy["pcr_text"]) == (
        "775.00",
        "761.22",
        "1.83",
    )


def test_the_charts_bars_and_the_books_prices_are_served_with_two_decimals():
    """SPY's and AMZN's bars and book prices are served with two decimals.

    The bars at each timeframe, and each venue's top of book, mark, spread and levels; each
    depth's imbalance three decimals.
    """
    for name in ("spy", "amzn"):
        p = _panels(name)
        for tf, bars in p["bars"].items():
            assert bars["bars"], (name, tf)
            for b in bars["bars"]:
                ohlc = ("OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE")
                assert [b[f"{k}_text"] for k in ohlc] == [price(b[k]) for k in ohlc]
        for venue, book in p["book"].items():
            tob = book["top_of_book"]
            for k in ("BID_PRICE", "ASK_PRICE"):
                assert tob[f"{k}_text"] == price(tob[k]), (name, venue, k)
            for k in ("MARK", "microprice", "spread_pts"):
                assert book[f"{k}_text"] == price(book[k]), (name, venue, k)
            for d in book["depth"].values():
                im = d["imbalance"]
                assert d["imbalance_text"] == (None if im is None else decimals(im, 3))
            pressure = book["depth_pressure"]
            for r in pressure["bid_levels"]:
                assert r["BID_PRICE_text"] == price(r["BID_PRICE"])
            for r in pressure["ask_levels"]:
                assert r["ASK_PRICE_text"] == price(r["ASK_PRICE"])


def test_the_strikes_and_their_moves_are_served_as_listed():
    """SPY's chain ladder, per-strike rows, window centre and day-over-day level moves.

    The strikes that grew and traded most, as listed.
    """
    p = _panels("spy")
    sent = _sent("spy")
    quoted = 0
    for r in p["chain"]["ladder"]:
        assert r["strikePrice_text"] == listed(r["strikePrice"])
        for c in (r["call"], r["put"]):
            if c is None:
                continue
            # a quoted contract's bid and ask are its quote's; one Schwab streams shows the
            # stream's, which the capture does not hold: read by their form
            quote = sent[c["symbol"]].get("quote")
            shown = (c["BID_PRICE_text"], c["ASK_PRICE_text"])
            if quote:
                quoted += 1
                assert shown == (price(quote["bidPrice"]), price(quote["askPrice"]))
            else:
                assert all(re.fullmatch(r"\d+\.\d\d", text) for text in shown), shown
    assert quoted == 200  # of the expiry's 258 contracts; Schwab streams the other 58
    # the price beside the chain is the price row's, which the page draws: the chain serves no
    # copy of it
    assert not {"spot_text", "spot_time_ct"} & p["chain"].keys()
    strikes = p["strikes"]
    # at All Expirations and at the expiry chosen
    for body in (strikes, p["strikes_second_expiry"]):
        for r in body["today"]:
            assert r["strikePrice_text"] == listed(r["strikePrice"])
        assert body["view"]["centre_text"] == listed(body["view"]["centre"])
        m = body["migration"]
        # the migration's sentences name each strike as the screen lists it (AGENTS.md rule 4)
        assert "/".join(map(listed, m["grew"])) in m["moved_said"]
        assert m["busiest_text"] == "Heaviest option trading at " + "–".join(
            map(listed, m["busiest"])
        )
    # SPY's walls and flip, 2026-11-11 to 2026-11-12: the call wall moved up 15, the put wall
    # stood, the flip rose 0.45, each strike as the screen lists it
    assert strikes["level_moves_said"] == (
        "Levels since the prior close: Gamma Call 760 → 775 (+15) · Gamma Put 760 → 760 "
        "(unchanged) · Gamma Flip 760.77 → 761.22 (+0.45)"
    )


def test_the_heatmaps_strikes_are_served_as_listed():
    """SPY's heatmap (2026-10-22) serves each strike as listed.

    Each row's strike to the cent with no trailing zeros, and the window's centre the same.
    """
    surface = json.loads(
        (FX / "real_spy_gamma_surface_at_a_stopped_price_2026_10_22.json").read_text(
            encoding="utf-8"
        )
    )
    rows = surface["cells"]
    assert rows
    for row in rows:
        k = row["strikePrice"]
        assert row["strikePrice_text"] == (str(int(k)) if k == int(k) else f"{k:g}")
    centre = surface["view"]["centre"]
    assert surface["view"]["centre_text"] == (None if centre is None else f"{centre:g}")
    assert (strike_text(397.5), strike_text(400.0), strike_text(6812.25)) == (
        "397.5",
        "400",
        "6812.25",
    )


def test_a_count_shows_every_unit_it_moves_by():
    """Open interest or volume ticking up from 20,000: each step shows."""
    assert [count_text(v) for v in (20000, 20001, 20010, 20100)] == [
        "20,000",
        "20,001",
        "20,010",
        "20,100",
    ]
    assert (count_text(1234567.0), count_text(-1200)) == ("1,234,567", "-1,200")


def test_a_count_with_its_noun_says_one_as_one():
    """Exactly one takes the noun for one; none and every other count take the other."""
    said = [count_noun_text(n, "session", "sessions") for n in (0, 1, 2, 1204)]
    assert said == ["0 sessions", "1 session", "2 sessions", "1,204 sessions"]
    assert count_noun_text(1.0, "touch", "touches") == "1 touch"


def test_a_share_is_a_whole_percent_and_a_lean_is_signed_with_two_decimals():
    """SPY's Options Level II as the browser tests draw it (option_book_spy.json).

    Each side's share of its calls, puts and volume a whole percent (share_text), each lean of
    the book signed with two decimals (signed_text), the text worked here from the number.
    """
    book = json.loads((E2E / "option_book_spy.json").read_text(encoding="utf-8"))["auto"]
    for kind in ("calls_bar", "puts_bar", "volume_bar"):
        for side in ("left", "right"):
            share = book["book_summary"][kind][f"{side}_share"]
            assert book["book_summary"][kind][f"{side}_share_text"] == f"{round(share * 100)}%"
            assert share_text(share) == f"{round(share * 100)}%"
    lean = book["options_lean"]
    readings = ("lean_value", "calls_reading", "puts_reading", "volume_reading")
    for key in readings:
        assert lean[f"{key}_text"] == signed_text(lean[key], 2)
    # every lean the book serves, and INDUCED: one of exactly 0 and one that rounds to zero, which
    # no captured book holds
    for value in [*(lean[key] for key in readings), 0.0, -0.004]:
        assert signed_text(value, 2) == signed(value, 2), value
    assert (share_text(None), signed_text(None, 2)) == (None, None)


def test_a_day_count_is_written_by_its_one_formatter_wherever_it_is_served():
    """Schwab's daysToExpiration as every screen shows it: the count Schwab sent, then DTE.

    One formatter writes it (dte_text): each heatmap column, an expired one saying EXPIRED, and
    max pain's row, its name with the day count of the one expiry it is computed on, as the
    browser tests' panels serve them, worked out here from the count each panel serves. A count
    Schwab did not send is unknown: no text, drawn "-".
    """
    assert (dte_text(0), dte_text(18.0), dte_text(None)) == ("0DTE", "18DTE", None)
    for name in (
        "panels_spy_two_day.json",
        "panels_amzn_two_day.json",
        "vanna_charm_panels_crwd.json",
    ):
        panels = json.loads((E2E / name).read_text(encoding="utf-8"))
        columns = panels["surface"]["expirations"]
        assert columns, name
        for c in columns:
            want = "EXPIRED" if c["expired"] else f"{c['daysToExpiration']:g}DTE"
            assert c["daysToExpiration_text"] == want, (name, c["expiry"])
        terrain = panels["terrain"]
        assert terrain["max_pain_dte_text"] == f"Max Pain ({terrain['max_pain_dte']:g}DTE)", name


def test_a_value_not_known_has_no_text_and_zero_is_a_value():
    assert (dollars_text(None), count_text(None), compact_text(None), iv_text(None)) == (
        None,
        None,
        None,
        None,
    )
    assert (dollars_text(0.0), count_text(0), compact_text(0), iv_text(0)) == (
        "$0",
        "0",
        "0",
        "0.00",
    )


def test_a_compact_number_takes_its_unit_after_rounding():
    """INDUCED: values at a unit's edge: 999.6 is 1.00K, 999,999 is 1.00M, $999.996M is $1.00B."""
    assert (compact_text(999.6), dollars_text(999.6)) == ("1.00K", "$1.00K")
    assert (compact_text(999_999.0), dollars_text(-999_999.0)) == ("1.00M", "-$1.00M")
    assert (compact_text(999_996_000.0), dollars_text(999_996_000.0)) == ("1.00B", "$1.00B")
    assert (compact_text(999.4), compact_text(999_994.0)) == ("999", "999.99K")


def _half_cents() -> list[float]:
    """Return every price on a half cent in SPY's 2026-11-20 chain and quotes, as Schwab sent it.

    Real data (tests/fixtures/real_spy_2026_11_20_chain_and_quotes.json): each contract's mark,
    bid, ask and last from /chains, and its mark, bid, ask and last price from /quotes.
    """
    nov20 = fixture_json("real_spy_2026_11_20_chain_and_quotes.json")
    sent = [c[k] for c in nov20["chain"] for k in ("mark", "bid", "ask", "last") if k in c]
    sent += [
        e["quote"][k]
        for q in nov20["quotes"]
        for e in q["reply"].values()
        if "quote" in e
        for k in ("mark", "bidPrice", "askPrice", "lastPrice")
        if k in e["quote"]
    ]
    return [float(v) for v in sent if type(v) in (int, float) and repr(float(v)).endswith("5")]


def test_a_price_on_a_half_cent_rounds_up_at_every_size_as_a_bank_rounds():
    """Schwab's price keeps every digit; the screen shows two decimals, a half rounded up.

    The operator (message 28): "the most precise data from Schwab but then on the screen only two
    decimal points". Rounded from the digits Schwab sent, a half rounds the same way at every
    size: 0.595 is 0.60 and 465.325 is 465.33, where the binary number under each (0.59499...,
    465.32499...) once showed 0.59 and 465.32 while 757.075 showed 757.08. Real data: every
    price on a half cent in SPY's 2026-11-20 chain and quotes, which held such prices both ways.
    """
    half = [v for v in _half_cents() if len(repr(v).partition(".")[2]) == 3]
    assert len(half) > 100, len(half)
    assert {f"{v:.2f}" == decimals(v, 2) for v in half} == {True, False}  # binary went both ways
    assert all(price_text(v) == iv_text(v) == decimals(v, 2) for v in half)
    assert all(fixed_text(v, 2) == decimals(v, 2) for v in half)
    assert all(signed_text(-v, 2) == "-" + decimals(v, 2) for v in half)
    assert (price_text(0.595), price_text(465.325), price_text(757.075)) == (
        "0.60",
        "465.33",
        "757.08",
    )


def test_every_formatter_rounds_a_half_away_from_zero():
    """INDUCED: a half at each formatter's last place, each sign; worked by hand."""
    assert (price_text(2.675), price_text(-2.675), fixed_text(1.0005, 3)) == (
        "2.68",
        "-2.68",
        "1.001",
    )
    assert (strike_text(0.125), count_text(2.5), count_text(-1_234.5)) == ("0.13", "3", "-1,235")
    assert (signed_text(0.005, 2), signed_text(-0.005, 2), signed_text(-0.004, 2)) == (
        "+0.01",
        "-0.01",
        "-0.00",
    )
    assert (change_percent_text(1.005), signed_count_text(-2.5), signed_text(0.0, 2)) == (
        "+1.01%",
        "-3",
        "0.00",
    )
    assert (compact_text(1_234.5), dollars_text(-2_675.0), share_text(0.625)) == (
        "1.23K",
        "-$2.68K",
        "63%",
    )
    assert (percent_text(22.5), percent_text(-22.5), percent_text(0.4)) == ("+23%", "-23%", "0%")
