from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path

from app.core.repository_adapter import DownloadResult, RepositoryStatus


class RemoteDownloadIntegrityError(ValueError):
    pass


def verify_download_result(
    remote_ref: str,
    local_target: Path,
    result: DownloadResult,
) -> None:
    target = Path(local_target)
    if result.status is not RepositoryStatus.OK:
        raise RemoteDownloadIntegrityError(f"下载状态不是成功：{remote_ref}")
    if not target.is_file():
        raise RemoteDownloadIntegrityError(f"未生成本地文件：{remote_ref}")
    if result.size is None or result.sha256 is None:
        raise RemoteDownloadIntegrityError(f"缺少大小或 SHA-256：{remote_ref}")

    actual_size = target.stat().st_size
    actual_sha256 = _sha256(target)
    if actual_size != result.size or actual_sha256.casefold() != result.sha256.casefold():
        raise RemoteDownloadIntegrityError(f"大小或 SHA-256 不一致：{remote_ref}")


def verify_download_set(staging_root: Path, expected_targets: Iterable[Path]) -> None:
    root = Path(staging_root).resolve()
    expected = {_inside_root(root, Path(path).resolve()) for path in expected_targets}
    actual = {_inside_root(root, path.resolve()) for path in root.rglob("*") if path.is_file()}
    if actual != expected:
        raise RemoteDownloadIntegrityError(
            f"下载文件数量或清单不一致：应有 {len(expected)} 个，实际 {len(actual)} 个。"
        )


def _inside_root(root: Path, candidate: Path) -> Path:
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise RemoteDownloadIntegrityError("下载目标不在本地暂存目录内。") from exc
    return candidate


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
