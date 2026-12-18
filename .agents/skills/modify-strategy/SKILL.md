---
name: modify-strategy
description: >-
  매수·매도 전략, 기술적 지표, 종목 스캔 조건, 손절/트레일링 익절 등 리스크 규칙을
  추가·수정·삭제할 때 따르는 프로젝트 전용 절차입니다.
---

# 매매 전략 및 리스크 규칙 변경 절차

## 1. 수정 대상 파일 확인
- **기술적 지표**: `backend/app/strategy/indicators.py` (`compute_indicators`)
- **실행 코디네이터**: `backend/app/strategy/coordinator.py` (`ExecutionCoordinator`, `execution_coordinator`)
- **시장 일정**: `backend/app/strategy/market_hours.py` (`get_market_session_status`, `is_market_holiday`, `get_cached_market_calendar`)
- **국내 후보 탐색**: `backend/app/strategy/screener.py` (`evaluate_candidate` — `min_alpha_score`, `block_overheated` 포함)
- **백테스트 (학습/검증 분리)**: `backend/app/strategy/backtest.py` (`run_split_backtest`)
- **리스크 및 포지션 사이징**: `backend/app/strategy/risk.py` (`evaluate_safety_status`, `check_position_exit`, `calculate_order_quantity`, `validate_quote_freshness`)
- **매매 엔진 및 기업행위 가드**: `backend/app/strategy/engine.py` (`run_scan_and_trade`, `monitor_positions`, `run_backtest_comparison`, `_inspect_corporate_action_guard`)
- **기본 설정 및 스키마 검증**: `backend/app/services/runtime_config.py` (`DEFAULT_RUNTIME_CONFIG`, `DEFAULT_PRESETS`, `RuntimeConfigUpdateSchema`)
- **모의 브로커(멱등성·대기주문 재조정)**: `backend/app/brokers/paper.py` (`PaperBroker`)
- **종목 스캔/뉴스·공시 수집**: `backend/app/collectors/market_data.py`, `backend/app/collectors/opendart.py`

## 2. 구현 체크리스트
1. `PaperBroker`와 `TossBroker` 모두에서 동일하게 동작하도록 `BrokerInterface` 메서드를 사용합니다.
2. 새로운 설정 키를 추가한 경우 `DEFAULT_RUNTIME_CONFIG`, `RuntimeConfigUpdateSchema` 범위 검증, 프론트엔드 `ControlAndSettingsTab.tsx` 입력 필드를 함께 반영합니다.
3. 모의 운용 전용 원칙(`ALLOW_LIVE_TRADING=False` 시 실거래 전환 차단), 일일 손실 `-5%` Sticky 서킷브레이커, 기업행위·거래정지 가드(`_inspect_corporate_action_guard`), 장 운영 시간(`09:00~15:30`) 가드, `ExecutionCoordinator` 직렬화 및 개별 종목 `stale_quote_seconds` 검증이 유지되는지 확인합니다.
4. `backend/tests/test_core.py`, `test_safety_and_swing.py`, `test_coordinator_and_schedule.py`, `test_corporate_action_guard.py`, `test_ledger_and_circuit_breaker.py`, `test_paper_safety_and_quality.py`에 추가/수정된 전략·리스크 로직의 단위·통합 테스트를 추가하거나 갱신합니다.
5. 제한된 종목 목록은 시장별 교차 순환하며 거래대금 순위나 전체 시장 검색으로 설명하지 않습니다. 목록 캐시와 별도로 거래정지·기업행위 검증을 유지합니다.

## 3. 검증 및 문서 동기화
1. `cd backend && PYTHONPATH=. .venv/bin/pytest -v` 실행 및 전체 통과 확인
2. 전략/설정 구조가 변경되었다면 `AGENTS.md`, 본 `SKILL.md`, `README.md`를 함께 업데이트합니다.
