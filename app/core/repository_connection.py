from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from app.core.repository_adapter import (
    RepositoryAdapter,
    RepositoryManifest,
    RepositoryStatus,
)
from app.core.repository_config import RepositoryConfig

_REQUIRED_DIRECTORIES = ("合并完成", "已盖章的", "数据库", "系统配置")
_MIN_MANIFEST_SCHEMA_VERSION = 1


class RepositoryConnectionStatus(StrEnum):
    NORMAL = "normal"
    READ_ONLY = "read_only"
    OFFLINE = "offline"
    PERMISSION_DENIED = "permission_denied"
    PATH_NOT_FOUND = "path_not_found"
    INVALID_STRUCTURE = "invalid_structure"
    INCOMPATIBLE_CONFIG = "incompatible_config"
    IO_ERROR = "io_error"


@dataclass(frozen=True)
class RepositoryConnectionDetail:
    key: str
    title: str
    passed: bool
    message: str


@dataclass(frozen=True)
class RepositoryConnectionResult:
    repository_id: str
    status: RepositoryConnectionStatus
    root: Path | None
    free_bytes: int | None
    details: tuple[RepositoryConnectionDetail, ...]
    message: str


def test_repository_connection(
    repository_id: str,
    adapter: RepositoryAdapter,
) -> RepositoryConnectionResult:
    root = Path(adapter.root) if adapter.root is not None else None
    details: list[RepositoryConnectionDetail] = []
    free_bytes: int | None = None

    health = adapter.health()
    if root is None or health.status is RepositoryStatus.UNAVAILABLE and adapter.root is None:
        details.append(
            RepositoryConnectionDetail(
                key="root_access",
                title="根路径可达",
                passed=False,
                message="资料库当前离线或未提供同步根目录。",
            )
        )
        return _result(
            repository_id,
            RepositoryConnectionStatus.OFFLINE,
            root,
            free_bytes,
            details,
            "资料库当前不可用或未同步，处于离线状态。",
        )

    if health.status is RepositoryStatus.PERMISSION_DENIED:
        details.append(
            RepositoryConnectionDetail(
                key="root_access",
                title="根路径可达",
                passed=False,
                message="没有权限访问资料库根路径。",
            )
        )
        return _result(
            repository_id,
            RepositoryConnectionStatus.PERMISSION_DENIED,
            root,
            free_bytes,
            details,
            "没有权限访问资料库根路径。",
        )

    if health.status is RepositoryStatus.IO_ERROR:
        details.append(
            RepositoryConnectionDetail(
                key="root_access",
                title="根路径可达",
                passed=False,
                message=health.message or "检测资料库根路径时发生 IO 异常。",
            )
        )
        return _result(
            repository_id,
            RepositoryConnectionStatus.IO_ERROR,
            root,
            free_bytes,
            details,
            "检测资料库根路径时发生 IO 异常。",
        )

    if health.status is RepositoryStatus.UNAVAILABLE:
        try:
            if root is None or not root.exists():
                details.append(
                    RepositoryConnectionDetail(
                        key="root_access",
                        title="根路径可达",
                        passed=False,
                        message="资料库根路径不存在。",
                    )
                )
                return _result(
                    repository_id,
                    RepositoryConnectionStatus.PATH_NOT_FOUND,
                    root,
                    free_bytes,
                    details,
                    "资料库根路径不存在。",
                )
            if not root.is_dir():
                details.append(
                    RepositoryConnectionDetail(
                        key="root_access",
                        title="根路径可达",
                        passed=False,
                        message="资料库根路径不是有效目录。",
                    )
                )
                return _result(
                    repository_id,
                    RepositoryConnectionStatus.INVALID_STRUCTURE,
                    root,
                    free_bytes,
                    details,
                    "资料库根路径不是有效目录。",
                )
        except PermissionError:
            details.append(
                RepositoryConnectionDetail(
                    key="root_access",
                    title="根路径可达",
                    passed=False,
                    message="没有权限访问资料库根路径。",
                )
            )
            return _result(
                repository_id,
                RepositoryConnectionStatus.PERMISSION_DENIED,
                root,
                free_bytes,
                details,
                "没有权限访问资料库根路径。",
            )
        except OSError as exc:
            details.append(
                RepositoryConnectionDetail(
                    key="root_access",
                    title="根路径可达",
                    passed=False,
                    message=str(exc),
                )
            )
            return _result(
                repository_id,
                RepositoryConnectionStatus.IO_ERROR,
                root,
                free_bytes,
                details,
                "检测资料库根路径时发生 IO 异常。",
            )

    details.append(
        RepositoryConnectionDetail(
            key="root_access",
            title="根路径可达",
            passed=True,
            message="资料库根路径可达。",
        )
    )

    read_status, read_detail = _check_read_access(root)
    details.append(read_detail)
    if read_status is not RepositoryConnectionStatus.NORMAL:
        return _result(
            repository_id,
            read_status,
            root,
            free_bytes,
            details,
            read_detail.message,
        )

    free_space_status, free_space_message, free_bytes = _check_free_space(root)
    details.append(
        RepositoryConnectionDetail(
            key="free_space",
            title="剩余空间",
            passed=free_space_status is RepositoryConnectionStatus.NORMAL,
            message=free_space_message,
        )
    )
    if free_space_status is not RepositoryConnectionStatus.NORMAL:
        return _result(
            repository_id,
            free_space_status,
            root,
            free_bytes,
            details,
            free_space_message,
        )

    structure_status, structure_detail = _check_directory_structure(root)
    details.append(structure_detail)
    if structure_status is not RepositoryConnectionStatus.NORMAL:
        return _result(
            repository_id,
            structure_status,
            root,
            free_bytes,
            details,
            structure_detail.message,
        )

    manifest_status, manifest_detail = _check_manifest(adapter)
    details.append(manifest_detail)
    if manifest_status is not RepositoryConnectionStatus.NORMAL:
        return _result(
            repository_id,
            manifest_status,
            root,
            free_bytes,
            details,
            manifest_detail.message,
        )

    config_status, config_detail = _check_repository_config(root)
    details.append(config_detail)
    if config_status is not RepositoryConnectionStatus.NORMAL:
        return _result(
            repository_id,
            config_status,
            root,
            free_bytes,
            details,
            config_detail.message,
        )

    write_status, write_detail = _check_write_access(root)
    details.append(write_detail)
    if write_status is RepositoryConnectionStatus.READ_ONLY:
        return _result(
            repository_id,
            RepositoryConnectionStatus.READ_ONLY,
            root,
            free_bytes,
            details,
            "资料库可以读取，但当前没有写入权限，已按只读处理。",
        )
    if write_status is not RepositoryConnectionStatus.NORMAL:
        return _result(
            repository_id,
            write_status,
            root,
            free_bytes,
            details,
            write_detail.message,
        )

    return _result(
        repository_id,
        RepositoryConnectionStatus.NORMAL,
        root,
        free_bytes,
        details,
        "资料库连接正常，可读可写。",
    )


test_repository_connection.__test__ = False


def _check_read_access(
    root: Path,
) -> tuple[RepositoryConnectionStatus, RepositoryConnectionDetail]:
    try:
        next(root.iterdir(), None)
    except PermissionError:
        return (
            RepositoryConnectionStatus.PERMISSION_DENIED,
            RepositoryConnectionDetail(
                key="read_access",
                title="读取权限",
                passed=False,
                message="没有权限读取资料库内容。",
            ),
        )
    except OSError as exc:
        return (
            RepositoryConnectionStatus.IO_ERROR,
            RepositoryConnectionDetail(
                key="read_access",
                title="读取权限",
                passed=False,
                message=f"读取资料库内容时发生 IO 异常：{exc}",
            ),
        )
    return (
        RepositoryConnectionStatus.NORMAL,
        RepositoryConnectionDetail(
            key="read_access",
            title="读取权限",
            passed=True,
            message="资料库内容可读取。",
        ),
    )


def _check_free_space(root: Path) -> tuple[RepositoryConnectionStatus, str, int | None]:
    try:
        usage = shutil.disk_usage(root)
    except PermissionError:
        return (
            RepositoryConnectionStatus.PERMISSION_DENIED,
            "没有权限读取资料库所在磁盘的容量信息。",
            None,
        )
    except OSError as exc:
        return (
            RepositoryConnectionStatus.IO_ERROR,
            f"读取资料库剩余空间时发生 IO 异常：{exc}",
            None,
        )
    return (RepositoryConnectionStatus.NORMAL, f"剩余空间可用：{usage.free} 字节。", usage.free)


def _check_directory_structure(
    root: Path,
) -> tuple[RepositoryConnectionStatus, RepositoryConnectionDetail]:
    for directory_name in _REQUIRED_DIRECTORIES:
        status, message = _validate_repository_path(
            root,
            root / directory_name,
            label=directory_name,
            expect_directory=True,
            missing_message=f"资料库缺少标准目录：{directory_name}。",
        )
        if status is not RepositoryConnectionStatus.NORMAL:
            return (
                status,
                RepositoryConnectionDetail(
                    key="directory_structure",
                    title="标准目录结构",
                    passed=False,
                    message=message,
                ),
            )
    return (
        RepositoryConnectionStatus.NORMAL,
        RepositoryConnectionDetail(
            key="directory_structure",
            title="标准目录结构",
            passed=True,
            message="标准目录结构完整。",
        ),
    )


def _check_manifest(
    adapter: RepositoryAdapter,
) -> tuple[RepositoryConnectionStatus, RepositoryConnectionDetail]:
    manifest = adapter.read_manifest()
    if manifest.status is RepositoryStatus.OK:
        return _validate_manifest_payload(manifest)
    if manifest.status is RepositoryStatus.NOT_FOUND:
        return (
            RepositoryConnectionStatus.INVALID_STRUCTURE,
            RepositoryConnectionDetail(
                key="manifest",
                title="Manifest",
                passed=False,
                message="资料库缺少 manifest.json。",
            ),
        )
    if manifest.status is RepositoryStatus.PERMISSION_DENIED:
        return (
            RepositoryConnectionStatus.PERMISSION_DENIED,
            RepositoryConnectionDetail(
                key="manifest",
                title="Manifest",
                passed=False,
                message=manifest.message or "没有权限读取资料库 manifest.json。",
            ),
        )
    if manifest.status is RepositoryStatus.UNAVAILABLE:
        return (
            RepositoryConnectionStatus.OFFLINE,
            RepositoryConnectionDetail(
                key="manifest",
                title="Manifest",
                passed=False,
                message="资料库当前离线，无法读取 manifest.json。",
            ),
        )
    if manifest.status is RepositoryStatus.IO_ERROR:
        return (
            RepositoryConnectionStatus.IO_ERROR,
            RepositoryConnectionDetail(
                key="manifest",
                title="Manifest",
                passed=False,
                message=manifest.message or "读取资料库 manifest.json 时发生 IO 异常。",
            ),
        )
    return (
        RepositoryConnectionStatus.INVALID_STRUCTURE,
        RepositoryConnectionDetail(
            key="manifest",
            title="Manifest",
            passed=False,
            message=manifest.message or "资料库 manifest.json 路径无效。",
        ),
    )


def _validate_manifest_payload(
    manifest: RepositoryManifest,
) -> tuple[RepositoryConnectionStatus, RepositoryConnectionDetail]:
    payload = manifest.payload
    if not isinstance(payload, Mapping):
        return (
            RepositoryConnectionStatus.INCOMPATIBLE_CONFIG,
            RepositoryConnectionDetail(
                key="manifest",
                title="Manifest",
                passed=False,
                message="manifest.json 不是有效的 JSON 对象。",
            ),
        )
    schema_version = payload.get("schema_version")
    if not isinstance(schema_version, int) or schema_version < _MIN_MANIFEST_SCHEMA_VERSION:
        return (
            RepositoryConnectionStatus.INCOMPATIBLE_CONFIG,
            RepositoryConnectionDetail(
                key="manifest",
                title="Manifest",
                passed=False,
                message="manifest.json 缺少兼容的 schema_version。",
            ),
        )
    return (
        RepositoryConnectionStatus.NORMAL,
        RepositoryConnectionDetail(
            key="manifest",
            title="Manifest",
            passed=True,
            message="manifest.json schema_version 兼容。",
        ),
    )


def _check_repository_config(
    root: Path,
) -> tuple[RepositoryConnectionStatus, RepositoryConnectionDetail]:
    config_dir = root / "系统配置"
    dir_status, dir_message = _validate_repository_path(
        root,
        config_dir,
        label="系统配置",
        expect_directory=True,
        missing_message="资料库缺少系统配置目录。",
    )
    if dir_status is not RepositoryConnectionStatus.NORMAL:
        return (
            dir_status,
            RepositoryConnectionDetail(
                key="repository_config",
                title="资料库配置",
                passed=False,
                message=dir_message,
            ),
        )

    config_path = config_dir / "repository-config.json"
    path_status, path_message = _validate_repository_path(
        root,
        config_path,
        label="repository-config.json",
        expect_file=True,
        missing_message="资料库缺少 repository-config.json。",
    )
    if path_status is not RepositoryConnectionStatus.NORMAL:
        return (
            path_status,
            RepositoryConnectionDetail(
                key="repository_config",
                title="资料库配置",
                passed=False,
                message=path_message,
            ),
        )

    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
        RepositoryConfig.from_payload(payload)
    except PermissionError:
        return (
            RepositoryConnectionStatus.PERMISSION_DENIED,
            RepositoryConnectionDetail(
                key="repository_config",
                title="资料库配置",
                passed=False,
                message="没有权限读取资料库配置文件。",
            ),
        )
    except FileNotFoundError:
        return (
            RepositoryConnectionStatus.INVALID_STRUCTURE,
            RepositoryConnectionDetail(
                key="repository_config",
                title="资料库配置",
                passed=False,
                message="资料库缺少 repository-config.json。",
            ),
        )
    except json.JSONDecodeError as exc:
        return (
            RepositoryConnectionStatus.INCOMPATIBLE_CONFIG,
            RepositoryConnectionDetail(
                key="repository_config",
                title="资料库配置",
                passed=False,
                message=f"repository-config.json 不是有效 JSON：{exc}",
            ),
        )
    except ValueError as exc:
        return (
            RepositoryConnectionStatus.INCOMPATIBLE_CONFIG,
            RepositoryConnectionDetail(
                key="repository_config",
                title="资料库配置",
                passed=False,
                message=f"repository-config.json 不兼容：{exc}",
            ),
        )
    except OSError as exc:
        return (
            RepositoryConnectionStatus.IO_ERROR,
            RepositoryConnectionDetail(
                key="repository_config",
                title="资料库配置",
                passed=False,
                message=f"读取 repository-config.json 时发生 IO 异常：{exc}",
            ),
        )
    return (
        RepositoryConnectionStatus.NORMAL,
        RepositoryConnectionDetail(
            key="repository_config",
            title="资料库配置",
            passed=True,
            message="repository-config.json schema/version 兼容。",
        ),
    )


def _check_write_access(
    root: Path,
) -> tuple[RepositoryConnectionStatus, RepositoryConnectionDetail]:
    probe_dir = root / ".connection-probes"
    probe_path = probe_dir / f"{uuid4().hex}.probe"
    path_status, path_message = _validate_repository_path(
        root,
        probe_dir,
        label=".connection-probes",
        expect_directory=True,
        missing_message="",
        allow_missing=True,
    )
    if path_status is not RepositoryConnectionStatus.NORMAL:
        return (
            path_status,
            RepositoryConnectionDetail(
                key="write_access",
                title="写入权限",
                passed=False,
                message=path_message,
            ),
        )

    result_status = RepositoryConnectionStatus.NORMAL
    result_message = "资料库可写，连接测试探针已写入并清理。"
    try:
        probe_dir.mkdir(parents=True, exist_ok=True)
        with probe_path.open("xb") as probe_file:
            probe_file.write(b"repository-connection-probe")
    except PermissionError:
        result_status = RepositoryConnectionStatus.READ_ONLY
        result_message = "资料库当前只读，无法创建连接测试探针文件。"
    except OSError as exc:
        result_status = RepositoryConnectionStatus.IO_ERROR
        result_message = f"写入连接测试探针时发生 IO 异常：{exc}"

    cleanup_error = _cleanup_probe(probe_path, probe_dir)
    if cleanup_error is not None:
        return (
            RepositoryConnectionStatus.IO_ERROR,
            RepositoryConnectionDetail(
                key="write_access",
                title="写入权限",
                passed=False,
                message=f"探针清理失败：{cleanup_error}",
            ),
        )

    if result_status is RepositoryConnectionStatus.NORMAL:
        return (
            RepositoryConnectionStatus.NORMAL,
            RepositoryConnectionDetail(
                key="write_access",
                title="写入权限",
                passed=True,
                message=result_message,
            ),
        )
    return (
        result_status,
        RepositoryConnectionDetail(
            key="write_access",
            title="写入权限",
            passed=False,
            message=result_message,
        ),
    )


def _cleanup_probe(probe_path: Path, probe_dir: Path) -> str | None:
    errors: list[str] = []

    try:
        if probe_path.exists():
            probe_path.unlink()
    except OSError as exc:
        errors.append(f"删除探针文件失败：{exc}")

    try:
        if probe_dir.exists():
            probe_entries = list(probe_dir.iterdir())
            if not probe_entries:
                try:
                    probe_dir.rmdir()
                except OSError as exc:
                    if not _is_probe_directory_race(probe_dir):
                        errors.append(f"清理探针目录失败：{exc}")
    except OSError as exc:
        errors.append(f"清理探针目录失败：{exc}")

    if errors:
        return "；".join(errors)
    return None


def _is_probe_directory_race(probe_dir: Path) -> bool:
    try:
        if not probe_dir.exists():
            return False
        return next(probe_dir.iterdir(), None) is not None
    except OSError:
        return False


def _validate_repository_path(
    root: Path,
    candidate: Path,
    *,
    label: str,
    expect_directory: bool = False,
    expect_file: bool = False,
    missing_message: str,
    allow_missing: bool = False,
) -> tuple[RepositoryConnectionStatus, str]:
    try:
        candidate_exists = candidate.exists()
        if not candidate_exists:
            if allow_missing:
                return (RepositoryConnectionStatus.NORMAL, "")
            return (RepositoryConnectionStatus.INVALID_STRUCTURE, missing_message)
        if not _is_within_repository_root(root, candidate):
            return (
                RepositoryConnectionStatus.INVALID_STRUCTURE,
                f"{label} 路径超出资料库根目录。",
            )
        if expect_directory and not candidate.is_dir():
            return (
                RepositoryConnectionStatus.INVALID_STRUCTURE,
                f"{label} 不是有效目录。",
            )
        if expect_file and not candidate.is_file():
            return (
                RepositoryConnectionStatus.INVALID_STRUCTURE,
                f"{label} 不是有效文件。",
            )
    except PermissionError:
        return (
            RepositoryConnectionStatus.PERMISSION_DENIED,
            f"没有权限检查 {label}。",
        )
    except OSError as exc:
        return (
            RepositoryConnectionStatus.IO_ERROR,
            f"检查 {label} 时发生 IO 异常：{exc}",
        )
    return (RepositoryConnectionStatus.NORMAL, "")


def _is_within_repository_root(root: Path, candidate: Path) -> bool:
    resolved_root = root.resolve(strict=False)
    resolved_candidate = candidate.resolve(strict=False)
    try:
        resolved_candidate.relative_to(resolved_root)
    except ValueError:
        return False
    return True


def _result(
    repository_id: str,
    status: RepositoryConnectionStatus,
    root: Path | None,
    free_bytes: int | None,
    details: list[RepositoryConnectionDetail],
    message: str,
) -> RepositoryConnectionResult:
    return RepositoryConnectionResult(
        repository_id=repository_id,
        status=status,
        root=root,
        free_bytes=free_bytes,
        details=tuple(details),
        message=message,
    )
