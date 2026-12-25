# Toss Securities AI Auto-Trading — Project Rules (`AGENTS.md`)

이 문서는 본 프로젝트(`/Users/yoonms5319/Desktop/AI/toss`)에서 기능을 **추가 · 수정 · 삭제**할 때 에이전트가 반드시 준수해야 하는 상시 규칙입니다.

---

## 1. 핵심 아키텍처 및 역할 분담
- **브로커 추상화**: 모든 주문·잔고·시세 로직은 `backend/app/brokers/base.py`의 `BrokerInterface`를 통해 `PaperBroker`(모의투자, `idempotency_key` 멱등성·체결 직전 대기 주문 안전장치 재검증 `reconcile_pending_orders`·일반 신규 매수 전 보유 종목 실시간 손익 재평가 `evaluate_held_positions_realtime_pnl` 및 `PENDING_ORDER_POLICY` — `BEGIN IMMEDIATE` 경계 내 실시간 보유 평가액 기반 서킷브레이커 Sticky 영속화·슬롯/현금 일관 검증)와 `TossBroker`(토스증권 Open API v1.2.32, OAuth 2.0 Client Credentials + `/api/v1/*`, 전송 전 `SUBMITTING` 사전 저널·응답 유실/타임아웃/409 `request-in-progress` 시 `UNKNOWN` 전환 및 신규 매수 차단·공식 `GET /api/v1/orders?status=OPEN|CLOSED` 페이지네이션 및 `GET /api/v1/orders/{orderId}` 상세 조회·`execution` 누적 증분 반영과 수수료/세금 중복 방지 `reconcile_live_orders` 체결 동기화, `normalize_kr_tick_price` 호가 정규화)가 동일한 파이프라인을 공유해야 합니다. 활성 매매 스캔 범위는 국내 주식(`KR`, `09:00~15:30 KST` 반개방 `[open, close)` 구간) 전용이며, `monitor_positions`·`emergency_liquidate_all`은 기존 활성 `PENDING`/`PARTIAL`/`PARTIAL_FILLED`/`PENDING_CANCEL`/`PENDING_REPLACE` 매도 수량을 차감해 중복 대기 매도를 차단하고 텔레그램 HTML 동적 본문을 이스케이프합니다.
- **공시·시황 데이터**: `backend/app/collectors/opendart.py`는 `DART_API_KEY`가 설정된 경우에만 최근 공시를 수집해 전략/리포트 컨텍스트에 합류시키며(`inspect_recent_disclosures`로 미설정·오류·매핑 누락·범위 초과·공시 없음을 구분), 미설정·오류 시 매매 파이프라인을 차단하지 않습니다(미확인 사유 및 사용자 조치는 `SystemLog`와 대시보드에 기록). 단, 분할·합병·감자·상장폐지 등 기업행위 공시 또는 `trading_suspended` 감지 시 `_inspect_corporate_action_guard`가 신규 매수 차단 및 자동 손절 보류를 수행합니다.
- **일봉 품질 및 모의 체결 정합성**: `backend/app/strategy/indicators.py`의 `validate_and_normalize_daily_candles`가 날짜·정렬·중복·장중 미확정 봉·최신성을 검증하며, `QuoteData` 및 `risk.py`의 `validate_quote_freshness`가 시세 조회 시각(`fetched_at`)과 원본 시장 발생 시각(`quote_timestamp`)·실시간성(`is_realtime`)을 분리 검증해 일봉 종가 폴백이나 원본 시각 미확인 시세가 실시간 시세로 판정되지 않도록 차단·보류합니다. `screener.py`는 `min_alpha_score`(기본 50.0점)와 `block_overheated`(단기 과열 차단)로 저득점·과열 추격 후보를 제외하고, `engine.py`는 후보 선정용 일봉 종가와 실제 모의 체결 기준 시세(`quote.price`)를 분리하며 `max_intraday_gap_pct`(기본 4.0%) 초과 급등 시 신규 매수를 보류하고 장 외 시간 자동 청산·긴급 매도는 `PENDING`으로 보류합니다.
- **AI 역할 분담** (`requests` 기반 경량 REST 클라이언트, 공식 SDK 미사용):
  - **Gemini**: 정량 스윙 전략(`screener.py`, `risk.py`)이 확정한 후보에 대한 초보자용 한국어 설명(`explain_candidate`, 실패 시 `"미확인"` 기록 후 정량 규칙으로 진행 — 쿼터 95% 안전선·PT 자정 리셋·쿨다운 가드 적용) 및 보조 의사결정 메서드(`decide_trade`, 직접 호출 시 Fail-Closed `HOLD` 차단)
  - **보고서**: Gemini로 일일 운용 복기와 종목 분석을 작성하며, 응답 실패 시 기본 양식을 저장합니다. `gemini-3.5-flash-lite`를 기본 우선 모델로 사용하고 실행 중 최근 성공한 보고서용 모델을 우선하되 기존 대체·쿨다운·쿼터 정책을 유지합니다. 모델별 HTTP 시도 시간·상태를 파일 로그에 기록하고 전체 제한 시간 초과 시 마지막 실제 호출 오류와 전체 경과 시간을 보존하며, 요청 본문과 인증 키는 기록하지 않습니다.
  - **보고서 형식**: 일일·종목 보고서의 제목과 목차는 `services/report_format.py`가 고정하고 AI는 검증된 JSON 항목 내용만 제공합니다. AI 실패 시 같은 목차에서 미확인을 표시하고 자산·시세 수치는 수집된 값으로 출력하며, `DAILY_QUANT` 보고서는 당일 거래·보유·후보 스캔 데이터가 존재할 때 AI가 `미확인`을 반환하더라도 정량 요약을 보완합니다.
- **실행 직렬화 및 시장 일정**: `backend/app/strategy/coordinator.py`의 `ExecutionCoordinator`(`asyncio.Lock`)가 APScheduler 잡(`main.py`)과 수동 제어·복구 엔드포인트(`routes.py`의 `GET /api/live-orders/unresolved`, `POST /api/live-orders/{journal_id}/link-broker-order`, `POST /api/live-orders/{journal_id}/mark-not-submitted`)의 `run_scan_and_trade`, `monitor_positions`, `emergency_liquidate_all`, `run_with_lock`을 직렬화합니다. `risk.py`와 `market_hours.py`는 `get_market_session_status`(마감 시각 `>= close_t` 즉시 마감, 토스 캘린더 개장·마감 시각 파싱 및 형식/의미 손상 시 Fail-Closed) 및 일일 1회 캐시된 `TossBroker.get_market_calendar`를 공유합니다.
- **제한된 종목 탐색**: 성공한 토스 종목 목록을 최대 1시간 캐시하고(`get_stock_info`는 120초 TTL 캐시, `corporate_action_guard` INFO 로그는 일별 중복 제거) 코스피·코스닥을 교차해 30분 구간별 최대 12종목을 순환 평가합니다. 거래대금 순위나 전체 시장 탐색으로 표현하지 않으며, 개별 거래정지·기업행위 검증은 유지합니다. 요청 간격과 캐시는 호출 제한 방지의 보장이 아닙니다.
- **DB 스키마 마이그레이션 및 멱등성**: `backend/app/database.py`의 `init_db()`는 레거시 SQLite 스키마 컬럼(`circuit_breaker_triggered`, `idempotency_key`, `client_order_id` 등) 자동 마이그레이션과 `(mode, idempotency_key)` 부분 유니크 인덱스(`uq_order_mode_idem`)를 보장합니다.
- **대기 매수와 시세 검증**: 당일 시작 자산이 없을 때 첫 대기 매수는 보류하고 다음 실행에서 손익을 재평가합니다. 미래 시각과 의미가 검증되지 않은 토스 시세 시각 필드(`unverified:toss:*`)는 체결에 사용하지 않으며, `PaperBroker.get_quote`는 토스 시세의 원본 시각이 미확인·미검증(거래정지 제외)일 때 네이버 금융(`localTradedAt`)으로 폴백합니다. 또한 `run_scan_and_trade`는 `PaperBroker`의 이전 시세 성공 시각이 유휴로 노후화된 경우 대표 종목(`005930`) 1회 시세 프로브로 실제 연결·신선도를 재확인합니다.
- **실행 환경**: Mac mini 로컬 상시 구동 (Python 3.9.6 `FastAPI` + `SQLite WAL` / `React + Vite` TypeScript)
- **로깅 및 보관 정책**: `backend/app/logging_config.py`가 `logs/trader.log` 일별 로테이션(`TimedRotatingFileHandler`), `uvicorn` 타임스탬프 통합, 노이즈 필터(`/assets/*`, `/health`, `httpx`)를 담당하며, `log_system()`은 파일 로깅·민감정보 마스킹 후 DB 커밋을 수행합니다. `SystemLog`는 `SYSTEM_LOG_RETENTION_DAYS` 기준으로 일 1회 자동 정리됩니다.
- **문서 감시**: `tools/doc_watch.py`는 백엔드·프론트엔드·운영 스크립트의 코드 변경을 로컬 검토 기준과 비교합니다. 문서 변경 여부를 별도로 기록하며, 관련 문서를 사람이 검토한 후 `python3 tools/doc_watch.py --ack`로 기준을 갱신합니다. 감시 상태는 문서의 의미나 정확성을 검증하지 않습니다.
- **프로덕션 단일 서빙**: `frontend/dist` 빌드 후 FastAPI가 포트 `8000`에서 API와 SPA를 함께 서빙하며, `APScheduler` 중복 실행 방지를 위해 `--workers 1`을 유지해야 합니다.
- **macOS 자동 실행**: 설치된 `local.toss.trader` LaunchAgent는 `scripts/run_launchd.sh`를 전경 실행하여 로그인 시 기동 및 비정상 종료 후 재시작하며, `start.sh`와 `stop.sh`가 에이전트를 관리합니다. 바탕화면 접근 권한이 없으면 기동되지 않습니다.

---

## 2. 절대 준수 안전 규칙 (Safety & Risk Guardrails)
1. **모의 운용 전용 범위 및 실거래 전환 선행 조건**: `Settings.ALLOW_LIVE_TRADING` 기본값은 `False`이며 `trading_mode` 기본값은 `paper`입니다. `ALLOW_LIVE_TRADING=False`인 동안 `TossBroker.place_order`와 `runtime_config` API/프리셋 경로는 실거래 전환 및 실주문을 구조적으로 차단합니다. 실거래 전환은 (a) 사용자의 명시적 승인, (b) `ALLOW_LIVE_TRADING=True` 환경변수 설정, (c) 토스증권 Open API 실계좌·키 및 호가/주문 스펙 검증, (d) 모의 운용·백테스트 검증 완료를 모두 충족한 경우에만 수행할 수 있습니다.
2. **일일 손실 한도 우회 금지**: `backend/app/strategy/risk.py`의 일일 누적 손실 `-5%` 서킷브레이커(DB 영속 Sticky 플래그 `AccountSnapshot.circuit_breaker_triggered` 포함) 및 종목당 손절(`-5%` 기본)/본절 보호(`+4.5%` 도달 시 `+0.6%` 하단)/트레일링 익절(`+7%`/`-2.5%`, 고점 수익률 `peak_pnl_pct` 기준 활성화) 로직을 임의로 비활성화하거나 우회하는 코드를 작성하지 마세요.
3. **모드 임의 전환 금지**: 사용자의 명시적 요청 없이 `trading_mode` 기본값을 `paper`에서 `live`로 변경하거나, 테스트 중 실전 주문을 발생시키지 마세요.
4. **시크릿 보호**: `backend/.env`, API Key/Secret, 텔레그램 토큰, DB 파일(`*.db`)을 코드에 하드코딩하거나 커밋하지 마세요.
5. **Python 3.9 호환성**: 백엔드 파일은 `from __future__ import annotations`를 유지하고, Pydantic/SQLAlchemy 런타임 타입에서는 `Optional[...]`, `List[...]`, `Dict[...]`를 사용하세요.
6. **운영 DB 보호 및 테스트 격리**: 테스트는 운영 DB(`backend/toss_trader.db`)를 직접 건드리지 말고 `backend/tests/conftest.py`의 `tmp_path` 기반 임시 파일 SQLite fixture(`async_engine`, `async_session_factory`, `db_session`) 및 전역 엔진 격리를 사용하세요. `database.py`는 `PYTEST_CURRENT_TEST` 환경에서 `toss_trader.db` 접근을 런타임 차단합니다. 운영 DB 백업 시에는 `scripts/backup_db.sh`(`sqlite3 .backup`)를 사용하세요.
7. **로컬 바인딩 및 인증 Fail-Closed**: `HOST` 기본값은 `127.0.0.1`이며, IPv4/IPv6 루프백(`127.0.0.0/8`, `::1`, `localhost`) 외의 비루프백 주소(`0.0.0.0`, `::`, 사설/외부 IP, 기타 호스트명)로 바인딩하거나 `uvicorn --host` 실행 인자에 비루프백 주소를 지정할 때 `DASHBOARD_AUTH_TOKEN`이 비어 있으면 기동이 차단됩니다. `DASHBOARD_AUTH_TOKEN` 설정 시 `/api/*`(Bearer)와 `/ws/live`(query `token` 또는 `Sec-WebSocket-Protocol`) 인증을 우회하지 말고, 설정/프리셋 입력은 `RuntimeConfigUpdateSchema`로 범위 검증을 유지하세요. (단, 앞단의 리버스 프록시/터널을 통한 간접 노출이나 Python 코드 내 `uvicorn.run(host=...)` 직접 호출은 백엔드가 인지할 수 없으므로 별도 프록시 인증·토큰 설정이 필요합니다.)

---

## 3. 문서 및 스킬 동기화 의무 (필수)
> **앞으로 이 프로젝트에서 어떠한 기능이 추가 · 수정 · 삭제되더라도, 코드 변경만으로 끝내지 말고 아래 문서를 반드시 함께 업데이트해야 합니다.**

1. **`AGENTS.md`**: 새로운 아키텍처 규칙, 안전장치, 금지 사항, 실행/검증 명령어가 생기거나 변경되면 즉시 반영합니다.
2. **`.agents/skills/*/SKILL.md`**: 전략·대시보드·API 연동 절차나 파일 경로가 바뀌면 해당 스킬의 체크리스트와 경로를 최신화합니다. 새로운 반복 작업 영역이 생기면 새 스킬 디렉토리를 추가합니다.
3. **`README.md`**: 새로운 환경변수(`.env.example`), 실행 방법, 주요 기능, 디렉토리 구조 변경 사항을 항상 최신 상태로 유지합니다.

---

## 4. 변경 후 필수 검증 명령어
- **백엔드 테스트**:
  ```bash
  cd backend && PYTHONPATH=. .venv/bin/pytest -v
  ```
- **프론트엔드 타입 체크 및 빌드**:
  ```bash
  cd frontend && npm run build
  ```
  *(로컬 npm 캐시 권한 문제 발생 시 `--cache /tmp/npm-cache` 사용)*
