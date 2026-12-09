"""One OHLCV bar, as the program's readers of Schwab's candles hold it."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Candle:
    """Single OHLCV bar, as received: never changed in place, so a held one is the one sent."""

    bar_start_ts: float  # epoch seconds
    OPEN_PRICE: float
    HIGH_PRICE: float
    LOW_PRICE: float
    CLOSE_PRICE: float
    VOLUME: float | None = None
