import hashlib
import json
from pathlib import Path

import pytest

from scripts.create_release_manifest import create_release_manifest
from scripts.prepare_delivery import prepare_delivery
from scripts.verify_delivery import DeliveryVerificationError, verify_delivery_bundle


def test_prepare_delivery_uses_an_isolated_frontend_stage(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    web_root = project_root / "app" / "web"
    web_root.mkdir(parents=True)
    (web_root / "index.html").write_text("<html>  index  </html>", encoding="utf-8")
    (web_root / "phase2.html").write_text("<html>  search  </html>", encoding="utf-8")
    (web_root / "phase3.html").write_text("<html>  monitor  </html>", encoding="utf-8")
    (web_root / "phase4-production.js").write_text("void 0", encoding="utf-8")
    (web_root / "phase4-production.css").write_text("body {}", encoding="utf-8")
    (web_root / "检测电子章.png").write_bytes(b"png")
    (project_root / "tests").mkdir()
    (project_root / "tests" / "secret.py").write_text("PASSWORD='no'", encoding="utf-8")
    stage_root = project_root / "packaging" / ".delivery-stage"

    def fake_minifier(source: Path, destination: Path) -> None:
        minified = source.read_text(encoding="utf-8").replace("  ", "")
        destination.write_text(minified, encoding="utf-8")

    manifest = prepare_delivery(project_root, stage_root, html_minifier=fake_minifier)

    staged_index = stage_root / "app" / "web" / "index.html"
    assert staged_index.read_text(encoding="utf-8") == "<html>index</html>"
    assert (stage_root / "app" / "web" / "phase2.html").is_file()
    assert (stage_root / "app" / "web" / "检测电子章.png").read_bytes() == b"png"
    assert not (stage_root / "tests").exists()
    assert manifest["source_root"] == "app/web"
    assert manifest["file_count"] == 6
    assert (stage_root / "delivery-stage-manifest.json").is_file()
    source_index = web_root / "index.html"
    assert source_index.read_text(encoding="utf-8") == "<html>  index  </html>"


def _create_complete_delivery_bundle(bundle: Path) -> None:
    web = bundle / "_internal" / "app" / "web"
    poppler = bundle / "_internal" / "native" / "poppler" / "Library" / "bin"
    webview_js = bundle / "_internal" / "webview" / "js"
    pythonnet_runtime = bundle / "_internal" / "pythonnet" / "runtime"
    rapidocr_root = bundle / "_internal" / "native" / "ocr" / "rapidocr-ppocrv5"
    for directory in (
        web,
        poppler,
        webview_js,
        pythonnet_runtime,
        rapidocr_root / "detection",
        rapidocr_root / "recognition",
        rapidocr_root / "classification",
        rapidocr_root / "dictionary",
    ):
        directory.mkdir(parents=True)

    (bundle / "QualificationPlatform.exe").write_bytes(b"exe")
    (web / "index.html").write_text("index", encoding="utf-8")
    (web / "phase2.html").write_text("phase2", encoding="utf-8")
    (web / "phase3.html").write_text("phase3", encoding="utf-8")
    (web / "phase4-production.js").write_text("void 0", encoding="utf-8")
    (web / "phase4-production.css").write_text("body {}", encoding="utf-8")
    (web / "检测电子章.png").write_bytes(b"png")
    (poppler / "pdftoppm.exe").write_bytes(b"poppler")
    (webview_js / "api.js").write_text("window.pywebview = {};", encoding="utf-8")
    (pythonnet_runtime / "Python.Runtime.dll").write_bytes(b"pythonnet")
    (rapidocr_root / "detection" / "model.onnx").write_bytes(b"rapidocr-det")
    (rapidocr_root / "recognition" / "model.onnx").write_bytes(b"rapidocr-rec")
    (rapidocr_root / "classification" / "model.onnx").write_bytes(b"rapidocr-cls")
    (rapidocr_root / "dictionary" / "ppocrv5_dict.txt").write_text("dict", encoding="utf-8")


def test_verify_delivery_rejects_project_source_and_accepts_required_runtime(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "QualificationPlatform"
    _create_complete_delivery_bundle(bundle)

    report = verify_delivery_bundle(bundle)
    assert report["status"] == "passed"

    leaked_source = bundle / "_internal" / "app" / "main.py"
    leaked_source.parent.mkdir(parents=True, exist_ok=True)
    leaked_source.write_text("print('leak')", encoding="utf-8")

    with pytest.raises(DeliveryVerificationError, match="Python source"):
        verify_delivery_bundle(bundle)


def test_verify_delivery_rejects_incomplete_paddle_runtime(tmp_path: Path) -> None:
    bundle = tmp_path / "QualificationPlatform"
    _create_complete_delivery_bundle(bundle)
    missing_model = (
        bundle
        / "_internal"
        / "native"
        / "ocr"
        / "rapidocr-ppocrv5"
        / "recognition"
        / "model.onnx"
    )
    missing_model.unlink()

    with pytest.raises(DeliveryVerificationError, match="model.onnx"):
        verify_delivery_bundle(bundle)


def test_release_manifest_records_installer_hash_and_bundle_summary(tmp_path: Path) -> None:
    installer = tmp_path / "资质整理平台-Setup-0.1.9.exe"
    installer.write_bytes(b"installer")
    bundle = tmp_path / "QualificationPlatform"
    bundle.mkdir()
    (bundle / "QualificationPlatform.exe").write_bytes(b"exe")
    output = tmp_path / "资质整理平台-Setup-0.1.9.manifest.json"

    manifest = create_release_manifest("0.1.9", installer, bundle, output)

    assert manifest["version"] == "0.1.9"
    assert manifest["installer"]["sha256"] == hashlib.sha256(b"installer").hexdigest()
    assert manifest["bundle"]["file_count"] == 1
    assert json.loads(output.read_text(encoding="utf-8"))["protection_level"] == "basic"
