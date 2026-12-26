"""설치된 앱 파일 이름을 옛 이름(hossam-repo-sync)에서 새 이름(Hossam Repo Sync)으로 옮긴다.

릴리스 첨부 파일 이름과 zip 안의 앱 이름은 옛 이름 그대로 둔다. 이전 버전의 자동 업데이트가 그 이름으로
찾고 확인하기 때문이다. 그래서 새 버전은 처음 켜질 때 자기 파일 이름을 바꾸고 새 경로로 다시 시작한다.

- 맥: 실행 중인 앱 폴더도 이름을 바꿀 수 있으므로 바로 바꾸고, 같은 프로세스를 새 경로로 다시 실행(execve)한다.
- 윈도우: 실행 중인 exe 는 잠겨 있으므로 보조 스크립트가 프로그램이 끝나기를 기다렸다가 바꾸고 새 이름으로 연다.
  바꾸지 못하면 옛 이름으로 다시 열면서 KEEP_FLAG 를 붙이고, 그 경로는 다시 시도하지 않는다.

바꿀 수 없으면(쓸 권한 없음, 새 이름이 이미 있음, 맥의 격리 실행 위치 등) 아무것도 하지 않고 그대로 실행한다.
설정·작업 기록은 이름과 상관없는 폴더에 있으므로 그대로 이어진다.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import settings

NEW_MAC = "Hossam Repo Sync.app"
NEW_WIN = "Hossam Repo Sync.exe"
_OLD_MAC = {"hossam-repo-sync.app"}
# 릴리스에서 받은 그대로의 이름과, 사용자가 줄여 둔 이름
_OLD_WIN = {"hossam-repo-sync.exe", "hossam-repo-sync-windows-x64.exe", "hossam-repo-sync-windows-arm64.exe"}
KEEP_FLAG = "--keep-name"  # 윈도우에서 이름을 바꾸지 못해 옛 이름으로 다시 열 때 붙인다
_KEEP_KEY = "keep_app_name"  # 이름을 바꾸지 못한 실행 파일 경로(윈도우). 그 경로는 다시 시도하지 않는다


def plan(executable: str, frozen: bool, platform: str) -> tuple[Path, Path] | None:
    """(지금 앱 경로, 새 앱 경로). 바꾸지 않을 때는 None."""
    if not frozen:
        return None
    exe = Path(executable)
    if platform == "darwin":
        app = next((p for p in exe.parents if p.suffix == ".app"), None)
        if app is None or app.name not in _OLD_MAC or "AppTranslocation" in app.parts:
            return None
        new = app.with_name(NEW_MAC)
    elif platform == "win32":
        if exe.name.lower() not in _OLD_WIN:
            return None
        app, new = exe, exe.with_name(NEW_WIN)
    else:
        return None
    if new.exists() or not os.access(app.parent, os.W_OK):
        return None
    return app, new


def _env() -> dict:
    env = dict(os.environ)
    # PyInstaller 로 묶은 프로그램이 넘겨주는 실행 환경을 새로 띄우는 프로그램이 물려받지 않게 한다
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _ps(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def windows_script(old: Path, new: Path, pid: int, args: list[str]) -> str:
    """윈도우용 보조 스크립트(PowerShell). 프로그램이 끝나면 exe 이름을 바꾸고 새 이름으로 연다."""
    def start(path: Path, extra: list[str]) -> str:
        argv = [*args, *extra]
        tail = f" -ArgumentList @({', '.join(_ps(a) for a in argv)})" if argv else ""
        return f"Start-Process -FilePath {_ps(path)}{tail}"
    return f"""$old = {_ps(old)}
$new = {_ps(new)}
for ($i = 0; $i -lt 120 -and (Get-Process -Id {int(pid)} -ErrorAction SilentlyContinue); $i++) {{
    Start-Sleep -Milliseconds 500
}}
# 한 파일로 묶은 실행 파일은 뒷정리가 끝날 때까지 잠겨 있으므로 풀릴 때까지 다시 해 본다
$moved = $false
for ($i = 0; $i -lt 60 -and -not $moved; $i++) {{
    try {{
        Move-Item -LiteralPath $old -Destination $new -ErrorAction Stop
        $moved = $true
    }} catch {{
        Start-Sleep -Milliseconds 500
    }}
}}
if ($moved) {{
    {start(new, [])}
}} else {{
    {start(old, [KEEP_FLAG])}
}}
"""


def migrate(argv: list[str], executable: str | None = None, frozen: bool | None = None,
            platform: str | None = None) -> bool:
    """이름을 옮겨 새 경로로 다시 띄웠으면 True(부른 쪽은 곧바로 끝낸다). 그대로 실행하면 False."""
    executable = executable or sys.executable
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    platform = platform or sys.platform
    if KEEP_FLAG in argv:
        try:
            data = settings.load()
            data[_KEEP_KEY] = executable
            settings.save(data)
        except settings.SettingsError:
            pass
        return False
    found = plan(executable, frozen, platform)
    if found is None or settings.peek().get(_KEEP_KEY) == executable:
        return False
    app, new = found
    args = [a for a in argv[1:] if a != KEEP_FLAG]
    if platform == "win32":
        script = Path(tempfile.mkdtemp(prefix="hossam-repo-sync-rename-")) / "rename.ps1"
        script.write_text(windows_script(app, new, os.getpid(), args), encoding="utf-8-sig")
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                             env=_env(), creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return False
        return True
    try:
        os.rename(app, new)
    except OSError:
        return False
    exe = new / Path(executable).relative_to(app)
    try:
        os.execve(exe, [str(exe), *args], _env())  # 성공하면 돌아오지 않는다
    except OSError:
        try:
            os.rename(new, app)  # 새 경로로 띄우지 못했으면 원래 이름으로 되돌려 지금 프로세스가 계속 돌게 한다
        except OSError:
            pass
    return False
