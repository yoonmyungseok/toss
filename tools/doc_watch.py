from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[1]
STATE_NAME = ".doc-watch-status.json"


def snapshot(root: Path) -> dict:
    """현재 구조에서 감시 대상 코드와 문서의 SHA-256 지문을 수집합니다."""
    code_dirs = ("backend/app", "frontend/src", "scripts", "tools")
    doc_dirs = ("docs", ".agents/skills")
    code_suffixes = {".py", ".ts", ".tsx", ".js", ".jsx", ".css", ".sh"}
    files = {"code": {}, "docs": {}}
    for kind, directories, suffixes in (
        ("code", code_dirs, code_suffixes), ("docs", doc_dirs, {".md"})
    ):
        for directory in directories:
            for path in sorted((root / directory).rglob("*")):
                if path.is_symlink() or not path.is_file() or path.suffix not in suffixes:
                    continue
                if any(part in {"__pycache__", "node_modules", ".venv"} for part in path.parts):
                    continue
                files[kind][str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    for name in ("start.sh", "stop.sh", "restart.sh"):
        path = root / name
        if path.is_file() and not path.is_symlink():
            files["code"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    for name in ("README.md", "AGENTS.md"):
        path = root / name
        if path.is_file() and not path.is_symlink():
            files["docs"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def changed(before: dict, after: dict) -> list:
    """추가·삭제도 포함하여 기준과 다른 파일을 반환합니다."""
    return sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))


def notify() -> str | None:
    """변경이 처음 감지되면 알림을 요청하고 실패 시 사유를 남깁니다."""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", 'display notification "코드 변경을 확인하고 관련 문서를 검토하세요." with title "Toss 문서 검토 필요"'],
            capture_output=True, text=True, timeout=10, check=False,
        )
        return result.stderr.strip()[:500] or (f"osascript 종료 코드 {result.returncode}" if result.returncode else None)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)[:500]


def run(root: Path, acknowledge: bool = False, send_notification: bool = True) -> dict:
    """명시적으로 검토한 기준과 현재 상태를 비교해 결과를 원자적으로 저장합니다."""
    state_path = root / STATE_NAME
    lock_path = root / ".doc-watch.lock"
    with lock_path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        current = snapshot(root)
        baseline = current if acknowledge else state.get("baseline")
        if not baseline:
            status, code_changes, doc_changes = "기준 미설정", [], []
        else:
            code_changes = changed(baseline.get("code", {}), current["code"])
            doc_changes = changed(baseline.get("docs", {}), current["docs"])
            status = "검토 필요" if code_changes else "정상"
        # 파일이 추가로 바뀌어도 검토 전에는 알림을 반복하지 않습니다.
        notification_error = state.get("notification_error") if status == "검토 필요" else None
        if status == "검토 필요" and state.get("status") != "검토 필요" and send_notification:
            notification_error = notify()
        result = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "code_changes": code_changes,
            "doc_changes": doc_changes,
            "notification_error": notification_error,
            "baseline": baseline,
        }
        # 같은 디렉터리의 임시 파일을 교체해 중단 중에도 JSON 손상을 방지합니다.
        fd, tmp = tempfile.mkstemp(prefix=".doc-watch-", dir=str(root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(result, output, ensure_ascii=False, indent=2)
                output.write("\n")
            os.replace(tmp, state_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description="코드 변경에 따른 문서 검토 필요 여부를 점검합니다.")
    parser.add_argument("--ack", action="store_true", help="관련 문서를 검토한 뒤 현재 상태를 기준으로 저장")
    args = parser.parse_args()
    result = run(ROOT, acknowledge=args.ack)
    print(f"{result['checked_at']} 문서 감시: {result['status']} (코드 변경 {len(result['code_changes'])}개, 문서 변경 {len(result['doc_changes'])}개)")


if __name__ == "__main__":
    main()
