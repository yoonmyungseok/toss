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
    with (
        patch.object(market_data, "datetime", wraps=real_datetime) as clock,
        patch.object(market_data, "scan_top_stocks", new=AsyncMock(return_value=[])),
    ):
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
async def test_보고서_Gemini_실패원인을_유지한다():
    gemini = MagicMock()
    gemini.generate_text.return_value = ProviderResult(provider="gemini", error_kind="deadline", error_code="DEADLINE")
    router = AIRouter(gemini=gemini)
    content, _, error = await router.generate_report(None, "보고서")
    assert content is None
    assert "gemini=deadline:DEADLINE" in error


@pytest.mark.asyncio
async def test_유동성_씨드와_토스_순환_종목을_결합한다():
    """토스 활성 종목에 매칭되는 공개 유동성 씨드(최대 6건)와 토스 순환 종목(나머지)을 슬롯별로 결합합니다."""
    broker = MagicMock()
    broker._is_configured.return_value = True
    broker.list_stocks = AsyncMock(side_effect=lambda db, market, status: [
        {"symbol": f"{'00' if market == 'KOSPI' else '10'}{i:04d}", "name": f"{market}-{i}"}
        for i in range(25)
    ])
    seed_rows = [{"symbol": f"00{i:04d}"} for i in range(12)] + [{"symbol": "999999"}]  # 999999는 토스 미매칭

    real_datetime = datetime
    with (
        patch.object(market_data, "datetime", wraps=real_datetime) as clock,
        patch.object(market_data, "scan_top_stocks", new=AsyncMock(return_value=seed_rows)),
    ):
        clock.now.return_value = datetime(2026, 12, 14, 0, 5, tzinfo=timezone.utc)
        first = await market_data.scan_market_universe(toss_broker=broker, db=object(), top_volume=15, top_surge=10)
        clock.now.return_value = datetime(2026, 12, 14, 0, 35, tzinfo=timezone.utc)
        later = await market_data.scan_market_universe(toss_broker=broker, db=object(), top_volume=15, top_surge=10)

    assert len(first["items"]) == 12
    assert len(later["items"]) == 12
    seed_syms = {f"00{i:04d}" for i in range(12)}
    first_syms = [x["symbol"] for x in first["items"]]
    later_syms = [x["symbol"] for x in later["items"]]
    assert sum(1 for s in first_syms if s in seed_syms) == 6
    assert sum(1 for s in later_syms if s in seed_syms) == 6
    assert "999999" not in first_syms
    assert not (set(first_syms) & set(later_syms))
    assert "공개 유동성 씨드 6건" in first["limitation_reason"]


@pytest.mark.asyncio
async def test_종목목록_연속_호출시_최소_간격을_지키고_캐시_히트시_대기하지_않는다():
    """KOSPI/KOSDAQ 연속 조회 시 최소 간격을 대기하고, 캐시 히트 시에는 대기하지 않음을 검증합니다."""
    broker = TossBroker()
    broker._list_stocks_min_interval_sec = 1.1
    broker._request = AsyncMock(
        side_effect=[
            {"result": [{"symbol": "005930"}]},
            {"result": [{"symbol": "247540"}]},
        ]
    )
    sleep_mock = AsyncMock()
    with patch("app.brokers.toss.asyncio.sleep", sleep_mock):
        kospi = await broker.list_stocks(None, "KOSPI")
        kosdaq = await broker.list_stocks(None, "KOSDAQ")
        kospi_cached = await broker.list_stocks(None, "KOSPI")

    assert kospi[0]["symbol"] == "005930"
    assert kosdaq[0]["symbol"] == "247540"
    assert kospi_cached[0]["symbol"] == "005930"
    assert broker._request.await_count == 2
    assert sleep_mock.await_count == 1
    assert sleep_mock.await_args.args[0] > 0


def test_후보_평가가_확정_일봉_전일대비_등락률을_계산하고_씨드_등락률을_보존한다():
    """토스 마스터(change_pct=0.0) 종목도 확정 일봉 전일 대비 등락률을 산출하고, 씨드 매칭 시 등락률을 보존합니다."""
    from datetime import timedelta
    from app.strategy.screener import evaluate_candidate

    # 1) 씨드 매칭 시 change_pct 보조 보존
    ordered = [
        {"symbol": "005930", "name": "삼성전자", "price": 0.0, "change_pct": 0.0, "trading_value": 0.0},
    ]
    seeds = [{"symbol": "005930", "price": 60000.0, "change_pct": 2.35, "trading_value": 100_000_000_000.0}]
    picked, seed_cnt = market_data._select_universe_slot_items(ordered, seeds, slot=0, limit=12)
    assert seed_cnt == 1
    assert picked[0]["change_pct"] == pytest.approx(2.35)
    assert ordered[0]["change_pct"] == 0.0  # 원본 격리 확인

    # 2) 확정 일봉 기반 전일 대비 등락률 계산
    base_day = datetime(2026, 10, 1, tzinfo=timezone.utc).date()
    candles = []
    for i in range(65):
        close = 10000.0 if i < 64 else 10250.0  # 마지막 확정 일봉 +2.50%
        candles.append(
            {
                "date": (base_day + timedelta(days=i)).isoformat(),
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": 1_000_000,
            }
        )
    res = evaluate_candidate(
        {"symbol": "005930", "name": "삼성전자", "price": 0.0, "change_pct": 0.0},
        candles,
        config={"min_history_days": 60},
    )
    assert res["price"] == pytest.approx(10250.0)
    assert res["change_pct"] == pytest.approx(2.5)

