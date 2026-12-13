#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$ROOT_DIR/.toss_trader.pid"
LOG_DIR="$ROOT_DIR/logs"
LOG_FILE="$LOG_DIR/trader.log"
BOOT_LOG_FILE="$LOG_DIR/boot.log"

mkdir -p "$LOG_DIR"

if [[ -f "$PID_FILE" ]]; then
  OLD_PID="$(cat "$PID_FILE")"
  if kill -0 "$OLD_PID" 2>/dev/null; then
    echo "⚠️  이미 실행 중입니다 (PID: $OLD_PID). 재시작하려면 ./restart.sh 를 사용하세요."
    exit 0
  else
    rm -f "$PID_FILE"
  fi
fi

if [[ "${1:-}" != "--no-build" ]]; then
  echo "▶ 프론트엔드 프로덕션 빌드 중..."
  cd "$ROOT_DIR/frontend"
  npm run build
fi

echo "▶ 백엔드 + 대시보드 프로덕션 서버 백그라운드 기동 중..."
cd "$ROOT_DIR/backend"
HOST_ENV="$(printenv HOST 2>/dev/null || true)"
PORT_ENV="$(printenv PORT 2>/dev/null || true)"
BIND_HOST="${HOST_ENV:-}"
BIND_PORT="${PORT_ENV:-}"
if [[ -z "$BIND_HOST" && -f "$ROOT_DIR/backend/.env" ]]; then
  BIND_HOST="$(grep -E '^HOST=' "$ROOT_DIR/backend/.env" | tail -n 1 | cut -d'=' -f2- | tr -d '[:space:]"'\''' || true)"
fi
if [[ -z "$BIND_PORT" && -f "$ROOT_DIR/backend/.env" ]]; then
  BIND_PORT="$(grep -E '^PORT=' "$ROOT_DIR/backend/.env" | tail -n 1 | cut -d'=' -f2- | tr -d '[:space:]"'\''' || true)"
fi
BIND_HOST="${BIND_HOST:-127.0.0.1}"
BIND_PORT="${BIND_PORT:-8000}"
LOG_TO_CONSOLE=false nohup .venv/bin/uvicorn app.main:app --host "$BIND_HOST" --port "$BIND_PORT" --workers 1 >> "$BOOT_LOG_FILE" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"

sleep 2
if kill -0 "$NEW_PID" 2>/dev/null; then
  echo "✅ 기동 완료 (PID: $NEW_PID)"
  echo "   - 대시보드: http://localhost:$BIND_PORT (bind: $BIND_HOST:$BIND_PORT)"
  echo "   - 로그 확인: tail -f $LOG_FILE"
else
  echo "❌ 기동 실패. 로그를 확인하세요: $BOOT_LOG_FILE / $LOG_FILE"
  rm -f "$PID_FILE"
  exit 1
fi
