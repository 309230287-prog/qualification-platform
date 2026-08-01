from __future__ import annotations

import argparse
import json
from pathlib import Path


class DeliveryVerificationError(RuntimeError):
    pass


def _bundle_summary(bundle_dir: Path) -> tuple[int, int]:
    files = [path for path in bundle_dir.rglob("*") if path.is_file()]
    return len(files), sum(path.stat().st_size for path in files)


def verify_delivery_bundle(bundle_dir: Path) -> dict[str, object]:
    bundle_dir = bundle_dir.resolve()
    required = [
        bundle_dir / "QualificationPlatform.exe",
        bundle_dir / "_internal" / "app" / "web" / "index.html",
        bundle_dir / "_internal" / "app" / "web" / "phase2.html",
        bundle_dir / "_internal" / "app" / "web" / "phase3.html",
        bundle_dir / "_internal" / "app" / "web" / "phase4-production.js",
        bundle_dir / "_internal" / "app" / "web" / "phase4-production.css",
        bundle_dir / "_internal" / "app" / "web" / "检测电子章.png",
        bundle_dir
        / "_internal"
        / "native"
        / "poppler"
        / "Library"
        / "bin"
        / "pdftoppm.exe",
        bundle_dir
        / "_internal"
        / "native"
        / "ocr"
        / "ppocrv5"
        / "detection"
        / "inference.json",
        bundle_dir
        / "_internal"
        / "native"
        / "ocr"
        / "ppocrv5"
        / "detection"
        / "inference.pdiparams",
        bundle_dir
        / "_internal"
        / "native"
        / "ocr"
        / "ppocrv5"
        / "recognition"
        / "inference.json",
        bundle_dir
        / "_internal"
        / "native"
        / "ocr"
        / "ppocrv5"
        / "recognition"
        / "inference.pdiparams",
        bundle_dir
        / "_internal"
        / "native"
        / "ocr"
        / "ppstructurev3"
        / "layout_detection"
        / "inference.json",
        bundle_dir
        / "_internal"
        / "native"
        / "ocr"
        / "ppstructurev3"
        / "layout_detection"
        / "inference.pdiparams",
        bundle_dir
        / "_internal"
        / "native"
        / "ocr"
        / "rapidocr-ppocrv5"
        / "classification"
        / "model.onnx",
        bundle_dir / "_internal" / "paddle" / "base" / "libpaddle.pyd",
        bundle_dir / "_internal" / "webview" / "js" / "api.js",
        bundle_dir / "_internal" / "pythonnet" / "runtime" / "Python.Runtime.dll",
    ]
    missing = [str(path.relative_to(bundle_dir)) for path in required if not path.is_file()]
    if missing:
        raise DeliveryVerificationError(f"Bundle missing required files: {', '.join(missing)}")

    metadata_files = tuple(
        (bundle_dir / "_internal").glob("paddlepaddle-*.dist-info/METADATA")
    )
    if not metadata_files:
        raise DeliveryVerificationError(
            "Bundle missing required files: _internal/paddlepaddle-*.dist-info/METADATA"
        )

    forbidden_directories = {"tests", "test", "docs", "demo", "demo-v2", "logs", "backups"}
    leaked_directories = sorted(
        str(path.relative_to(bundle_dir))
        for path in bundle_dir.rglob("*")
        if path.is_dir() and path.name.casefold() in forbidden_directories
    )
    if leaked_directories:
        raise DeliveryVerificationError(
            f"Bundle contains development directories: {', '.join(leaked_directories)}"
        )

    leaked_sources = sorted(
        str(path.relative_to(bundle_dir))
        for path in bundle_dir.rglob("*.py")
        if "app" in {part.casefold() for part in path.relative_to(bundle_dir).parts}
    )
    if leaked_sources:
        raise DeliveryVerificationError(
            f"Bundle contains project Python source: {', '.join(leaked_sources)}"
        )

    sensitive_markers = ("D:\\Users\\weis", "C:\\Users\\weis", "AppData\\Local\\Temp")
    leaked_markers: list[str] = []
    for path in bundle_dir.rglob("*"):
        if not path.is_file() or path.suffix.casefold() not in {".html", ".json", ".txt", ".ini"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if any(marker.casefold() in text.casefold() for marker in sensitive_markers):
            leaked_markers.append(str(path.relative_to(bundle_dir)))
    if leaked_markers:
        raise DeliveryVerificationError(
            f"Bundle contains development paths: {', '.join(sorted(leaked_markers))}"
        )

    file_count, total_size = _bundle_summary(bundle_dir)
    return {
        "status": "passed",
        "protection_level": "basic",
        "file_count": file_count,
        "total_size": total_size,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="验证资质整理平台基础保护目录包")
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    report = verify_delivery_bundle(args.bundle_dir)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
