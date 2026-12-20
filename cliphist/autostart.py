from __future__ import annotations

import os
import sys
from pathlib import Path

_STARTUP_LINK_NAME = "ClipHist.lnk"
_MAC_AGENT_NAME = "com.cliphist.app.plist"


def startup_shortcut_path() -> str:
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~/Library/LaunchAgents"), _MAC_AGENT_NAME)
    startup_dir = os.path.join(
        os.environ.get("APPDATA") or "",
        "Microsoft",
        "Windows",
        "Start Menu",
        "Programs",
        "Startup",
    )
    return os.path.join(startup_dir, _STARTUP_LINK_NAME)


def is_autostart_enabled() -> bool:
    return os.path.isfile(startup_shortcut_path())


def set_autostart_enabled(enabled: bool) -> None:
    link_path = startup_shortcut_path()
    if enabled:
        os.makedirs(os.path.dirname(link_path), exist_ok=True)
        if sys.platform == "darwin":
            _create_launch_agent(link_path)
        else:
            _create_shortcut(link_path)
        return
    if os.path.exists(link_path):
        os.remove(link_path)


def _create_launch_agent(plist_path: str) -> None:
    target_path, arguments, working_directory = _launch_command()
    program_args = [target_path]
    if arguments:
        program_args.append(arguments.strip('"'))
    args_xml = "\n".join(f"    <string>{_xml_escape(arg)}</string>" for arg in program_args)
    content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.cliphist.app</string>
  <key>ProgramArguments</key>
  <array>
{args_xml}
  </array>
  <key>WorkingDirectory</key>
  <string>{_xml_escape(working_directory)}</string>
  <key>RunAtLoad</key>
  <true/>
</dict>
</plist>
"""
    with open(plist_path, "w", encoding="utf-8") as file:
        file.write(content)


def _xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _create_shortcut(link_path: str) -> None:
    # Import COM lazily. Importing win32com at application startup may rebuild
    # its generated cache even when autostart settings are never changed.
    from win32com.client import Dispatch

    shell = Dispatch("WScript.Shell")
    shortcut = shell.CreateShortcut(link_path)

    target_path, arguments, working_directory = _launch_command()
    shortcut.TargetPath = target_path
    shortcut.Arguments = arguments
    shortcut.WorkingDirectory = working_directory

    icon_path = Path(working_directory) / "assets" / "icon.ico"
    if icon_path.is_file():
        shortcut.IconLocation = f"{icon_path},0"

    shortcut.Save()


def _launch_command() -> tuple[str, str, str]:
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return str(exe_path), "", str(exe_path.parent)

    project_root = Path(__file__).resolve().parent.parent
    run_py = project_root / "run.py"
    if sys.platform == "darwin":
        project_python = project_root / ".venv" / "bin" / "python"
        launcher = project_python.resolve() if project_python.is_file() else Path(sys.executable).resolve()
        return str(launcher), f'"{run_py}"', str(project_root)

    # Prefer the project's environment so a shortcut keeps using the same
    # dependencies even when the app was started from another Python on PATH.
    project_python = project_root / ".venv" / "Scripts" / "pythonw.exe"
    if project_python.is_file():
        launcher = project_python.resolve()
    else:
        python_executable = Path(sys.executable).resolve()
        pythonw_executable = python_executable.with_name("pythonw.exe")
        launcher = pythonw_executable if pythonw_executable.is_file() else python_executable
    return str(launcher), f'"{run_py}"', str(project_root)
