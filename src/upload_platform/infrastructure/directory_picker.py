import ctypes
from ctypes import wintypes
import os
from threading import Lock

from upload_platform.domain.core import Problem

BIF_NEWDIALOGSTYLE = 0x0040
BIF_NONEWFOLDERBUTTON = 0x0200
BFFM_SETSELECTIONW = 0x0467
FNERR_BUFFERTOOSMALL = 0x3003
RPC_E_CHANGED_MODE = -2147417850


class DirectoryPicker:
    def __init__(self):
        self._open = Lock()

    @staticmethod
    def _ensure_interactive_desktop() -> None:
        if os.name != "nt":
            raise Problem("picker_unavailable", "原生选择器需要 Windows，请手动输入路径", 503)
        desktop = ctypes.WinDLL("user32", use_last_error=True)
        desktop.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        desktop.OpenInputDesktop.restype = wintypes.HANDLE
        desktop.CloseDesktop.argtypes = [wintypes.HANDLE]
        desktop.CloseDesktop.restype = wintypes.BOOL
        handle = desktop.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not handle:
            raise Problem("picker_unavailable", "服务未运行在可交互桌面，请手动输入路径", 503)
        desktop.CloseDesktop(handle)

    def choose(self, initial_directory, *, title="文件上传平台 · 选择作品目录", owner=0):
        self._ensure_interactive_desktop()
        if not self._open.acquire(blocking=False):
            raise Problem("picker_busy", "已有目录选择窗口，请先完成或取消", 409)
        try:
            return self._dialog(initial_directory, title, owner)
        finally:
            self._open.release()

    def choose_files(self, initial_directory, *, title="文件上传平台 · 选择要上传的文件", owner=0):
        self._ensure_interactive_desktop()
        if not self._open.acquire(blocking=False):
            raise Problem("picker_busy", "已有文件或目录选择窗口，请先完成或取消", 409)
        try:
            return self._files_dialog(initial_directory, title, owner)
        finally:
            self._open.release()

    @staticmethod
    def _files_dialog(initial_directory, title, owner):
        import pythoncom
        import pywintypes
        import win32con
        import win32gui

        flags = (
            win32con.OFN_ALLOWMULTISELECT
            | win32con.OFN_EXPLORER
            | win32con.OFN_FILEMUSTEXIST
            | win32con.OFN_PATHMUSTEXIST
            | win32con.OFN_NOCHANGEDIR
        )
        com_initialized = False
        try:
            try:
                pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
                com_initialized = True
            except pythoncom.com_error as exc:
                if exc.hresult != RPC_E_CHANGED_MODE:
                    raise Problem(
                        "picker_unavailable", "无法初始化文件选择器环境，请手动输入路径", 503
                    ) from exc
            try:
                selected, _, _ = win32gui.GetOpenFileNameW(
                    hwndOwner=owner,
                    InitialDir=str(initial_directory),
                    Title=title,
                    Filter="所有文件 (*.*)\0*.*\0",
                    Flags=flags,
                    MaxFile=65535,
                )
            except pywintypes.error as exc:
                if exc.winerror == 0:
                    return []
                if exc.winerror == FNERR_BUFFERTOOSMALL:
                    raise Problem(
                        "too_many_files",
                        "一次选择的文件数量过多，请分批选择或直接选择所在文件夹",
                        422,
                    ) from exc
                raise Problem(
                    "picker_unavailable", "无法打开文件选择器，请手动输入路径", 503
                ) from exc
        finally:
            if com_initialized:
                pythoncom.CoUninitialize()
        if not selected:
            return []
        trimmed = selected.split("\x00\x00", 1)[0]
        parts = [item for item in trimmed.split("\x00") if item]
        if not parts:
            return []
        if len(parts) == 1:
            return parts
        base = parts[0]
        return [os.path.join(base, name) for name in parts[1:]]

    @staticmethod
    def _dialog(initial_directory, title, owner):
        import pythoncom
        import win32gui
        from win32com.shell import shell, shellcon

        def show_title(hwnd, event, _value, _context):
            if event == shellcon.BFFM_INITIALIZED:
                win32gui.SetWindowText(hwnd, title)
                win32gui.SendMessage(hwnd, BFFM_SETSELECTIONW, 1, str(initial_directory))
            return 0

        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
            try:
                flags = (
                    shellcon.BIF_RETURNONLYFSDIRS
                    | shellcon.BIF_EDITBOX
                    | BIF_NEWDIALOGSTYLE
                    | BIF_NONEWFOLDERBUTTON
                )
                folder, _, _ = shell.SHBrowseForFolder(owner, None, title, flags, show_title)
                return shell.SHGetPathFromIDListW(folder) if folder is not None else None
            finally:
                pythoncom.CoUninitialize()
        except (pythoncom.com_error, shell.error) as exc:
            raise Problem("picker_unavailable", "无法打开目录选择器，请手动输入路径", 503) from exc
