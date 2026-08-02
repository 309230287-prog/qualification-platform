import os
import sys
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _packaged_install_directory() -> Path | None:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return None


def default_bind_port() -> int:
    install_directory = _packaged_install_directory()
    # 0.1.22 正式版端口 8776（与源码验证约定一致；0.1.21 OCR 验证版曾用 8775）
    return 8776 if install_directory is not None else 8773


def default_machine_config_path() -> Path:
    install_directory = _packaged_install_directory()
    if install_directory is not None:
        return install_directory / "工作区" / "config" / "preview" / "machine-settings.json"
    local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return local_app_data / "QualificationPlatform" / "machine-settings.json"


class RuntimeSettings(BaseSettings):
    """Runtime settings shared by the local service and future Windows launcher."""

    model_config = SettingsConfigDict(env_prefix="QUALIFICATION_", extra="ignore")

    bind_host: str = "127.0.0.1"
    bind_port: int = Field(default_factory=default_bind_port, ge=1, le=65535)
    machine_config_path: Path = Field(default_factory=default_machine_config_path)
    phase4_collaboration_enabled: bool = False
    admin_session_timeout_seconds: int = Field(default=1800, ge=60)
    admin_max_failed_attempts: int = Field(default=5, ge=1)
    admin_lockout_seconds: int = Field(default=300, ge=1)
    default_stamp_width_mm: float = Field(default=55.0, gt=0)
    a4_tolerance_pt: float = Field(default=1.0, ge=0)
    max_parallel_jobs: int = Field(default=1, ge=1)
    log_retention_days: int = Field(default=30, ge=1)
    backup_retention_count: int = Field(default=10, ge=1)
