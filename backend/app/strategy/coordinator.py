from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.strategy.engine import TradingEngine, trading_engine


class ExecutionCoordinator:
    """스케줄러 및 수동 API 요청 간의 매매·모니터링·청산 실행을 asyncio.Lock으로 직렬화합니다."""

    def __init__(self, engine: Optional[TradingEngine] = None) -> None:
        self._engine = engine or trading_engine
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    @property
    def is_locked(self) -> bool:
        if self._lock is None:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if self._lock_loop is not loop:
            return False
        return self._lock.locked()

    async def run_scan_and_trade(
        self,
        db: AsyncSession,
        force_ignore_hours: bool = False,
    ) -> Dict[str, Any]:
        async with self._get_lock():
            return await self._engine.run_scan_and_trade(db, force_ignore_hours=force_ignore_hours)

    async def monitor_positions(
        self,
        db: AsyncSession,
        mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        async with self._get_lock():
            return await self._engine.monitor_positions(db, mode=mode)

    async def emergency_liquidate_all(
        self,
        db: AsyncSession,
        mode: str,
    ) -> Dict[str, Any]:
        async with self._get_lock():
            return await self._engine.emergency_liquidate_all(db, mode)


execution_coordinator = ExecutionCoordinator(trading_engine)
