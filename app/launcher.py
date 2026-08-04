from __future__ import annotations

import argparse
import ctypes
import json
import multiprocessing
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
import uuid
import webbrowser
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import uvicorn

from app.core.config import RuntimeSettings
from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.core.resources import resource_path
from app.core.version import APP_VERSION

APPLICATION_ID = "qualification-platform"
DEFAULT_FALLBACK_PORTS = tuple(range(8773, 8781))
UVICORN_LOG_FORMAT = "%(levelprefix)s %(message)s"


@dataclass(frozen=True)
class LaunchDecision:
    action: Literal["reuse", "start"]
    port: int


HealthProbe = Callable[[int], dict[str, object] | None]
PortProbe = Callable[[int], bool]


class NativeDownloadApi:
    _ALLOWED_DOWNLOADS = {
        ("GET", "/api/system/operation-log/download"),
        ("POST", "/api/catalog/export"),
        ("POST", "/api/monitor/export-ledger"),
    }
    _DELIVERY_DOWNLOAD = re.compile(
        r"^/api/delivery/batches/DELIVERY-[A-Za-z0-9_-]+/package/"
        r"(?:download|artifacts/(?:excel|txt|zip)/download)$"
    )

    def __init__(
        self,
        base_url: str,
        *,
        opener: Callable[..., object] = urllib.request.urlopen,
        open_dialog_type: int = 10,
        folder_dialog_type: int = 20,
        save_dialog_type: int = 30,
    ) -> None:
        # pywebview recursively inspects every public attribute on js_api objects.
        # Keep runtime helpers private so only the intended bridge methods are exposed.
        self._base_url = base_url.rstrip("/")
        self._opener = opener
        self._open_dialog_type = open_dialog_type
        self._folder_dialog_type = folder_dialog_type
        self._save_dialog_type = save_dialog_type
        self._window = None

    def _bind_window(self, window: object) -> None:
        self._window = window

    def select_directory(self) -> dict[str, str]:
        return self._select_path(
            dialog_type=self._folder_dialog_type,
            file_types=(),
            invalid_message="请选择文件夹。",
        )

    def select_png_file(self) -> dict[str, str]:
        return self._select_path(
            dialog_type=self._open_dialog_type,
            file_types=("PNG 文件 (*.png)",),
            invalid_message="请选择 PNG 格式的电子章文件。",
            required_suffix=".png",
        )

    def _select_path(
        self,
        *,
        dialog_type: int,
        file_types: tuple[str, ...],
        invalid_message: str,
        required_suffix: str | None = None,
    ) -> dict[str, str]:
        if self._window is None:
            return {"status": "error", "message": "应用窗口尚未准备完成。"}
        try:
            selected = self._window.create_file_dialog(
                dialog_type=dialog_type,
                allow_multiple=False,
                file_types=file_types,
            )
        except Exception as exc:
            write_launcher_log(f"Native picker failed: {exc}")
            return {"status": "error", "message": f"打开选择窗口失败：{exc}"}
        if not selected:
            return {"status": "cancelled"}
        path = Path(str(selected[0])).expanduser()
        if required_suffix and path.suffix.lower() != required_suffix:
            return {"status": "error", "message": invalid_message}
        return {"status": "selected", "path": str(path)}

    def save_file(
        self,
        request_path: str,
        method: str,
        body: str,
        suggested_filename: str,
    ) -> dict[str, str]:
        normalized_method = str(method or "GET").upper()
        normalized_path = str(request_path or "")
        allowed = (normalized_method, normalized_path) in self._ALLOWED_DOWNLOADS
        if normalized_method == "GET" and self._DELIVERY_DOWNLOAD.fullmatch(normalized_path):
            allowed = True
        if not allowed:
            return {"status": "error", "message": "不允许访问该下载地址。"}
        if self._window is None:
            return {"status": "error", "message": "应用窗口尚未准备完成。"}

        safe_name = self._safe_filename(suggested_filename)
        selected = self._window.create_file_dialog(
            dialog_type=self._save_dialog_type,
            save_filename=safe_name,
        )
        if not selected:
            return {"status": "cancelled"}
        target = Path(str(selected[0])).expanduser()
        suggested_suffix = Path(safe_name).suffix
        if not target.suffix and suggested_suffix:
            target = target.with_name(f"{target.name}{suggested_suffix}")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
        request_body = body.encode("utf-8") if normalized_method == "POST" else None
        headers = {"Content-Type": "application/json"} if request_body is not None else {}
        request = urllib.request.Request(
            f"{self._base_url}{normalized_path}",
            data=request_body,
            headers=headers,
            method=normalized_method,
        )
        try:
            with self._opener(request, timeout=300) as response, temporary.open("wb") as handle:
                while chunk := response.read(1024 * 1024):
                    handle.write(chunk)
            os.replace(temporary, target)
        except Exception as exc:
            temporary.unlink(missing_ok=True)
            write_launcher_log(f"Native download failed: {normalized_path}: {exc}")
            return {"status": "error", "message": f"保存失败：{exc}"}
        return {"status": "saved", "path": str(target)}

    @staticmethod
    def _safe_filename(value: str) -> str:
        name = Path(str(value or "下载文件")).name
        for character in '<>:"/\\|?*':
            name = name.replace(character, "_")
        return name.strip(" .") or "下载文件"


def is_platform_health(payload: dict[str, object] | None) -> bool:
    if not payload:
        return False
    return (
        payload.get("status") == "ok"
        and payload.get("application") == APPLICATION_ID
        and payload.get("version") == APP_VERSION
        and bool(payload.get("instance_id"))
    )


def choose_launch_decision(
    ports: Iterable[int],
    *,
    probe_health: HealthProbe,
    port_is_open: PortProbe,
) -> LaunchDecision:
    for port in ports:
        if is_platform_health(probe_health(port)):
            return LaunchDecision(action="reuse", port=port)
        if not port_is_open(port):
            return LaunchDecision(action="start", port=port)
    raise RuntimeError("没有可用的本机端口用于启动资质整理平台。")


def probe_health(
    port: int, *, host: str = "127.0.0.1", timeout_seconds: float = 0.5
) -> dict[str, object] | None:
    url = f"http://{host}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout_seconds) as response:
            if response.status != 200:
                return None
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return payload if isinstance(payload, dict) else None


def port_is_open(port: int, *, host: str = "127.0.0.1", timeout_seconds: float = 0.2) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(timeout_seconds)
        return client.connect_ex((host, port)) == 0


def wait_for_platform_ready(port: int, *, host: str, attempts: int = 120) -> bool:
    for _ in range(attempts):
        if is_platform_health(probe_health(port, host=host, timeout_seconds=0.5)):
            return True
        time.sleep(0.25)
    return False


def build_server_command(port: int) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--server", "--port", str(port)]
    return [sys.executable, "-m", "app.launcher", "--server", "--port", str(port)]


def start_server_process(port: int) -> subprocess.Popen[bytes]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    startupinfo = None
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    return subprocess.Popen(
        build_server_command(port),
        creationflags=creationflags,
        startupinfo=startupinfo,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _enable_dpi_awareness() -> None:
    """让 webview2 内容按物理像素 1:1 渲染（不随系统 DPI 放大）。

    高分屏（如 200% 缩放）下若不声明 DPI 感知，webview2 会把界面放大
    2 倍导致窗口内容过大、一屏放不下。
    """
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-Monitor V2
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def run_native_window(url: str, *, webview_module=None) -> None:
    _enable_dpi_awareness()
    if webview_module is None:
        import webview as webview_module

    open_dialog_type = int(webview_module.FileDialog.OPEN)
    folder_dialog_type = int(webview_module.FileDialog.FOLDER)
    dialog_type = int(webview_module.FileDialog.SAVE)
    api = NativeDownloadApi(
        url,
        open_dialog_type=open_dialog_type,
        folder_dialog_type=folder_dialog_type,
        save_dialog_type=dialog_type,
    )
    window = webview_module.create_window(
        "资质整理平台",
        url,
        js_api=api,
        width=1296,
        height=810,
        min_size=(990, 630),
        resizable=True,
        text_select=True,
        zoomable=True,
    )
    if window is None:
        raise RuntimeError("无法创建 Windows 应用窗口。")
    api._bind_window(window)
    webview_module.start(debug=False, private_mode=False)


def open_browser_window(url: str, *, opener: Callable[[str], bool] | None = None) -> bool:
    browser_opener = opener or (lambda target: webbrowser.open(target, new=2))
    try:
        opened = bool(browser_opener(url))
    except Exception as exc:
        write_launcher_log(f"Browser fallback failed: {exc}")
        return False
    if opened:
        write_launcher_log(f"Opened platform in default browser: {url}")
    return opened


def run_user_interface(
    url: str,
    *,
    webview_module=None,
    browser_opener: Callable[[str], bool] | None = None,
) -> Literal["native", "browser"]:
    try:
        run_native_window(url, webview_module=webview_module)
        return "native"
    except Exception as exc:
        write_launcher_log(f"Native shell failed, falling back to browser: {exc}")
        if open_browser_window(url, opener=browser_opener):
            return "browser"
        raise RuntimeError(f"Windows 应用壳启动失败，浏览器也无法打开：{exc}") from exc


def build_uvicorn_log_config() -> dict[str, object]:
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "()": "uvicorn.logging.DefaultFormatter",
                "fmt": UVICORN_LOG_FORMAT,
                "use_colors": False,
            },
            "access": {
                "()": "uvicorn.logging.AccessFormatter",
                "fmt": '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
                "use_colors": False,
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
            },
            "access": {
                "formatter": "access",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"level": "INFO"},
            "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
        },
    }


def ensure_standard_streams() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def default_launcher_log_path() -> Path:
    if getattr(sys, "frozen", False):
        return application_install_directory() / "工作区" / "logs" / "preview" / "launcher.log"
    local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return local_app_data / "QualificationPlatform" / "logs" / "launcher.log"


def write_launcher_log(message: str, *, log_path: Path | None = None) -> None:
    target = log_path or default_launcher_log_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().isoformat(timespec="seconds")
    with target.open("a", encoding="utf-8") as handle:
        handle.write(f"[{timestamp}] {message}\n")


def show_startup_error(message: str) -> None:
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, "资质整理平台启动失败", 0x10)
            return
        except Exception:
            pass
    print(message, file=sys.stderr)


def handle_fatal_error(
    exc: BaseException,
    *,
    log_path: Path | None = None,
    show_message: Callable[[str], None] = show_startup_error,
) -> None:
    details = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    write_launcher_log(details.rstrip(), log_path=log_path)
    message = (
        "资质整理平台启动失败。\n\n"
        f"错误信息：{exc}\n\n"
        f"详细日志：{log_path or default_launcher_log_path()}"
    )
    show_message(message)


def application_install_directory() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _bundled_monitor_ocr_runtime_root() -> Path | None:
    if not getattr(sys, "frozen", False):
        return None
    bundled_root = resource_path(Path("native") / "ocr" / "rapidocr-ppocrv5")
    return bundled_root if bundled_root.is_dir() else None


def seed_workspace_monitor_ocr_runtime(workspace_root: Path) -> None:
    bundled_root = _bundled_monitor_ocr_runtime_root()
    if bundled_root is None:
        return

    target_root = ProjectPaths(workspace_root).resolve_relative(
        Path("runtime") / "ocr" / "rapidocr-ppocrv5"
    )
    if not target_root.exists():
        target_root.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(bundled_root, target_root)
        return

    for source_path in bundled_root.rglob("*"):
        relative_path = source_path.relative_to(bundled_root)
        target_path = target_root / relative_path
        if source_path.is_dir():
            target_path.mkdir(parents=True, exist_ok=True)
            continue
        if target_path.exists():
            continue
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, target_path)


def initialize_default_workspace(
    settings_store: LocalSettingsStore,
    install_directory: Path,
) -> Path | None:
    try:
        existing_root = settings_store.load_project_root()
    except (OSError, ValueError, json.JSONDecodeError):
        return None

    if existing_root is not None:
        try:
            resolved_root = Path(existing_root).expanduser().resolve()
            ProjectPaths(resolved_root).initialize()
        except (OSError, ValueError):
            return None
        return resolved_root

    default_root = (Path(install_directory) / "工作区").resolve()
    try:
        ProjectPaths(default_root).initialize()
        seed_workspace_monitor_ocr_runtime(default_root)
        settings_store.save_project_root(default_root)
    except (OSError, ValueError):
        return None
    return default_root


def load_application():
    from app.main import app

    return app


def run_server(settings: RuntimeSettings, *, port: int) -> None:
    from app.services.monitor_maintenance_service import start_maintenance_thread

    start_maintenance_thread(settings.machine_config_path)
    uvicorn.run(
        load_application(),
        host=settings.bind_host,
        port=port,
        log_level="info",
        log_config=build_uvicorn_log_config(),
    )


def main(argv: list[str] | None = None) -> None:
    if getattr(sys, "frozen", False):
        multiprocessing.freeze_support()
    ensure_standard_streams()
    try:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--server", action="store_true")
        parser.add_argument("--port", type=int)
        parser.add_argument("--ocr-smoke-input")
        parser.add_argument("--ocr-smoke-output")
        parser.add_argument("--ocr-smoke-page", type=int, default=1)
        parser.add_argument("--monitor-ocr-smoke-input")
        parser.add_argument("--monitor-ocr-smoke-output")
        parser.add_argument("--monitor-ocr-smoke-page", type=int, default=1)
        arguments, _ = parser.parse_known_args(argv)
        smoke_requested = bool(arguments.ocr_smoke_input or arguments.ocr_smoke_output)
        if smoke_requested:
            if not arguments.ocr_smoke_input or not arguments.ocr_smoke_output:
                raise SystemExit(2)
            from app.services.ocr_smoke_service import run_ocr_bundle_smoke

            smoke = run_ocr_bundle_smoke(
                arguments.ocr_smoke_input,
                arguments.ocr_smoke_output,
                page_number=arguments.ocr_smoke_page,
            )
            if smoke.get("status") != "passed":
                raise SystemExit(2)
            return
        monitor_smoke_requested = bool(
            arguments.monitor_ocr_smoke_input or arguments.monitor_ocr_smoke_output
        )
        if monitor_smoke_requested:
            if not arguments.monitor_ocr_smoke_input or not arguments.monitor_ocr_smoke_output:
                raise SystemExit(2)
            from app.services.monitor_ocr_smoke_service import (
                default_monitor_ocr_runtime_root,
                default_monitor_ocr_trusted_manifest_path,
                run_monitor_ocr_smoke,
            )

            install_directory = application_install_directory()
            if getattr(sys, "frozen", False):
                workspace_root = (install_directory / "工作区").resolve()
                ProjectPaths(workspace_root).initialize()
                seed_workspace_monitor_ocr_runtime(workspace_root)
                cache_root = workspace_root / "cache" / "monitor-ocr"
            else:
                cache_root = install_directory / ".tmp" / "moc"
            smoke = run_monitor_ocr_smoke(
                arguments.monitor_ocr_smoke_input,
                arguments.monitor_ocr_smoke_output,
                page_number=arguments.monitor_ocr_smoke_page,
                runtime_root=default_monitor_ocr_runtime_root(
                    frozen=bool(getattr(sys, "frozen", False)),
                    install_directory=install_directory,
                ),
                trusted_manifest_path=default_monitor_ocr_trusted_manifest_path(),
                cache_root=cache_root,
            )
            if smoke.get("status") != "passed":
                raise SystemExit(2)
            return
        settings = RuntimeSettings()
        workspace_root = initialize_default_workspace(
            LocalSettingsStore(settings.machine_config_path),
            application_install_directory(),
        )
        if workspace_root is None:
            write_launcher_log(
                "Default workspace was not initialized; waiting for manual initialization"
            )
        else:
            write_launcher_log(f"Workspace configured at {workspace_root}")
            try:
                from app.services.monitor_hotfix_service import repair_empty_ocr_degradation

                hotfix = repair_empty_ocr_degradation(ProjectPaths(workspace_root))
                if hotfix.applied:
                    write_launcher_log(
                        "Monitor OCR hotfix restored "
                        f"{hotfix.restored_count} records from {hotfix.source_backup}; "
                        f"safety backup={hotfix.safety_backup}"
                    )
            except Exception as exc:
                write_launcher_log(f"Monitor OCR hotfix skipped after error: {exc}")
        if arguments.server:
            run_server(settings, port=arguments.port or settings.bind_port)
            return
        ports = (
            settings.bind_port,
            *(port for port in DEFAULT_FALLBACK_PORTS if port != settings.bind_port),
        )
        decision = choose_launch_decision(
            ports,
            probe_health=lambda port: probe_health(port, host=settings.bind_host),
            port_is_open=lambda port: port_is_open(port, host=settings.bind_host),
        )
        if decision.action == "reuse":
            write_launcher_log(f"Reusing running instance on {settings.bind_host}:{decision.port}")
            run_user_interface(f"http://{settings.bind_host}:{decision.port}/")
            return

        write_launcher_log(f"Starting server on {settings.bind_host}:{decision.port}")
        server_process = start_server_process(decision.port)
        if not wait_for_platform_ready(decision.port, host=settings.bind_host):
            server_process.terminate()
            server_process.wait(timeout=10)
            raise RuntimeError("本机服务启动超时。")
        interface_mode: Literal["native", "browser"] | None = None
        try:
            interface_mode = run_user_interface(f"http://{settings.bind_host}:{decision.port}/")
        finally:
            if interface_mode != "browser" and server_process.poll() is None:
                server_process.terminate()
                server_process.wait(timeout=10)
    except Exception as exc:
        handle_fatal_error(exc)


if __name__ == "__main__":
    main()
