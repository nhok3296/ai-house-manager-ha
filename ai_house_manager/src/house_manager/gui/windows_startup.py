"""Windows Startup Registry helper and .env mode updater."""

from __future__ import annotations

import os
import sys
from pathlib import Path

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_REG_NAME = "AIHouseManagerGUI"


def build_startup_command(project_root: Path, minimized: bool = True) -> str:
    """Build the Windows Run command for either frozen EXE or pythonw.exe."""
    flag = " --minimized" if minimized else ""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return f'"{exe_path}"{flag}'
    pythonw = project_root / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    runner = project_root / "scripts" / "run_gui.py"
    return f'"{pythonw}" "{runner}"{flag}'


def is_autostart_enabled(reg_name: str = APP_REG_NAME) -> bool:
    """Check whether AI House Manager is registered in HKCU Run."""
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, reg_name)
            return bool(val)
    except FileNotFoundError:
        return False
    except OSError:
        return False


def get_autostart_command(reg_name: str = APP_REG_NAME) -> str | None:
    if os.name != "nt":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, reg_name)
            return str(val)
    except OSError:
        return None


def set_autostart(
    enabled: bool,
    project_root: Path,
    minimized: bool = True,
    reg_name: str = APP_REG_NAME,
) -> str:
    """Enable or disable Windows startup in HKCU Run."""
    if os.name != "nt":
        raise RuntimeError("Windows startup registry is only supported on Windows.")
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            cmd = build_startup_command(project_root, minimized=minimized)
            winreg.SetValueEx(key, reg_name, 0, winreg.REG_SZ, cmd)
            return cmd
        try:
            winreg.DeleteValue(key, reg_name)
        except FileNotFoundError:
            pass
        return ""


def update_env_key(env_path: Path, key: str, value: str) -> None:
    """Safely update or append a single key in .env without modifying other entries."""
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    prefix = f"{key}="
    replaced = False
    new_lines: list[str] = []
    for line in lines:
        if line.strip().startswith(prefix):
            new_lines.append(f"{key}={value}")
            replaced = True
        else:
            new_lines.append(line)
    if not replaced:
        new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
