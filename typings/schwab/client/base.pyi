from enum import Enum
from typing import Any

import httpx2
from schwab.auth import TokenMetadata
from schwab.utils import EnumEnforcer

class BaseClient(EnumEnforcer):
    api_key: str
    session: httpx2.Client | httpx2.AsyncClient
    token_metadata: TokenMetadata | None
    def __init__(
        self,
        api_key: str,
        session: httpx2.Client | httpx2.AsyncClient,
        *,
        enforce_enums: bool = True,
        token_metadata: TokenMetadata | None = None,
    ) -> None: ...
    # a synchronous client's answer, an httpx2.Response (an async client's, its coroutine)
    def get_user_preferences(self) -> Any: ...

    class MarketHours:
        class Market(Enum):
            EQUITY = "equity"
            OPTION = "option"
            BOND = "bond"
            FUTURE = "future"
            FOREX = "forex"
