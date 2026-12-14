from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "doc_watch.py"
SPEC = importlib.util.spec_from_file_location("doc_watch", SCRIPT)
watch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watch)


def test_기준_설정과_추가_수정_삭제_감지(tmp_path):
    # 실제 프로젝트와 운영 상태를 건드리지 않고 임시 프로젝트에서 감시합니다.
    source = tmp_path / "backend/app/sample.py"
    source.parent.mkdir(parents=True)
    source.write_text("# 첫 버전\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("설명\n", encoding="utf-8")
    assert watch.run(tmp_path, send_notification=False)["status"] == "기준 미설정"
    assert watch.run(tmp_path, acknowledge=True, send_notification=False)["status"] == "정상"
    source.write_text("# 변경\n", encoding="utf-8")
    added = tmp_path / "backend/app/new.py"
    added.write_text("# 추가\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("설명 변경\n", encoding="utf-8")
    result = watch.run(tmp_path, send_notification=False)
    assert result["status"] == "검토 필요"
    assert result["code_changes"] == ["backend/app/new.py", "backend/app/sample.py"]
    assert result["doc_changes"] == ["README.md"]
    watch.run(tmp_path, acknowledge=True, send_notification=False)
    source.unlink()
    assert watch.run(tmp_path, send_notification=False)["code_changes"] == ["backend/app/sample.py"]


def test_알림은_검토_필요_전환에만_요청한다(tmp_path):
    source = tmp_path / "frontend/src/app.tsx"
    source.parent.mkdir(parents=True)
    source.write_text("// 기준\n", encoding="utf-8")
    watch.run(tmp_path, acknowledge=True, send_notification=False)
    source.write_text("// 변경\n", encoding="utf-8")
    with patch.object(watch, "notify", return_value="알림 실패") as notification:
        assert watch.run(tmp_path)["notification_error"] == "알림 실패"
        assert watch.run(tmp_path)["notification_error"] == "알림 실패"
        assert notification.call_count == 1
