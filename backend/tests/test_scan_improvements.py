from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ai.base import ProviderResult
from app.ai.router import AIRouter
from app.brokers.toss import TossBroker
from app.collectors import market_data


@pytest.mark.asyncio
async def test_시장별_교차_순환으로_후보를_선택한다():
    # 두 시장이 충분히 클 때 동일한 시간대는 안정적이고 다음 구간은 다른 종목을 평가합니다.
    broker = MagicMock()
    broker._is_configured.return_value = True
    broker.list_stocks = AsyncMock(side_effect=lambda db, market, status: [
        {"symbol": f"{market}{i:03d}"} for i in range(30)
    ])
    real_datetime = datetime
    with patch.object(market_data, "datetime", wraps=real_datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 14, 0, 5, tzinfo=timezone.utc)
        first = await market_data.scan_market_universe(toss_broker=broker, db=object())
        again = await market_data.scan_market_universe(toss_broker=broker, db=object())
        clock.now.return_value = datetime(2026, 12, 14, 0, 35, tzinfo=timezone.utc)
        later = await market_data.scan_market_universe(toss_broker=broker, db=object())
    assert first["items"] == again["items"]
    assert {x["scan_source"] for x in first["items"]} == {"TOSS_KOSPI", "TOSS_KOSDAQ"}
    assert not ({x["symbol"] for x in first["items"]} & {x["symbol"] for x in later["items"]})
    assert first["scope_limited"]


@pytest.mark.asyncio
async def test_종목목록_성공만_캐시하고_호출자_변경을_격리한다():
    broker = TossBroker()
    broker._request = AsyncMock(side_effect=[None, {"result": [{"symbol": "005930"}]}])
    assert await broker.list_stocks(None, "KOSPI") == []
    result = await broker.list_stocks(None, "KOSPI")
    result[0]["symbol"] = "변경"
    assert (await broker.list_stocks(None, "KOSPI"))[0]["symbol"] == "005930"
    assert broker._request.await_count == 2


@pytest.mark.asyncio
async def test_보고서_양쪽_실패원인과_로컬_제한시간을_유지한다():
    gemini = MagicMock()
    ollama = MagicMock()
    gemini.generate_text.return_value = ProviderResult(provider="gemini", error_kind="deadline", error_code="DEADLINE")
    ollama.generate_text.return_value = ProviderResult(provider="ollama", error_kind="timeout", error_code="TIMEOUT")
    router = AIRouter(gemini=gemini, ollama=ollama)
    content, _, error = await router.generate_report(None, "보고서")
    assert content is None
    assert "gemini=deadline:DEADLINE" in error and "ollama=timeout:TIMEOUT" in error
    assert ollama.generate_text.call_args.kwargs["timeout"] == 90.0
