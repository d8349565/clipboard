import os
import sys
import ctypes
import logging
import time
from logging.handlers import RotatingFileHandler


def _app_dir() -> str:
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ClipHist")
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "ClipHist")


def _configure_logging() -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    try:
        app_dir = _app_dir()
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
_mutex_handle: int | None = None
_mac_lock_file = None


def _mac_lock_path() -> str:
    return os.path.join(_app_dir(), "cliphist.lock")


def _mac_socket_path() -> str:
    return os.path.join(_app_dir(), "cliphist.sock")


def _acquire_single_instance() -> bool:
    global _mutex_handle, _mac_lock_file
    if sys.platform == "darwin":
        import fcntl

        os.makedirs(_app_dir(), exist_ok=True)
        lock_file = open(_mac_lock_path(), "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            return False
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(str(os.getpid()))
        lock_file.flush()
        _mac_lock_file = lock_file
        return True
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
    global _mutex_handle, _mac_lock_file
    if sys.platform == "darwin":
        lock_file = _mac_lock_file
        _mac_lock_file = None
        if lock_file is not None:
            try:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                lock_file.close()
            except Exception:
                pass
        return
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
    """在 --windowed 打包模式下 sys.stderr 为 None，使用系统弹窗通知用户。"""
    if sys.platform == "darwin":
        try:
            import subprocess

            subprocess.run(
                ["osascript", "-e", f'display notification {text!r} with title {title!r}'],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
        if sys.stderr is not None:
            sys.stderr.write(text + "\n")
        return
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
        missing_root = missing.split(".")[0]
        known = {
            "win32api", "win32gui", "win32con", "win32clipboard", "pythoncom", "win32com",
            "PySide6", "shiboken6", "AppKit", "Quartz", "Foundation", "objc",
        }
        if missing_root in known:
            python_exe = sys.executable
            requirements = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
            install_hint = (
                f'  "{python_exe}" -m pip install -r "{requirements}"'
                if sys.platform == "darwin"
                else f'  & "{python_exe}" -m pip install -r "{requirements}"'
            )
            _msgbox(
                f"依赖缺失：{missing}\n"
                "请使用当前解释器安装依赖：\n"
                f"{install_hint}",
                "ClipHist - 缺少依赖",
            )
        raise
    return ClipHistApp


def _activate_existing_instance() -> bool:
    if sys.platform == "darwin":
        import socket

        sock_path = _mac_socket_path()
        for attempt in range(8):
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(0.4)
                    client.connect(sock_path)
                    client.sendall(b"SHOW")
                return True
            except Exception:
                if attempt < 7:
                    time.sleep(0.08)
        return False
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        find_window = user32.FindWindowW
        find_window.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        find_window.restype = ctypes.c_void_p

        get_pid = user32.GetWindowThreadProcessId
        get_pid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_pid.restype = ctypes.c_uint32

        allow_fg = user32.AllowSetForegroundWindow
        allow_fg.argtypes = [ctypes.c_uint32]
        allow_fg.restype = ctypes.c_int

        post_msg = user32.PostMessageW
        post_msg.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        post_msg.restype = ctypes.c_int

        hwnd = None
        for attempt in range(5):
            hwnd = find_window("ClipHistHiddenWindow", "ClipHistHiddenWindow")
            if hwnd:
                break
            if attempt < 4:
                time.sleep(0.06)
        if not hwnd:
            return False

        pid = ctypes.c_uint32(0)
        get_pid(hwnd, ctypes.byref(pid))
        if pid.value:
            allow_fg(pid.value)
        return bool(post_msg(hwnd, _WM_APP_SHOW_PANEL, 0, 0))
    except Exception:
        return False


def main() -> None:
    if not _acquire_single_instance():
        if not _activate_existing_instance():
            hint = "请查看菜单栏的 ClipHist 图标。" if sys.platform == "darwin" else "请查看系统托盘区域的 ClipHist 图标。"
            _msgbox(f"ClipHist 已在运行中。\n\n{hint}")
        raise SystemExit(0)

    ClipHistApp = _load_app()
    try:
        app = ClipHistApp()
        raise SystemExit(app.run())
    finally:
        _release_single_instance()


if __name__ == "__main__":
    main()
