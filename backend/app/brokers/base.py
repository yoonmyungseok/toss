from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class QuoteData:
    symbol: str
    name: str
    price: float
    change_pct: float
    volume: int
    trading_value: float
    high: float
    low: float
    open_price: float
    source: str
    fetched_at: datetime
    # 원본 시장 가격 발생 시각(미확인 시 None) 및 가격 성격 구분
    quote_timestamp: Optional[datetime] = None
    is_realtime: bool = True
    price_basis: str = "realtime"  # realtime | daily_close_fallback | unknown
    timestamp_source: str = ""
    trading_suspended: bool = False


@dataclass
class OrderResult:
    order_id: str
    symbol: str
    name: str
    side: str
    quantity: int
    filled_price: float
    fee_krw: float
    tax_krw: float
    realized_pnl_krw: float
    status: str
    message: str = ""


class BrokerInterface(ABC):
    mode: str

    @abstractmethod
    async def get_quote(self, db: AsyncSession, symbol: str) -> Optional[QuoteData]:
        ...

    @abstractmethod
    async def get_daily_candles(self, db: AsyncSession, symbol: str, days: int = 60) -> List[Dict[str, Any]]:
        ...

    @abstractmethod
    async def get_balance(self, db: AsyncSession) -> Dict[str, Any]:
        ...

    @abstractmethod
    async def place_order(
        self,
        db: AsyncSession,
        symbol: str,
        name: str,
        side: str,
        quantity: int,
        price: Optional[float] = None,
        reason: str = "",
        ai_provider: str = "",
    ) -> OrderResult:
        ...

    @abstractmethod
    async def get_health(self) -> Dict[str, Any]:
        ...
