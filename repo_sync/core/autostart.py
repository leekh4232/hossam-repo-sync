"""컴퓨터를 켜고 로그인하면 프로그램이 저절로 시작되게 등록하거나 푼다.

맥은 LaunchAgents 의 plist, 윈도우는 레지스트리의 Run 키, 리눅스는 autostart 의 .desktop 파일을 쓴다.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from . import appname

# 화면에 보이지 않는 등록 키. 바꾸면 이미 등록한 컴퓨터에서 두 번 시작하거나 등록이 풀릴 수 있어 처음 이름을 그대로 쓴다
NAME = "repo-sync"
LABEL = "io.github.leekh4232.repo-sync"
TRAY_FLAG = "--tray"  # 자동으로 시작할 때는 창을 띄우지 않고 트레이에만 둔다
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def command() -> list[str]:
    """이 프로그램을 다시 시작하는 명령. 실행 파일로 만든 것이면 그 파일, 아니면 지금의 파이썬."""
    if getattr(sys, "frozen", False):
        return [appname.program(), TRAY_FLAG]
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")  # 윈도우에서 검은 콘솔 창이 뜨지 않게
    return [str(pythonw if sys.platform == "win32" and pythonw.exists() else exe), "-m", "repo_sync", TRAY_FLAG]


def _file() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "autostart" / f"{NAME}.desktop"


def is_enabled() -> bool:
    if sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
                winreg.QueryValueEx(key, NAME)
            return True
        except OSError:
            return False
    return _file().exists()


def set_enabled(on: bool) -> None:
    """등록하거나 푼다. 실패하면 OSError."""
    if sys.platform == "win32":
        import winreg
        # 새로 만든 계정에는 Run 키가 아직 없을 수 있으므로, 없으면 만든다
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if on:
                winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, subprocess.list2cmdline(command()))
            else:
                try:
                    winreg.DeleteValue(key, NAME)
                except FileNotFoundError:
                    pass
        return
    file = _file()
    if not on:
        file.unlink(missing_ok=True)
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        file.write_bytes(plistlib.dumps({"Label": LABEL, "ProgramArguments": command(), "RunAtLoad": True}))
    else:
        exec_line = " ".join(f'"{part}"' for part in command())
        file.write_text(f"[Desktop Entry]\nType=Application\nName={NAME}\nExec={exec_line}\n", encoding="utf-8")


def refresh() -> None:
    """등록해 둔 명령을 지금의 실행 파일로 고친다. 앱 이름이나 위치가 바뀌면 옛 경로가 남기 때문이다."""
    if getattr(sys, "frozen", False) and is_enabled():
        set_enabled(True)
