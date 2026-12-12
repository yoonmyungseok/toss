# 토스증권 국내·미국 주식 모의 스윙 운용 시스템 설계 및 구현 계획

## 1. 설계 원칙 및 안전 가드레일

1. **실주문 원천 차단 (모의 운용 전용 구조 및 실거래 전환 선행 조건)**:
   - `Settings.ALLOW_LIVE_TRADING` 기본값을 `False`로 고정하고, 모의 모드(`PaperBroker`) 및 `TossBroker.place_order` 경로에서 `ALLOW_LIVE_TRADING=False`일 때 실주문 API(`POST /api/v1/orders`) 호출을 구조적으로 차단한다.
   - 런타임 설정 API(`runtime_config.py`) 및 프리셋 적용에서도 `ALLOW_LIVE_TRADING=False`인 한 `trading_mode`를 `"live"`로 전환할 수 없도록 거부한다.
   - **실거래 전환 선행 조건**: (1) 사용자 명시적 승인, (2) `ALLOW_LIVE_TRADING=True` 설정, (3) 토스증권 Open API 실계좌·키 및 호가/주문 스펙 검증, (4) 모의 운용·백테스트 검증 완료.
2. **Gemini 역할 엄격 분리 (분석·설명 전용)**:
   - 종목 순위, 매수/매도 여부, 주문 수량은 전적으로 정량 스윙 전략과 리스크 엔진이 결정한다.
   - Gemini는 선정된 후보의 정량 지표와 확인된 뉴스·공시(출처 및 발행 시각 포함)를 입력받아 초보자 친화적인 한국어 설명(선정 이유, 위험 요인, 정보 부족 사항)만 생성한다.
   - Gemini 호출 실패, 시간 초과, 잘못된 응답 시 분석 상태를 `"미확인"`으로 표시하며 모의 포지션 관리와 정량 전략은 중단 없이 계속 진행한다.
   - 계좌 식별자, API 키, 토큰, 주문 식별자는 Gemini 입력·로그·대시보드에서 마스킹 및 제외한다.
3. **체결 가정 및 미래 데이터 누수 방지**:
   - 시장별(한국/미국) 장 마감 후 확정된 일봉을 기준으로 신호를 계산한다.
   - 당일 종가를 확인한 신호를 당일 종가에 체결한 것으로 처리하지 않고, **다음 거래일 가용 가격(시가 또는 다음 거래일 기준가 + 슬리피지)**으로 체결한다.
   - 갭 하락 등 가격 급변 시 손절 기준 가격에 반드시 체결된다고 가정하지 않고, 실제 다음 거래일 가용 가격으로 손절을 처리한다.
   - 모의 운용과 백테스트가 동일한 정량 지표(`indicators.py`)와 전략/체결 규칙(`swing_strategy.py`)을 공유한다.

---

## 2. 모듈별 상세 설계

### 2.1 토스 Open API 읽기 전용 수집기 (`backend/app/brokers/toss.py`, `backend/app/collectors/market_data.py`)
- `GET /api/v1/stocks/all` (국내 `KOSPI`/`KOSDAQ`, 미국 `NYSE`/`NASDAQ`/`AMEX`), `GET /api/v1/stocks` (거래정지 여부), `GET /api/v1/stocks/{symbol}/warnings` (매수 유의사항), `GET /api/v1/candles` (`1d`, `before` 커서, `adjusted`), `GET /api/v1/exchange-rate`, `GET /api/v1/market-calendar/KR`, `GET /api/v1/market-calendar/US` 연동.
- Rate Limit(`X-RateLimit-Remaining`, `429 Retry-After`) 감지 및 백오프 적용.
- 토큰은 클라이언트당 1개만 유효하므로 `asyncio.Lock`으로 단일 캐시 유지.

### 2.2 시장 일정·시간대·서머타임 (`backend/app/strategy/market_hours.py`)
- 한국(`Asia/Seoul`): 정규장 `09:00 ~ 15:30 KST` 반개방(`[open_t, close_t)` 구간, `15:30:00` 정각은 마감 처리), 주말·공휴일·토스 KR 캘린더 휴장 및 개장/마감 특이 일정(지연 개장·조기 마감) 반영.
- 미국(`America/New_York` via `zoneinfo`): 서머타임(EDT/EST) 자동 반영, 정규장 `09:30 ~ 16:00 ET` 반개방 구간, 주말·미국 주요 휴장일·토스 US 캘린더 휴장 반영.
- 캘린더 미제공(`None`) 시 기본 정규장/휴장일 폴백을 사용하되, 캘린더 형식·의미가 손상된 경우 Fail-Closed(개장 불가·확정 일봉 불가)로 매매를 보류한다.
- 장 마감 후 확정 일봉 여부 및 다음 거래일 체결 가능 시각 판정.

### 2.3 국내·미국 후보 종목 탐색 (`backend/app/strategy/screener.py`)
- 국내(`KR`)와 미국(`US`)을 각각 분리하여 탐색.
- **필터 및 제외 사유 기록**:
  - 거래정지(`krxTradingSuspended` / `nxtTradingSuspended` / `status != ACTIVE`)
  - 투자경고/정리매매/관리종목 등 매수 유의사항
  - 상품 유형(보통주 `commonShare` 우선, `ETF` 포함 여부는 설정 `include_etf`로 제어)
  - 사용자 제외 종목(`excluded_symbols`)
  - 일봉 이력 부족(`min_history_days`, 기본 60일) 및 비정상 데이터(0 이하 가격, 연속 거래량 0, 비정상 급등락)
  - 유동성 부족(국내 최소 거래대금 KRW, 미국 최소 거래대금 USD 설정 가능)
- **정량 점수 구성** (모든 임계값 설정 가능, 초기값은 실험적 예시이며 검증된 수익 전략이 아님을 명시):
  - 추세 점수(20일·60일 이동평균선 정배열 및 종가 위치)
  - 유동성 점수(최근 20일 평균 거래대금)
  - 변동성 점수(ATR% 적정 구간 평가, 과도한 변동성 감점)
  - 단기 과열 감점(RSI 14 과매수 또는 20일선 이격도 과다)

### 2.4 스윙 전략 및 모의 운용 (`backend/app/brokers/paper.py`, `backend/app/strategy/engine.py`, `backend/app/strategy/risk.py`)
- **원화(KRW) / 달러(USD) 분리 가상 잔고**: `AccountSnapshot`에 `cash_krw`, `cash_usd`, `fx_rate_krw_per_usd`, `fx_updated_at` 저장.
- **분리된 비용 가정(추정치/설정값)**:
  - 국내: 매수/매도 수수료율(`kr_fee_rate`), 매도 증권거래세(`kr_sell_tax_rate`), 슬리피지(`kr_slippage_bps`)
  - 미국: 매수/매도 수수료율(`us_fee_rate`), 매도 SEC/TAF 추정 비용(`us_sell_fee_rate`), 슬리피지(`us_slippage_bps`)
- **예외·장애·보안 처리**:
  - 미체결(`PENDING`), 부분 체결(`PARTIAL`), 거래정지(`trading_suspended`), 휴장, 시세 누락/노후화(종목별 `stale_quote_seconds`), 재시작 시 `idempotency_key` 및 SQLite 부분 유니크 인덱스(`uq_order_journals_mode_idempotency`) 기반 중복 반영 방지.
  - 일일 누적 손실 `-5%` 서킷브레이커는 `AccountSnapshot.circuit_breaker_triggered` DB 영속 Sticky 플래그로 당일 마감까지 유지된다. 일반 신규 매수 스캔 시에도 `evaluate_held_positions_realtime_pnl`로 보유 종목의 실시간 시세 신선도를 재평가해(시세 미확인·노후화 시 신규 매수 보류) 오래된 저장 가격으로 손실 한도를 우회하지 않도록 한다. (단, 시세 조회 I/O와 SQLite `BEGIN IMMEDIATE` 체결 경계 사이의 짧은 시차로 인한 가격 변동 경합 가능성은 남아 있다.)
  - 실주문 복구 설계(`TossBroker.place_order` / `reconcile_live_orders`, 현재 `ALLOW_LIVE_TRADING=False`로 차단): 전송 전 `SUBMITTING` 상태 사전 저널 영속화, 타임아웃/5xx 등 응답 불명 시 `UNKNOWN` 전환 및 신규 매수 차단(`order_state_uncertain`), 4xx 거절 시에만 `REJECTED` 확정을 구현한다. 단, 토스 Open API의 `clientOrderId` 멱등성 보장 여부 및 `GET /api/v1/orders` 응답의 `clientOrderId` 반환 계약은 실계좌·공식 문서 검증 전까지 미확인 상태이다.
  - 기업행위 가드(`_inspect_corporate_action_guard`): OpenDART 분할·합병·감자·상장폐지 공시 및 `trading_suspended` 감지 시 신규 매수를 차단하고 자동 손절을 보류한다.
  - DART 미설정·오류·불완전 수집은 미확인과 후속 조치를 기록하되 기존 비차단 규칙을 따른다. 제목 검색은 기업행위 부재나 원장 정합성을 증명하지 않는다.
  - 날짜 변경 후 당일 시작 자산이 없는 첫 대기 매수는 보류하고 다음 실행에서 보유 시세를 재검증한다. 원본 의미가 검증되지 않은 토스·네이버 시각과 허용 오차를 넘는 미래 시각은 체결에 사용하지 않는다. 공급자 계약 검증 전 모의 체결이 보류될 수 있다.
  - `ExecutionCoordinator`(`asyncio.Lock`)로 스캔·모니터링·긴급매도를 직렬화하고, `HOST=127.0.0.1` 기본 바인딩 및 모든 비루프백 인터페이스(`HOST` 및 `uvicorn --host`) 바인딩 시 `DASHBOARD_AUTH_TOKEN` Fail-Closed 인증을 강제한다.

### 2.5 Gemini 분석 설명 모듈 (`backend/app/ai/router.py`, `backend/app/strategy/engine.py`)
- 정량 엔진이 확정한 후보에 대해서만 설명 요청(`explain_candidate_for_beginner`).
- 확인된 뉴스·공시(출처, 발행 시각 포함)만 전달하며, 계좌 식별자·API 키는 제거.
- 출력 항목: 선정 이유, 위험 요인, 관련 뉴스·공시 요약, 정보 부족 사항.
- 실패 시 `"미확인"` 기록 및 정량 운용 계속.

### 2.6 백테스트 엔진 (`backend/app/strategy/backtest.py` 및 `engine.py`)
- 학습/조정 기간과 별도 검증 기간 분리 실행.
- `t`일 확정 일봉 신호 -> `t+1`일 시가(+슬리피지) 체결로 미래 데이터 누수 차단.
- 수익률, MDD, 거래 횟수, 승률, 비용, 시장별(KR/US) 결과 산출.
- 데이터 부족 시 검증 불가 사유 반환, 생존자 편향·수정주가 한계 명시.

### 2.7 한국어 대시보드 (`frontend/src/components/*`)
- 국내·미국 후보 종목 및 선정/제외 이유, 점수 분해, 탐색 범위 한계
- KRW/USD 가상 잔고, 환율 적용 시각, 보유 종목·보유 기간·평가손익·매도 조건
- 모의 주문·체결 내역(미체결/부분체결 포함) 및 체결 가정/실제와의 차이 명시
- 시장별 백테스트 성과(학습/검증 구분) 및 한계
- Gemini 한국어 분석 및 자료 출처·발행 시각
- 토스증권 연결 상태, 기준 시각, 오류, 실주문 차단 배지

---

## 3. 단계별 작업 순서

1. **Step 1 (완료)**: 기존 프로젝트 및 토스증권 공식 Open API(`v1.2.32`) 조사 및 기록 (`docs/TOSS_API_SURVEY.md`)
2. **Step 2 (완료)**: 설계안 및 구현 계획 문서 작성 (`docs/DESIGN_AND_PLAN.md`)
3. **Step 3 (완료)**: 안전 가드(실주문 차단, 민감정보 마스킹, 로컬 바인딩 및 인증 Fail-Closed), 토스 Open API 읽기 전용 확장, 시장 일정/서머타임, 국내·미국 후보 탐색기 구현 및 테스트
4. **Step 4 (완료)**: 스윙 전략(다음 거래일 체결 가정, KRW/USD 분리, 미체결/부분체결/재시작 멱등성, Sticky 서킷브레이커, 기업행위 가드) 및 백테스트(학습/검증 분리, 누수 방지) 구현 및 테스트
5. **Step 5 (완료)**: Gemini 설명 전용 파이프라인 및 한국어 관제 대시보드 확장·빌드
6. **Step 6 (완료)**: 전체 회귀·동시성·마이그레이션 테스트 검증 및 `AGENTS.md` / `README.md` / `docs/DESIGN_AND_PLAN.md` / `.agents/skills/*/SKILL.md` 동기화
