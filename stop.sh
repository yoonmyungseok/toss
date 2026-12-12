#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$ROOT_DIR/.toss_trader.pid"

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
