from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable
from uuid import uuid4

_SYNC_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_DRIVE_PREFIX_PATTERN = re.compile(r"^[A-Za-z]:")
_TERMINAL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
_WINDOWS_INVALID_CHARS = set('<>:"|?*')


class RepositoryStatus(StrEnum):
    OK = "ok"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    NOT_FOUND = "not_found"
    PERMISSION_DENIED = "permission_denied"
    CONFLICT = "conflict"
    VERIFICATION_FAILED = "verification_failed"
    INVALID_PATH = "invalid_path"
    IO_ERROR = "io_error"


class RepositoryPathError(ValueError):
    pass


@dataclass(frozen=True)
class RepositoryHealth:
    status: RepositoryStatus
    root: Path | None = None
    message: str = ""


@dataclass(frozen=True)
class RemoteEntry:
    name: str
    relative_path: str
    is_directory: bool
    size: int
    sha256: str | None = None


@dataclass(frozen=True)
class DirectoryListing:
    status: RepositoryStatus
    entries: tuple[RemoteEntry, ...] = ()
    message: str = ""


@dataclass(frozen=True)
class DownloadResult:
    status: RepositoryStatus
    remote_ref: str = ""
    local_path: Path | None = None
    size: int | None = None
    sha256: str | None = None
    message: str = ""


@dataclass(frozen=True)
class SyncFileItem:
    local_path: Path
    target_relative_path: str
    size: int
    sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "local_path", Path(self.local_path))
        object.__setattr__(
            self,
            "target_relative_path",
            _normalize_relative_path(self.target_relative_path),
        )
        if self.size < 0:
            raise ValueError("size 必须大于等于 0。")
        if not _SHA256_PATTERN.fullmatch(self.sha256):
            raise ValueError("sha256 必须为 64 位小写十六进制字符串。")


@dataclass(frozen=True)
class SyncPackage:
    sync_id: str
    files: tuple[SyncFileItem, ...]

    def __post_init__(self) -> None:
        if not _SYNC_ID_PATTERN.fullmatch(self.sync_id):
            raise ValueError("sync_id 格式无效。")
        _validate_windows_name_component(self.sync_id, field_label="sync_id")
        files = tuple(self.files)
        if not files:
            raise ValueError("files 至少需要包含一个文件。")
        target_paths = [item.target_relative_path for item in files]
        if len(target_paths) != len(set(target_paths)):
            raise ValueError("target_relative_path 不能重复。")
        object.__setattr__(self, "files", files)


@dataclass(frozen=True)
class StagedSyncFile:
    target_relative_path: str
    staged_path: Path
    size: int
    sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "target_relative_path",
            _normalize_relative_path(self.target_relative_path),
        )
        object.__setattr__(self, "staged_path", Path(self.staged_path))
        if self.size < 0:
            raise ValueError("size 必须大于等于 0。")
        if not _SHA256_PATTERN.fullmatch(self.sha256):
            raise ValueError("sha256 必须为 64 位小写十六进制字符串。")


@dataclass(frozen=True)
class StagedUpload:
    status: RepositoryStatus
    sync_id: str
    staging_root: Path
    files: tuple[StagedSyncFile, ...] = ()
    message: str = ""

    def __post_init__(self) -> None:
        if self.sync_id and not _SYNC_ID_PATTERN.fullmatch(self.sync_id):
            raise ValueError("sync_id 格式无效。")
        object.__setattr__(self, "staging_root", Path(self.staging_root))
        object.__setattr__(self, "files", tuple(self.files))


@dataclass(frozen=True)
class VerificationResult:
    status: RepositoryStatus
    files: tuple[StagedSyncFile, ...] = ()
    message: str = ""


@dataclass(frozen=True)
class PublishResult:
    status: RepositoryStatus
    published_paths: tuple[Path, ...] = ()
    conflicts: tuple[str, ...] = ()
    message: str = ""


@dataclass(frozen=True)
class RepositoryManifest:
    status: RepositoryStatus
    manifest_path: Path | None = None
    payload: dict[str, object] | None = None
    message: str = ""


@dataclass(frozen=True)
class TerminalHeartbeat:
    terminal_id: str
    terminal_name: str
    active_repository: str
    timestamp: str
    project_root: str
    platform_version: str

    def __post_init__(self) -> None:
        if not _TERMINAL_ID_PATTERN.fullmatch(self.terminal_id):
            raise ValueError("terminal_id 格式无效，必须为安全文件名。")
        _validate_windows_name_component(self.terminal_id, field_label="terminal_id")


@dataclass(frozen=True)
class HeartbeatWriteResult:
    status: RepositoryStatus
    heartbeat_path: Path | None = None
    message: str = ""


@runtime_checkable
class RepositoryAdapter(Protocol):
    root: Path | None

    def health(self) -> RepositoryHealth: ...

    def list_sources(self, relative_path: str) -> DirectoryListing: ...

    def download(self, remote_ref: str, local_target: Path) -> DownloadResult: ...

    def stage_upload(self, package: SyncPackage) -> StagedUpload: ...

    def verify_upload(self, staged: StagedUpload) -> VerificationResult: ...

    def publish(self, staged: StagedUpload) -> PublishResult: ...

    def read_manifest(self) -> RepositoryManifest: ...

    def write_terminal_heartbeat(self, heartbeat: TerminalHeartbeat) -> HeartbeatWriteResult: ...


class _FileSystemRepositoryAdapter:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def health(self) -> RepositoryHealth:
        try:
            root = self._resolved_root()
            if self.root.exists() and self.root.is_dir():
                return RepositoryHealth(status=RepositoryStatus.AVAILABLE, root=root)
            return RepositoryHealth(
                status=RepositoryStatus.UNAVAILABLE,
                root=self.root,
                message="资料库根目录不可用。",
            )
        except PermissionError:
            return RepositoryHealth(
                status=RepositoryStatus.PERMISSION_DENIED,
                root=self.root,
                message="资料库根目录无权限访问。",
            )
        except OSError as exc:
            return RepositoryHealth(
                status=RepositoryStatus.IO_ERROR,
                root=self.root,
                message=str(exc),
            )

    def list_sources(self, relative_path: str) -> DirectoryListing:
        try:
            normalized = _normalize_relative_path(relative_path, allow_empty=True)
            directory = self._repository_path(normalized)
            if not directory.exists() or not directory.is_dir():
                return DirectoryListing(status=RepositoryStatus.NOT_FOUND, message="目录不存在。")

            entries: list[RemoteEntry] = []
            for child in sorted(directory.iterdir(), key=lambda item: item.name):
                self._ensure_inside_root(child)
                relative = child.relative_to(self.root).as_posix()
                entries.append(
                    RemoteEntry(
                        name=child.name,
                        relative_path=relative,
                        is_directory=child.is_dir(),
                        size=child.stat().st_size if child.is_file() else 0,
                        sha256=_file_sha256(child) if child.is_file() else None,
                    )
                )
            return DirectoryListing(status=RepositoryStatus.OK, entries=tuple(entries))
        except (RepositoryPathError, ValueError) as exc:
            return DirectoryListing(status=RepositoryStatus.INVALID_PATH, message=str(exc))
        except PermissionError:
            return DirectoryListing(
                status=RepositoryStatus.PERMISSION_DENIED,
                message="目录无权限访问。",
            )
        except OSError as exc:
            return DirectoryListing(status=RepositoryStatus.IO_ERROR, message=str(exc))

    def download(self, remote_ref: str, local_target: Path) -> DownloadResult:
        target_path = Path(local_target)
        temp_path: Path | None = None
        try:
            normalized = _normalize_relative_path(remote_ref)
            source_path = self._repository_path(normalized)
            if not source_path.exists() or not source_path.is_file():
                return DownloadResult(status=RepositoryStatus.NOT_FOUND, remote_ref=normalized)

            source_sha256 = _file_sha256(source_path)
            source_size = source_path.stat().st_size
            if target_path.exists():
                if not target_path.is_file():
                    return DownloadResult(
                        status=RepositoryStatus.CONFLICT,
                        remote_ref=normalized,
                        local_path=target_path,
                        message="下载目标已存在且不是文件。",
                    )
                if _file_sha256(target_path) != source_sha256:
                    return DownloadResult(
                        status=RepositoryStatus.CONFLICT,
                        remote_ref=normalized,
                        local_path=target_path,
                        size=source_size,
                        sha256=source_sha256,
                        message="下载目标已存在不同内容文件。",
                    )
                return DownloadResult(
                    status=RepositoryStatus.OK,
                    remote_ref=normalized,
                    local_path=target_path,
                    size=source_size,
                    sha256=source_sha256,
                )

            target_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = _temp_path_for(target_path)
            shutil.copyfile(source_path, temp_path)
            _assert_file_matches(temp_path, source_size, source_sha256)
            temp_path.replace(target_path)
            temp_path = None
            return DownloadResult(
                status=RepositoryStatus.OK,
                remote_ref=normalized,
                local_path=target_path,
                size=source_size,
                sha256=source_sha256,
            )
        except (RepositoryPathError, ValueError) as exc:
            return DownloadResult(
                status=RepositoryStatus.INVALID_PATH,
                remote_ref=remote_ref,
                local_path=target_path,
                message=str(exc),
            )
        except PermissionError:
            return DownloadResult(
                status=RepositoryStatus.PERMISSION_DENIED,
                remote_ref=remote_ref,
                local_path=target_path,
            )
        except OSError as exc:
            return DownloadResult(
                status=RepositoryStatus.IO_ERROR,
                remote_ref=remote_ref,
                local_path=target_path,
                message=str(exc),
            )
        finally:
            _cleanup_file(temp_path)

    def stage_upload(self, package: SyncPackage) -> StagedUpload:
        staging_root = self.root / ".incoming" / package.sync_id
        staged_files: list[StagedSyncFile] = []
        created = False
        try:
            incoming_root = self._repository_path(".incoming")
            expected_root = self._repository_path(f".incoming/{package.sync_id}")
            if staging_root.resolve(strict=False) != expected_root.resolve(strict=False):
                raise RepositoryPathError("暂存目录路径无效。")
            if staging_root.exists():
                return StagedUpload(
                    status=RepositoryStatus.CONFLICT,
                    sync_id=package.sync_id,
                    staging_root=staging_root,
                    message="同 sync_id 的暂存目录已存在，不能复用。",
                )

            incoming_root.mkdir(parents=True, exist_ok=True)
            self._ensure_inside_root(incoming_root)
            staging_root.mkdir(parents=True, exist_ok=False)
            self._ensure_inside_root(staging_root)
            created = True

            for file_item in package.files:
                if not file_item.local_path.exists() or not file_item.local_path.is_file():
                    raise FileNotFoundError(f"源文件不存在：{file_item.local_path}")
                staged_path = self._staged_file_path(staging_root, file_item.target_relative_path)
                staged_path.parent.mkdir(parents=True, exist_ok=True)
                self._ensure_inside_root(staged_path.parent)
                shutil.copyfile(file_item.local_path, staged_path)
                _assert_file_matches(staged_path, file_item.size, file_item.sha256)
                staged_files.append(
                    StagedSyncFile(
                        target_relative_path=file_item.target_relative_path,
                        staged_path=staged_path,
                        size=file_item.size,
                        sha256=file_item.sha256,
                    )
                )
        except RepositoryPathError as exc:
            if created:
                _cleanup_tree(staging_root)
            return StagedUpload(
                status=RepositoryStatus.INVALID_PATH,
                sync_id=package.sync_id,
                staging_root=staging_root,
                message=str(exc),
            )
        except FileNotFoundError as exc:
            if created:
                _cleanup_tree(staging_root)
            return StagedUpload(
                status=RepositoryStatus.NOT_FOUND,
                sync_id=package.sync_id,
                staging_root=staging_root,
                message=str(exc),
            )
        except PermissionError:
            if created:
                _cleanup_tree(staging_root)
            return StagedUpload(
                status=RepositoryStatus.PERMISSION_DENIED,
                sync_id=package.sync_id,
                staging_root=staging_root,
            )
        except ValueError:
            if created:
                _cleanup_tree(staging_root)
            return StagedUpload(
                status=RepositoryStatus.VERIFICATION_FAILED,
                sync_id=package.sync_id,
                staging_root=staging_root,
                message="暂存文件与声明的 size 或 sha256 不一致。",
            )
        except OSError as exc:
            if created:
                _cleanup_tree(staging_root)
            return StagedUpload(
                status=RepositoryStatus.IO_ERROR,
                sync_id=package.sync_id,
                staging_root=staging_root,
                message=str(exc),
            )

        return StagedUpload(
            status=RepositoryStatus.OK,
            sync_id=package.sync_id,
            staging_root=staging_root,
            files=tuple(staged_files),
        )

    def verify_upload(self, staged: StagedUpload) -> VerificationResult:
        if staged.status is not RepositoryStatus.OK:
            return VerificationResult(
                status=staged.status,
                files=staged.files,
                message=staged.message,
            )
        try:
            self._validate_staged_upload(staged)
            return VerificationResult(status=RepositoryStatus.OK, files=staged.files)
        except RepositoryPathError as exc:
            return VerificationResult(
                status=RepositoryStatus.INVALID_PATH,
                files=staged.files,
                message=str(exc),
            )
        except PermissionError:
            return VerificationResult(
                status=RepositoryStatus.PERMISSION_DENIED,
                files=staged.files,
            )
        except FileNotFoundError as exc:
            return VerificationResult(
                status=RepositoryStatus.NOT_FOUND,
                files=staged.files,
                message=str(exc),
            )
        except ValueError as exc:
            return VerificationResult(
                status=RepositoryStatus.VERIFICATION_FAILED,
                files=staged.files,
                message=str(exc),
            )
        except OSError as exc:
            return VerificationResult(
                status=RepositoryStatus.IO_ERROR,
                files=staged.files,
                message=str(exc),
            )

    def publish(self, staged: StagedUpload) -> PublishResult:
        if staged.status is not RepositoryStatus.OK:
            return PublishResult(status=staged.status, message=staged.message)

        verification = self.verify_upload(staged)
        if verification.status is not RepositoryStatus.OK:
            return PublishResult(
                status=verification.status,
                message=verification.message,
            )

        temp_files: list[tuple[Path, Path]] = []
        created_finals: list[tuple[Path, str]] = []
        published_paths: list[Path] = []
        try:
            planned_targets: list[tuple[StagedSyncFile, Path]] = []
            conflicts: list[str] = []
            for staged_file in staged.files:
                final_path = self._repository_path(staged_file.target_relative_path)
                planned_targets.append((staged_file, final_path))
                if final_path.exists():
                    if not final_path.is_file():
                        conflicts.append(staged_file.target_relative_path)
                        continue
                    if _file_sha256(final_path) != staged_file.sha256:
                        conflicts.append(staged_file.target_relative_path)
            if conflicts:
                return PublishResult(
                    status=RepositoryStatus.CONFLICT,
                    conflicts=tuple(conflicts),
                    message="正式目录存在同名不同内容文件。",
                )

            for staged_file, final_path in planned_targets:
                published_paths.append(final_path)
                if final_path.exists():
                    continue
                final_path.parent.mkdir(parents=True, exist_ok=True)
                self._ensure_inside_root(final_path.parent)
                temp_path = _temp_path_for(final_path)
                shutil.copyfile(staged_file.staged_path, temp_path)
                _assert_file_matches(temp_path, staged_file.size, staged_file.sha256)
                temp_files.append((temp_path, final_path, staged_file.size, staged_file.sha256))

            for temp_path, final_path, expected_size, expected_sha256 in temp_files:
                relative_path = _normalize_relative_path(str(final_path.relative_to(self.root)))
                temp_sha256 = _file_sha256(temp_path)
                if final_path.exists():
                    existing_sha256 = _file_sha256(final_path) if final_path.is_file() else None
                    if not final_path.is_file() or existing_sha256 != temp_sha256:
                        _rollback_created_finals(created_finals)
                        return PublishResult(
                            status=RepositoryStatus.CONFLICT,
                            conflicts=(relative_path,),
                            message="正式目录出现新的同名冲突文件。",
                        )
                    _cleanup_file(temp_path)
                    continue
                try:
                    os.link(temp_path, final_path)
                except FileExistsError:
                    existing_sha256 = _file_sha256(final_path) if final_path.is_file() else None
                    if not final_path.is_file() or existing_sha256 != temp_sha256:
                        _rollback_created_finals(created_finals)
                        return PublishResult(
                            status=RepositoryStatus.CONFLICT,
                            conflicts=(relative_path,),
                            message="正式目录出现新的同名冲突文件。",
                        )
                    _cleanup_file(temp_path)
                    continue
                except OSError:
                    try:
                        _copy_file_exclusive(
                            temp_path,
                            final_path,
                            expected_size=expected_size,
                            expected_sha256=expected_sha256,
                        )
                    except FileExistsError:
                        existing_sha256 = _file_sha256(final_path) if final_path.is_file() else None
                        if not final_path.is_file() or existing_sha256 != temp_sha256:
                            _rollback_created_finals(created_finals)
                            return PublishResult(
                                status=RepositoryStatus.CONFLICT,
                                conflicts=(relative_path,),
                                message="正式目录出现新的同名冲突文件。",
                            )
                        _cleanup_file(temp_path)
                        continue
                created_finals.append((final_path, temp_sha256))
                _cleanup_file(temp_path)
            return PublishResult(
                status=RepositoryStatus.OK,
                published_paths=tuple(published_paths),
            )
        except RepositoryPathError as exc:
            _rollback_created_finals(created_finals)
            return PublishResult(status=RepositoryStatus.INVALID_PATH, message=str(exc))
        except PermissionError:
            _rollback_created_finals(created_finals)
            return PublishResult(status=RepositoryStatus.PERMISSION_DENIED)
        except ValueError as exc:
            _rollback_created_finals(created_finals)
            return PublishResult(
                status=RepositoryStatus.VERIFICATION_FAILED,
                message=str(exc),
            )
        except OSError as exc:
            _rollback_created_finals(created_finals)
            return PublishResult(status=RepositoryStatus.IO_ERROR, message=str(exc))
        finally:
            for temp_path, _final_path, _expected_size, _expected_sha256 in temp_files:
                _cleanup_file(temp_path)
            _cleanup_tree(staged.staging_root)

    def read_manifest(self) -> RepositoryManifest:
        manifest_path = self.root / "数据库" / "manifest.json"
        try:
            manifest_path = self._repository_path("数据库/manifest.json")
            if not manifest_path.exists() or not manifest_path.is_file():
                return RepositoryManifest(
                    status=RepositoryStatus.NOT_FOUND,
                    manifest_path=manifest_path,
                    payload=None,
                )
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return RepositoryManifest(
                    status=RepositoryStatus.IO_ERROR,
                    manifest_path=manifest_path,
                    payload=None,
                    message="manifest.json 必须为 JSON 对象。",
                )
            return RepositoryManifest(
                status=RepositoryStatus.OK,
                manifest_path=manifest_path,
                payload=payload,
            )
        except RepositoryPathError as exc:
            return RepositoryManifest(
                status=RepositoryStatus.INVALID_PATH,
                manifest_path=manifest_path,
                payload=None,
                message=str(exc),
            )
        except PermissionError:
            return RepositoryManifest(
                status=RepositoryStatus.PERMISSION_DENIED,
                manifest_path=manifest_path,
                payload=None,
            )
        except (OSError, json.JSONDecodeError) as exc:
            return RepositoryManifest(
                status=RepositoryStatus.IO_ERROR,
                manifest_path=manifest_path,
                payload=None,
                message=str(exc),
            )

    def write_terminal_heartbeat(self, heartbeat: TerminalHeartbeat) -> HeartbeatWriteResult:
        heartbeat_path = self.root / "系统配置" / "终端状态" / f"{heartbeat.terminal_id}.json"
        temp_path: Path | None = None
        try:
            heartbeat_dir = self._repository_path("系统配置/终端状态")
            heartbeat_dir.mkdir(parents=True, exist_ok=True)
            self._ensure_inside_root(heartbeat_dir)
            heartbeat_path = self._repository_path(
                f"系统配置/终端状态/{heartbeat.terminal_id}.json"
            )
            temp_path = _temp_path_for(heartbeat_path)
            temp_path.write_text(
                json.dumps(asdict(heartbeat), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temp_path.replace(heartbeat_path)
            temp_path = None
            return HeartbeatWriteResult(status=RepositoryStatus.OK, heartbeat_path=heartbeat_path)
        except RepositoryPathError as exc:
            return HeartbeatWriteResult(
                status=RepositoryStatus.INVALID_PATH,
                heartbeat_path=heartbeat_path,
                message=str(exc),
            )
        except PermissionError:
            return HeartbeatWriteResult(
                status=RepositoryStatus.PERMISSION_DENIED,
                heartbeat_path=heartbeat_path,
            )
        except OSError as exc:
            return HeartbeatWriteResult(
                status=RepositoryStatus.IO_ERROR,
                heartbeat_path=heartbeat_path,
                message=str(exc),
            )
        finally:
            _cleanup_file(temp_path)

    def _resolved_root(self) -> Path:
        return self.root.resolve(strict=False)

    def _ensure_inside_root(self, path: Path) -> Path:
        root = self._resolved_root()
        candidate = Path(path).resolve(strict=False)
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise RepositoryPathError("路径超出资料库根目录。") from exc
        return candidate

    def _repository_path(self, relative_path: str) -> Path:
        normalized = _normalize_relative_path(relative_path, allow_empty=True)
        candidate = self.root if not normalized else self.root / Path(normalized)
        self._ensure_inside_root(candidate)
        return candidate

    def _staged_file_path(self, staging_root: Path, target_relative_path: str) -> Path:
        normalized = _normalize_relative_path(target_relative_path)
        staged_path = staging_root / Path(normalized)
        expected_path = (staging_root / Path(normalized)).resolve(strict=False)
        actual_path = self._ensure_inside_root(staged_path)
        if actual_path != expected_path:
            raise RepositoryPathError("暂存文件路径无效。")
        self._ensure_inside_root(staging_root)
        return staged_path

    def _validate_staged_upload(self, staged: StagedUpload) -> None:
        expected_root = self._repository_path(f".incoming/{staged.sync_id}")
        if staged.staging_root.resolve(strict=False) != expected_root.resolve(strict=False):
            raise RepositoryPathError("staging_root 不在预期的暂存目录中。")
        self._ensure_inside_root(staged.staging_root)
        for staged_file in staged.files:
            expected_path = self._staged_file_path(
                staged.staging_root,
                staged_file.target_relative_path,
            )
            if staged_file.staged_path.resolve(strict=False) != expected_path.resolve(strict=False):
                raise RepositoryPathError("暂存文件路径与目标路径不一致。")
            if not staged_file.staged_path.exists() or not staged_file.staged_path.is_file():
                raise FileNotFoundError(f"暂存文件不存在：{staged_file.staged_path}")
            _assert_file_matches(staged_file.staged_path, staged_file.size, staged_file.sha256)


class LocalRepositoryAdapter(_FileSystemRepositoryAdapter):
    pass


class LanFileRepositoryAdapter(_FileSystemRepositoryAdapter):
    pass


class WeComDriveRepositoryAdapter(_FileSystemRepositoryAdapter):
    def __init__(self, root: Path | None) -> None:
        self.root = Path(root) if root is not None else None

    def health(self) -> RepositoryHealth:
        if self.root is None:
            return RepositoryHealth(
                status=RepositoryStatus.UNAVAILABLE,
                root=None,
                message="企业微信微盘同步目录不可用。",
            )
        return super().health()

    def list_sources(self, relative_path: str) -> DirectoryListing:
        if self.root is None:
            return DirectoryListing(
                status=RepositoryStatus.UNAVAILABLE,
                message="企业微信微盘同步目录不可用。",
            )
        return super().list_sources(relative_path)

    def download(self, remote_ref: str, local_target: Path) -> DownloadResult:
        if self.root is None:
            return DownloadResult(
                status=RepositoryStatus.UNAVAILABLE,
                remote_ref=remote_ref,
                local_path=Path(local_target),
            )
        return super().download(remote_ref, local_target)

    def stage_upload(self, package: SyncPackage) -> StagedUpload:
        if self.root is None:
            return StagedUpload(
                status=RepositoryStatus.UNAVAILABLE,
                sync_id=package.sync_id,
                staging_root=Path("."),
                message="企业微信微盘同步目录不可用。",
            )
        return super().stage_upload(package)

    def verify_upload(self, staged: StagedUpload) -> VerificationResult:
        if self.root is None:
            return VerificationResult(
                status=RepositoryStatus.UNAVAILABLE,
                files=staged.files,
                message="企业微信微盘同步目录不可用。",
            )
        return super().verify_upload(staged)

    def publish(self, staged: StagedUpload) -> PublishResult:
        if self.root is None:
            return PublishResult(
                status=RepositoryStatus.UNAVAILABLE,
                message="企业微信微盘同步目录不可用。",
            )
        return super().publish(staged)

    def read_manifest(self) -> RepositoryManifest:
        if self.root is None:
            return RepositoryManifest(
                status=RepositoryStatus.UNAVAILABLE,
                payload=None,
                message="企业微信微盘同步目录不可用。",
            )
        return super().read_manifest()

    def write_terminal_heartbeat(self, heartbeat: TerminalHeartbeat) -> HeartbeatWriteResult:
        if self.root is None:
            return HeartbeatWriteResult(
                status=RepositoryStatus.UNAVAILABLE,
                message="企业微信微盘同步目录不可用。",
            )
        return super().write_terminal_heartbeat(heartbeat)


def _normalize_relative_path(relative_path: str, *, allow_empty: bool = False) -> str:
    raw = "" if relative_path is None else str(relative_path)
    if not raw:
        if allow_empty:
            return ""
        raise ValueError("资料库内路径必须为相对路径。")
    if raw != raw.strip():
        raise ValueError("资料库内相对路径不能包含首尾空白。")
    if raw.startswith(("/", "\\")) or _DRIVE_PREFIX_PATTERN.match(raw):
        raise ValueError("资料库内路径必须为相对路径。")

    normalized = raw.replace("\\", "/")
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("资料库内相对路径无效。")
    for part in parts:
        _validate_windows_name_component(part, field_label="资料库内相对路径")
    return "/".join(parts)


def _validate_windows_name_component(component: str, *, field_label: str) -> None:
    if component in {".", ".."}:
        raise ValueError(f"{field_label} 格式无效，必须符合 Windows 安全文件名规则。")
    if component.endswith((" ", ".")):
        raise ValueError(f"{field_label} 格式无效，必须符合 Windows 安全文件名规则。")
    stem = component.split(".", 1)[0]
    if stem.endswith((" ", ".")):
        raise ValueError(f"{field_label} 格式无效，必须符合 Windows 安全文件名规则。")
    if any(ord(char) < 32 for char in component):
        raise ValueError(f"{field_label} 格式无效，必须符合 Windows 安全文件名规则。")
    if any(char in _WINDOWS_INVALID_CHARS for char in component):
        raise ValueError(f"{field_label} 格式无效，必须符合 Windows 安全文件名规则。")
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"{field_label} 格式无效，必须符合 Windows 安全文件名规则。")


def _copy_file_exclusive(
    source_path: Path,
    target_path: Path,
    *,
    expected_size: int,
    expected_sha256: str,
) -> None:
    created_target = False
    try:
        with source_path.open("rb") as source_file:
            with target_path.open("xb") as target_file:
                created_target = True
                shutil.copyfileobj(source_file, target_file, length=1024 * 1024)
        _assert_file_matches(target_path, expected_size, expected_sha256)
    except Exception:
        if created_target:
            _cleanup_file(target_path)
        raise


def _assert_file_matches(path: Path, expected_size: int, expected_sha256: str) -> None:
    actual_size = path.stat().st_size
    actual_sha256 = _file_sha256(path)
    if actual_size != expected_size or actual_sha256 != expected_sha256:
        raise ValueError("文件的 size 或 sha256 与声明值不一致。")


def _temp_path_for(target_path: Path) -> Path:
    return target_path.parent / f".{target_path.name}.{uuid4().hex}.tmp"


def _cleanup_tree(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists():
            shutil.rmtree(path)
    except OSError:
        pass


def _rollback_created_finals(created_finals: list[tuple[Path, str]]) -> None:
    for path, expected_sha256 in created_finals:
        try:
            if path.exists() and path.is_file() and _file_sha256(path) == expected_sha256:
                path.unlink()
        except OSError:
            pass


def _cleanup_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
