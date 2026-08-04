from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

HtmlMinifier = Callable[[Path, Path], None]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _assert_safe_stage(project_root: Path, stage_root: Path) -> None:
    project_root = project_root.resolve()
    stage_root = stage_root.resolve()
    packaging_root = (project_root / "packaging").resolve()
    if stage_root == project_root or not stage_root.is_relative_to(packaging_root):
        raise ValueError("交付暂存目录必须位于项目 packaging 目录内。")


def _default_minifier(project_root: Path) -> HtmlMinifier:
    executable = project_root / "node_modules" / ".bin" / "html-minifier-terser.cmd"
    if not executable.is_file():
        raise FileNotFoundError("缺少前端构建依赖，请先执行 npm install。")

    def minify(source: Path, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                str(executable),
                str(source),
                "--output",
                str(destination),
                "--collapse-whitespace",
                "--remove-comments",
                "--remove-redundant-attributes",
                "--remove-script-type-attributes",
                "--remove-style-link-type-attributes",
                "--use-short-doctype",
                "--minify-css",
                "true",
                "--minify-js",
                "true",
            ],
            check=True,
            cwd=project_root,
            creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )

    return minify


def prepare_delivery(
    project_root: Path,
    stage_root: Path,
    *,
    html_minifier: HtmlMinifier | None = None,
) -> dict[str, object]:
    project_root = project_root.resolve()
    stage_root = stage_root.resolve()
    _assert_safe_stage(project_root, stage_root)

    source_web = project_root / "app" / "web"
    if not source_web.is_dir():
        raise FileNotFoundError(f"找不到生产前端目录：{source_web}")

    if stage_root.exists():
        shutil.rmtree(stage_root)
    destination_web = stage_root / "app" / "web"
    destination_web.mkdir(parents=True)
    minify = html_minifier or _default_minifier(project_root)

    for source in sorted(source_web.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(source_web)
        destination = destination_web / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.suffix.casefold() == ".html":
            minify(source, destination)
        else:
            shutil.copy2(source, destination)

    files = []
    for path in sorted(destination_web.rglob("*")):
        if path.is_file():
            files.append(
                {
                    "path": path.relative_to(stage_root).as_posix(),
                    "size": path.stat().st_size,
                    "sha256": _sha256(path),
                }
            )

    required = {
        "app/web/index.html",
        "app/web/phase2.html",
        "app/web/phase3.html",
        "app/web/phase4-production.js",
        "app/web/phase4-production.css",
        "app/web/检测电子章.png",
    }
    staged_paths = {str(item["path"]) for item in files}
    missing = sorted(required - staged_paths)
    if missing:
        raise RuntimeError(f"交付暂存目录缺少必要资源：{', '.join(missing)}")

    manifest: dict[str, object] = {
        "protection_level": "basic",
        "source_root": "app/web",
        "file_count": len(files),
        "files": files,
        "excluded": ["tests", "docs", "demo", "logs", "backups", "*.py source"],
    }
    manifest_path = stage_root / "delivery-stage-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="准备资质整理平台基础保护交付暂存目录")
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--stage-root", type=Path, required=True)
    args = parser.parse_args()
    manifest = prepare_delivery(args.project_root, args.stage_root)
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
