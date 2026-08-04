import logging.config
import sys
from io import BytesIO
from pathlib import Path

from app import launcher as launcher_module
from app.core.config import RuntimeSettings
from app.core.paths import ProjectPaths
from app.core.version import APP_VERSION
from app.launcher import (
    DEFAULT_FALLBACK_PORTS,
    LaunchDecision,
    NativeDownloadApi,
    build_server_command,
    build_uvicorn_log_config,
    choose_launch_decision,
    ensure_standard_streams,
    handle_fatal_error,
    initialize_default_workspace,
    is_platform_health,
    load_application,
    run_native_window,
    run_user_interface,
    seed_workspace_monitor_ocr_runtime,
    start_server_process,
)


def test_ocr_smoke_mode_exits_before_workspace_initialization(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"pdf")
    output = tmp_path / "smoke.json"
    calls: list[tuple[Path, Path, int]] = []
    monkeypatch.setattr(
        "app.services.ocr_smoke_service.run_ocr_bundle_smoke",
        lambda pdf, report, page_number=1: calls.append(
            (Path(pdf), Path(report), page_number)
        )
        or {"status": "passed"},
    )
    monkeypatch.setattr(
        launcher_module,
        "RuntimeSettings",
        lambda: (_ for _ in ()).throw(AssertionError("不应初始化工作区")),
    )

    launcher_module.main(
        [
            "--ocr-smoke-input",
            str(source),
            "--ocr-smoke-output",
            str(output),
            "--ocr-smoke-page",
            "1",
        ]
    )

    assert calls == [(source, output, 1)]


def test_ocr_smoke_mode_returns_nonzero_when_runtime_check_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"pdf")
    output = tmp_path / "smoke.json"
    monkeypatch.setattr(
        "app.services.ocr_smoke_service.run_ocr_bundle_smoke",
        lambda *_args, **_kwargs: {"status": "failed"},
    )

    try:
        launcher_module.main(
            [
                "--ocr-smoke-input",
                str(source),
                "--ocr-smoke-output",
                str(output),
            ]
        )
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("OCR 诊断失败时必须返回非零退出码")


def test_monitor_ocr_smoke_mode_exits_before_workspace_initialization(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"pdf")
    output = tmp_path / "smoke"
    calls: list[tuple[Path, Path, int]] = []
    monkeypatch.setattr(
        "app.services.monitor_ocr_smoke_service.run_monitor_ocr_smoke",
        lambda pdf, report, **kwargs: calls.append(
            (Path(pdf), Path(report), int(kwargs["page_number"]))
        )
        or {"status": "passed"},
    )
    monkeypatch.setattr(
        launcher_module,
        "RuntimeSettings",
        lambda: (_ for _ in ()).throw(AssertionError("不应初始化工作区")),
    )

    launcher_module.main(
        [
            "--monitor-ocr-smoke-input",
            str(source),
            "--monitor-ocr-smoke-output",
            str(output),
            "--monitor-ocr-smoke-page",
            "1",
        ]
    )

    assert calls == [(source, output, 1)]


def test_monitor_ocr_smoke_mode_returns_nonzero_when_runtime_check_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"pdf")
    output = tmp_path / "smoke"
    monkeypatch.setattr(
        "app.services.monitor_ocr_smoke_service.run_monitor_ocr_smoke",
        lambda *_args, **_kwargs: {"status": "failed"},
    )

    try:
        launcher_module.main(
            [
                "--monitor-ocr-smoke-input",
                str(source),
                "--monitor-ocr-smoke-output",
                str(output),
            ]
        )
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("监控OCR诊断失败时必须返回非零退出码")


def test_packaged_monitor_ocr_smoke_mode_seeds_workspace_runtime_before_running(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"pdf")
    output = tmp_path / "smoke"
    install_dir = tmp_path / "资质整理平台-0.1.21-OCR验证版"
    bundle_root = tmp_path / "_bundle"
    bundled_runtime = bundle_root / "native" / "ocr" / "rapidocr-ppocrv5"
    (bundled_runtime / "detection").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "recognition").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "dictionary").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "manifest.json").write_text("{}", encoding="utf-8")
    (bundled_runtime / "detection" / "model.onnx").write_bytes(b"det")
    (bundled_runtime / "recognition" / "model.onnx").write_bytes(b"rec")
    (bundled_runtime / "dictionary" / "ppocrv5_dict.txt").write_text(
        "dict", encoding="utf-8"
    )
    trusted_manifest = bundle_root / "app" / "services" / "monitor_ocr"
    trusted_manifest.mkdir(parents=True, exist_ok=True)
    (trusted_manifest / "trusted_manifest.json").write_text("{}", encoding="utf-8")

    captured: dict[str, Path] = {}
    monkeypatch.setattr(
        "app.services.monitor_ocr_smoke_service.run_monitor_ocr_smoke",
        lambda pdf, report, **kwargs: captured.update(
            {
                "pdf": Path(pdf),
                "report": Path(report),
                "runtime_root": Path(kwargs["runtime_root"]),
                "cache_root": Path(kwargs["cache_root"]),
                "trusted_manifest_path": Path(kwargs["trusted_manifest_path"]),
            }
        )
        or {"status": "passed"},
    )
    monkeypatch.setattr(
        launcher_module,
        "RuntimeSettings",
        lambda: (_ for _ in ()).throw(AssertionError("不应初始化完整应用运行时")),
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_root), raising=False)
    monkeypatch.setattr(
        sys,
        "executable",
        str(install_dir / "QualificationPlatform.exe"),
        raising=False,
    )

    launcher_module.main(
        [
            "--monitor-ocr-smoke-input",
            str(source),
            "--monitor-ocr-smoke-output",
            str(output),
            "--monitor-ocr-smoke-page",
            "1",
        ]
    )

    expected_runtime = install_dir / "工作区" / "runtime" / "ocr" / "rapidocr-ppocrv5"
    assert captured["pdf"] == source
    assert captured["report"] == output
    assert captured["runtime_root"] == expected_runtime
    assert captured["cache_root"] == install_dir / "工作区" / "cache" / "monitor-ocr"
    assert captured["trusted_manifest_path"] == trusted_manifest / "trusted_manifest.json"
    assert (expected_runtime / "manifest.json").read_text(encoding="utf-8") == "{}"
    assert (expected_runtime / "detection" / "model.onnx").read_bytes() == b"det"
    assert (expected_runtime / "recognition" / "model.onnx").read_bytes() == b"rec"
    assert (
        expected_runtime / "dictionary" / "ppocrv5_dict.txt"
    ).read_text(encoding="utf-8") == "dict"


def test_launcher_accepts_only_qualification_platform_health_response() -> None:
    assert is_platform_health(
        {
            "status": "ok",
            "application": "qualification-platform",
            "version": APP_VERSION,
            "instance_id": "instance-1",
        }
    )
    assert not is_platform_health({"status": "ok"})
    assert not is_platform_health(
        {
            "status": "ok",
            "application": "other-service",
            "version": APP_VERSION,
            "instance_id": "instance-1",
        }
    )


def test_launcher_reuses_running_platform_instance() -> None:
    decision = choose_launch_decision(
        [8772, 8773],
        probe_health=lambda port: (
            {
                "status": "ok",
                "application": "qualification-platform",
                "version": APP_VERSION,
                "instance_id": "instance-1",
            }
            if port == 8772
            else None
        ),
        port_is_open=lambda port: port == 8772,
    )

    assert decision == LaunchDecision(action="reuse", port=8772)


def test_launcher_skips_ports_owned_by_other_programs() -> None:
    decision = choose_launch_decision(
        [8772, 8773],
        probe_health=lambda port: (
            {
                "status": "ok",
                "application": "other-service",
                "version": APP_VERSION,
                "instance_id": "other",
            }
            if port == 8772
            else None
        ),
        port_is_open=lambda port: port == 8772,
    )

    assert decision == LaunchDecision(action="start", port=8773)


def test_launcher_starts_preferred_port_when_it_is_free() -> None:
    decision = choose_launch_decision(
        [8772, 8773],
        probe_health=lambda port: None,
        port_is_open=lambda port: False,
    )

    assert decision == LaunchDecision(action="start", port=8772)


def test_launcher_builds_server_child_command_for_source_runtime(monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", r"D:\Python311\python.exe")

    command = build_server_command(8774)

    assert command[0] == r"D:\Python311\python.exe"
    assert command[1:3] == ["-m", "app.launcher"]
    assert command[-3:] == ["--server", "--port", "8774"]


def test_launcher_builds_server_child_command_for_packaged_runtime(monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"D:\资质整理平台\QualificationPlatform.exe")

    command = build_server_command(8774)

    assert command == [
        r"D:\资质整理平台\QualificationPlatform.exe",
        "--server",
        "--port",
        "8774",
    ]


def test_launcher_starts_server_child_without_visible_console(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(launcher_module.subprocess, "Popen", fake_popen)

    start_server_process(8774)

    assert int(captured["creationflags"]) & launcher_module.subprocess.CREATE_NO_WINDOW
    startupinfo = captured["startupinfo"]
    assert startupinfo.dwFlags & launcher_module.subprocess.STARTF_USESHOWWINDOW
    assert startupinfo.wShowWindow == launcher_module.subprocess.SW_HIDE


def test_launcher_log_config_works_when_packaged_without_console(
    monkeypatch,
) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    logging.config.dictConfig(build_uvicorn_log_config())


def test_launcher_restores_standard_streams_when_packaged_without_console(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    ensure_standard_streams()
    logging.config.dictConfig(build_uvicorn_log_config())
    logging.getLogger("uvicorn.error").info("launcher logging smoke test")

    assert sys.stdout is not None
    assert sys.stderr is not None


def test_launcher_loads_fastapi_application_directly_for_packaging() -> None:
    application = load_application()

    assert application.title == "资质整理平台"


def test_launcher_opens_platform_in_standalone_windows_shell() -> None:
    calls: list[tuple[str, object]] = []

    class FakeWindow:
        pass

    class FakeWebView:
        class FileDialog:
            OPEN = 10
            FOLDER = 20
            SAVE = 30

        def create_window(self, title, url, **kwargs):
            calls.append(("create", (title, url, kwargs)))
            return FakeWindow()

        def start(self, **kwargs):
            calls.append(("start", kwargs))

    run_native_window("http://127.0.0.1:8772/", webview_module=FakeWebView())

    assert calls[0][0] == "create"
    title, url, options = calls[0][1]
    assert title == "资质整理平台"
    assert url == "http://127.0.0.1:8772/"
    assert options["width"] >= 1200
    assert options["height"] >= 760
    assert options["min_size"] == (1100, 700)
    assert options["js_api"]._window is not None
    assert hasattr(options["js_api"], "select_directory")
    assert hasattr(options["js_api"], "select_png_file")
    assert calls[1][0] == "start"


def test_native_api_exposes_only_intended_public_bridge_methods() -> None:
    api = NativeDownloadApi("http://127.0.0.1:8773")

    public_names = {name for name in dir(api) if not name.startswith("_")}

    assert public_names == {"save_file", "select_directory", "select_png_file"}


def test_phase_017_ports_never_include_8772() -> None:
    assert DEFAULT_FALLBACK_PORTS[0] == 8773
    assert 8772 not in DEFAULT_FALLBACK_PORTS


def test_launcher_falls_back_to_browser_when_windows_shell_fails() -> None:
    opened: list[str] = []

    class BrokenWebView:
        class FileDialog:
            OPEN = 10
            FOLDER = 20
            SAVE = 30

        def create_window(self, *_args, **_kwargs):
            raise RuntimeError("webview failed")

    result = run_user_interface(
        "http://127.0.0.1:8772/",
        webview_module=BrokenWebView(),
        browser_opener=lambda url: opened.append(url) is None or True,
    )

    assert result == "browser"
    assert opened == ["http://127.0.0.1:8772/"]


def test_native_api_selects_directory_and_png_with_bound_window() -> None:
    class FakeWindow:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def create_file_dialog(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs.get("allow_multiple") is False and kwargs.get("file_types"):
                return ("D:/stamps/seal.png",)
            return ("D:/资料来源",)

    window = FakeWindow()
    api = NativeDownloadApi("http://127.0.0.1:8772")
    api._bind_window(window)

    assert api.select_directory() == {"status": "selected", "path": "D:\\资料来源"}
    assert api.select_png_file() == {"status": "selected", "path": "D:\\stamps\\seal.png"}
    assert window.calls[0]["dialog_type"] == 20
    assert window.calls[1]["dialog_type"] == 10
    assert window.calls[1]["file_types"] == ("PNG 文件 (*.png)",)


def test_native_download_api_saves_allowed_local_download(tmp_path: Path) -> None:
    target = tmp_path / "资料台账.xlsx"

    class FakeWindow:
        def create_file_dialog(self, **kwargs):
            return (str(target),)

    class FakeResponse(BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    requests = []

    def opener(request, timeout):
        requests.append((request, timeout))
        return FakeResponse(b"xlsx-content")

    api = NativeDownloadApi("http://127.0.0.1:8772", opener=opener)
    api._bind_window(FakeWindow())

    result = api.save_file(
        "/api/monitor/export-ledger",
        "POST",
        '{"scope":"all"}',
        "资料台账.xlsx",
    )

    assert result == {"status": "saved", "path": str(target)}
    assert target.read_bytes() == b"xlsx-content"
    assert requests[0][0].full_url == "http://127.0.0.1:8772/api/monitor/export-ledger"
    assert requests[0][0].method == "POST"
    assert requests[0][0].data == b'{"scope":"all"}'


def test_native_download_api_restores_suggested_extension_when_dialog_drops_it(
    tmp_path: Path,
) -> None:
    selected_without_suffix = tmp_path / "已选资质2"
    expected_target = tmp_path / "已选资质2.zip"

    class FakeWindow:
        def create_file_dialog(self, **kwargs):
            return (str(selected_without_suffix),)

    class FakeResponse(BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    api = NativeDownloadApi(
        "http://127.0.0.1:8772", opener=lambda *_args, **_kwargs: FakeResponse(b"PK")
    )
    api._bind_window(FakeWindow())

    result = api.save_file("/api/catalog/export", "POST", "{}", "已选资质.zip")

    assert result == {"status": "saved", "path": str(expected_target)}
    assert expected_target.read_bytes() == b"PK"
    assert not selected_without_suffix.exists()


def test_native_download_api_cancel_does_not_request_or_create_file(tmp_path: Path) -> None:
    class FakeWindow:
        def create_file_dialog(self, **kwargs):
            return None

    def opener(*_args, **_kwargs):
        raise AssertionError("cancelled save must not request the download")

    api = NativeDownloadApi("http://127.0.0.1:8772", opener=opener)
    api._bind_window(FakeWindow())

    result = api.save_file(
        "/api/catalog/export",
        "POST",
        "{}",
        "已选资质.zip",
    )

    assert result == {"status": "cancelled"}
    assert list(tmp_path.iterdir()) == []


def test_native_download_api_rejects_unapproved_paths(tmp_path: Path) -> None:
    class FakeWindow:
        def create_file_dialog(self, **kwargs):
            return (str(tmp_path / "unsafe.bin"),)

    api = NativeDownloadApi("http://127.0.0.1:8772")
    api._bind_window(FakeWindow())

    result = api.save_file("https://example.com/file", "GET", "", "unsafe.bin")

    assert result["status"] == "error"
    assert "不允许" in result["message"]
    assert not (tmp_path / "unsafe.bin").exists()


def test_native_download_api_allows_delivery_package_download(tmp_path: Path) -> None:
    target = tmp_path / "客户交付包.zip"

    class FakeWindow:
        def create_file_dialog(self, **kwargs):
            return (str(target),)

    class FakeResponse(BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    requests = []

    def opener(request, timeout):
        requests.append(request)
        return FakeResponse(b"delivery-zip")

    api = NativeDownloadApi("http://127.0.0.1:8772", opener=opener)
    api._bind_window(FakeWindow())

    result = api.save_file(
        "/api/delivery/batches/DELIVERY-abc123/package/download",
        "GET",
        "",
        "客户交付包.zip",
    )

    assert result == {"status": "saved", "path": str(target)}
    assert target.read_bytes() == b"delivery-zip"
    assert requests[0].full_url.endswith(
        "/api/delivery/batches/DELIVERY-abc123/package/download"
    )


def test_native_download_api_allows_delivery_excel_artifact_download(
    tmp_path: Path,
) -> None:
    target = tmp_path / "资质清单.xlsx"

    class FakeWindow:
        def create_file_dialog(self, **kwargs):
            return (str(target),)

    class FakeResponse(BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    requests = []

    def opener(request, timeout):
        requests.append(request)
        return FakeResponse(b"delivery-excel")

    api = NativeDownloadApi("http://127.0.0.1:8772", opener=opener)
    api._bind_window(FakeWindow())

    result = api.save_file(
        "/api/delivery/batches/DELIVERY-abc123/package/artifacts/excel/download",
        "GET",
        "",
        "资质清单.xlsx",
    )

    assert result == {"status": "saved", "path": str(target)}
    assert target.read_bytes() == b"delivery-excel"
    assert requests[0].full_url.endswith(
        "/api/delivery/batches/DELIVERY-abc123/package/artifacts/excel/download"
    )


def test_launcher_records_and_shows_fatal_startup_errors(tmp_path: Path) -> None:
    messages: list[str] = []

    handle_fatal_error(
        RuntimeError("boom"),
        log_path=tmp_path / "launcher.log",
        show_message=messages.append,
    )

    log_text = (tmp_path / "launcher.log").read_text(encoding="utf-8")
    assert "RuntimeError: boom" in log_text
    assert messages
    assert "启动失败" in messages[0]


def test_fresh_install_initializes_workspace_below_install_directory(tmp_path: Path) -> None:
    from app.core.local_settings import LocalSettingsStore

    install_dir = tmp_path / "资质整理平台"
    store = LocalSettingsStore(tmp_path / "settings" / "machine-settings.json")

    result = initialize_default_workspace(store, install_dir)

    expected = (install_dir / "工作区").resolve()
    assert result == expected
    assert store.load_project_root() == expected
    assert (expected / "原始资质文档").is_dir()
    assert (expected / "合并完成").is_dir()
    assert (expected / "已盖章的").is_dir()
    assert (expected / "归档" / "已完成文件").is_dir()
    assert (expected / "data").is_dir()
    assert (expected / "cache" / "monitor-ocr").is_dir()
    assert (expected / "config" / "preview").is_dir()
    assert (expected / "logs" / "preview").is_dir()
    assert (expected / "temp" / "preview").is_dir()
    assert (expected / "runtime" / "ocr").is_dir()


def test_packaged_runtime_defaults_to_preview_port_and_workspace_machine_settings(
    monkeypatch,
    tmp_path: Path,
) -> None:
    install_dir = tmp_path / "资质整理平台-0.1.21-OCR验证版"
    executable = install_dir / "QualificationPlatform.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable), raising=False)
    monkeypatch.delenv("QUALIFICATION_BIND_PORT", raising=False)
    monkeypatch.delenv("QUALIFICATION_MACHINE_CONFIG_PATH", raising=False)

    settings = RuntimeSettings()

    assert settings.bind_port == 8776
    assert settings.machine_config_path == (
        install_dir / "工作区" / "config" / "preview" / "machine-settings.json"
    )


def test_fresh_packaged_install_seeds_monitor_ocr_runtime_into_workspace(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from app.core.local_settings import LocalSettingsStore

    install_dir = tmp_path / "资质整理平台-0.1.21-OCR验证版"
    bundle_root = tmp_path / "_bundle"
    bundled_runtime = (
        bundle_root / "native" / "ocr" / "rapidocr-ppocrv5"
    )
    (bundled_runtime / "detection").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "recognition").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "dictionary").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "classification").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "manifest.json").write_text("{}", encoding="utf-8")
    (bundled_runtime / "detection" / "model.onnx").write_bytes(b"det")
    (bundled_runtime / "recognition" / "model.onnx").write_bytes(b"rec")
    (bundled_runtime / "classification" / "model.onnx").write_bytes(b"cls")
    (bundled_runtime / "dictionary" / "ppocrv5_dict.txt").write_text(
        "dict", encoding="utf-8"
    )

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_root), raising=False)
    monkeypatch.setattr(
        sys,
        "executable",
        str(install_dir / "QualificationPlatform.exe"),
        raising=False,
    )

    store = LocalSettingsStore(tmp_path / "settings" / "machine-settings.json")

    workspace_root = initialize_default_workspace(store, install_dir)

    expected_runtime = (
        workspace_root / "runtime" / "ocr" / "rapidocr-ppocrv5"
    )
    assert (expected_runtime / "manifest.json").read_text(encoding="utf-8") == "{}"
    assert (expected_runtime / "detection" / "model.onnx").read_bytes() == b"det"
    assert (expected_runtime / "recognition" / "model.onnx").read_bytes() == b"rec"
    assert (expected_runtime / "classification" / "model.onnx").read_bytes() == b"cls"
    assert (
        expected_runtime / "dictionary" / "ppocrv5_dict.txt"
    ).read_text(encoding="utf-8") == "dict"


def test_packaged_install_repairs_missing_monitor_ocr_runtime_assets(
    monkeypatch,
    tmp_path: Path,
) -> None:
    install_dir = tmp_path / "资质整理平台-0.1.21-OCR验证版"
    workspace_root = install_dir / "工作区"
    ProjectPaths(workspace_root).initialize()
    existing_runtime = workspace_root / "runtime" / "ocr" / "rapidocr-ppocrv5"
    (existing_runtime / "detection").mkdir(parents=True, exist_ok=True)
    (existing_runtime / "recognition").mkdir(parents=True, exist_ok=True)
    (existing_runtime / "dictionary").mkdir(parents=True, exist_ok=True)
    (existing_runtime / "manifest.json").write_text("{}", encoding="utf-8")
    (existing_runtime / "detection" / "model.onnx").write_bytes(b"old-det")
    (existing_runtime / "recognition" / "model.onnx").write_bytes(b"old-rec")
    (existing_runtime / "dictionary" / "ppocrv5_dict.txt").write_text(
        "old-dict", encoding="utf-8"
    )

    bundle_root = tmp_path / "_bundle"
    bundled_runtime = bundle_root / "native" / "ocr" / "rapidocr-ppocrv5"
    (bundled_runtime / "detection").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "recognition").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "classification").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "dictionary").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "manifest.json").write_text("{}", encoding="utf-8")
    (bundled_runtime / "detection" / "model.onnx").write_bytes(b"new-det")
    (bundled_runtime / "recognition" / "model.onnx").write_bytes(b"new-rec")
    (bundled_runtime / "classification" / "model.onnx").write_bytes(b"new-cls")
    (bundled_runtime / "dictionary" / "ppocrv5_dict.txt").write_text(
        "new-dict", encoding="utf-8"
    )

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_root), raising=False)
    monkeypatch.setattr(
        sys,
        "executable",
        str(install_dir / "QualificationPlatform.exe"),
        raising=False,
    )

    seed_workspace_monitor_ocr_runtime(workspace_root)

    assert (existing_runtime / "classification" / "model.onnx").read_bytes() == b"new-cls"
    assert (existing_runtime / "detection" / "model.onnx").read_bytes() == b"old-det"
    assert (existing_runtime / "recognition" / "model.onnx").read_bytes() == b"old-rec"
    assert (
        existing_runtime / "dictionary" / "ppocrv5_dict.txt"
    ).read_text(encoding="utf-8") == "old-dict"


def test_existing_workspace_does_not_resync_monitor_ocr_runtime_from_bundle(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from app.core.local_settings import LocalSettingsStore

    existing = tmp_path / "已有工作区"
    ProjectPaths(existing).initialize()
    store = LocalSettingsStore(tmp_path / "settings.json")
    store.save_project_root(existing)

    install_dir = tmp_path / "资质整理平台-0.1.21-OCR验证版"
    bundle_root = tmp_path / "_bundle"
    bundled_runtime = bundle_root / "native" / "ocr" / "rapidocr-ppocrv5"
    (bundled_runtime / "detection").mkdir(parents=True, exist_ok=True)
    (bundled_runtime / "manifest.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_root), raising=False)
    monkeypatch.setattr(
        sys,
        "executable",
        str(install_dir / "QualificationPlatform.exe"),
        raising=False,
    )

    result = initialize_default_workspace(store, install_dir)

    assert result == existing.resolve()
    assert not (existing / "runtime" / "ocr" / "rapidocr-ppocrv5" / "manifest.json").exists()


def test_existing_workspace_wins_when_install_directory_changes(tmp_path: Path) -> None:
    from app.core.local_settings import LocalSettingsStore

    existing = tmp_path / "原有工作区"
    existing.mkdir()
    marker = existing / "用户文件.txt"
    marker.write_text("keep", encoding="utf-8")
    store = LocalSettingsStore(tmp_path / "settings.json")
    store.save_project_root(existing)

    result = initialize_default_workspace(store, tmp_path / "新安装目录")

    assert result == existing.resolve()
    assert store.load_project_root() == existing.resolve()
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not (tmp_path / "新安装目录" / "工作区").exists()


def test_existing_workspace_gets_missing_standard_directories_without_touching_files(
    tmp_path: Path,
) -> None:
    from app.core.local_settings import LocalSettingsStore

    existing = tmp_path / "原有工作区"
    existing.mkdir()
    marker = existing / "用户文件.txt"
    marker.write_text("keep", encoding="utf-8")
    store = LocalSettingsStore(tmp_path / "settings.json")
    store.save_project_root(existing)

    result = initialize_default_workspace(store, tmp_path / "安装目录")

    assert result == existing.resolve()
    assert marker.read_text(encoding="utf-8") == "keep"
    assert (existing / "原始资质文档").is_dir()
    assert (existing / "合并完成").is_dir()
    assert (existing / "已盖章的").is_dir()
    assert (existing / "归档" / "已完成文件").is_dir()


def test_default_workspace_initialization_is_idempotent(tmp_path: Path) -> None:
    from app.core.local_settings import LocalSettingsStore

    install_dir = tmp_path / "资质整理平台"
    store = LocalSettingsStore(tmp_path / "settings.json")
    first = initialize_default_workspace(store, install_dir)
    marker = first / "合并完成" / "历史文件.pdf"
    marker.write_bytes(b"unchanged")

    second = initialize_default_workspace(store, install_dir)

    assert second == first
    assert marker.read_bytes() == b"unchanged"


def test_legacy_workspace_setting_is_preserved_by_default_initialization(tmp_path: Path) -> None:
    import json

    from app.core.local_settings import LocalSettingsStore

    existing = tmp_path / "0.1.11工作区"
    config_path = tmp_path / "machine-settings.json"
    config_path.write_text(
        json.dumps({"last_project_root": str(existing)}, ensure_ascii=False),
        encoding="utf-8",
    )
    store = LocalSettingsStore(config_path)

    result = initialize_default_workspace(store, tmp_path / "四期安装目录")

    assert result == existing
    assert store.load_project_root() == existing
    assert not (tmp_path / "四期安装目录" / "工作区").exists()


def test_corrupt_machine_settings_are_not_overwritten(tmp_path: Path) -> None:
    from app.core.local_settings import LocalSettingsStore

    config_path = tmp_path / "machine-settings.json"
    config_path.write_text("{broken", encoding="utf-8")
    store = LocalSettingsStore(config_path)

    result = initialize_default_workspace(store, tmp_path / "资质整理平台")

    assert result is None
    assert config_path.read_text(encoding="utf-8") == "{broken"
    assert not (tmp_path / "资质整理平台" / "工作区").exists()


def test_unwritable_default_workspace_leaves_configuration_unset(
    monkeypatch, tmp_path: Path
) -> None:
    from app.core.local_settings import LocalSettingsStore
    from app.core.paths import ProjectPaths

    store = LocalSettingsStore(tmp_path / "settings.json")

    def deny_initialize(self: ProjectPaths):
        raise PermissionError("denied")

    monkeypatch.setattr(ProjectPaths, "initialize", deny_initialize)

    result = initialize_default_workspace(store, tmp_path / "资质整理平台")

    assert result is None
    assert store.load_project_root() is None
