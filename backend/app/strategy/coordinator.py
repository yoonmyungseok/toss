from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, TypeVar

T = TypeVar("T")

from sqlalchemy.ext.asyncio import AsyncSession

from app.strategy.engine import TradingEngine, trading_engine

logger = logging.getLogger("toss_trader.coordinator")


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
            logger.info("스캔 및 매매 실행 시작 (force_ignore_hours=%s)", force_ignore_hours)
            try:
                result = await self._engine.run_scan_and_trade(db, force_ignore_hours=force_ignore_hours)
                logger.info(
                    "스캔 및 매매 실행 완료 (executed=%s, candidates=%s)",
                    len(result.get("executed_orders", [])) if isinstance(result, dict) else "?",
                    len(result.get("candidates", [])) if isinstance(result, dict) else "?",
                )
                return result
            except Exception:
                logger.exception("스캔 및 매매 실행 중 예외 발생")
                raise

    async def monitor_positions(
        self,
        db: AsyncSession,
        mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        async with self._get_lock():
            logger.debug("포지션 모니터링 시작 (mode=%s)", mode)
            try:
                events = await self._engine.monitor_positions(db, mode=mode)
                if events:
                    logger.info("포지션 모니터링 이벤트 발생 (%d건, mode=%s)", len(events), mode)
                return events
            except Exception:
                logger.exception("포지션 모니터링 중 예외 발생 (mode=%s)", mode)
                raise

    async def run_with_lock(self, fn: Callable[[], Awaitable[T]]) -> T:
        """수동 복구·제어 작업도 매매/모니터링 루프와 동일한 asyncio.Lock으로 직렬화합니다."""
        async with self._get_lock():
            return await fn()

    async def emergency_liquidate_all(
        self,
        db: AsyncSession,
        mode: str,
    ) -> Dict[str, Any]:
        async with self._get_lock():
            logger.warning("긴급 일괄 청산 실행 시작 (mode=%s)", mode)
            try:
                result = await self._engine.emergency_liquidate_all(db, mode)
                logger.warning("긴급 일괄 청산 실행 완료 (mode=%s, result=%s)", mode, result)
                return result
            except Exception:
                logger.exception("긴급 일괄 청산 중 예외 발생 (mode=%s)", mode)
                raise


execution_coordinator = ExecutionCoordinator(trading_engine)
