# -*- mode: python ; coding: utf-8 -*-

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs, copy_metadata

spec_root = Path(SPECPATH)
project_root = spec_root if (spec_root / "app").is_dir() else spec_root.parent
launcher_script = project_root / "app/launcher.py"
configured_stage_root = os.environ.get("QUALIFICATION_DELIVERY_STAGE", "").strip()
if not configured_stage_root:
    raise RuntimeError("QUALIFICATION_DELIVERY_STAGE is required for protected builds")
stage_root = Path(configured_stage_root).resolve()
web_dir = stage_root / "app" / "web"
if not web_dir.is_dir():
    raise FileNotFoundError(f"Protected frontend stage is incomplete: {web_dir}")

configured_poppler_root = os.environ.get("QUALIFICATION_POPPLER_ROOT", "").strip()
if configured_poppler_root:
    poppler_root = Path(configured_poppler_root)
else:
    poppler_root = (
        Path.home()
        / ".cache"
        / "codex-runtimes"
        / "codex-primary-runtime"
        / "dependencies"
        / "native"
        / "poppler"
    )
pdftoppm_executable = poppler_root / "Library" / "bin" / "pdftoppm.exe"
if not pdftoppm_executable.is_file():
    raise FileNotFoundError(f"Poppler runtime is incomplete: {pdftoppm_executable}")

python_libcrypto = Path(sys.base_prefix) / "DLLs" / "libcrypto-3-x64.dll"
if not python_libcrypto.is_file():
    raise FileNotFoundError(f"Python SSL runtime is incomplete: {python_libcrypto}")

monitor_ocr_root = project_root / "runtime" / "ocr" / "rapidocr-ppocrv5"
trusted_manifest_path = project_root / "app" / "services" / "monitor_ocr" / "trusted_manifest.json"
required_monitor_assets = (
    monitor_ocr_root / "detection" / "model.onnx",
    monitor_ocr_root / "recognition" / "model.onnx",
    monitor_ocr_root / "classification" / "model.onnx",
    monitor_ocr_root / "dictionary" / "ppocrv5_dict.txt",
    monitor_ocr_root / "manifest.json",
    trusted_manifest_path,
)
for required_path in required_monitor_assets:
    if not required_path.is_file():
        raise FileNotFoundError(f"Monitor OCR runtime is incomplete: {required_path}")

configured_ocr_root = os.environ.get("QUALIFICATION_OCR_MODEL_ROOT", "").strip()
ocr_model_root = (
    Path(configured_ocr_root)
    if configured_ocr_root
    else Path.home() / ".paddlex" / "official_models"
)


def resolve_ocr_model(canonical_relative, downloaded_name):
    canonical = ocr_model_root / canonical_relative
    downloaded = ocr_model_root / downloaded_name
    model_dir = canonical if canonical.is_dir() else downloaded
    for required_name in ("inference.json", "inference.pdiparams"):
        required_path = model_dir / required_name
        if not required_path.is_file():
            raise FileNotFoundError(f"OCR model is incomplete: {required_path}")
    return model_dir


ocr_detection_model = resolve_ocr_model(Path("ppocrv5") / "detection", "PP-OCRv5_mobile_det")
ocr_recognition_model = resolve_ocr_model(Path("ppocrv5") / "recognition", "PP-OCRv5_mobile_rec")
structure_layout_model = resolve_ocr_model(
    Path("ppstructurev3") / "layout_detection",
    "PP-DocLayout_plus-L",
)

paddleocr_datas, paddleocr_binaries, paddleocr_hidden = collect_all("paddleocr")
paddlex_datas, paddlex_binaries, paddlex_hidden = collect_all("paddlex")
rapidocr_datas, rapidocr_binaries, rapidocr_hidden = collect_all("rapidocr")
paddle_binaries = collect_dynamic_libs("paddle")
onnxruntime_binaries = collect_dynamic_libs("onnxruntime")
paddle_metadata = copy_metadata("paddlepaddle")
rapidocr_metadata = copy_metadata("rapidocr")
onnxruntime_metadata = copy_metadata("onnxruntime")
ocr_core_metadata = [
    *copy_metadata("imagesize"),
    *copy_metadata("opencv-contrib-python"),
    *copy_metadata("pyclipper"),
    *copy_metadata("pypdfium2"),
    *copy_metadata("python-bidi"),
    *copy_metadata("shapely"),
]

a = Analysis(
    [str(launcher_script)],
    pathex=[str(project_root)],
    binaries=[
        *paddleocr_binaries,
        *paddlex_binaries,
        *rapidocr_binaries,
        *paddle_binaries,
        *onnxruntime_binaries,
    ],
    datas=[
        (str(web_dir), "app/web"),
        (str(poppler_root), "native/poppler"),
        (str(ocr_detection_model), "native/ocr/ppocrv5/detection"),
        (str(ocr_recognition_model), "native/ocr/ppocrv5/recognition"),
        (str(monitor_ocr_root / "detection"), "native/ocr/rapidocr-ppocrv5/detection"),
        (str(monitor_ocr_root / "recognition"), "native/ocr/rapidocr-ppocrv5/recognition"),
        (str(monitor_ocr_root / "classification"), "native/ocr/rapidocr-ppocrv5/classification"),
        (str(monitor_ocr_root / "dictionary"), "native/ocr/rapidocr-ppocrv5/dictionary"),
        (str(monitor_ocr_root / "manifest.json"), "native/ocr/rapidocr-ppocrv5"),
        (str(trusted_manifest_path), "app/services/monitor_ocr"),
        (str(structure_layout_model), "native/ocr/ppstructurev3/layout_detection"),
        *paddleocr_datas,
        *paddlex_datas,
        *rapidocr_datas,
        *paddle_metadata,
        *rapidocr_metadata,
        *onnxruntime_metadata,
        *ocr_core_metadata,
    ],
    hiddenimports=[
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "webview.platforms.winforms",
        *paddleocr_hidden,
        *paddlex_hidden,
        *rapidocr_hidden,
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "_tkinter"],
    noarchive=False,
    optimize=1,
)


def is_development_data(entry):
    destination = Path(str(entry[0]).replace("\\", "/"))
    forbidden_stems = {"test", "doc", "demo", "log", "backup"}
    return any(
        part.casefold().rstrip("s") in forbidden_stems
        for part in destination.parts
    )


a.datas = [entry for entry in a.datas if not is_development_data(entry)]
a.binaries = [
    entry
    for entry in a.binaries
    if str(entry[0]).replace("\\", "/").casefold() != "libcrypto-3-x64.dll"
]
a.binaries.append(
    ("libcrypto-3-x64.dll", str(python_libcrypto), "BINARY")
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="QualificationPlatform",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="QualificationPlatform",
)
