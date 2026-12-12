# 토스증권 공식 Open API 조사 결과 및 데이터 한계

- **조사 기준일**: 2026-12-12
- **공식 문서 출처**:
  - OpenAPI 3.0 명세 (`v1.2.32`, 40개 엔드포인트): `https://openapi.tossinvest.com/openapi-docs/latest/openapi.json`
  - 개요 및 Rate Limit 가이드: `https://openapi.tossinvest.com/openapi-docs/overview.md`
  - 자주 묻는 질문(FAQ): `https://openapi.tossinvest.com/openapi-docs/faq.md`
  - LLM용 안내: `https://developers.tossinvest.com/llms.txt`

---

## 1. 항목별 지원 여부 구분 (지원 / 미지원 / 미확인)

| 조사 항목 | 상태 | 공식 문서 기준 세부 내용 |
|---|---|---|
| **1. 국내·미국 주식 종목 목록과 상품 유형 조회** | **지원** | `GET /api/v1/stocks/all` 지원. `market` (`KOSPI`, `KOSDAQ`, `NYSE`, `NASDAQ`, `AMEX`, `KR_ETC`, `US_ETC`), `status` (`SCHEDULED`, `ACTIVE`, `DELISTED`), `securityType` (`STOCK`, `FOREIGN_STOCK`, `DEPOSITARY_RECEIPT`, `INFRASTRUCTURE_FUND`, `REIT`, `ETF`, `FOREIGN_ETF`, `ETN`, `STOCK_WARRANTS`), `commonShare` (`boolean`) 필터 제공. 단, 토스증권에서 거래 가능한 종목만 반환됨. |
| **2. 시세, 일봉, 호가, 거래 가능 상태, 환율 조회** | **지원** (일부 제한) | - 현재가: `GET /api/v1/prices` (다건 조회 가능, 단 전일 기준가·등락률은 `GET /api/v1/rankings`에만 포함)<br>- 일봉/분봉: `GET /api/v1/candles` (`1m`, `1d`)<br>- 호가: `GET /api/v1/orderbook` (국내 KRX+NXT 통합 호가, 미국은 일부 거래소 기준이며 NBBO 아님)<br>- 거래 가능 상태·거래정지: `GET /api/v1/stocks` (`krxTradingSuspended`, `nxtTradingSuspended`, `status`) 및 `GET /api/v1/stocks/{symbol}/warnings` (정리매매, 과열, 투자경고/위험, VI)<br>- 환율: `GET /api/v1/exchange-rate` (KRW↔USD)<br>- 장 운영 정보/휴장일: `GET /api/v1/market-calendar/KR`, `GET /api/v1/market-calendar/US` |
| **3. 캔들 조회 기간, 수정주가, 페이지네이션과 호출 제한** | **지원** | - `1m`: 국내 2022-11-23 이후, 미국 2021-12-01 이후<br>- `1d`: 기간 제한 없음<br>- 페이지네이션: 1회 최대 200개, `before` 커서 역순 페이지네이션 (`nextBefore`)<br>- 수정주가(`adjusted`): 국내는 기준가가 직전 정규장 종가와 다르면 적용, 미국은 5% 초과 차이 시에만 적용(5% 이하 현금배당·분배락 미반영). 제공 시작 이전 과거 구간은 `adjusted=false`여도 수정주가만 보유.<br>- 호출 제한(Rate Limit): 그룹별 초당 제한(`STOCK_ALL` 1/s, `MARKET_INFO` 3/s, `STOCK` 5/s, `MARKET_DATA` 15/s, `MARKET_DATA_CHART` 20/s), 응답 헤더 `X-RateLimit-*` 및 429 `Retry-After` 제공. |
| **4. API 인증, 토큰 재발급, 허용 IP와 WebSocket 제약** | **지원** | - 인증: `POST /oauth2/token` (OAuth 2.0 Client Credentials Grant)<br>- **토큰 제약**: 클라이언트당 유효한 액세스 토큰은 **1개**만 유지됨. 재발급 시 직전 토큰은 즉시 `401 token-revoked`로 무효화됨.<br>- **허용 IP**: WTS 설정에서 등록한 고정 IP에서만 REST 및 WebSocket 호출 가능 (미등록 IP는 `403 ip-not-allowed`).<br>- **WebSocket** (`wss://openapi-ws.tossinvest.com/ws/v1`): 계정당 동시 연결 최대 2개, 연결당 구독 100건, 선언 5회/초, 180초 무수신 시 종료(60초 `PING` 권장), `trade`/`orderbook` 채널은 LOSSY(지연 시 프레임 유실 가능). |
| **5. 공식 모의투자 또는 테스트 환경 제공 여부** | **미지원** | 공식 문서(`overview.md`, `faq.md`, `openapi.json`)상 별도의 모의투자(Paper) 서버나 샌드박스 환경이 제공되지 않음. 단일 프로덕션 엔드포인트(`https://openapi.tossinvest.com`)만 존재하므로, 모의 운용 시 실주문 엔드포인트를 코드/구조적으로 완전히 차단하고 자체 모의 원장으로 체결을 시뮬레이션해야 함. |
| **6. 뉴스·공시와 과거 시점 종목 목록의 제공 범위** | **미지원** | - **뉴스·공시 API**: 토스증권 Open API는 뉴스 및 공시 조회 엔드포인트를 제공하지 않음.<br>- **과거 시점 종목 목록(Point-in-time universe) 및 과거 거래정지 이력**: 제공하지 않음.<br>- **상장폐지 종목 과거 시세**: 조회 불가 (`404 stock-not-found`). |

---

## 2. 대체 데이터 소스 및 기능 제한 사항

1. **국내 기업 공시 대체 소스**:
   - **출처**: 금융감독원 OpenDART 전자공시 API (`https://opendart.fss.or.kr/api/`)
   - **이용 조건**: `DART_API_KEY` 환경변수 설정 시 사용, 비상업적/개인 조회 한도 준수.
   - **갱신 시각**: 공시 접수일 기준 수집 및 `fetched_at` 기록. 미설정 시 공시 없이 전략은 정상 동작하며 분석에서 "공시 미연동(정보 부족)"으로 표시.
2. **국내 시황/뉴스 및 토스 API 미연동 시 시세 폴백**:
   - **출처**: 네이버 금융 공개 웹/모바일 JSON 및 XML 차트 (`m.stock.naver.com`, `fchart.stock.naver.com`)
   - **이용 조건**: 공개 웹 데이터로 실시간 보장이나 SLA가 없으며, 토스증권 Open API 키가 설정된 경우 토스 공식 API를 우선 사용.
   - **갱신 시각**: 수집 시점 UTC/KST 타임스탬프를 모든 응답에 기록.
3. **미국 뉴스·공시 및 과거 상장폐지 종목**:
   - **제한 사항**: 미국 공시(SEC EDGAR 등) 및 미국 개별 종목 뉴스는 현재 파이프라인에 미연동 상태이며, 추정이나 가상 데이터로 채우지 않고 **"미국 공시/뉴스 미연동 — 정보 부족"**으로 명시.
   - **백테스트 생존자 편향**: 토스증권 Open API가 과거 시점 상장 종목 목록과 상장폐지 종목 과거 시세를 제공하지 않으므로, 현재 상장 종목 기준 백테스트에는 **생존자 편향(Survivorship Bias)**이 존재함을 대시보드와 보고서에 반드시 명시.
4. **미국 시세 및 수정주가 한계**:
   - 미국 호가·체결·캔들은 일부 미국 거래소 기준(NBBO 아님)이며, 일봉 종가는 정규장 공식 종가이나 거래량에는 시간외 체결이 포함될 수 있음.
   - 미국 수정주가는 5% 초과 기업행위만 반영되므로 5% 이하 배당락은 반영되지 않음.
