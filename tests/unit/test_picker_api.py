from pathlib import Path

import httpx
import pytest

import app.api.system as system_api
from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_directory_picker_api_returns_selected_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(system_api, "select_directory", lambda: tmp_path)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/system/select-directory")

    assert response.status_code == 200
    assert response.json() == {"selected": str(tmp_path)}


@pytest.mark.anyio
async def test_png_picker_api_returns_selected_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamp = tmp_path / "stamp.png"
    stamp.write_bytes(b"png")
    monkeypatch.setattr(system_api, "select_png_file", lambda: stamp)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/system/select-png")

    assert response.status_code == 200
    assert response.json() == {"selected": str(stamp)}


@pytest.mark.anyio
async def test_picker_api_returns_null_when_user_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system_api, "select_directory", lambda: None)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/system/select-directory")

    assert response.status_code == 200
    assert response.json() == {"selected": None}


@pytest.mark.anyio
async def test_picker_api_reports_busy_without_crashing_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.native_picker_service import PickerBusyError

    def raise_busy() -> None:
        raise PickerBusyError("已有文件选择窗口正在打开。")

    monkeypatch.setattr(system_api, "select_png_file", raise_busy)
    transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/system/select-png")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "FILE_PICKER_BUSY"


def test_directory_picker_uses_modern_windows_dialog() -> None:
    import inspect

    from app.services import native_picker_service

    source = inspect.getsource(native_picker_service)
    assert "IFileOpenDialog" in source
    assert "FOS_PICKFOLDERS" in source
    assert "SHBrowseForFolderW" not in source


def test_directory_picker_attaches_to_foreground_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import native_picker_service as picker_module

    captured: dict[str, object] = {}

    monkeypatch.setattr(picker_module, "_foreground_window_handle", lambda: 12345)

    def fake_dialog(**kwargs: object) -> Path:
        captured.update(kwargs)
        return Path("D:/selected")

    monkeypatch.setattr(picker_module, "_select_with_file_open_dialog", fake_dialog)

    assert picker_module._select_directory_windows() == Path("D:/selected")
    assert captured["owner_hwnd"] == 12345
