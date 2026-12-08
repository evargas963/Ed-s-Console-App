"""The chain panel serves the ladder the Chain view draws (terrain_engine.chain_ladder).

Strikes high to low, one row per listed contract, in-the-money flags as Schwab sends them (its
money intrinsic value, positive in the money). Real CRWD chain; real SPY 2026-11-20 chain with its
/quotes answers; a real LEVELONE_OPTIONS record.
"""

import json
from collections import Counter
from pathlib import Path

from calc.math_exposure_core import overlay_contract
from calc.terrain_engine import LadderRow
from calc.terrain_engine import chain_ladder as _chain_ladder
from option_contract import NO_GREEKS, ChainRow, Streamed, chain_row, read_chain, streamed_top

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FX = json.loads((FIXTURES / "real_crwd_complete_chain_quarter.json").read_text(encoding="utf-8"))
SPY = json.loads(
    (FIXTURES / "real_spy_2026_11_20_chain_and_quotes.json").read_text(encoding="utf-8")
)
SPY_QUOTES = {s: e["quote"] for q in SPY["quotes"] for s, e in q["reply"].items()}
STREAM = json.loads(
    (FIXTURES / "real_options_stream_history_samples.json").read_text(encoding="utf-8")
)


def chain_ladder(raw, spot):
    """Return the ladder the chain panel serves for the raw contracts.

    Each read once, shown by chain_row.
    """
    contracts = read_chain(raw)
    shown = [chain_row(c) for c in contracts]
    return _chain_ladder(contracts, spot, shown)


def placed(rows: list[LadderRow[ChainRow]]) -> list[ChainRow]:
    """Every contract the ladder placed: each row's call, then its put."""
    return [leg for r in rows for leg in (r["call"], r["put"]) if leg is not None]


def test_a_field_schwab_did_not_send_is_not_on_the_chain_row():
    """A contract sent without its symbol, settlement, multiplier, flag or Greeks (INDUCED).

    CRWD's first real contract with those six fields taken out: the row the chain screens show
    holds none of them (each shows "-"), never a value of ours; its LISTED terms stay as sent.
    """
    raw = dict(FX["chain"][0])
    for name in ("symbol", "settlementType", "multiplier", "nonStandard", "gamma", "delta"):
        raw.pop(name, None)
    [contract] = read_chain([raw])
    row = chain_row(contract)
    assert not {"symbol", "settlementType", "multiplier", "nonStandard", "gamma", "delta"} & set(
        row
    ), row
    assert row == dict(contract.listing)


def test_every_contract_on_one_row_strikes_high_to_low():
    rows, unplaced = chain_ladder(FX["chain"], FX["spot"])
    assert unplaced == 0
    ks = [r["strikePrice"] for r in rows]
    assert ks == sorted(ks, reverse=True)
    symbols = Counter(leg.get("symbol") for leg in placed(rows))
    assert symbols == Counter(c["symbol"] for c in FX["chain"])
    assert len({r["strikePrice"] for r in rows}) == FX["n_strikes"]


def test_in_the_money_is_schwabs_and_one_spot_row():
    """Each contract's flag is its /quotes moneyIntrinsicValue positive.

    Checked against the quote's own underlyingPrice (762.63) for every one of the 442 SPY
    contracts: a call below it and a put above it. Schwab's /chains inTheMoney was answered at
    another price (766.31) and differs on the strikes between the two, so the flag is the one
    answer's, never a mix.
    """
    raw = [dict(c, quote=SPY_QUOTES[c["symbol"]]) for c in SPY["chain"]]
    spot = SPY["spot"]
    rows, unplaced = chain_ladder(raw, spot)
    assert unplaced == 0
    flags = {
        leg.get("symbol"): itm
        for r in rows
        for leg, itm in ((r["call"], r["call_itm"]), (r["put"], r["put_itm"]))
        if leg is not None
    }
    assert len(flags) == 442
    underlying = {c["symbol"]: SPY_QUOTES[c["symbol"]]["underlyingPrice"] for c in SPY["chain"]}
    assert set(underlying.values()) == {762.63}
    assert flags == {
        c["symbol"]: c["strikePrice"] < 762.63
        if c["putCall"] == "CALL"
        else c["strikePrice"] > 762.63
        for c in SPY["chain"]
    }
    assert flags == {
        c["symbol"]: SPY_QUOTES[c["symbol"]]["moneyIntrinsicValue"] > 0 for c in SPY["chain"]
    }
    (s,) = [r for r in rows if r["at_spot"]]
    assert s["strikePrice"] == min({r["strikePrice"] for r in rows}, key=lambda k: abs(k - spot))


def test_without_a_value_from_schwab_nothing_is_marked():
    """The CRWD chain was captured with no quote: no money intrinsic value, so no flag.

    Without a spot, no row is marked as spot.
    """
    rows, _ = chain_ladder(FX["chain"], None)
    assert all(r["call_itm"] is None and r["put_itm"] is None and not r["at_spot"] for r in rows)
    rows, _ = chain_ladder(FX["chain"], FX["spot"])
    assert all(r["call_itm"] is None and r["put_itm"] is None for r in rows)


def test_a_streamed_contract_takes_the_streams_money_intrinsic_value():
    """The pushed MONEY_INTRINSIC_VALUE is a streamed contract's flag (AGENTS.md rule 3).

    Real TSLA 367.5 call record: underlying 365.855, intrinsic -1.645, out of the money. Stand-in:
    it is laid over a SPY contract of the capture, whose own quote says in the money.
    """
    content = STREAM["contracts"][0]["events"][0]["content"]
    assert content["MONEY_INTRINSIC_VALUE"] == -1.645
    raw = dict(SPY["chain"][0], quote=SPY_QUOTES[SPY["chain"][0]["symbol"]])
    (contract,) = read_chain([raw])
    assert contract.contract_intrinsic_value == 462.63
    streamed = overlay_contract(contract, Streamed(streamed_top(content), NO_GREEKS))
    assert streamed.contract_intrinsic_value == -1.645
    rows, _ = _chain_ladder([streamed], SPY["spot"], [chain_row(streamed)])
    assert rows[0]["call_itm"] is False
    # the flag is the value's one use on the screen: the row carries no copy of the number
    call = rows[0]["call"]
    assert call is not None and "moneyIntrinsicValue" not in call


def test_a_streamed_record_keeps_the_chains_values_of_the_fields_it_has_not_sent():
    """The real TSLA 367.5 call record carries ASK_PRICE but no BID_PRICE or TOTAL_VOLUME.

    Stand-in: it is laid over a SPY contract of the capture. Its ask is the stream's; its bid and
    its volume stay the chain's, values Schwab sent never replaced by none (operator's order,
    message 452), until the stream sends its own.
    """
    content = STREAM["contracts"][0]["events"][0]["content"]
    assert "ASK_PRICE" in content and not {"BID_PRICE", "TOTAL_VOLUME"} & set(content)
    raw = dict(SPY["chain"][0], quote=SPY_QUOTES[SPY["chain"][0]["symbol"]])
    (contract,) = read_chain([raw])
    assert contract.contract_bid is not None and contract.contract_volume is not None, "not vacuous"
    streamed = overlay_contract(contract, Streamed(streamed_top(content), NO_GREEKS))
    assert streamed.contract_ask == content["ASK_PRICE"]
    assert (streamed.contract_bid, streamed.contract_volume) == (
        contract.contract_bid,
        contract.contract_volume,
    )


def test_a_second_contract_at_one_strike_and_side_gets_its_own_row():
    """Stand-in: the CRWD capture lists one contract per strike and side; one call is repeated."""
    chain = FX["chain"] + [dict(FX["chain"][0], symbol="CRWD-ADJ")]
    rows = [
        r
        for r in chain_ladder(chain, FX["spot"])[0]
        if r["strikePrice"] == FX["chain"][0]["strikePrice"]
    ]
    assert [r["first"] for r in rows] == [True, False]


def test_a_number_schwab_did_not_send_is_absent_and_an_unknown_side_is_not_a_call():
    """Register P-23 / M-29: the ladder carried contracts raw, so a -999 printed as "-999.00".

    And any putCall other than PUT was placed as a call. Stand-in: one contract's delta set to
    Schwab's no-value -999, and one contract with an unknown side.
    """
    first = dict(FX["chain"][0], delta=-999.0)
    odd = dict(FX["chain"][1], putCall="X", symbol="CRWD-ODD")
    rows, unplaced = chain_ladder([first, odd] + FX["chain"][2:], FX["spot"])
    row, shown = next(
        (r, leg)
        for r in rows
        for leg in (r["call"], r["put"])
        if leg is not None and leg.get("symbol") == first["symbol"]
    )
    assert (
        "contract_delta" in shown
        and shown["contract_delta"] is None
        and row["strikePrice"] == first["strikePrice"]
    )
    assert unplaced == 1 and all(leg.get("symbol") != "CRWD-ODD" for leg in placed(rows))
