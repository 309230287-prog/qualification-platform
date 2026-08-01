import json
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).parents[2]


def test_pyinstaller_is_recorded_as_a_build_dependency() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    dev_dependencies = pyproject["dependency-groups"]["dev"]

    assert any(dependency.startswith("pyinstaller") for dependency in dev_dependencies)


def test_windows_shell_runtime_is_a_production_dependency() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert any(
        dependency.startswith("pywebview")
        for dependency in pyproject["project"]["dependencies"]
    )


def test_monitor_ocr_preview_dependencies_are_locked_in_production() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]

    assert any(dependency.startswith("paddleocr") for dependency in dependencies)
    assert any(dependency.startswith("paddlex[ocr]") for dependency in dependencies)
    assert any(dependency.startswith("paddlepaddle") for dependency in dependencies)
    assert any(dependency == "rapidocr==3.9.1" for dependency in dependencies)
    assert any(dependency == "onnxruntime==1.27.0" for dependency in dependencies)
    assert not any(dependency.startswith("rapidocr-onnxruntime") for dependency in dependencies)


def test_pyinstaller_spec_uses_formal_launcher_and_collects_only_phase_one_assets() -> None:
    spec = (PROJECT_ROOT / "packaging" / "qualification_platform.spec").read_text(encoding="utf-8")

    assert "app/launcher.py" in spec or "app\\launcher.py" in spec
    assert ".parent.parent" not in spec
    assert 'spec_root / "app"' in spec
    assert "QualificationPlatform" in spec
    assert "app/web" in spec
    assert "native/poppler" in spec
    assert "collect_all" in spec
    assert "collect_dynamic_libs" in spec
    assert "copy_metadata" in spec
    assert 'collect_all("paddleocr")' in spec
    assert 'collect_all("paddlex")' in spec
    assert 'collect_dynamic_libs("paddle")' in spec
    assert 'copy_metadata("paddlepaddle")' in spec
    assert 'collect_all("rapidocr")' in spec
    assert 'collect_dynamic_libs("onnxruntime")' in spec
    assert 'copy_metadata("onnxruntime")' in spec
    assert '"native/ocr/ppocrv5/detection"' in spec
    assert '"native/ocr/ppocrv5/recognition"' in spec
    assert '"native/ocr/rapidocr-ppocrv5/detection"' in spec
    assert '"native/ocr/rapidocr-ppocrv5/recognition"' in spec
    assert '"native/ocr/rapidocr-ppocrv5/dictionary"' in spec
    assert '(str(monitor_ocr_root / "manifest.json"), "native/ocr/rapidocr-ppocrv5")' in spec
    assert '(str(trusted_manifest_path), "app/services/monitor_ocr")' in spec
    assert '"native/ocr/ppstructurev3/layout_detection"' in spec
    assert "rapidocr_onnxruntime" not in spec
    assert '"webview.platforms.winforms"' in spec
    assert "is_development_data" in spec
    assert "a.datas = [entry for entry in a.datas" in spec
    assert "pdftoppm.exe" in spec
    assert ".venv" not in spec
    assert "tests" not in spec
    assert "alembic" not in spec.lower()
    assert "sqlite" not in spec.lower()
    assert "upx=True" not in spec
    assert spec.count("upx=False") >= 2


def test_pyinstaller_keeps_python_ssl_libcrypto_separate_from_poppler() -> None:
    spec = (PROJECT_ROOT / "packaging" / "qualification_platform.spec").read_text(
        encoding="utf-8"
    )

    assert "python_libcrypto" in spec
    assert "sys.base_prefix" in spec
    assert '"libcrypto-3-x64.dll"' in spec
    assert "a.binaries = [" in spec
    assert "a.binaries.append(" in spec


def test_pyinstaller_copies_paddlex_ocr_core_dependency_metadata() -> None:
    spec = (PROJECT_ROOT / "packaging" / "qualification_platform.spec").read_text(
        encoding="utf-8"
    )

    for distribution in (
        "imagesize",
        "opencv-contrib-python",
        "pyclipper",
        "pypdfium2",
        "python-bidi",
        "shapely",
    ):
        assert f'copy_metadata("{distribution}")' in spec


def test_pyinstaller_spec_collects_monitor_ocr_classification_model() -> None:
    spec = (PROJECT_ROOT / "packaging" / "qualification_platform.spec").read_text(
        encoding="utf-8"
    )

    assert '"native/ocr/rapidocr-ppocrv5/classification"' in spec


def test_inno_setup_script_defaults_to_d_drive_and_creates_windows_shortcuts() -> None:
    script = (PROJECT_ROOT / "installer" / "qualification_platform.iss").read_text(encoding="utf-8")

    assert "AppName=资质整理平台 0.1.21 OCR验证版" in script
    assert "DefaultDirName=D:\\资质整理平台-0.1.21-OCR验证版" in script
    assert 'Name: "{commondesktop}\\资质整理平台 0.1.21 OCR验证版"' in script
    assert 'Name: "{group}\\资质整理平台 0.1.21 OCR验证版"' in script
    assert "QualificationPlatform.exe" in script
    assert "Check: IsNotCDrive" in script
    assert "PrivilegesRequired=lowest" not in script


def test_windows_package_build_script_is_utf8_bom_for_windows_powershell() -> None:
    script_path = PROJECT_ROOT / "scripts" / "build_windows_package.ps1"

    assert script_path.read_bytes().startswith(b"\xef\xbb\xbf")


def test_windows_package_build_script_has_one_formal_build_path() -> None:
    script = (PROJECT_ROOT / "scripts" / "build_windows_package.ps1").read_text(encoding="utf-8")

    assert (
        "uv run python -m PyInstaller --clean --noconfirm "
        "packaging\\qualification_platform.spec" in script
    )
    assert "uv run ruff check app tests scripts" in script
    assert "uv run ruff check ." not in script
    assert "ISCC.exe" in script or "iscc" in script.lower()
    assert "Get-FileHash" in script
    assert "Assert-NativeCommandSucceeded" in script
    assert '$LASTEXITCODE -ne 0' in script
    assert "pdftoppm.exe" in script
    assert "QUALIFICATION_POPPLER_ROOT" in script
    assert "D:\\Users\\weis" not in script
    assert "归档\\已完成文件" not in script
    assert "Test-Path -LiteralPath $PopplerExecutable" in script
    assert "& $PopplerExecutable -v" not in script


def test_pdf_services_do_not_launch_visible_console_subprocesses() -> None:
    service_files = (
        "product_merge_service.py",
        "a4_service.py",
        "stamp_service.py",
    )

    for filename in service_files:
        source = (PROJECT_ROOT / "app" / "services" / filename).read_text(encoding="utf-8")
        assert "subprocess.run(" not in source


def test_release_version_is_consistent_across_application_and_installer() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version_module = (PROJECT_ROOT / "app" / "core" / "version.py").read_text(encoding="utf-8")
    installer = (PROJECT_ROOT / "installer" / "qualification_platform.iss").read_text(
        encoding="utf-8"
    )

    assert pyproject["project"]["version"] == "0.1.21"
    assert 'APP_VERSION = "0.1.21"' in version_module
    assert '#define MyAppVersion "0.1.21"' in installer
    assert '#define MyPreviewVersion "0.1.21-ocr-preview.1"' in installer


def test_monitor_ocr_runtime_bundle_is_checked_in_with_trusted_manifest() -> None:
    runtime_root = PROJECT_ROOT / "runtime" / "ocr" / "rapidocr-ppocrv5"
    trusted_manifest_path = (
        PROJECT_ROOT / "app" / "services" / "monitor_ocr" / "trusted_manifest.json"
    )

    manifest_path = runtime_root / "manifest.json"
    detection_model = runtime_root / "detection" / "model.onnx"
    recognition_model = runtime_root / "recognition" / "model.onnx"
    dictionary_path = runtime_root / "dictionary" / "ppocrv5_dict.txt"

    assert manifest_path.is_file()
    assert detection_model.is_file()
    assert recognition_model.is_file()
    assert dictionary_path.is_file()
    assert trusted_manifest_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    trusted_manifest = json.loads(trusted_manifest_path.read_text(encoding="utf-8"))

    assert manifest["rapidocr_package"] == "rapidocr"
    assert manifest["rapidocr_version"] == "3.9.1"
    assert manifest["backend_package"] == "onnxruntime"
    assert manifest["backend_version"] == "1.27.0"
    assert manifest["dictionary"]["path"] == "dictionary/ppocrv5_dict.txt"
    assert trusted_manifest["detection_model"]["sha256"] == manifest["detection_model"]["sha256"]
    assert (
        trusted_manifest["recognition_model"]["sha256"]
        == manifest["recognition_model"]["sha256"]
    )
    assert trusted_manifest["dictionary"]["sha256"] == manifest["dictionary"]["sha256"]


def test_packaged_server_does_not_embed_tk_file_dialogs() -> None:
    system_api = (PROJECT_ROOT / "app" / "api" / "system.py").read_text(encoding="utf-8")
    picker_service = PROJECT_ROOT / "app" / "services" / "native_picker_service.py"

    assert picker_service.is_file()
    assert "tkinter" not in system_api
    assert "tkinter" not in picker_service.read_text(encoding="utf-8")


def test_pyinstaller_explicitly_excludes_tk_runtime() -> None:
    spec = (PROJECT_ROOT / "packaging" / "qualification_platform.spec").read_text(encoding="utf-8")

    assert '"tkinter"' in spec
    assert '"_tkinter"' in spec


def test_basic_protection_build_uses_delivery_stage_and_release_manifest() -> None:
    spec = (PROJECT_ROOT / "packaging" / "qualification_platform.spec").read_text(encoding="utf-8")
    script = (PROJECT_ROOT / "scripts" / "build_windows_package.ps1").read_text(encoding="utf-8")

    assert "QUALIFICATION_DELIVERY_STAGE" in spec
    assert 'stage_root / "app" / "web"' in spec
    assert "prepare_delivery.py" in script
    assert "verify_delivery.py" in script
    assert "create_release_manifest.py" in script
    assert "npm ci" in script
    assert script.index("prepare_delivery.py") < script.index("PyInstaller")
    assert script.index("PyInstaller") < script.index("verify_delivery.py")
    assert script.index("verify_delivery.py") < script.index("qualification_platform.iss")
    assert script.index("qualification_platform.iss") < script.index("create_release_manifest.py")


def test_delivery_verification_checks_windows_shell_runtime() -> None:
    script = (PROJECT_ROOT / "scripts" / "verify_delivery.py").read_text(encoding="utf-8")

    assert '"webview"' in script
    assert '"pythonnet"' in script or '"Python.Runtime.dll"' in script


def test_delivery_verification_checks_monitor_ocr_classification_model() -> None:
    script = (PROJECT_ROOT / "scripts" / "verify_delivery.py").read_text(encoding="utf-8")

    assert '"rapidocr-ppocrv5"' in script
    assert '"classification"' in script
    assert '"model.onnx"' in script


def test_installer_explicitly_preserves_runtime_workspace_data() -> None:
    script = (PROJECT_ROOT / "installer" / "qualification_platform.iss").read_text(
        encoding="utf-8"
    )

    assert '[Dirs]' in script
    assert 'Name: "{app}\\工作区"; Flags: uninsneveruninstall' in script
    assert 'Name: "{app}\\工作区"; Flags: uninsalwaysuninstall' not in script
    assert 'Type: filesandordirs; Name: "{app}\\工作区"' not in script


def test_upgrade_patch_only_updates_an_existing_0_1_19_installation() -> None:
    script_path = PROJECT_ROOT / "installer" / "qualification_platform_patch.iss"

    assert script_path.is_file()
    script = script_path.read_text(encoding="utf-8-sig")

    assert '#define MyBaseVersion "0.1.19"' in script
    assert '#define MyTargetVersion "0.1.19"' in script
    assert "资质整理平台-0.1.19-OCR结果自动写回补丁" in script
    assert "InstallLocation" in script
    assert "DisplayVersion" in script
    assert "QualificationPlatform.exe" in script
    assert (
        'Source: "..\\dist-patch-0.1.19\\QualificationPlatform\\QualificationPlatform.exe"'
        in script
    )


def test_upgrade_patch_preserves_workspace_and_has_no_destructive_delete_section() -> None:
    script = (PROJECT_ROOT / "installer" / "qualification_platform_patch.iss").read_text(
        encoding="utf-8-sig"
    )

    assert "[InstallDelete]" not in script
    assert 'Type: filesandordirs; Name: "{app}\\工作区"' not in script
    assert "RemoveDir" not in script
    assert "DelTree" not in script
    assert "uninsalwaysuninstall" not in script


def test_windows_patch_build_script_is_reproducible_and_utf8_bom() -> None:
    script_path = PROJECT_ROOT / "scripts" / "build_windows_patch.ps1"

    assert script_path.is_file()
    assert script_path.read_bytes().startswith(b"\xef\xbb\xbf")
    script = script_path.read_text(encoding="utf-8-sig")

    assert "qualification_platform_patch.iss" in script
    assert "dist-patch-0.1.19\\QualificationPlatform" in script
    assert "ISCC.exe" in script or "iscc" in script.lower()
    assert "Get-FileHash" in script
    assert "0.1.19" in script
    assert "D:\\Users\\weis" not in script
