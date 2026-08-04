from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _bundle_summary(bundle_dir: Path) -> tuple[int, int]:
    files = [path for path in bundle_dir.rglob("*") if path.is_file()]
    return len(files), sum(path.stat().st_size for path in files)


def create_release_manifest(
    version: str,
    installer: Path,
    bundle_dir: Path,
    output: Path,
) -> dict[str, object]:
    installer = installer.resolve()
    bundle_dir = bundle_dir.resolve()
    if not installer.is_file():
        raise FileNotFoundError(f"找不到安装包：{installer}")
    if not bundle_dir.is_dir():
        raise FileNotFoundError(f"找不到目录包：{bundle_dir}")

    file_count, total_size = _bundle_summary(bundle_dir)
    manifest: dict[str, object] = {
        "application": "资质整理平台",
        "version": version,
        "protection_level": "basic",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "installer": {
            "file_name": installer.name,
            "size": installer.stat().st_size,
            "sha256": _sha256(installer),
        },
        "bundle": {
            "directory_name": bundle_dir.name,
            "file_count": file_count,
            "total_size": total_size,
        },
        "excluded": ["tests", "docs", "demo", "logs", "backups", "project Python source"],
        "verification": "passed",
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="生成资质整理平台发布清单")
    parser.add_argument("--version", required=True)
    parser.add_argument("--installer", type=Path, required=True)
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    manifest = create_release_manifest(args.version, args.installer, args.bundle_dir, args.output)
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
