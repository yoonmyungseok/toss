---
name: add-dashboard-widget
description: >-
  관제 대시보드(React + Vite)에 새로운 패널, 차트, 원격 제어 버튼 또는 탭을
  추가·수정·삭제할 때 따르는 프로젝트 전용 절차입니다.
---

# 대시보드 UI 및 API 추가/수정 절차

## 1. 수정 대상 파일 확인
- **백엔드 API 및 인증/검증**: `backend/app/api/routes.py` (`/api/dashboard/overview` 등 REST 엔드포인트, Bearer 토큰 인증), `backend/app/main.py` (`/ws/live` WebSocket 인증 및 SPA 정적 서빙), `backend/app/services/runtime_config.py` (`RuntimeConfigUpdateSchema`)
- **프론트엔드 API 클라이언트 및 타입**: `frontend/src/api/client.ts`, `frontend/src/types/api.ts`
- **탭 컴포넌트**:
  - 실시간 관제: `frontend/src/components/LiveMonitorTab.tsx`
  - 원격 제어 · 설정: `frontend/src/components/ControlAndSettingsTab.tsx`
  - 전략 분석 · 백테스트: `frontend/src/components/AnalyticsAndBacktestTab.tsx`
  - AI 보고서: `frontend/src/components/ReportsTab.tsx`
- **공용 모달/위젯**: `frontend/src/components/EmergencySellModal.tsx`, `frontend/src/components/LinkBrokerOrderModal.tsx`, `frontend/src/components/TelemetryMonitoringPanel.tsx`
- **최상위 라우팅/헤더**: `frontend/src/App.tsx`

## 2. 구현 체크리스트
1. 위험한 조작(긴급 매도, 실전 모드 전환 등)에는 반드시 대상 모드(`paper` / `live`) 표시와 확인 절차를 포함하며, `ALLOW_LIVE_TRADING=False` 상태에서는 실전 모드 전환이 구조적으로 차단됨을 명확히 안내합니다.
2. `paper`와 `live` 모드 전환 시 선택된 모드의 데이터가 정확히 조회되도록 `mode` 파라미터를 전달합니다.
3. `DASHBOARD_AUTH_TOKEN` 설정 시 REST(`/api/*` Bearer) 및 WebSocket(`/ws/live` query/subprotocol) 인증이 정상 동작하는지 확인합니다.
4. UI 텍스트는 한국어 관제 대시보드 톤을 유지하고 다크 테마(`slate-950` / `slate-900`)와 일관되게 작성합니다.

## 3. 검증 및 문서 동기화
1. `cd frontend && npm run build` 실행 (`tsc -b` 타입 오류 및 Vite 빌드 확인)
2. 백엔드 API 스키마/인증 변경 시 `cd backend && PYTHONPATH=. .venv/bin/pytest tests/test_api_auth_and_validation.py -v` 포함 전체 테스트 실행
3. 새 탭이나 주요 기능이 추가/삭제되었다면 `README.md`, `AGENTS.md`, 본 `SKILL.md`의 파일 목록을 업데이트합니다.
