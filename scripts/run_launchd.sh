#!/bin/zsh
set -euo pipefail

# launchd가 서버를 직접 감시하도록 별도 백그라운드 프로세스 없이 실행합니다.
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR/backend"
HOST_VALUE="$(.venv/bin/python -c 'from app.config import settings; print(settings.HOST)')"
PORT_VALUE="$(.venv/bin/python -c 'from app.config import settings; print(settings.PORT)')"
echo "$$" > "$ROOT_DIR/.toss_trader.pid"
exec env LOG_TO_CONSOLE=false .venv/bin/uvicorn app.main:app --host "$HOST_VALUE" --port "$PORT_VALUE" --workers 1
