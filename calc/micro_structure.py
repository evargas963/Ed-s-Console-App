"""One OHLCV bar, as the program's readers of Schwab's candles hold it."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Candle:
    """Single OHLCV bar, as received: never changed in place, so a held one is the one sent."""

    bar_start_ts: float  # epoch seconds
    bar_open: float
    bar_high: float
    bar_low: float
    bar_close: float
    bar_volume: float | None = None
