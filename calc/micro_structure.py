"""One OHLCV bar, as the program's readers of Schwab's candles hold it."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Candle:
    """Single OHLCV bar, as received: never changed in place, so a held one is the one sent."""

    ts: float  # epoch seconds
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
