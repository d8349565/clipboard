import os
import sys
import ctypes
import json
import logging
import time
from logging.handlers import RotatingFileHandler


def _configure_logging() -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    try:
        app_dir = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "ClipHist")
        os.makedirs(app_dir, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                os.path.join(app_dir, "cliphist.log"),
                maxBytes=1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
        )
    except Exception:
        pass
    if not handlers:
        handlers.append(logging.NullHandler())
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


_configure_logging()


_SINGLE_INSTANCE_MUTEX = "Local\\ClipHist.SingleInstance"
_ERROR_ALREADY_EXISTS = 183
_WM_APP_SHOW_PANEL = 0x8000 + 3
_WM_COPYDATA = 0x004A
_COPYDATA_SEND_FILES = 0x43484D53
_SMTO_ABORTIFHUNG = 0x0002
_mutex_handle: int | None = None


class _COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [
        ("dwData", ctypes.c_size_t),
        ("cbData", ctypes.c_uint32),
        ("lpData", ctypes.c_void_p),
    ]


def _parse_send_file_args(argv: list[str]) -> list[str]:
    paths: list[str] = []
    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg == "--send-file":
            if i + 1 < n:
                raw = argv[i + 1].strip().strip('"')
                if raw:
                    paths.append(os.path.abspath(raw))
                i += 2
                continue
        i += 1
    return paths


def _acquire_single_instance() -> bool:
    global _mutex_handle
    if os.name != "nt":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    create_mutex.restype = ctypes.c_void_p
    handle = create_mutex(None, False, _SINGLE_INSTANCE_MUTEX)
    if not handle:
        return True
    _mutex_handle = int(ctypes.cast(handle, ctypes.c_void_p).value or 0)
    return ctypes.get_last_error() != _ERROR_ALREADY_EXISTS


def _release_single_instance() -> None:
    global _mutex_handle
    if os.name != "nt" or not _mutex_handle:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
        close_handle(ctypes.c_void_p(_mutex_handle))
    except Exception:
        pass
    _mutex_handle = None


def _msgbox(text: str, title: str = "ClipHist") -> None:
    """在 --windowed 打包模式下 sys.stderr 为 None，使用 Win32 弹窗通知用户。"""
    try:
        MB_OK = 0x0
        MB_ICONINFORMATION = 0x40
        ctypes.windll.user32.MessageBoxW(None, text, title, MB_OK | MB_ICONINFORMATION)
    except Exception:
        # 终极兜底：尝试 stderr（开发模式可用）
        if sys.stderr is not None:
            sys.stderr.write(text + "\n")


def _load_app():
    try:
        os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.window=false")
        from cliphist.qt_app import ClipHistApp
    except ModuleNotFoundError as e:
        missing = getattr(e, "name", "") or ""
        if missing.split(".")[0] in ("win32api", "win32gui", "win32con", "win32clipboard", "pythoncom", "win32com", "PySide6", "shiboken6"):
            python_exe = os.path.join(os.path.dirname(sys.executable), "python.exe")
            requirements = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
            _msgbox(
                f"依赖缺失：{missing}\n"
                "请使用当前解释器安装依赖：\n"
                f'  & "{python_exe}" -m pip install -r "{requirements}"',
                "ClipHist - 缺少依赖",
            )
        raise
    return ClipHistApp


def _find_hidden_window(attempts: int = 5, delay_s: float = 0.06) -> tuple[ctypes.WinDLL, int | None]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    find_window = user32.FindWindowW
    find_window.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    find_window.restype = ctypes.c_void_p

    hwnd = None
    for attempt in range(attempts):
        hwnd = find_window("ClipHistHiddenWindow", "ClipHistHiddenWindow")
        if hwnd:
            break
        if attempt + 1 < attempts:
            time.sleep(delay_s)
    return user32, hwnd


def _allow_window_foreground(user32: ctypes.WinDLL, hwnd: int) -> None:
    get_pid = user32.GetWindowThreadProcessId
    get_pid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    get_pid.restype = ctypes.c_uint32

    allow_fg = user32.AllowSetForegroundWindow
    allow_fg.argtypes = [ctypes.c_uint32]
    allow_fg.restype = ctypes.c_int

    pid = ctypes.c_uint32(0)
    get_pid(hwnd, ctypes.byref(pid))
    if pid.value:
        allow_fg(pid.value)


def _activate_existing_instance() -> bool:
    if os.name != "nt":
        return False
    try:
        user32, hwnd = _find_hidden_window(attempts=5, delay_s=0.06)
        if not hwnd:
            return False

        _allow_window_foreground(user32, hwnd)
        post_msg = user32.PostMessageW
        post_msg.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        post_msg.restype = ctypes.c_int
        return bool(post_msg(hwnd, _WM_APP_SHOW_PANEL, 0, 0))
    except Exception:
        return False


def _send_files_to_existing_instance(paths: list[str]) -> bool:
    if os.name != "nt" or not paths:
        return False
    try:
        # Wait up to ~12s in case a parallel Explorer multi-select invocation just started ClipHist cold
        # (PyInstaller --onefile extraction + Qt startup can exceed 3s).
        user32, hwnd = _find_hidden_window(attempts=200, delay_s=0.06)
        if not hwnd:
            return False

        _allow_window_foreground(user32, hwnd)
        payload = json.dumps(paths, ensure_ascii=False).encode("utf-8")
        buf = ctypes.create_string_buffer(payload, len(payload))
        cds = _COPYDATASTRUCT(
            dwData=_COPYDATA_SEND_FILES,
            cbData=len(payload),
            lpData=ctypes.cast(buf, ctypes.c_void_p),
        )
        send_timeout = user32.SendMessageTimeoutW
        send_timeout.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        send_timeout.restype = ctypes.c_ssize_t
        result = ctypes.c_size_t(0)
        ok = send_timeout(hwnd, _WM_COPYDATA, 0, ctypes.byref(cds), _SMTO_ABORTIFHUNG, 3000, ctypes.byref(result))
        return bool(ok and result.value)
    except Exception:
        return False


def main() -> None:
    send_files = _parse_send_file_args(sys.argv[1:])
    if not _acquire_single_instance():
        if send_files:
            if not _send_files_to_existing_instance(send_files):
                _msgbox("无法向正在运行的 ClipHist 发送文件，请确认程序正常运行后重试。")
        elif not _activate_existing_instance():
            _msgbox("ClipHist 已在运行中。\n\n请查看系统托盘区域的 ClipHist 图标。")
        raise SystemExit(0)

    ClipHistApp = _load_app()
    try:
        app = ClipHistApp(initial_send_files=send_files or None)
        raise SystemExit(app.run())
    finally:
        _release_single_instance()


if __name__ == "__main__":
    main()
