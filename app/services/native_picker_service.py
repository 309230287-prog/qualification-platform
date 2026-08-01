from __future__ import annotations

import ctypes
import os
import uuid
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from threading import Lock


class PickerBusyError(RuntimeError):
    """Raised when another native file picker is already open."""


class NativePickerError(RuntimeError):
    """Raised when Windows cannot open a native file picker."""


class _Guid(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, value: str) -> _Guid:
        raw = uuid.UUID(value).bytes_le
        return cls.from_buffer_copy(raw)


class _ComDlgFilterSpec(ctypes.Structure):
    _fields_ = [("pszName", wintypes.LPCWSTR), ("pszSpec", wintypes.LPCWSTR)]


class NativePickerService:
    def __init__(self) -> None:
        self._dialog_lock = Lock()

    def select_directory(self) -> Path | None:
        return self._run_exclusive(_select_directory_windows)

    def select_png_file(self) -> Path | None:
        return self._run_exclusive(_select_png_windows)

    def _run_exclusive(self, selector: Callable[[], Path | None]) -> Path | None:
        if not self._dialog_lock.acquire(blocking=False):
            raise PickerBusyError("已有文件选择窗口正在打开，请先完成当前选择。")
        try:
            return selector()
        finally:
            self._dialog_lock.release()


def _require_windows() -> None:
    if os.name != "nt":
        raise NativePickerError("本机文件选择功能仅支持 Windows。")


def _foreground_window_handle() -> int | None:
    """Return the current foreground window so native dialogs stay off the taskbar."""
    _require_windows()
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    handle = user32.GetForegroundWindow()
    return int(handle) if handle else None


def _hresult_failed(result: int) -> bool:
    return bool(ctypes.c_uint32(result).value & 0x80000000)


def _format_hresult(result: int) -> str:
    return f"0x{ctypes.c_uint32(result).value:08X}"


def _com_method(
    instance: ctypes.c_void_p,
    index: int,
    result_type: type[ctypes._SimpleCData],
    *argument_types: type[ctypes._SimpleCData],
) -> Callable[..., int]:
    vtable = ctypes.cast(instance, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    address = vtable[index]
    prototype = ctypes.WINFUNCTYPE(result_type, ctypes.c_void_p, *argument_types)
    return prototype(address)


def _release_com(instance: ctypes.c_void_p | None) -> None:
    if instance and instance.value:
        _com_method(instance, 2, ctypes.c_ulong)(instance)


def _select_png_windows() -> Path | None:
    return _select_with_file_open_dialog(
        title="选择电子章 PNG 文件",
        pick_folders=False,
        png_only=True,
        owner_hwnd=_foreground_window_handle(),
    )


def _select_directory_windows() -> Path | None:
    return _select_with_file_open_dialog(
        title="选择待处理文件夹",
        pick_folders=True,
        png_only=False,
        owner_hwnd=_foreground_window_handle(),
    )


def _select_with_file_open_dialog(
    *,
    title: str,
    pick_folders: bool,
    png_only: bool,
    owner_hwnd: int | None,
) -> Path | None:
    """Open the modern Windows IFileOpenDialog and return a filesystem path."""
    _require_windows()
    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_Guid),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_Guid),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    coinit_result = ole32.CoInitializeEx(None, 0x2)
    rpc_e_changed_mode = 0x80010106
    changed_mode = ctypes.c_uint32(coinit_result).value == rpc_e_changed_mode
    if _hresult_failed(coinit_result) and not changed_mode:
        raise NativePickerError(
            "Windows 文件选择组件初始化失败，错误代码：" + _format_hresult(coinit_result) + "。"
        )
    should_uninitialize = coinit_result in (0, 1)

    clsid_file_open_dialog = _Guid.from_string("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")
    iid_i_file_open_dialog = _Guid.from_string("D57C7288-D4AD-4768-BE02-9D969532D960")
    dialog = ctypes.c_void_p()
    shell_item = ctypes.c_void_p()
    display_name = ctypes.c_void_p()
    try:
        result = ole32.CoCreateInstance(
            ctypes.byref(clsid_file_open_dialog),
            None,
            0x1,
            ctypes.byref(iid_i_file_open_dialog),
            ctypes.byref(dialog),
        )
        if _hresult_failed(result):
            raise NativePickerError(
                "Windows 文件选择框创建失败，错误代码：" + _format_hresult(result) + "。"
            )

        get_options = _com_method(dialog, 10, ctypes.c_long, ctypes.POINTER(wintypes.DWORD))
        set_options = _com_method(dialog, 9, ctypes.c_long, wintypes.DWORD)
        options = wintypes.DWORD()
        result = get_options(dialog, ctypes.byref(options))
        if _hresult_failed(result):
            raise NativePickerError("Windows 无法读取文件选择框设置。")

        FOS_PICKFOLDERS = 0x00000020
        FOS_FORCEFILESYSTEM = 0x00000040
        FOS_PATHMUSTEXIST = 0x00000800
        FOS_FILEMUSTEXIST = 0x00001000
        requested_options = options.value | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST
        requested_options |= FOS_PICKFOLDERS if pick_folders else FOS_FILEMUSTEXIST
        result = set_options(dialog, requested_options)
        if _hresult_failed(result):
            raise NativePickerError("Windows 无法设置文件选择框模式。")

        set_title = _com_method(dialog, 17, ctypes.c_long, wintypes.LPCWSTR)
        result = set_title(dialog, title)
        if _hresult_failed(result):
            raise NativePickerError("Windows 无法设置文件选择框标题。")

        if png_only:
            filters = (_ComDlgFilterSpec * 2)(
                _ComDlgFilterSpec("PNG 文件", "*.png"),
                _ComDlgFilterSpec("所有文件", "*.*"),
            )
            set_file_types = _com_method(
                dialog,
                4,
                ctypes.c_long,
                wintypes.UINT,
                ctypes.POINTER(_ComDlgFilterSpec),
            )
            result = set_file_types(dialog, len(filters), filters)
            if _hresult_failed(result):
                raise NativePickerError("Windows 无法设置 PNG 文件筛选条件。")
            set_default_extension = _com_method(dialog, 22, ctypes.c_long, wintypes.LPCWSTR)
            set_default_extension(dialog, "png")

        show = _com_method(dialog, 3, ctypes.c_long, wintypes.HWND)
        result = show(dialog, owner_hwnd)
        error_cancelled = 0x800704C7
        if ctypes.c_uint32(result).value == error_cancelled:
            return None
        if _hresult_failed(result):
            raise NativePickerError(
                "Windows 文件选择框打开失败，错误代码：" + _format_hresult(result) + "。"
            )

        get_result = _com_method(dialog, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
        result = get_result(dialog, ctypes.byref(shell_item))
        if _hresult_failed(result):
            raise NativePickerError("Windows 无法读取所选项目。")

        get_display_name = _com_method(
            shell_item,
            5,
            ctypes.c_long,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        SIGDN_FILESYSPATH = 0x80058000
        result = get_display_name(shell_item, SIGDN_FILESYSPATH, ctypes.byref(display_name))
        if _hresult_failed(result) or not display_name.value:
            raise NativePickerError("Windows 无法读取所选路径。")

        selected = Path(ctypes.wstring_at(display_name.value))
        if png_only and selected.suffix.lower() != ".png":
            raise NativePickerError("请选择 PNG 格式的电子章文件。")
        return selected
    finally:
        if display_name.value:
            ole32.CoTaskMemFree(display_name)
        _release_com(shell_item)
        _release_com(dialog)
        if should_uninitialize:
            ole32.CoUninitialize()


native_picker_service = NativePickerService()
