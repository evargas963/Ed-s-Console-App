"""The `bars` panel: a ticker's chart bars at the chart's timeframe, each with its texts.

Read from State: the bars and candles the bar writer holds (state.bar_store) and the price row
(live_market_plane). Its daily candles are the ATR's own (daily_candles).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from itertools import groupby
from typing import TypedDict

import live_market_plane as lmp
from calc.micro_structure import Candle
from live_price_rows import bar_change
from numeric_contract import count_text, price_text
from push.asked import PanelAsk, tf_asked
from state import bar_store
from time_et import ET, ct_label, ct_ticks, et_date, session

#: the most 1-minute bars one `bars` panel spans
BARS_LIMIT_MAX = 12000

#: the chart timeframes Schwab sends as a /pricehistory series of their own (the daemon's
#: PRICE_HISTORY): chart timeframe -> series
SCHWAB_SERIES = {"5": "5m", "15": "15m", "30": "30m", "D": "1d"}

#: a chart bar as served (_served): its start `t` (epoch seconds), its open, high, low, close and
#: volume by Schwab's CHART_EQUITY names (OPEN_PRICE, HIGH_PRICE, LOW_PRICE, CLOSE_PRICE, VOLUME;
#: a /pricehistory candle's open, high, low, close, volume), its change (live_price_rows
#: BarChange), and each as the screen shows it (`<field>_text`). A mapping by those keys, built
#: once at the frame. A bar is a Candle until then.
ServedBar = dict[str, float | str | list[str] | None]


class LastBar(TypedDict):
    """The newest completed minute a `bars` panel holds: its start and its start as text."""

    bar_start: float
    bar_start_text: str


class FormingPanel(TypedDict):
    """The `forming` panel (forming)."""

    tf: str
    bars: list[ServedBar]
    TRADE_TIME_MILLIS: float | None
    TRADE_TIME_MILLIS_text: str | None


class BarsPanel(TypedDict):
    """The `bars` panel (bars)."""

    bars: list[ServedBar]
    tf: str
    last_bar: LastBar | None
    none_said: str | None
    #: where the bars come from (state.bar_store.BAR_SOURCE); None with no bar to draw
    source_said: str | None
    #: the bars Schwab has not sent whole at the same instant, as the `forming` panel serves them
    #: (forming): a chart draws them with these bars from this one answer
    forming: FormingPanel


def traded_since(row: lmp.QuoteRow, opened: float) -> bool:
    """Whether the regular session's last trade was at `opened` or after.

    By Schwab's REGULAR_MARKET_TRADE_MILLIS, the time of REGULAR_MARKET_LAST_PRICE itself, never
    an extended hours trade's: before it, the regular session's values are an earlier day's.
    """
    traded = row.REGULAR_MARKET_TRADE_MILLIS
    return traded is not None and traded / 1000.0 >= opened


def todays_candles(tk: str, now: datetime) -> list[Candle]:
    """Today's daily candle as Schwab pushes it: one candle, or none yet.

    LEVELONE_EQUITIES OPEN_PRICE, HIGH_PRICE, LOW_PRICE, REGULAR_MARKET_LAST_PRICE and
    TOTAL_VOLUME, as the price row holds them (live_market_plane.get_quote). Only regular session
    trades set the first three, and each is 0 until one does (Schwab Streamer API §3.1, fields
    17, 10 and 11); the last stands from the session's close while the extended hours trade on.
    None before today's regular session Schwab sent (/markets) opens, on a day without one, and
    until the ticker's first regular trade; and while the regular session's last trade (Schwab's
    REGULAR_MARKET_TRADE_MILLIS) is before today's open, its values an earlier day's. Its time is
    the session's open.
    """
    s = session(et_date(now).isoformat())
    row = lmp.get_quote(tk)
    if s is None or not s.regular_hours or now < s.regular_hours[0][0]:
        return []
    if not traded_since(
        row, s.regular_hours[0][0].timestamp()
    ):  # the day values are an earlier day's
        return []
    o, h, lo, c = row.OPEN_PRICE, row.HIGH_PRICE, row.LOW_PRICE, row.REGULAR_MARKET_LAST_PRICE
    if o is None or h is None or lo is None or c is None or o == 0:
        return []
    return [Candle(s.regular_hours[0][0].timestamp(), o, h, lo, c, row.TOTAL_VOLUME)]


def daily_candles(tk: str, now: datetime) -> list[Candle]:
    """`tk`'s daily candles through today, every one Schwab's: the ATR's and the daily chart's.

    Schwab's /pricehistory series as the bar writer holds it (state.bar_store; none from Schwab
    yet: none held), today's candle of it once Schwab's regular window for today has ended and
    Schwab has sent it. Until then today's is the one Schwab pushes (todays_candles).
    """
    today = et_date(now)
    s = session(today.isoformat())
    ended = s is not None and bool(s.regular_hours) and now >= s.regular_hours[-1][1]
    sent = bar_store.series(tk, "1d")
    daily = [
        c
        for day, c in ((et_date(c.bar_start_ts), c) for c in sent)
        if day < today or (ended and day == today)
    ]
    if daily and et_date(daily[-1].bar_start_ts) == today:
        return daily
    return daily + todays_candles(tk, now)


def bars(ticker: str, now: float, params: PanelAsk) -> BarsPanel:
    """Return the `bars` panel at `now`: the ticker's bars at chart timeframe `tf`, newest-last.

    The page's socket sends it (live_ui, PAGE_PANELS) to every chart, at once and with each new
    bar (BARS_PANELS). [{t,o,h,l,c,v}] epoch-seconds bar starts (chart_bars), over the span of its
    newest `limit` 1-minute bars, from the bars the console holds (state.bar_store): no database, no
    Schwab call; each bar with its start as the screen shows it (`time_ct`, the chart's readout
    and crosshair) and as its time axis marks it (`ticks`, time_et.ct_ticks).
    `last_bar`: the newest completed minute and its start's text. `forming`: the bars Schwab has not
    sent whole at `now` (forming), carried with these, so a chart never draws a new answer's bars
    without the newest bar as it stands. A `tf` not in LEVEL_TIMEFRAMES or a `limit` not a count
    up to BARS_LIMIT_MAX raises: the socket sends that panel's words. `ticker` is the levels' own
    key.
    """
    tf = tf_asked(params)
    held = held_minutes(ticker, params.get("limit"))
    shown = chart_bars(ticker, tf, held, datetime.fromtimestamp(now, ET))
    return {
        "bars": [_served(b) for b in shown],
        "tf": tf,
        "last_bar": {
            "bar_start": float(held[-1].bar_start_ts),
            "bar_start_text": ct_label(held[-1].bar_start_ts),
        }
        if held
        else None,
        # what the screen says with no bar to draw, a whole sentence (AGENTS.md rule 4)
        "none_said": None if shown else _no_bars_said(tf),
        "source_said": bar_store.BAR_SOURCE if shown else None,
        "forming": forming(ticker, now, params),
    }


def _no_bars_said(tf: str) -> str:
    """Return what the screen says with no bar at timeframe `tf` (LEVEL_TIMEFRAMES)."""
    return f"no {'daily' if tf == 'D' else tf + '-minute'} bars for this symbol"


def _served(bar: Candle) -> ServedBar:
    """Return a chart bar as served: with its change, its start's labels and its texts."""
    change = bar_change(bar.OPEN_PRICE, bar.CLOSE_PRICE)
    return {
        "t": float(bar.bar_start_ts),
        "OPEN_PRICE": bar.OPEN_PRICE,
        "HIGH_PRICE": bar.HIGH_PRICE,
        "LOW_PRICE": bar.LOW_PRICE,
        "CLOSE_PRICE": bar.CLOSE_PRICE,
        "VOLUME": bar.VOLUME,
        "chg": change["chg"],
        "chg_pct": change["chg_pct"],
        "chg_text": change["chg_text"],
        "time_ct": ct_label(bar.bar_start_ts),
        "ticks": ct_ticks(bar.bar_start_ts),
        "VOLUME_text": count_text(bar.VOLUME),
        "OPEN_PRICE_text": price_text(bar.OPEN_PRICE),
        "HIGH_PRICE_text": price_text(bar.HIGH_PRICE),
        "LOW_PRICE_text": price_text(bar.LOW_PRICE),
        "CLOSE_PRICE_text": price_text(bar.CLOSE_PRICE),
    }


def forming(ticker: str, now: float, params: PanelAsk) -> FormingPanel:
    """Return the `forming` panel at `now`: the chart bars at `tf` Schwab has not sent whole yet.

    Sent with each price row (server.PRICED_PANELS), and carried in each `bars` answer (bars), for
    the page to draw over the bars' newest, as trading platforms move the newest bar with each
    trade.
    Each minute built from the price row (calc.forming_bar, live_market_plane.built_minutes) that
    Schwab has not sent its own bar for (state.bar_store: a held minute as new or newer drops
    it), rolled up to `tf` with the minutes held in its chart bar (chart_bars): `bars`, oldest
    first, none when every minute is Schwab's. A built minute's volume is unknown (None) until
    Schwab's bar brings it, so is a bar holding one (aggregate_bars). The daily bar is today's
    daily candle (daily_candles), none before Schwab sends it. `TRADE_TIME_MILLIS`: the newest
    built trade's time as Schwab sent it, and `TRADE_TIME_MILLIS_text` as the screen shows it.
    """
    tf = tf_asked(params)
    at = datetime.fromtimestamp(now, ET)
    if tf == "D":
        daily = daily_candles(ticker, at)
        today = [c for c in daily[-1:] if et_date(c.bar_start_ts) == at.date()]
        bars = [_served(c) for c in today]
        return {"tf": tf, "bars": bars, "TRADE_TIME_MILLIS": None, "TRADE_TIME_MILLIS_text": None}
    newest = bar_store.bars_1m(ticker, int(tf))
    built = [
        m
        for m in lmp.built_minutes(ticker)
        if not newest or m.bar_start_ts > newest[-1].bar_start_ts
    ]
    if not built:
        return {"tf": tf, "bars": [], "TRADE_TIME_MILLIS": None, "TRADE_TIME_MILLIS_text": None}
    first = _tf_bucket_key(built[0].bar_start_ts, tf)
    minutes = [c for c in newest if _tf_bucket_key(c.bar_start_ts, tf) == first] + [
        Candle(m.bar_start_ts, m.OPEN_PRICE, m.HIGH_PRICE, m.LOW_PRICE, m.CLOSE_PRICE)
        for m in built
    ]
    return {
        "tf": tf,
        "bars": [_served(b) for b in chart_bars(ticker, tf, minutes, at)],
        "TRADE_TIME_MILLIS": built[-1].TRADE_TIME_MILLIS,
        "TRADE_TIME_MILLIS_text": ct_label(built[-1].TRADE_TIME_MILLIS / 1000.0),
    }


def held_minutes(ticker: str, limit: object) -> list[Candle]:
    """`ticker`'s newest `limit` 1-minute bars the console holds, oldest first: a chart's span.

    From state.bar_store. A `limit` not a count from 1 to BARS_LIMIT_MAX raises.
    """
    if type(limit) is not int or not 1 <= limit <= BARS_LIMIT_MAX:
        raise ValueError(f"limit {limit!r} is not a count from 1 to {BARS_LIMIT_MAX}")
    return bar_store.bars_1m(ticker, limit)


def _tf_bucket_key(t: float, tf: str) -> date | float:
    """Return the chart bar a timestamp belongs to.

    Its ET trading date ("D"), or the start of its tf-minute step of the clock (epoch seconds):
    the time of that bar, as Schwab stamps its own.
    """
    if tf == "D":
        return et_date(t)
    step = int(tf) * 60
    return float(t // step * step)


def aggregate_vwap(rows: Sequence[Sequence[float]], tf: str) -> list[list[float]]:
    """VWAP rows [t, vwap] rolled up to the chart timeframe.

    Exactly as aggregate_bars rolls the bars: each bar takes the value as of its last minute,
    stamped with the bar's own `t`.
    """
    if tf == "1":
        return [list(r) for r in rows]
    out: list[list[float]]
    out, cur_key = [], None
    for r in rows:
        k = _tf_bucket_key(float(r[0]), tf)
        if k != cur_key:
            out.append([k if isinstance(k, float) else r[0], *r[1:]])
            cur_key = k
        else:
            out[-1] = [out[-1][0]] + list(r[1:])
    return out


def chart_bars(tk: str, tf: str, minutes: list[Candle], now: datetime) -> list[Candle]:
    """`tk`'s bars at chart timeframe `tf` over the span of `minutes` (its 1-minute bars).

    A timeframe Schwab sends (SCHWAB_SERIES) is Schwab's series as the bar writer holds it, but
    for the bar Schwab has not sent whole yet: a minute series' newest bar (forming, or not asked
    again yet; the daemon asks as each completes), which is rolled up (aggregate_bars) from
    Schwab's 1-minute bars; and today's daily candle (daily_candles). Every other timeframe (3
    and 60 minutes, which Schwab does not send), or one whose series is not held yet, is rolled
    up from the 1-minute bars. The daily bars are always daily_candles', the ATR's own.
    """
    if tf == "D":
        first_day = et_date(minutes[0].bar_start_ts) if minutes else None
        return [
            c
            for c in daily_candles(tk, now)
            if first_day is None or first_day <= et_date(c.bar_start_ts)
        ]
    sent = bar_store.series(tk, SCHWAB_SERIES[tf]) if tf in SCHWAB_SERIES else []
    if not sent:
        return aggregate_bars(minutes, tf)
    newest = sent[-1].bar_start_ts
    first = minutes[0].bar_start_ts if minutes else sent[0].bar_start_ts
    schwab = [c for c in sent if first <= c.bar_start_ts < newest]
    return schwab + aggregate_bars([m for m in minutes if m.bar_start_ts >= newest], tf)


def aggregate_bars(bars: list[Candle], tf: str) -> list[Candle]:
    """Roll up 1m bars to a chart timeframe: THE chart-timeframe roll-up.

    The timeframe is "1", "3", "5", "15", "30", "60" minutes, or "D" = the ET trading date: first
    open, max high, min low, last close. Volume is the sum only when every minute in the bucket
    reported one -- otherwise None (unknown), never a partial sum or a 0. A minute timeframe's
    bar is stamped with its step's start, whichever of its minutes traded first, as Schwab stamps
    its own; the daily bar with its first minute.
    """
    if tf == "1":
        return list(bars)
    out: list[Candle] = []
    for k, group in groupby(bars, key=lambda b: _tf_bucket_key(float(b.bar_start_ts), tf)):
        first, *rest = group
        high, low, close = first.HIGH_PRICE, first.LOW_PRICE, first.CLOSE_PRICE
        volume = first.VOLUME
        for b in rest:
            high, low, close = max(high, b.HIGH_PRICE), min(low, b.LOW_PRICE), b.CLOSE_PRICE
            volume = None if (volume is None or b.VOLUME is None) else volume + b.VOLUME
        out.append(
            Candle(
                bar_start_ts=k if isinstance(k, float) else first.bar_start_ts,
                OPEN_PRICE=first.OPEN_PRICE,
                HIGH_PRICE=high,
                LOW_PRICE=low,
                CLOSE_PRICE=close,
                VOLUME=volume,
            )
        )
    return out
