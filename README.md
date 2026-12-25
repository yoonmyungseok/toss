# 토스증권 국내 주식 AI 자동매매 시스템

국내 정규장(`09:00 ~ 15:30 KST`)을 대상으로 **Gemini**를 활용한 스윙 및 뉴스/공시 기반 AI 자동매매 백엔드와 관제 대시보드입니다.

---

## 1. 주요 특징 및 아키텍처

- **운용 범위 (국내 주식 모의 운용 전용)**: 현재 시스템은 **국내 주식(`KOSPI`·`KOSDAQ`, 초기 자금 `100,000원` 기준)** 모의 스윙 운용(`TRADING_MODE=paper`, `ALLOW_LIVE_TRADING=False`) 전용으로 구성되어 있으며, 한국 정규장(`09:00~15:30 KST`)·휴장일을 준수합니다. (미국 시장은 운용하지 않으며 스캔 대상은 `KR`로 고정됩니다.)
- **실주문 구조적 차단 및 실거래 전환 선행 조건**: `ALLOW_LIVE_TRADING=False` 기본값 하에 `PaperBroker`, `TossBroker.place_order`/`reconcile_live_orders`, `runtime_config` API/프리셋 경로에서 실주문·실거래 동기화 API 호출 및 `live` 모드 전환을 구조적으로 차단합니다. 실거래 체결 동기화는 토스증권 Open API(v1.2.32)의 `GET /api/v1/orders?status=OPEN|CLOSED` 페이지네이션 및 `execution` 누적 증분 반영 계약을 따르며, 공식 `Order` 스키마에 `clientOrderId`가 없으므로 응답 유실(`UNKNOWN`/`SUBMITTING`) 시 추정 매칭이나 자동 재주문 없이 운영자 확인 전 신규 매수를 차단합니다. 실거래 전환을 위해서는 (1) 사용자 명시적 승인, (2) `ALLOW_LIVE_TRADING=true` 설정, (3) 토스증권 Open API 실계좌·키 및 호가/주문 스펙 검증, (4) 모의 운용·백테스트 검증 완료가 선행되어야 합니다.
- **정량 스윙 + Gemini 설명 분리**: 종목 순위·매매·수량은 정량 탐색기(`screener.py`)와 리스크 엔진(`risk.py`)이 결정하며, Gemini는 선정 후보에 대한 초보자용 한국어 설명(선정 이유·위험 요인·뉴스/공시 출처·정보 부족 사항)만 담당합니다.
- **탐색 범위와 호출 제한**: 토스 종목 목록은 성공한 결과만 최대 1시간 캐시하며 코스피·코스닥을 교차해 30분 구간마다 최대 12개씩 순환 평가합니다. 거래대금 순위가 아니고 전체 시장을 한 번에 확인하지 않습니다. 종목별 요청 간격을 두지만 호출 제한이 완전히 없어지는 것은 아닙니다. 캐시 중 종목 상태 변경은 목록에 즉시 반영되지 않으므로 별도 거래정지·기업행위 검증이 중요합니다.
- **API 사용량 표시**: 토스증권과 Gemini 사용량 카드를 같은 너비로 나란히 표시합니다. Gemini 모델별 일일 한도는 Flash 20회, Flash Lite 500회로 표시합니다. 대시보드 호출 기록은 한국 시간 기준 앱 기록이며, 태평양 시간 기준으로 초기화되는 구글 콘솔 사용량과 다를 수 있습니다.
- **보유 종목 최근 검사**: 손절 검사 시각을 접속 기기의 시간대와 관계없이 한국 시간으로 표시합니다. 시세 오류 등으로 검사가 보류된 경우에도 시도 시각이 표시됩니다.
- **AI 보고서 작성 시각**: 보고서 목록과 상세 화면에 한국 시간으로 표시합니다.
- **일일 보고서**: Gemini 실패 시 실패 사유를 시스템 로그에 기록하고 기본 양식으로 저장합니다. 모델별 HTTP 시도 시간과 상태는 `logs/trader.log`에서 확인하며, 전체 시간 초과에는 마지막 모델 오류와 전체 경과 시간을 함께 기록합니다. 요청 본문과 인증 키는 기록하지 않습니다.
- **보고서 형식**: 일일 보고서와 종목 보고서는 프로그램이 제목과 항목 순서를 고정하고 AI는 항목별 내용만 작성합니다. AI 실패 시에도 같은 목차를 유지하며 미확인으로 표시합니다. 기존에 저장한 보고서는 변경하지 않습니다.
- **보고서 모델 우선순위**: 실제 보고서 생성에 성공한 `gemini-3.5-flash-lite`를 기본으로 먼저 사용합니다. 실행 중 다른 모델이 성공하면 다음 보고서부터 그 모델을 우선하며 실패·쿨다운·사용량 제한 시 기존 대체 모델을 시도합니다. 최근 성공 모델은 프로세스 재시작 시 초기화됩니다.
- **조사 및 설계 문서**: [docs/TOSS_API_SURVEY.md](docs/TOSS_API_SURVEY.md), [docs/DESIGN_AND_PLAN.md](docs/DESIGN_AND_PLAN.md)
- **모의/실전 통합 파이프라인**: `PaperBroker`(모의투자)와 `TossBroker`(토스증권 Open API 실전투자)가 동일한 전략·AI·리스크 엔진을 공유합니다.
- **2단계 AI 역할 분담 (`requests` 기반 하이브리드 클라이언트)**:
  - **Gemini**: 정량 스윙 전략이 선정한 후보의 초보자용 한국어 설명(`explain_candidate`), 시황 요약 및 보고서 생성 (종목 순위·주문·수량은 결정하지 않으며, 실패 시 `'미확인'` 기록 후 정량 규칙으로만 진행)
- **리스크 관리 (Safety Guard)**:
  - 일일 누적 손실 **`-5%`** 도달 시 당일 신규 매수 전면 중단 (DB 영속 Sticky Circuit Breaker)
  - 종목당 손절 **`-5%`** 고정 손절 / 본절 보호(고점 **`+4.5%`** 도달 시 하단 **`+0.6%`** 보호) / 트레일링 익절(고점 **`+7%`** 활성화 → 고점 대비 **`-2.5%`** 하락 시 익절)
  - 기업행위·거래정지 가드(`_inspect_corporate_action_guard`, `inspect_recent_disclosures`): OpenDART 분할·합병·감자·상장폐지 공시 및 `trading_suspended` 감지 시 신규 매수 차단 및 자동 손절 보류(미설정·조회 실패·매핑 누락·수집 범위 초과 상태 및 제목 기반 점검 한계 구분 표시)
  - 대기 주문 안전장치 재검증(`reconcile_pending_orders`, `PENDING_ORDER_POLICY`): `PENDING`·`PARTIAL` 주문 체결 직전 매수 중지·보유 종목 실시간 평가액 기반 일일 손실 한도(Sticky 서킷브레이커)·`BEGIN IMMEDIATE` 경계 내 다중 대기 매수 보유 슬롯 제한·시장 시간·시세 신선도·거래정지·기업행위를 재평가해 유지/보류/취소
  - 일봉·시세 품질 검증(`validate_and_normalize_daily_candles`, `validate_quote_freshness`) 및 체결 시점 분리: 장중 미확정 일봉 제외·최신성 검증, 시세 조회 시각(`fetched_at`)과 원본 시장 발생 시각(`quote_timestamp`)·비실시간 일봉 종가 폴백(`is_realtime=False`) 분리 검증, 장외 자동/긴급 매도 `PENDING` 보류 적용
  - 당일 시작 자산이 아직 준비되지 않은 첫 대기 매수는 보류 후 재평가한다. 미래 시각과 의미가 검증되지 않은 토스 시세 시각 필드(`unverified:toss:*`)는 체결 근거로 사용할 수 없으며, 네이버 금융 `localTradedAt`은 명시적 시간대 포함 ISO 8601 포맷으로 파싱되는 경우에만 원본 시각으로 인정한다.
  - DART 미설정·오류·수집 누락은 기업행위 미확인으로 기록하지만 기존 규칙에 따라 그 사실만으로 주문을 차단하지 않는다. 공시 제목 검색은 원장 정합성을 증명하지 않는다.
  - `ExecutionCoordinator`(`asyncio.Lock`) 실행 직렬화, 개별 종목 `stale_quote_seconds` 검증, `idempotency_key` 기반 중복 체결 방지
- **로컬 바인딩 및 인증 Fail-Closed**: `HOST=127.0.0.1` 기본 바인딩, 비루프백 인터페이스(`0.0.0.0`, `::`, 특정 외부/사설 IP, `localhost` 외 호스트명)로 `HOST` 또는 `uvicorn --host` 실행 인자를 지정할 때 `DASHBOARD_AUTH_TOKEN` 미설정이면 기동 차단(Bearer `/api/*` 및 `/ws/live` 보호; 리버스 프록시/터널 경유 노출은 별도 토큰 설정 필요)
- **텔레그램 실시간 알림**: 체결, 손절/트레일링 익절, 일일 한도 차단, 긴급 매도 알림 전송

---

## 2. 프로젝트 구조

```text
toss/
├── AGENTS.md                    # 에이전트 상시 규칙 및 문서 동기화 원칙
├── .agents/skills/              # 작업별 온디맨드 스킬 (전략수정, 대시보드, 토스API)
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI 앱, APScheduler 정규장 스케줄, WebSocket
│   │   ├── config.py            # 환경변수 설정
│   │   ├── logging_config.py    # 일별 로테이션 파일 로거, uvicorn 통합, 노이즈 필터
│   │   ├── database.py          # SQLite WAL 비동기 DB 연결 및 레거시 스키마 마이그레이션
│   │   ├── models/              # 주문, 포지션, 판단기록, 텔레메트리, 보고서 ORM
│   │   ├── brokers/             # PaperBroker(모의, 멱등성·대기주문 재조정), TossBroker(실전/읽기전용)
│   │   ├── ai/                  # requests 기반 Gemini(Fail-Closed) 클라이언트, 텔레메트리, AIRouter
│   │   ├── services/            # 런타임 설정/스키마 검증(runtime_config), 민감정보 마스킹(security)
│   │   ├── strategy/            # 지표, 리스크 가드, 실행 코디네이터, 시장일정, 탐색기, 매매 엔진, 백테스트
│   │   ├── collectors/          # 시세/뉴스 수집(market_data), OpenDART 공시 수집(opendart)
│   │   ├── notifications/       # 텔레그램 알림
│   │   └── api/                 # 대시보드 REST API 라우터
│   ├── tests/                   # 단위·통합·동시성 테스트 (conftest, test_core, test_ai_providers, test_api_auth_and_validation, test_coordinator_and_schedule, test_corporate_action_guard, test_db_fixture_smoke, test_db_migration, test_integrations, test_ledger_and_circuit_breaker, test_paper_safety_and_quality, test_safety_and_swing)
│   ├── requirements.txt
│   └── .env.example
├── docs/
│   ├── DESIGN_AND_PLAN.md       # 설계 원칙 및 구현 계획
│   └── TOSS_API_SURVEY.md       # 토스증권 Open API 조사 기록
├── scripts/
│   └── backup_db.sh             # sqlite3 .backup 기반 운영 DB 타임스탬프 백업 스크립트
└── frontend/
    ├── src/
    │   ├── App.tsx              # 모드 전환 헤더 및 4개 관제 탭
    │   ├── api/client.ts        # 백엔드 API 클라이언트 (Bearer 토큰 지원)
    │   ├── types/api.ts         # 대시보드 TypeScript API 타입 정의
    │   └── components/          # 실시간 관제, 원격제어·설정, 전략분석·백테스트, 보고서, 긴급매도 모달, 텔레메트리 패널
    └── package.json
```

---

## 3. 설치 및 실행 방법

### 3.1 환경변수 설정
```bash
cd backend
cp .env.example .env
```
`backend/.env` 파일에 아래 값을 입력합니다.
- `TRADING_MODE`, `ALLOW_LIVE_TRADING`: 운용 모드 및 실거래 허용 플래그 (기본 `paper`, `false` — `false`일 때 실주문 API 구조적 차단)
- `INITIAL_CAPITAL_KRW`: 모의 운용 초기 원화 자금 (기본 `100000`)
- `TOSS_API_KEY`, `TOSS_API_SECRET`, `TOSS_API_BASE_URL`, `TOSS_WS_URL`: 토스증권 Open API OAuth2 Client Credentials 키 및 엔드포인트
- `GEMINI_API_KEY`, `GEMINI_MODEL`: Gemini AI API 키 및 모델명 (기본 `gemini-3.5-flash-lite`)
- `DART_API_KEY`: OpenDART 공시 조회 API 키 (선택, 설정 시 종목별 최근 공시를 설명·기업행위 가드·리포트에 자동 반영)
- `AI_TELEMETRY_DIR`: 일일 AI 텔레메트리 JSON 저장 경로
- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`: 텔레그램 알림용 (선택)
- `DATABASE_URL`, `HOST`, `PORT`, `DASHBOARD_AUTH_TOKEN`, `CORS_ORIGINS`: SQLite 경로, 서버 바인딩 호스트(기본 `127.0.0.1` 로컬 전용, 포트 `8000`) 및 원격 제어용 Bearer 인증 토큰 (`HOST=0.0.0.0` 설정 시 `DASHBOARD_AUTH_TOKEN`이 비어 있으면 기동 차단 — Fail-Closed, `/api/*` 및 `/ws/live` 보호)
- `LOG_DIR`, `LOG_LEVEL`, `LOG_BACKUP_DAYS`, `LOG_TO_CONSOLE`, `SYSTEM_LOG_RETENTION_DAYS`: 일별 로테이션 파일 로그(`logs/trader.log`, 기본 30일 보관) 및 DB `SystemLog` 보관 주기(기본 90일) 설정

### 3.2 프로덕션 모드 실행 (Mac mini 상시 구동 권장)
프론트엔드를 정적 번들로 빌드한 뒤, FastAPI 서버가 백엔드 API와 대시보드(`frontend/dist`)를 단일 포트(`8000`)에서 백그라운드로 서빙합니다.

```bash
chmod +x start.sh stop.sh restart.sh

# 시작 (프론트엔드 빌드 + 백엔드 백그라운드 실행)
./start.sh

# 종료
./stop.sh

# 재시작 (프론트엔드 재빌드 생략 시: ./restart.sh --no-build)
./restart.sh
```
- **대시보드 접속**: `http://localhost:8000` (먼저 **모의투자(Paper)** 모드에서 검증 권장)
- **로그 확인**: `LOG_DIR` 설정 시 해당 디렉터리의 `trader.log`, 미설정 시 `logs/trader.log`를 확인합니다.
- *(참고: `APScheduler` 중복 실행을 막기 위해 `start.sh`는 `--workers 1`을 유지합니다.)*
- macOS 사용자 LaunchAgent `local.toss.trader`가 설치된 경우 로그인 시 자동 기동하고 비정상 종료 시 재시도합니다. `./stop.sh`는 해당 에이전트를 내리고, `./start.sh`는 다시 등록합니다. 현재 설치 설정은 바탕화면 접근이 허용된 `/opt/homebrew/bin/python3.11`을 통해 실행되므로 해당 경로나 macOS 접근 권한이 바뀌면 재설정이 필요합니다. LaunchAgent 기동 오류는 `/tmp/toss-trader-launchd.log`에서 확인합니다.

### 3.3 개발(Dev) 모드 실행 (코드 수정 시)
```bash
# 터미널 1: 백엔드 (Hot Reload, 기본 로컬 전용)
cd backend && .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

# 터미널 2: 프론트엔드 (Vite Dev Server - http://localhost:5173)
cd frontend && npm run dev
```

---

## 4. 테스트 및 빌드 검증

```bash
# 백엔드 단위/통합 테스트 (`tmp_path` 임시 파일 SQLite fixture 포함)
cd backend && PYTHONPATH=. .venv/bin/pytest -v

# 운영 DB 안전 백업 (`sqlite3 .backup` -> backups/toss_trader_YYYYMMDD_HHMMSS.db)
./scripts/backup_db.sh

# 프론트엔드 타입 체크 및 프로덕션 빌드
cd frontend && npm run build
```

---

## 5. 유지보수 및 확장 가이드
- 본 프로젝트는 `AGENTS.md`와 `.agents/skills/*/SKILL.md`를 통해 에이전트 작업 규칙을 관리합니다.
- 기능을 **추가 · 수정 · 삭제**할 때는 관련 코드뿐만 아니라 `AGENTS.md`, 해당 `SKILL.md`, 그리고 이 `README.md`를 함께 최신화해야 합니다.
- **문서 감시**: `tools/doc_watch.py`는 `backend/app`, `frontend/src`, `scripts`, `tools`, 시작·종료 스크립트의 소스 변경을 마지막 검토 기준과 비교합니다. 문서도 함께 바뀌었는지 표시하지만, 코드가 바뀌면 문서를 수정했더라도 사람이 검토를 완료할 때까지 `검토 필요` 상태를 유지합니다. `README.md`, `AGENTS.md`, `docs/**/*.md`, `.agents/skills/**/*.md`를 기록합니다. 검토 후 `python3 tools/doc_watch.py --ack`로 기준을 갱신하고 `.doc-watch-status.json`에서 상태·파일 목록·알림 오류를 확인합니다. 기준 파일은 로컬 전용이며 `--ack`는 문서의 정확성을 자동 증명하지 않습니다.
- macOS에서 기존 `local.toss.documentation-watch` LaunchAgent가 설치돼 있다면 로그인된 Mac에서 60초마다 감시하고 상태가 `검토 필요`로 바뀔 때 알림을 요청합니다. 알림 허용 여부 및 화면 표시는 macOS 설정에 좌우되며, Mac이 꺼져 있거나 로그아웃한 동안은 감시하지 않습니다. 실행 기록은 `.doc-watch.log`에서 확인합니다.
