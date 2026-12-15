#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$ROOT_DIR/.toss_trader.pid"

# 자동 재시작과 수동 종료가 충돌하지 않도록 먼저 서비스를 내립니다.
LAUNCHD_DOMAIN="gui/$(id -u)"
if launchctl print "$LAUNCHD_DOMAIN/local.toss.trader" >/dev/null 2>&1; then
  launchctl bootout "$LAUNCHD_DOMAIN/local.toss.trader"
  rm -f "$PID_FILE"
  echo "✅ launchd 서비스를 종료했습니다."
  exit 0
fi

if [[ ! -f "$PID_FILE" ]]; then
  echo "ℹ️  실행 중인 PID 파일이 없습니다."
  exit 0
fi

PID="$(cat "$PID_FILE")"
if ! kill -0 "$PID" 2>/dev/null; then
  echo "ℹ️  프로세스(PID: $PID)가 이미 종료되어 PID 파일을 정리합니다."
  rm -f "$PID_FILE"
  exit 0
fi

echo "▶ 서버 종료 중 (PID: $PID)..."
kill -TERM "$PID"

for _ in {1..20}; do
  if ! kill -0 "$PID" 2>/dev/null; then
    rm -f "$PID_FILE"
    echo "✅ 정상 종료되었습니다."
    exit 0
  fi
  sleep 0.5
done

echo "⚠️  응답이 없어 강제 종료합니다 (PID: $PID)..."
kill -KILL "$PID" 2>/dev/null || true
rm -f "$PID_FILE"
echo "✅ 강제 종료 완료."
