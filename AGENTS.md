# Toss Securities AI Auto-Trading — Project Rules (`AGENTS.md`)

이 문서는 본 프로젝트(`/Users/yoonms5319/Desktop/AI/toss`)에서 기능을 **추가 · 수정 · 삭제**할 때 에이전트가 반드시 준수해야 하는 상시 규칙입니다.

---

## 1. 핵심 아키텍처 및 역할 분담
- **브로커 추상화**: 모든 주문·잔고·시세 로직은 `backend/app/brokers/base.py`의 `BrokerInterface`를 통해 `PaperBroker`(모의투자, KRW/USD 분리 원장·부분체결·`idempotency_key` 멱등성·체결 직전 대기 주문 안전장치 재검증 `reconcile_pending_orders` 및 `PENDING_ORDER_POLICY` — `BEGIN IMMEDIATE` 경계 내 실시간 보유 평가액 기반 서킷브레이커 Sticky 영속화·슬롯/현금 일관 검증)와 `TossBroker`(토스증권 Open API, OAuth 2.0 Client Credentials + `/api/v1/*`)가 동일한 파이프라인을 공유해야 합니다.
- **공시·시황 데이터**: `backend/app/collectors/opendart.py`는 `DART_API_KEY`가 설정된 경우에만 최근 공시를 수집해 전략/리포트 컨텍스트에 합류시키며(`inspect_recent_disclosures`로 미설정·오류·매핑 누락·범위 초과·공시 없음을 구분), 미설정·오류 시 매매 파이프라인을 차단하지 않습니다(미확인 사유 및 사용자 조치는 `SystemLog`와 대시보드에 기록). 단, 분할·합병·감자·상장폐지 등 기업행위 공시 또는 `trading_suspended` 감지 시 `_inspect_corporate_action_guard`가 신규 매수 차단 및 자동 손절 보류를 수행합니다.
- **일봉 품질 및 모의 체결 정합성**: `backend/app/strategy/indicators.py`의 `validate_and_normalize_daily_candles`가 날짜·정렬·중복·장중 미확정 봉·최신성을 검증하며, `QuoteData` 및 `risk.py`의 `validate_quote_freshness`가 시세 조회 시각(`fetched_at`)과 원본 시장 발생 시각(`quote_timestamp`)·실시간성(`is_realtime`)을 분리 검증해 일봉 종가 폴백이나 원본 시각 미확인 시세가 실시간 시세로 판정되지 않도록 차단·보류합니다. `engine.py`는 후보 선정용 일봉 종가와 실제 모의 체결 기준 시세(`quote.price`)를 분리하고 장 외 시간 자동 청산·긴급 매도는 `PENDING`으로 보류합니다.
- **AI 역할 분담** (`requests` 기반 경량 REST 클라이언트, 공식 SDK 미사용):
  - **Gemini**: 정량 스윙 전략(`screener.py`, `risk.py`)이 확정한 후보에 대한 초보자용 한국어 설명·시황 요약 및 의사결정 보조 (**Fail-Closed** — 쿼터 95% 안전선·PT 자정 리셋·쿨다운 가드 적용, 실패 시 신규 진입 차단 또는 `"미확인"` 기록)
  - **Ollama (`qwen3.5:9b`)**: 매매 크리티컬 패스에서 완전 분리(Read-Only Observer) — 전역 `threading.Lock` 직렬화, `/api/tags` 60s TTL 캐시, `<think>` 제거, `num_ctx` 제한 적용 하에 백그라운드 요약 및 최종 보고서 폴백 전담
- **실행 직렬화 및 시장 일정**: `backend/app/strategy/coordinator.py`의 `ExecutionCoordinator`(`asyncio.Lock`)가 APScheduler 잡(`main.py`)과 수동 제어 엔드포인트(`routes.py`)의 `run_scan_and_trade`, `monitor_positions`, `emergency_liquidate_all`을 직렬화합니다. `risk.py`와 `market_hours.py`는 `get_market_session_status` 및 일일 1회 캐시된 `TossBroker.get_market_calendar`를 공유합니다.
- **DB 스키마 마이그레이션 및 멱등성**: `backend/app/database.py`의 `init_db()`는 레거시 SQLite 스키마 컬럼(`circuit_breaker_triggered`, `idempotency_key` 등) 자동 마이그레이션과 `(mode, idempotency_key)` 부분 유니크 인덱스(`uq_order_journals_mode_idempotency`)를 보장합니다.
- **대기 매수와 시세 검증**: 당일 시작 자산이 없을 때 첫 대기 매수는 보류하고 다음 실행에서 손익을 재평가합니다. 미래 시각과 원본 의미가 검증되지 않은 토스·네이버 시각 필드는 체결에 사용하지 않습니다. 공급자 계약 검증 전에는 모의 체결과 자동 청산이 보류될 수 있습니다.
- **실행 환경**: Mac mini 로컬 상시 구동 (Python 3.9.6 `FastAPI` + `SQLite WAL` / `React + Vite` TypeScript)
- **로깅 및 보관 정책**: `backend/app/logging_config.py`가 `logs/trader.log` 일별 로테이션(`TimedRotatingFileHandler`), `uvicorn` 타임스탬프 통합, 노이즈 필터(`/assets/*`, `/health`, `httpx`)를 담당하며, `log_system()`은 파일 로깅·민감정보 마스킹 후 DB 커밋을 수행합니다. `SystemLog`는 `SYSTEM_LOG_RETENTION_DAYS` 기준으로 일 1회 자동 정리됩니다.
- **프로덕션 단일 서빙**: `frontend/dist` 빌드 후 FastAPI가 포트 `8000`에서 API와 SPA를 함께 서빙하며, `APScheduler` 중복 실행 방지를 위해 `--workers 1`을 유지해야 합니다.

---

## 2. 절대 준수 안전 규칙 (Safety & Risk Guardrails)
1. **모의 운용 전용 범위 및 실거래 전환 선행 조건**: `Settings.ALLOW_LIVE_TRADING` 기본값은 `False`이며 `trading_mode` 기본값은 `paper`입니다. `ALLOW_LIVE_TRADING=False`인 동안 `TossBroker.place_order`와 `runtime_config` API/프리셋 경로는 실거래 전환 및 실주문을 구조적으로 차단합니다. 실거래 전환은 (a) 사용자의 명시적 승인, (b) `ALLOW_LIVE_TRADING=True` 환경변수 설정, (c) 토스증권 Open API 실계좌·키 및 호가/주문 스펙 검증, (d) 모의 운용·백테스트 검증 완료를 모두 충족한 경우에만 수행할 수 있습니다.
2. **일일 손실 한도 우회 금지**: `backend/app/strategy/risk.py`의 일일 누적 손실 `-5%` 서킷브레이커(DB 영속 Sticky 플래그 `AccountSnapshot.circuit_breaker_triggered` 포함) 및 종목당 손절(`-5%` 기본)/트레일링 익절(`+7%`/`-2.5%`) 로직을 임의로 비활성화하거나 우회하는 코드를 작성하지 마세요.
3. **모드 임의 전환 금지**: 사용자의 명시적 요청 없이 `trading_mode` 기본값을 `paper`에서 `live`로 변경하거나, 테스트 중 실전 주문을 발생시키지 마세요.
4. **시크릿 보호**: `backend/.env`, API Key/Secret, 텔레그램 토큰, DB 파일(`*.db`)을 코드에 하드코딩하거나 커밋하지 마세요.
5. **Python 3.9 호환성**: 백엔드 파일은 `from __future__ import annotations`를 유지하고, Pydantic/SQLAlchemy 런타임 타입에서는 `Optional[...]`, `List[...]`, `Dict[...]`를 사용하세요.
6. **운영 DB 보호 및 테스트 격리**: 테스트는 운영 DB(`backend/toss_trader.db`)를 직접 건드리지 말고 `backend/tests/conftest.py`의 `tmp_path` 기반 임시 파일 SQLite fixture(`async_engine`, `async_session_factory`, `db_session`)를 사용하세요. 운영 DB 백업 시에는 `scripts/backup_db.sh`(`sqlite3 .backup`)를 사용하세요.
7. **로컬 바인딩 및 인증 Fail-Closed**: `HOST` 기본값은 `127.0.0.1`이며, `HOST=0.0.0.0` 외부 노출 시 `DASHBOARD_AUTH_TOKEN`이 비어 있으면 기동이 차단됩니다. `DASHBOARD_AUTH_TOKEN` 설정 시 `/api/*`(Bearer)와 `/ws/live`(query `token` 또는 `Sec-WebSocket-Protocol`) 인증을 우회하지 말고, 설정/프리셋 입력은 `RuntimeConfigUpdateSchema`로 범위 검증을 유지하세요.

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
