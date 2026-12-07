"""One option contract of a Schwab chain, read once (AGENTS.md rules 2, 3 and 12).

`read_contract` is the one reader of a chain contract's fields, its symbol by `contract_symbol`,
which the sweep reads it by too (Schwab's /chains contract, with
the sweep's Greeks: the stream's or the quote's, schwab_client.flatten_chain_contracts and
feed.chain_sweep.ChainSweep). Every calculator, the console's carry rules, the
gamma surface and the chain panel take the record; none reads the contract's fields again.
`chain_row` is the record as the chain screens show it, under Schwab's own field names.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, TypedDict

from numeric_contract import schwab_count, schwab_number, schwab_time_ms

log = logging.getLogger("option_contract")

#: the Greeks the chain carries, each Schwab's stream or quote value
GREEKS = ("gamma", "delta", "theta", "vega", "rho")
#: the contract fields Schwab's chain sends rounded, which it cannot change (Schwab's reply,
#: docs/schwab/schwab_support_emails_2026_10_06.txt item 6), and its quotes and its
#: LEVELONE_OPTIONS stream send as computed
GREEK_FIELDS = (*GREEKS, "volatility")
type ListedField = Literal["pennyPilot", "exerciseType", "expirationType", "lastTradingDay"]
#: the contract's terms from /chains the Structures tab shows as sent, beside those read into
#: the record; no other /chains field reaches the screen
LISTED: tuple[ListedField, ...] = (
    "pennyPilot",
    "exerciseType",
    "expirationType",
    "lastTradingDay",
)


class Listing(TypedDict, total=False):
    """A contract's LISTED terms, each as Schwab sent it: one it did not send is not there."""

    pennyPilot: object
    exerciseType: object
    expirationType: object
    lastTradingDay: object


class ChainRow(Listing, total=False):
    """A contract as the chain screens show it, under Schwab's field names (chain_row).

    Its LISTED terms, then each of these Schwab sent or the record holds a value for (a streamed
    Greek): a field with neither is not there.
    """

    symbol: str | None
    settlementType: object
    multiplier: float | None
    nonStandard: bool | None
    gamma: float | None
    delta: float | None


@dataclass(frozen=True)
class OptionContract:
    """A chain contract's values by AGENTS.md rule 2: None where Schwab sent no value."""

    symbol: str | None
    #: "CALL" or "PUT"; None for any other putCall
    side: str | None
    strike: float | None
    #: Schwab's expirationDate as sent (time_et.time_to_expiry_years reads its time)
    expiration: Any
    #: its calendar day (YYYY-MM-DD); None when it was not sent as a date
    expiry: str | None
    #: the expiration as a time (epoch seconds); None when it is not one
    expires_at: float | None
    days_to_expiry: float | None
    settlement: Any
    open_interest: float | None
    volume: float | None
    #: its quote's bidPrice and askPrice (Schwab's /quotes answer the chain sweep asked for, or
    #: the stream's BID_PRICE and ASK_PRICE for a contract it streams); never the chain's
    bid: float | None
    ask: float | None
    #: its money intrinsic value from the same quote (/quotes' moneyIntrinsicValue, or the
    #: stream's MONEY_INTRINSIC_VALUE): positive in the money, negative out of it (Schwab
    #: Streamer API, LEVELONE_OPTIONS field 11)
    money_intrinsic: float | None
    #: a contract size: None when not a number or negative
    multiplier: float | None
    #: Schwab's volatility, a percent
    volatility: float | None
    #: each Greek as Schwab sent it: None when not sent or sent as no number (rule 2)
    gamma: float | None
    delta: float | None
    theta: float | None
    vega: float | None
    rho: float | None
    #: Schwab's nonStandard flag (an adjusted deliverable); None when not sent as true or false
    non_standard: bool | None
    #: the chain's interestRate and dividendYield as sent, percents (schwab_client.
    #: flatten_chain_contracts puts the chain's own on each contract)
    interest_rate: float | None
    dividend_yield: float | None
    #: when Schwab's stream sent each of its Greeks, as the chain sweep stamped it (`greeksTime`:
    #: {field: Schwab's time}); None when its Greeks are the quote's. On no screen
    greeks_time: object
    #: the newest of Schwab's times on the values it carries, seconds (sent_at); None: none sent
    sent_at: float | None
    #: the LISTED terms Schwab sent, as sent, for the screen only
    listing: Listing = field(repr=False)
    #: the fields Schwab sent: the screen shows a field Schwab did not send only with a value
    sent: frozenset[str] = field(repr=False, default=frozenset())


#: a LEVELONE record's Greeks, volatility and the stock's price, each a number (rule 2), which
#: the record holds under Schwab's name
STREAMED_NUMBERS = ("GAMMA", "DELTA", "THETA", "VEGA", "RHO", "VOLATILITY", "UNDERLYING_PRICE")


def streamed_greeks(
    content: Mapping[str, Any], stamps: Mapping[str, tuple[Any, Any]]
) -> StreamedGreeks:
    """Return the Greeks, volume and stock price a LEVELONE record carries, each with its time.

    The one reader of those stream fields (stream_spine.read_streamed, for the chain sweep and
    the console's order-flow state and history). A field the record does not carry is NOT_SENT
    (on Change delivery a message carries only what changed); one it carries is as Schwab sent
    it, read from that field alone, at Schwab's time of its `stamps` (stamped): a Greek Schwab
    sends as -999 is no value at its time, and a TOTAL_VOLUME that is not a count is not held.
    """
    held = {
        field: stamped(schwab_number(content[field]), stamps[field])
        for field in STREAMED_NUMBERS
        if content.get(field) is not None
    }
    volume = schwab_count(content.get("TOTAL_VOLUME"))
    if volume is not None:
        held["TOTAL_VOLUME"] = stamped(volume, stamps["TOTAL_VOLUME"])
    return StreamedGreeks(**held)


class GreekSet(TypedDict, total=False):
    """The Greeks and volatility the stream has sent a contract a value for, each as sent."""

    gamma: float
    delta: float
    theta: float
    vega: float
    rho: float
    volatility: float


def streamed_greek_set(greeks: StreamedGreeks) -> GreekSet:
    """Return each of a contract's six Greek fields the stream has sent a value for, as sent.

    The stream is the producer of what it pushes (rule 3), field by field: a field it has not
    sent, or sent as no number, is not here, and its value is the quote's (the chain sweep asks
    /quotes for it). No field's value voids another's (operator 2026-11-29: "we don't limit
    because of another issue").
    """
    out: GreekSet = {}
    if (v := greeks.GAMMA.value) is not None:
        out["gamma"] = v
    if (v := greeks.DELTA.value) is not None:
        out["delta"] = v
    if (v := greeks.THETA.value) is not None:
        out["theta"] = v
    if (v := greeks.VEGA.value) is not None:
        out["vega"] = v
    if (v := greeks.RHO.value) is not None:
        out["rho"] = v
    if (v := greeks.VOLATILITY.value) is not None:
        out["volatility"] = v
    return out


#: a streamed contract's top of book on LEVELONE_OPTIONS: each stream field, which the record
#: holds under Schwab's name, and its reader (rule 2)
STREAMED_TOP = (
    ("BID_PRICE", schwab_number),
    ("ASK_PRICE", schwab_number),
    ("BID_SIZE", schwab_count),
    ("ASK_SIZE", schwab_count),
    ("MARK", schwab_number),
    ("QUOTE_TIME_MILLIS", schwab_time_ms),
    ("MONEY_INTRINSIC_VALUE", schwab_number),
)
#: the quote among them: its bid and ask, their sizes and Schwab's time of it. A message that
#: changes one of these replaces the quote (stream_spine.MessageBus keeps the one it replaced)
QUOTE_FIELDS = ("BID_PRICE", "ASK_PRICE", "BID_SIZE", "ASK_SIZE", "QUOTE_TIME_MILLIS")


@dataclass(frozen=True)
class StreamedTop:
    """A contract's or an equity's top of book as Schwab's LEVELONE stream last sent each field.

    Each field the newest value Schwab sent for it (STREAMED_TOP's readers): None until Schwab
    sends one, and when the one it sent is not a number. Each under Schwab's own name.
    """

    BID_PRICE: float | None = None
    ASK_PRICE: float | None = None
    BID_SIZE: float | None = None
    ASK_SIZE: float | None = None
    MARK: float | None = None
    QUOTE_TIME_MILLIS: float | None = None
    MONEY_INTRINSIC_VALUE: float | None = None


#: a symbol with no top of book received: every field unknown
NO_TOP = StreamedTop()


@dataclass(frozen=True)
class Received:
    """One streamed field: the value Schwab sent (None: not a number) and when Schwab sent it.

    `at`: Schwab's time on the message that brought it, in seconds (Streamer API §1.3); None when
    its frame carried none. NOT_SENT, with neither, is a field the stream has not sent.
    """

    value: float | None
    at: float | None


#: a field the stream has not sent
NOT_SENT = Received(None, None)


def stamped(value: float | None, stamp: Sequence[Any]) -> Received:
    """Return a streamed field's `value` at Schwab's time of the message that brought it.

    `stamp` is the field's stamp on the bus (stream_spine.MessageBus._merge): Schwab's time in
    milliseconds, then our receive time, which measures the delay alone (operator, message 584).
    """
    ms = schwab_time_ms(stamp[0])
    return Received(value, None if ms is None else ms / 1000)


@dataclass(frozen=True)
class StreamedGreeks:
    """A contract's Greeks, volatility and volume as LEVELONE_OPTIONS last sent each one.

    Each under Schwab's own name, with Schwab's time of its own (a message carries only the
    fields that changed); NOT_SENT until the stream sends it. With them the stock's price the
    record carries (UNDERLYING_PRICE), the price its DELTA is at. An equity's LEVELONE record
    sends TOTAL_VOLUME alone of these.
    """

    GAMMA: Received = NOT_SENT
    DELTA: Received = NOT_SENT
    THETA: Received = NOT_SENT
    VEGA: Received = NOT_SENT
    RHO: Received = NOT_SENT
    VOLATILITY: Received = NOT_SENT
    TOTAL_VOLUME: Received = NOT_SENT
    UNDERLYING_PRICE: Received = NOT_SENT

    def newest_ts(self) -> float | None:
        """Return when Schwab sent the newest of its GAMMA, DELTA and TOTAL_VOLUME; None: none."""
        times = [f.at for f in (self.GAMMA, self.DELTA, self.TOTAL_VOLUME) if f.at is not None]
        return max(times) if times else None


#: a contract with no Greeks streamed
NO_GREEKS = StreamedGreeks()


@dataclass(frozen=True)
class Streamed:
    """What the stream holds of one contract: its top of book and its Greeks."""

    top: StreamedTop
    greeks: StreamedGreeks

    def sent_at(self) -> float | None:
        """Return the newest of Schwab's times on it: its Greeks' and volume's, its quote's."""
        quote = None if self.top.QUOTE_TIME_MILLIS is None else self.top.QUOTE_TIME_MILLIS / 1000
        times = [t for t in (self.greeks.newest_ts(), quote) if t is not None]
        return max(times) if times else None


class StreamedQuote(TypedDict):
    """A streamed contract's volume, bid, ask and money intrinsic value: the stream's newest."""

    volume: float | None
    bid: float | None
    ask: float | None
    money_intrinsic: float | None


def streamed_quote(sent: Streamed) -> StreamedQuote:
    """Return the quote a streamed contract's record takes: its volume, bid, ask and intrinsic.

    Each the stream's newest (`sent`), None until the stream sends it; the one builder of them
    (the levels' overlay and the chain sweep).
    """
    return {
        "volume": sent.greeks.TOTAL_VOLUME.value,
        "bid": sent.top.BID_PRICE,
        "ask": sent.top.ASK_PRICE,
        "money_intrinsic": sent.top.MONEY_INTRINSIC_VALUE,
    }


def streamed_top(content: Mapping[str, Any]) -> StreamedTop:
    """Return the top of book a contract's LEVELONE_OPTIONS record carries, under Schwab's names.

    The one reader of those stream fields (the console's order-flow state and the chain sweep).
    A field the record does not carry is None; one it carries is as Schwab sent it, None when it
    is not a number, each read from its own field alone: a quote time of 0 is no time, and the
    bid, ask and sizes beside it are as sent (live_market_plane reads an equity's the same way).
    """
    return StreamedTop(
        **{field: read(content[field]) for field, read in STREAMED_TOP if field in content}
    )


def _expires_at(raw: Any, symbol: Any) -> float | None:
    """Schwab's expirationDate ("2026-09-18T20:00:00.000+00:00") as a time.

    None, logged, when it was not sent as one (rule 2).
    """
    try:
        return datetime.fromisoformat(raw).timestamp()
    except (TypeError, ValueError) as e:
        log.warning("%s has no expirationDate as a date (%s: %s)", symbol, type(e).__name__, e)
        return None


def _shown(value: Any) -> Any:
    """Return a listing value as the screen shows it: a number by rule 2, anything else as sent."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return schwab_number(value)
    return value


class QuoteValues(TypedDict):
    """A contract record's values from Schwab's /quotes answer for it: quote, volume, Greeks."""

    bid: float | None
    ask: float | None
    money_intrinsic: float | None
    volume: float | None
    volatility: float | None
    gamma: float | None
    delta: float | None
    theta: float | None
    vega: float | None
    rho: float | None


def quote_values(quote: Mapping[str, Any]) -> QuoteValues:
    """Return a contract record's values from Schwab's /quotes answer for it (its `quote`).

    Its bid and ask, volume, Greeks and volatility, each read from its own field as sent (rule 2).
    """
    return {
        "bid": schwab_number(quote.get("bidPrice")),
        "ask": schwab_number(quote.get("askPrice")),
        "money_intrinsic": schwab_number(quote.get("moneyIntrinsicValue")),
        "volume": schwab_count(quote.get("totalVolume")),
        "volatility": schwab_number(quote.get("volatility")),
        "gamma": schwab_number(quote.get("gamma")),
        "delta": schwab_number(quote.get("delta")),
        "theta": schwab_number(quote.get("theta")),
        "vega": schwab_number(quote.get("vega")),
        "rho": schwab_number(quote.get("rho")),
    }


#: Schwab's times on a /quotes answer's quote and on a /chains contract (epoch milliseconds)
QUOTE_TIMES = ("quoteTime", "tradeTime")
CHAIN_TIMES = ("quoteTimeInLong", "tradeTimeInLong")


def newest_time(record: Mapping[str, Any], names: Iterable[str]) -> float | None:
    """Return the newest of Schwab's times `names` on `record`, in seconds; None: none sent.

    Each read as sent (schwab_time_ms: a 0 is no time). Of two values for one thing the one with
    the newest of Schwab's times is the one used (operator, message 586).
    """
    times = [ms for name in names if (ms := schwab_time_ms(record.get(name))) is not None]
    return max(times) / 1000 if times else None


def sent_at(raw: Mapping[str, Any]) -> float | None:
    """Return the newest of Schwab's times on a contract as the chain sweep delivers it.

    Its /chains times, its /quotes answer's and the stream's time of each Greek it took
    (`greeksTime`), in seconds; None: Schwab sent none.
    """
    times = [
        newest_time(raw, CHAIN_TIMES),
        newest_time(raw["quote"], QUOTE_TIMES) if isinstance(raw.get("quote"), Mapping) else None,
        newest_time(raw["greeksTime"], raw["greeksTime"])
        if isinstance(raw.get("greeksTime"), Mapping)
        else None,
    ]
    known = [t for t in times if t is not None]
    return max(known) if known else None


def _quoted(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return a contract's quote values as the chain sweep delivered it, or none.

    A contract Schwab streams: the stream's bid, ask and volume as the sweep read them
    (ChainSweep.take_greeks); any other, its /quotes answer's (quote_values).
    """
    if isinstance(raw.get("streamed"), Mapping):
        return raw["streamed"]
    if isinstance(raw.get("quote"), Mapping):
        return quote_values(raw["quote"])
    return {}


def _greeks(raw: Mapping[str, Any]) -> dict[str, float | None]:
    """Return a contract's Greeks and volatility as the chain sweep delivered them, field by field.

    Each the stream's where the stream sent it a value (the fields `greeksTime` stamps); any
    other its /quotes answer's when it has one (quote_values), else the value the contract
    carries. No field's value voids another's.
    """
    streamed: Mapping[str, Any] = (
        raw["greeksTime"] if isinstance(raw.get("greeksTime"), Mapping) else {}
    )
    quoted: Mapping[str, Any] = (
        quote_values(raw["quote"]) if isinstance(raw.get("quote"), Mapping) else {}
    )
    return {
        g: quoted[g] if g not in streamed and quoted else schwab_number(raw.get(g))
        for g in GREEK_FIELDS
    }


def contract_symbol(raw: Mapping[str, Any]) -> str | None:
    """Return a chain contract's symbol as Schwab sent it; None when it sent none as text (rule 2).

    The one read of it: the sweep streams and quotes a contract by it, and the record carries it.
    """
    symbol = raw.get("symbol")
    return symbol if isinstance(symbol, str) else None


def read_contract(raw: Mapping[str, Any]) -> OptionContract:
    """Return the record of one contract as the chain sweep delivers it."""
    symbol = contract_symbol(raw)
    put_call = raw.get("putCall")
    side = put_call.strip().upper() if isinstance(put_call, str) else None
    expiration = raw.get("expirationDate")
    multiplier = schwab_number(raw.get("multiplier"))
    quoted = _quoted(raw)
    volume = quoted.get("volume")
    listing: Listing = {}
    for name in LISTED:
        if name in raw:
            listing[name] = _shown(raw[name])
    return OptionContract(
        symbol=symbol,
        side=side if side in ("CALL", "PUT") else None,
        strike=schwab_count(raw.get("strikePrice")),
        expiration=expiration,
        expiry=expiration[:10] if isinstance(expiration, str) and len(expiration) >= 10 else None,
        expires_at=_expires_at(expiration, symbol),
        days_to_expiry=schwab_number(raw.get("daysToExpiration")),
        settlement=raw.get("settlementType"),
        open_interest=schwab_count(raw.get("openInterest")),
        # the quote's (the sweep's /quotes answer) or, for a streamed contract, the stream's; until
        # one has a value, the volume /chains sent
        volume=volume if volume is not None else schwab_count(raw.get("totalVolume")),
        bid=quoted.get("bid"),
        ask=quoted.get("ask"),
        money_intrinsic=quoted.get("money_intrinsic"),
        multiplier=None if multiplier is None or multiplier < 0 else multiplier,
        **_greeks(raw),
        non_standard=flag if isinstance(flag := raw.get("nonStandard"), bool) else None,
        interest_rate=schwab_number(raw.get("interestRate")),
        dividend_yield=schwab_number(raw.get("dividendYield")),
        greeks_time=raw.get("greeksTime"),
        sent_at=sent_at(raw),
        listing=listing,
        sent=frozenset(raw),
    )


def read_chain(contracts: Iterable[Mapping[str, Any]]) -> list[OptionContract]:
    """Each contract of a chain as the sweep delivers it, in order."""
    return [read_contract(c) for c in contracts]


def listed_expiries(answer: Mapping[str, Any], today: date) -> list[date]:
    """Return the expiries of Schwab's expiration chain answer from `today` on, ascending.

    The answer is /marketdata/v1/expirationchain's. The list still carries an expiry that has
    passed (a Saturday's list holds Friday's), and a chain request whose fromDate has passed is
    refused with HTTP 400, so those are left out.
    """
    return sorted(
        {
            d
            for e in answer["expirationList"]
            if (d := date.fromisoformat(e["expirationDate"][:10])) >= today
        }
    )


def _shows(c: OptionContract, name: str, value: object) -> bool:
    """Tell whether the chain screens show `name` of `c`: Schwab sent it, or the record holds it."""
    return name in c.sent or value is not None


def chain_row(c: OptionContract) -> ChainRow:
    """Return the contract as the chain screens show it, under Schwab's field names.

    Each field Schwab
    sent, and each value the record holds (a streamed Greek), and no other. Of its Greeks, the
    two the Chain ladder draws: gamma and delta. Its strike, its side and its in-the-money flag
    are the ladder row's (calc.terrain_engine.chain_ladder); its open interest, volume, IV, bid
    and ask are the texts served beside it (push.chain).
    """
    row: ChainRow = {**c.listing}
    if _shows(c, "symbol", c.symbol):
        row["symbol"] = c.symbol
    if _shows(c, "settlementType", c.settlement):
        row["settlementType"] = c.settlement
    if _shows(c, "multiplier", c.multiplier):
        row["multiplier"] = c.multiplier
    if _shows(c, "nonStandard", c.non_standard):
        row["nonStandard"] = c.non_standard
    if _shows(c, "gamma", c.gamma):
        row["gamma"] = c.gamma
    if _shows(c, "delta", c.delta):
        row["delta"] = c.delta
    return row
