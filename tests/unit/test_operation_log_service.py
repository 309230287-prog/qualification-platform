from pathlib import Path

from app.services.operation_log_service import OperationLogService


def test_operation_log_redacts_credentials_and_keeps_feedback(tmp_path: Path) -> None:
    service = OperationLogService()

    service.append(
        tmp_path,
        action="管理员配置",
        outcome="failed",
        detail=(
            "password=Manager#2026; recovery_key: QP-RECOVERY-secret; "
            "token abc123; 密码=中文口令; 系统反馈=连接失败"
        ),
    )

    _path, content = service.read(tmp_path)

    assert "Manager#2026" not in content
    assert "QP-RECOVERY-secret" not in content
    assert "abc123" not in content
    assert "中文口令" not in content
    assert content.count("[敏感字段]") == 4
    assert "系统反馈=连接失败" in content
