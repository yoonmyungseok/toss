#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SOURCE_DB="${1:-$ROOT_DIR/backend/toss_trader.db}"
BACKUP_DIR="${2:-$ROOT_DIR/backups}"
TIMESTAMP="$(date +"%Y%m%d_%H%M%S")"
BACKUP_FILE="$BACKUP_DIR/toss_trader_${TIMESTAMP}.db"

if ! command -v sqlite3 >/dev/null 2>&1; then
  echo "❌ sqlite3 명령을 찾을 수 없습니다." >&2
  exit 1
fi

if [[ ! -f "$SOURCE_DB" ]]; then
  echo "❌ 원본 DB 파일을 찾을 수 없습니다: $SOURCE_DB" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"

sqlite3 "$SOURCE_DB" ".backup '$BACKUP_FILE'"

INTEGRITY_CHECK="$(sqlite3 "$BACKUP_FILE" "PRAGMA integrity_check;")"
if [[ "$INTEGRITY_CHECK" != "ok" ]]; then
  echo "❌ 백업 무결성 검사 실패: $INTEGRITY_CHECK" >&2
  exit 1
fi

echo "✅ DB 백업 완료: $BACKUP_FILE"
