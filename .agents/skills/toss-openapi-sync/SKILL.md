---
name: toss-openapi-sync
description: >-
  토스증권 Open API 실전 엔드포인트, OAuth 2.0 Bearer 인증, 주문/시세/잔고 응답 스펙을
  점검·수정·확장할 때 따르는 체크리스트입니다.
---

# 토스증권 Open API 연동 및 동기화 절차

## 1. 관련 파일
- **실전/읽기전용 브로커**: `backend/app/brokers/toss.py` (`TossBroker`, `ALLOW_LIVE_TRADING=False` 시 `place_order` 실주문 구조적 차단)
- **모의 브로커(KRW/USD 분리·부분체결·멱등성)**: `backend/app/brokers/paper.py` (`PaperBroker`)
- **시장 일정 및 수집기**: `backend/app/strategy/market_hours.py` (일일 1회 캐시된 `get_market_calendar`), `backend/app/collectors/market_data.py`
- **민감정보 마스킹**: `backend/app/services/security.py`
- **환경설정**: `backend/app/config.py`, `backend/.env.example`

## 2. 점검 및 수정 체크리스트
1. **인증 및 토큰**: `TossBroker._ensure_access_token`이 `POST /oauth2/token` (`grant_type=client_credentials`)으로 발급받은 Bearer 토큰을 `asyncio.Lock` 하에 단일 캐시·재사용(401 시 1회 재발급)하는지, 계좌/주문 API에 `X-Tossinvest-Account: {accountSeq}` 헤더가 포함되는지 확인합니다.
2. **엔드포인트 및 페이로드**: `/api/v1/stocks/all`, `/api/v1/stocks`, `/api/v1/stocks/{symbol}/warnings`, `/api/v1/prices`, `/api/v1/candles`, `/api/v1/exchange-rate`, `/api/v1/market-calendar/KR`, `/api/v1/market-calendar/US`, `/api/v1/accounts`, `/api/v1/buying-power`, `/api/v1/holdings`, `/api/v1/orders` 경로 및 `OrderCreateRequest`(`quantity`/`price` 문자열 decimal, `LIMIT`/`MARKET`), Rate Limit(`X-RateLimit-Remaining`, `429 Retry-After`) 처리가 `https://openapi.tossinvest.com/openapi-docs/latest/openapi.json`과 일치하는지 검증합니다.
3. **텔레메트리**: 모든 API 호출은 `AITelemetry(provider="toss", ...)`에 성공 여부·지연시간·오류를 기록해 대시보드 텔레메트리 패널에 반영되도록 합니다.
4. **모의 운용 전용 및 실거래 전환 선행 조건**: `ALLOW_LIVE_TRADING=False` 기본값이 유지되는 동안 실주문 API는 절대 호출되지 않습니다. 실주문 전송 전 `SUBMITTING` 사전 저널 영속화, 응답 유실/타임아웃 시 `UNKNOWN` 전환 및 신규 매수 차단, `reconcile_live_orders` 동기화 경로가 구현되어 있으나, 토스 Open API `POST /api/v1/orders`의 `clientOrderId` 멱등성 및 `GET /api/v1/orders`의 `clientOrderId` 반환 계약은 실계좌·공식 문서로 추가 검증이 필요합니다. 실전 주문 테스트는 (a) 사용자 명시적 승인, (b) `ALLOW_LIVE_TRADING=True` 설정, (c) 실계좌·키 및 호가/주문·멱등성 스펙 검증, (d) 모의 운용·백테스트 검증 완료 후 소액/지정가 조건 하에만 수행합니다.

## 3. 검증 및 문서 동기화
1. `cd backend && PYTHONPATH=. .venv/bin/pytest -v`로 모의/회귀 테스트 통과 확인
2. 새 환경변수나 연동 제약이 생기면 `backend/.env.example`, `README.md`, `AGENTS.md`, 본 `SKILL.md`를 함께 업데이트합니다.
