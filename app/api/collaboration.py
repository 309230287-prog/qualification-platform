from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, Field, field_validator

from app.api.workspace import local_settings_store
from app.core.admin_security import (
    AdminAuthenticationError,
    AdminConfigNotFoundError,
    AdminDomainAlreadyInitializedError,
    AdminDomainService,
    AdminSessionLockedError,
    AdminSessionManager,
    SharedAdminConfigStore,
)
from app.core.config import RuntimeSettings
from app.core.errors import AppError
from app.core.paths import ProjectPaths
from app.core.repository_adapter import (
    LanFileRepositoryAdapter,
    RepositoryStatus,
    TerminalHeartbeat,
    WeComDriveRepositoryAdapter,
)
from app.core.repository_config import RepositoryConfig
from app.core.repository_connection import test_repository_connection
from app.core.version import APP_VERSION
from app.services.operation_log_service import operation_log_service
from app.services.remote_merged_import_service import (
    import_lan_merged_archive_pdfs,
    import_remote_merged_archive_pdfs,
)
from app.services.remote_source_import_service import import_remote_source_directories
from app.services.repository_config_store import load_repository_config, save_repository_config
from app.services.workspace_import_service import WorkspaceImportError

router = APIRouter()
TERMINAL_ONLINE_WINDOW = timedelta(seconds=120)
TERMINAL_CLOCK_SKEW = timedelta(seconds=30)
_admin_sessions = AdminSessionManager(
    session_timeout_seconds=RuntimeSettings().admin_session_timeout_seconds,
    max_failed_attempts=RuntimeSettings().admin_max_failed_attempts,
    lockout_seconds=RuntimeSettings().admin_lockout_seconds,
)


class PasswordRequest(BaseModel):
    password: str = Field(min_length=1, max_length=4096)


class AdminBootstrapRequest(PasswordRequest):
    confirm_first_terminal: bool = False


class AdminStateResponse(BaseModel):
    initialized: bool
    unlocked: bool
    version: int | None = None
    recovery_key: str | None = None


class CollaborationStatusResponse(BaseModel):
    mode: str
    active_repository: str
    admin_initialized: bool
    admin_unlocked: bool
    config: dict[str, Any]
    terminal_id: str
    terminal_name: str


class RepositoryConfigRequest(BaseModel):
    lan: dict[str, Any] = Field(default_factory=dict)
    wecom: dict[str, Any] = Field(default_factory=dict)
    default_upload_targets: list[str] = Field(default_factory=list)
    default_read_scope: str = "local"
    sync_policy: dict[str, Any] = Field(
        default_factory=lambda: {"mode": "auto", "retry_failed": True}
    )


class ConfigPullRequest(BaseModel):
    repository_id: str
    archive_root: Path

    @field_validator("repository_id")
    @classmethod
    def validate_repository_id(cls, value: str) -> str:
        if value not in {"lan", "wecom"}:
            raise ValueError("资料库类型无效。")
        return value

    @field_validator("archive_root")
    @classmethod
    def validate_archive_root(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("资料库归档总目录必须为绝对路径。")
        return value


class ConfigPullResponse(BaseModel):
    repository_id: str
    config_version: int
    remote_config_version: int
    configuration_updated: bool
    administrator_imported: bool
    message: str


class ActiveRepositoryRequest(BaseModel):
    repository_scope: str

    @field_validator("repository_scope")
    @classmethod
    def validate_scope(cls, value: str) -> str:
        if value not in {"local", "lan", "wecom", "all_remote"}:
            raise ValueError("资料库范围无效。")
        return value


class ConnectionTestRequest(BaseModel):
    repository_id: str
    archive_root: Path

    @field_validator("repository_id")
    @classmethod
    def validate_repository_id(cls, value: str) -> str:
        if value not in {"lan", "wecom"}:
            raise ValueError("资料库类型无效。")
        return value

    @field_validator("archive_root")
    @classmethod
    def validate_root(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("资料库归档总目录必须为绝对路径。")
        return value


class ConnectionTestResponse(BaseModel):
    repository_id: str
    status: str
    root: str | None
    free_bytes: int | None
    message: str
    details: list[dict[str, Any]]


class PublishResponse(BaseModel):
    config_version: int
    published_targets: list[str]
    failed_targets: dict[str, str]


class HeartbeatRequest(BaseModel):
    repository_id: str | None = None
    archive_root: Path | None = None


class HeartbeatResponse(BaseModel):
    written: bool
    targets: list[str]
    failures: dict[str, str]


class TerminalResponse(BaseModel):
    terminal_id: str
    terminal_name: str
    active_repository: str
    timestamp: str
    project_root: str
    platform_version: str
    repository_id: str
    online: bool
    is_current: bool


class TerminalListResponse(BaseModel):
    terminals: list[TerminalResponse]


class RemoteSourceImportRequest(BaseModel):
    repository_id: str
    archive_root: Path
    source_root: Path
    remote_directories: list[str]


class RemoteMergedImportRequest(BaseModel):
    repository_id: str
    archive_root: Path
    remote_batch_directory: str
    selected_remote_pdfs: list[str]


class MountedRemoteMergedImportRequest(BaseModel):
    repository_id: str
    archive_root: Path
    selected_directory: Path

    @field_validator("repository_id")
    @classmethod
    def validate_repository_id(cls, value: str) -> str:
        if value not in {"lan", "wecom"}:
            raise ValueError("资料库类型无效。")
        return value


class RemoteImportResponse(BaseModel):
    source_directory: str
    destination_directory: str
    product_count: int
    file_count: int
    source_type: str | None = None
    source_reference: str | None = None


def reset_runtime_state_for_tests() -> None:
    global _admin_sessions
    settings = RuntimeSettings()
    _admin_sessions = AdminSessionManager(
        session_timeout_seconds=settings.admin_session_timeout_seconds,
        max_failed_attempts=settings.admin_max_failed_attempts,
        lockout_seconds=settings.admin_lockout_seconds,
    )


def _paths() -> ProjectPaths:
    try:
        root = local_settings_store().load_project_root()
    except (OSError, ValueError):
        root = None
    if root is None:
        raise AppError(
            code="WORKSPACE_NOT_INITIALIZED",
            message="尚未完成项目初始化，请先选择项目根目录。",
            status_code=409,
        )
    return ProjectPaths(root)


def _log_operation(
    paths: ProjectPaths,
    *,
    action: str,
    outcome: str,
    detail: str = "",
) -> None:
    try:
        operation_log_service.append(
            paths.root,
            action=action,
            outcome=outcome,
            detail=detail,
        )
    except OSError:
        pass


def _admin_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "config" / "shared-admin.json"


def _admin_service(paths: ProjectPaths) -> AdminDomainService:
    return AdminDomainService(SharedAdminConfigStore(_admin_path(paths)), _admin_sessions)


def _require_admin(paths: ProjectPaths) -> AdminDomainService:
    service = _admin_service(paths)
    try:
        unlocked = service.is_unlocked()
    except AdminConfigNotFoundError:
        raise AppError(
            code="ADMIN_NOT_INITIALIZED",
            message="请先设置管理员密码。",
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    if not unlocked:
        raise AppError(
            code="ADMIN_UNLOCK_REQUIRED",
            message="管理员配置已锁定，请先输入管理员密码解锁。",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    return service


def _adapter(repository_id: str, root: Path):
    if repository_id == "lan":
        return LanFileRepositoryAdapter(root)
    if repository_id == "wecom":
        return WeComDriveRepositoryAdapter(root)
    raise AppError(code="INVALID_REPOSITORY", message="资料库类型无效。", status_code=400)


def _atomic_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
            handle.write(source.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())
            temporary_name = handle.name
        os.replace(temporary_name, target)
    finally:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)


def _load_remote_config(root: Path) -> RepositoryConfig:
    path = root / "系统配置" / "repository-config.json"
    if not path.is_file():
        raise ValueError("所选资料库中没有已发布的配置文件。")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("资料库配置文件无法读取或已经损坏。") from exc
    return RepositoryConfig.from_payload(payload)


def _response(result) -> RemoteImportResponse:
    return RemoteImportResponse(
        source_directory=str(result.source_directory),
        destination_directory=str(result.destination_directory),
        product_count=result.product_count,
        file_count=result.file_count,
        source_type=result.source_type,
        source_reference=str(result.source_reference) if result.source_reference else None,
    )


@router.get("/status", response_model=CollaborationStatusResponse)
def collaboration_status() -> CollaborationStatusResponse:
    paths = _paths()
    settings = local_settings_store().load()
    config = load_repository_config(paths)
    service = _admin_service(paths)
    try:
        admin_config = service.load_config()
        admin_initialized = True
        admin_unlocked = service.is_unlocked()
        _ = admin_config
    except AdminConfigNotFoundError:
        admin_initialized = False
        admin_unlocked = False
    return CollaborationStatusResponse(
        mode=config.mode,
        active_repository=settings.active_repository,
        admin_initialized=admin_initialized,
        admin_unlocked=admin_unlocked,
        config=config.to_payload(),
        terminal_id=settings.terminal_id,
        terminal_name=settings.terminal_name,
    )


@router.post("/admin/bootstrap", response_model=AdminStateResponse)
def bootstrap_admin(request: AdminBootstrapRequest) -> AdminStateResponse:
    paths = _paths()
    if not request.confirm_first_terminal:
        raise AppError(
            code="ADMIN_BOOTSTRAP_CONFIRMATION_REQUIRED",
            message="请确认这是首台配置电脑；已有资料库的电脑应先读取已有配置。",
            status_code=400,
        )
    _log_operation(paths, action="初始化协同管理员", outcome="started")
    try:
        result = _admin_service(paths).bootstrap(request.password)
    except AdminDomainAlreadyInitializedError as exc:
        _log_operation(
            paths, action="初始化协同管理员", outcome="warning", detail=str(exc)
        )
        raise AppError(
            code="ADMIN_ALREADY_INITIALIZED", message=str(exc), status_code=409
        ) from None
    except ValueError as exc:
        _log_operation(
            paths, action="初始化协同管理员", outcome="failed", detail=str(exc)
        )
        raise AppError(code="ADMIN_PASSWORD_INVALID", message=str(exc), status_code=400) from None
    _admin_service(paths).unlock(request.password)
    _log_operation(
        paths,
        action="初始化协同管理员",
        outcome="success",
        detail=f"version={result.config.version}; recovery_credential_issued=yes",
    )
    return AdminStateResponse(
        initialized=True,
        unlocked=True,
        version=result.config.version,
        recovery_key=result.recovery_key,
    )


@router.post("/admin/unlock", response_model=AdminStateResponse)
def unlock_admin(request: PasswordRequest) -> AdminStateResponse:
    paths = _paths()
    try:
        session = _admin_service(paths).unlock(request.password)
        version = _admin_service(paths).load_config().version
    except AdminConfigNotFoundError as exc:
        raise AppError(code="ADMIN_NOT_INITIALIZED", message=str(exc), status_code=409) from None
    except AdminSessionLockedError as exc:
        raise AppError(code="ADMIN_TEMPORARILY_LOCKED", message=str(exc), status_code=429) from None
    except AdminAuthenticationError as exc:
        raise AppError(
            code="ADMIN_AUTHENTICATION_FAILED", message=str(exc), status_code=401
        ) from None
    return AdminStateResponse(initialized=True, unlocked=bool(session), version=version)


@router.post("/admin/lock", response_model=AdminStateResponse)
def lock_admin() -> AdminStateResponse:
    paths = _paths()
    service = _admin_service(paths)
    try:
        version = service.load_config().version
        service.lock()
    except AdminConfigNotFoundError:
        return AdminStateResponse(initialized=False, unlocked=False)
    return AdminStateResponse(initialized=True, unlocked=False, version=version)


@router.put("/config", response_model=dict[str, Any])
def update_config(request: RepositoryConfigRequest) -> dict[str, Any]:
    paths = _paths()
    _require_admin(paths)
    current = load_repository_config(paths)
    payload = request.model_dump()
    payload["schema_version"] = current.schema_version
    payload["config_version"] = current.config_version + 1
    _log_operation(
        paths,
        action="保存资料库配置",
        outcome="started",
        detail=f"next_version={payload['config_version']}",
    )
    try:
        saved = save_repository_config(paths, payload)
        settings_store = local_settings_store()
        settings = settings_store.load()
        settings_store.save(
            replace(
                settings,
                mode=saved.mode,
                active_repository=saved.default_read_scope,
                feature_flags={
                    **settings.feature_flags,
                    "multi_repository_collaboration": saved.mode == "connected",
                },
            )
        )
    except (OSError, ValueError) as exc:
        _log_operation(
            paths, action="保存资料库配置", outcome="failed", detail=str(exc)
        )
        raise AppError(
            code="REPOSITORY_CONFIG_INVALID", message=str(exc), status_code=400
        ) from None
    _log_operation(
        paths,
        action="保存资料库配置",
        outcome="success",
        detail=(
            f"version={saved.config_version}; mode={saved.mode}; "
            f"scope={saved.default_read_scope}; "
            f"targets={','.join(saved.default_upload_targets) or 'local'}"
        ),
    )
    return saved.to_payload()


@router.put("/scope", response_model=CollaborationStatusResponse)
def update_active_repository(request: ActiveRepositoryRequest) -> CollaborationStatusResponse:
    paths = _paths()
    config = load_repository_config(paths)
    scope = request.repository_scope
    if config.mode == "standalone":
        if scope != "local":
            raise AppError(
                code="REPOSITORY_SCOPE_UNAVAILABLE",
                message="当前为单机模式，只能使用本地资料库。",
                status_code=409,
            )
    elif scope == "local":
        raise AppError(
            code="REPOSITORY_SCOPE_UNAVAILABLE",
            message="联网模式下搜索和监控必须使用正式资料库。",
            status_code=409,
        )
    elif scope in {"lan", "wecom"} and not getattr(config, scope).enabled:
        raise AppError(
            code="REPOSITORY_SCOPE_UNAVAILABLE",
            message="所选资料库未启用。",
            status_code=409,
        )
    store = local_settings_store()
    store.save(replace(store.load(), active_repository=scope, mode=config.mode))
    return collaboration_status()


@router.post("/repositories/test", response_model=ConnectionTestResponse)
def test_connection(request: ConnectionTestRequest) -> ConnectionTestResponse:
    paths = _paths()
    result = test_repository_connection(
        request.repository_id,
        _adapter(request.repository_id, request.archive_root),
    )
    _log_operation(
        paths,
        action="测试资料库连接",
        outcome="success" if result.status is RepositoryStatus.OK else "warning",
        detail=(
            f"repository={request.repository_id}; status={result.status.value}; "
            f"root={result.root or request.archive_root}; feedback={result.message or '-'}"
        ),
    )
    return ConnectionTestResponse(
        repository_id=result.repository_id,
        status=result.status.value,
        root=str(result.root) if result.root else None,
        free_bytes=result.free_bytes,
        message=result.message,
        details=[asdict(item) for item in result.details],
    )


@router.post("/config/pull", response_model=ConfigPullResponse)
def pull_config(request: ConfigPullRequest) -> ConfigPullResponse:
    paths = _paths()
    remote_config_path = request.archive_root / "系统配置" / "repository-config.json"
    remote_admin_path = request.archive_root / "系统配置" / "shared-admin.json"
    try:
        remote_config = _load_remote_config(request.archive_root)
        remote_admin = SharedAdminConfigStore(remote_admin_path).load()
    except (AdminConfigNotFoundError, OSError, ValueError) as exc:
        raise AppError(
            code="CONFIG_PULL_FAILED",
            message=str(exc),
            status_code=400,
        ) from None

    local_admin_path = _admin_path(paths)
    local_admin_store = SharedAdminConfigStore(local_admin_path)
    administrator_imported = False
    try:
        local_admin = local_admin_store.load()
    except AdminConfigNotFoundError:
        local_admin = None

    if local_admin is not None and local_admin.admin_domain_id != remote_admin.admin_domain_id:
        raise AppError(
            code="ADMIN_DOMAIN_CONFLICT",
            message="本机已属于另一套管理员配置，不能直接并入当前资料库。",
            status_code=409,
        )
    if local_admin is None or remote_admin.version > local_admin.version:
        try:
            _atomic_copy(remote_admin_path, local_admin_path)
        except OSError as exc:
            raise AppError(
                code="CONFIG_PULL_FAILED",
                message=f"管理员配置保存失败：{exc}",
                status_code=400,
            ) from None
        administrator_imported = True

    current = load_repository_config(paths)
    configuration_updated = remote_config.config_version > current.config_version
    if configuration_updated:
        try:
            current = save_repository_config(paths, remote_config)
        except (OSError, ValueError) as exc:
            raise AppError(
                code="CONFIG_PULL_FAILED",
                message=f"资料库配置保存失败：{exc}",
                status_code=400,
            ) from None

    store = local_settings_store()
    settings = store.load()
    active_repository = current.default_read_scope
    if current.mode == "connected" and request.repository_id in {"lan", "wecom"}:
        endpoint = getattr(current, request.repository_id)
        if endpoint.enabled:
            active_repository = request.repository_id
    store.save(
        replace(
            settings,
            mode=current.mode,
            active_repository=active_repository,
            admin_config_source=str(remote_config_path.parent),
            feature_flags={
                **settings.feature_flags,
                "multi_repository_collaboration": current.mode == "connected",
            },
        )
    )
    message = (
        "已读取资料库的新配置。"
        if configuration_updated or administrator_imported
        else "本机配置已是最新版本。"
    )
    return ConfigPullResponse(
        repository_id=request.repository_id,
        config_version=current.config_version,
        remote_config_version=remote_config.config_version,
        configuration_updated=configuration_updated,
        administrator_imported=administrator_imported,
        message=message,
    )


@router.post("/config/publish", response_model=PublishResponse)
def publish_config() -> PublishResponse:
    paths = _paths()
    _require_admin(paths)
    config = load_repository_config(paths)
    config_path = paths.system_data / "config" / "repository-config.json"
    admin_path = _admin_path(paths)
    published: list[str] = []
    failed: dict[str, str] = {}
    targets = [
        repository_id
        for repository_id in ("lan", "wecom")
        if getattr(config, repository_id).enabled
        and getattr(config, repository_id).archive_root is not None
    ]
    _log_operation(
        paths,
        action="发布资料库配置",
        outcome="started",
        detail=f"version={config.config_version}; targets={','.join(targets) or 'none'}",
    )
    for repository_id in targets:
        endpoint = getattr(config, repository_id)
        try:
            _atomic_copy(config_path, endpoint.archive_root / "系统配置" / "repository-config.json")
            _atomic_copy(admin_path, endpoint.archive_root / "系统配置" / "shared-admin.json")
            published.append(repository_id)
        except OSError as exc:
            failed[repository_id] = str(exc)
    if not published and failed:
        detail = "; ".join(f"{target}={reason}" for target, reason in failed.items())
        _log_operation(
            paths, action="发布资料库配置", outcome="failed", detail=detail
        )
        raise AppError(
            code="CONFIG_PUBLISH_FAILED",
            message="管理员配置发布失败：" + "；".join(failed.values()),
            status_code=400,
        )
    outcome = "warning" if failed else "success"
    detail = (
        f"version={config.config_version}; published={','.join(published) or 'none'}; "
        f"failed={','.join(failed) or 'none'}"
    )
    _log_operation(paths, action="发布资料库配置", outcome=outcome, detail=detail)
    return PublishResponse(
        config_version=config.config_version,
        published_targets=published,
        failed_targets=failed,
    )


@router.post("/heartbeat", response_model=HeartbeatResponse)
def heartbeat(request: HeartbeatRequest) -> HeartbeatResponse:
    paths = _paths()
    store = local_settings_store()
    settings = store.load()
    if not settings.terminal_id or not settings.terminal_name:
        store.save(settings)
        settings = store.load()
    targets: list[tuple[str, Path]] = []
    if request.repository_id and request.archive_root:
        targets.append((request.repository_id, request.archive_root))
    else:
        config = load_repository_config(paths)
        for repository_id in ("lan", "wecom"):
            endpoint = getattr(config, repository_id)
            if endpoint.enabled and endpoint.archive_root is not None:
                targets.append((repository_id, endpoint.archive_root))
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    written: list[str] = []
    failures: dict[str, str] = {}
    for repository_id, root in targets:
        result = _adapter(repository_id, root).write_terminal_heartbeat(
            TerminalHeartbeat(
                terminal_id=settings.terminal_id,
                terminal_name=settings.terminal_name,
                active_repository=settings.active_repository,
                timestamp=now,
                project_root=str(paths.root),
                platform_version=APP_VERSION,
            )
        )
        if result.status is RepositoryStatus.OK:
            written.append(repository_id)
        else:
            failures[repository_id] = result.message or result.status.value
    return HeartbeatResponse(written=bool(written), targets=written, failures=failures)



def _terminal_is_online(timestamp: str, *, now: datetime) -> bool:
    try:
        observed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=UTC)
    age = now - observed.astimezone(UTC)
    return -TERMINAL_CLOCK_SKEW <= age <= TERMINAL_ONLINE_WINDOW


@router.get("/terminals", response_model=TerminalListResponse)
def terminals(archive_root: Path | None = Query(default=None)) -> TerminalListResponse:
    paths = _paths()
    store = local_settings_store()
    settings = store.load()
    if not settings.terminal_id or not settings.terminal_name:
        store.save(settings)
        settings = store.load()

    roots: list[tuple[str, Path]] = []
    if archive_root is not None:
        roots.append(("lan", archive_root))
    else:
        config = load_repository_config(paths)
        for repository_id in ("lan", "wecom"):
            endpoint = getattr(config, repository_id)
            if endpoint.enabled and endpoint.archive_root is not None:
                roots.append((repository_id, endpoint.archive_root))

    now = datetime.now(UTC)
    found: dict[str, TerminalResponse] = {}
    for repository_id, root in roots:
        directory = root / "系统配置" / "终端状态"
        if not directory.is_dir():
            continue
        for path in directory.glob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                item = TerminalResponse(
                    terminal_id=str(payload["terminal_id"]),
                    terminal_name=str(payload["terminal_name"]),
                    active_repository=str(payload["active_repository"]),
                    timestamp=str(payload["timestamp"]),
                    project_root=str(payload["project_root"]),
                    platform_version=str(payload["platform_version"]),
                    repository_id=repository_id,
                    online=_terminal_is_online(str(payload["timestamp"]), now=now),
                    is_current=str(payload["terminal_id"]) == settings.terminal_id,
                )
            except (KeyError, OSError, ValueError, TypeError):
                continue
            current = found.get(item.terminal_id)
            if current is None or item.timestamp > current.timestamp:
                found[item.terminal_id] = item

    current_timestamp = now.isoformat().replace("+00:00", "Z")
    found[settings.terminal_id] = TerminalResponse(
        terminal_id=settings.terminal_id,
        terminal_name=settings.terminal_name,
        active_repository=settings.active_repository,
        timestamp=current_timestamp,
        project_root=str(paths.root),
        platform_version=APP_VERSION,
        repository_id=(
            settings.active_repository
            if settings.active_repository in {"lan", "wecom"}
            else "local"
        ),
        online=True,
        is_current=True,
    )
    return TerminalListResponse(
        terminals=sorted(
            found.values(),
            key=lambda item: (not item.is_current, item.timestamp),
            reverse=False,
        )
    )


@router.post("/import/source", response_model=RemoteImportResponse)
def import_remote_source(request: RemoteSourceImportRequest) -> RemoteImportResponse:
    paths = _paths()
    if request.repository_id != "wecom":
        raise AppError(
            code="REMOTE_SOURCE_UNSUPPORTED",
            message="当前远程待合并源文件入口仅支持企业微信微盘。",
            status_code=400,
        )
    try:
        result = import_remote_source_directories(
            paths,
            WeComDriveRepositoryAdapter(request.source_root),
            request.remote_directories,
        )
    except (OSError, ValueError, WorkspaceImportError) as exc:
        raise AppError(
            code="REMOTE_SOURCE_IMPORT_FAILED", message=str(exc), status_code=400
        ) from None
    return _response(result)


@router.post("/import/merged-folder", response_model=RemoteImportResponse)
def import_mounted_remote_merged(
    request: MountedRemoteMergedImportRequest,
) -> RemoteImportResponse:
    paths = _paths()
    try:
        root = request.archive_root.resolve(strict=True)
        selected = request.selected_directory.resolve(strict=True)
        relative_batch = selected.relative_to(root)
        if len(relative_batch.parts) != 2 or relative_batch.parts[0] != "合并完成":
            raise WorkspaceImportError(
                "请选择资料库“合并完成”目录下的日期批次文件夹。"
            )
        selected_pdfs = sorted(
            path.relative_to(root).as_posix()
            for path in selected.iterdir()
            if path.is_file()
            and not path.is_symlink()
            and path.suffix.casefold() == ".pdf"
        )
        adapter = _adapter(request.repository_id, root)
        if request.repository_id == "lan":
            result = import_lan_merged_archive_pdfs(
                paths, adapter, relative_batch.as_posix(), selected_pdfs
            )
        else:
            result = import_remote_merged_archive_pdfs(
                paths, adapter, relative_batch.as_posix(), selected_pdfs
            )
    except (OSError, ValueError, WorkspaceImportError) as exc:
        raise AppError(
            code="REMOTE_MERGED_IMPORT_FAILED", message=str(exc), status_code=400
        ) from None
    return _response(result)


@router.post("/import/merged", response_model=RemoteImportResponse)
def import_remote_merged(request: RemoteMergedImportRequest) -> RemoteImportResponse:
    paths = _paths()
    try:
        adapter = _adapter(request.repository_id, request.archive_root)
        if request.repository_id == "lan":
            result = import_lan_merged_archive_pdfs(
                paths, adapter, request.remote_batch_directory, request.selected_remote_pdfs
            )
        else:
            result = import_remote_merged_archive_pdfs(
                paths, adapter, request.remote_batch_directory, request.selected_remote_pdfs
            )
    except (OSError, ValueError, WorkspaceImportError) as exc:
        raise AppError(
            code="REMOTE_MERGED_IMPORT_FAILED", message=str(exc), status_code=400
        ) from None
    return _response(result)
