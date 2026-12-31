"""설치된 앱 파일을 지금 이름(mallang-repo-sync)으로 옮기고, 옛 경로로도 열리게 한다.

0.26.3 까지의 자동 업데이트는 새 버전을 옛 이름의 자리에 놓는다. 그래서 새 버전은 처음 켜질 때 자기 파일 이름을
바꾸고 새 경로로 다시 시작한다.

- 맥: 실행 중인 앱 폴더도 이름을 바꿀 수 있으므로 바로 바꾸고, 같은 프로세스를 새 경로로 다시 실행(execve)한다.
- 윈도우: 실행 중인 exe 는 잠겨 있으므로 보조 스크립트가 프로그램이 끝나기를 기다렸다가 바꾸고 새 이름으로 연다.
  바꾸지 못하면 옛 이름으로 다시 열면서 KEEP_FLAG 를 붙이고, 그 경로는 다시 시도하지 않는다.

옛 자리에는 새 앱을 가리키는 링크를 남긴다. AI 지침과 MCP 등록, 떠 있는 MCP 서버가 그 경로를 쓴다.
바꿀 수 없으면(쓸 권한 없음, 새 이름이 이미 있음, 맥의 격리 실행 위치 등) 아무것도 하지 않고 그대로 실행한다.
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

from . import settings

NEW_MAC = "mallang-repo-sync.app"
NEW_WIN = "mallang-repo-sync.exe"
OLD_MAC = "Hossam Repo Sync.app"
OLD_WIN = "Hossam Repo Sync.exe"
_OLD_MAC = {OLD_MAC, "hossam-repo-sync.app"}
# 앞 버전이 쓰던 이름과, 릴리스에서 받은 그대로의 이름
_OLD_WIN = {OLD_WIN.lower(), "hossam-repo-sync.exe", "hossam-repo-sync-windows-x64.exe", "hossam-repo-sync-windows-arm64.exe",
            "mallang-repo-sync-windows-x64.exe", "mallang-repo-sync-windows-arm64.exe"}
KEEP_FLAG = "--keep-name"  # 윈도우에서 이름을 바꾸지 못해 옛 이름으로 다시 열 때 붙인다
_KEEP_KEY = "keep_app_name"  # 이름을 바꾸지 못한 실행 파일 경로(윈도우). 그 경로는 다시 시도하지 않는다


def program() -> str:
    """지금 실행 파일. 맥에서 옛 경로의 링크로 켰으면 실제 자리를 준다."""
    return os.path.realpath(sys.executable) if sys.platform == "darwin" else sys.executable


def bundle(executable: str, platform: str) -> Path | None:
    """실행 파일이 든 앱(맥은 .app 폴더, 윈도우는 exe). 앱으로 묶이지 않았으면 None."""
    exe = Path(executable)
    if platform == "darwin":
        return next((p for p in exe.parents if p.suffix == ".app"), None)
    return exe if platform == "win32" else None


def _by_brew() -> bool:
    """Homebrew 로 설치했는지. Homebrew 는 설치한 앱의 이름을 적어 두므로 이름은 brew upgrade 가 바꾼다."""
    return any(Path(base, "Caskroom", name).exists() for base in ("/opt/homebrew", "/usr/local")
               for name in ("hossam-repo-sync", "mallang-repo-sync"))


def plan(executable: str, frozen: bool, platform: str) -> tuple[Path, Path] | None:
    """(지금 앱 경로, 새 앱 경로). 바꾸지 않을 때는 None."""
    app = bundle(executable, platform) if frozen else None
    if app is None:
        return None
    if platform == "darwin":
        if app.name not in _OLD_MAC or "AppTranslocation" in app.parts or _by_brew():
            return None
        new = app.with_name(NEW_MAC)
    else:
        if app.name.lower() not in _OLD_WIN:
            return None
        new = app.with_name(NEW_WIN)
    if new.exists() or not os.access(app.parent, os.W_OK):
        return None
    return app, new


def keep_old_path() -> None:
    """앞 버전을 쓰던 컴퓨터에서, 옛 이름의 자리로 불러도 지금 앱이 열리게 한다."""
    if not getattr(sys, "frozen", False) or not settings.upgraded():
        return
    app = bundle(program(), sys.platform)
    if app is not None and app.name in (NEW_MAC, NEW_WIN):
        _link_old(app)


def _link_old(app: Path) -> None:
    with suppress(OSError):
        if app.name == NEW_MAC:
            old = app.with_name(OLD_MAC)
            if not os.path.lexists(old):
                os.symlink(app.name, old)
                os.lchflags(old, stat.UF_HIDDEN)  # Finder 에 앱이 둘로 보이지 않게
        else:
            # 윈도우의 심볼릭 링크는 관리자 권한이 필요해 하드 링크로 둔다. 업데이트하면 옛 파일을 가리키게 되므로 다시 만든다
            old = app.with_name(OLD_WIN)
            if not (old.exists() and old.samefile(app)):
                old.unlink(missing_ok=True)
                os.link(app, old)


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
    executable = executable or program()
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    platform = platform or sys.platform
    if KEEP_FLAG in argv:
        try:
            with settings.edit() as data:
                data[_KEEP_KEY] = executable
        except settings.SettingsError:
            pass
        return False
    current = Path(executable).with_name(NEW_WIN)
    if frozen and platform == "win32" and Path(executable).name.lower() == OLD_WIN.lower() and current.exists():
        with suppress(OSError):  # 옛 경로의 링크로 켰다. 그대로 돌면 업데이트가 링크만 바꾼다
            subprocess.Popen([str(current), *argv[1:]], env=_env(), close_fds=True)
            return True
    found = plan(executable, frozen, platform)
    if found is None or settings.peek().get(_KEEP_KEY) == executable:
        return False
    app, new = found
    args = [a for a in argv[1:] if a != KEEP_FLAG]
    if platform == "win32":
        script = Path(tempfile.mkdtemp(prefix="mallang-repo-sync-rename-")) / "rename.ps1"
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
    _link_old(new)
    exe = new / Path(executable).relative_to(app)
    try:
        os.execve(exe, [str(exe), *args], _env())  # 성공하면 돌아오지 않는다
    except OSError:
        try:
            link = app.with_name(OLD_MAC)
            if link.is_symlink():
                link.unlink()  # 방금 남긴 링크
            os.rename(new, app)  # 새 경로로 띄우지 못했으면 원래 이름으로 되돌려 지금 프로세스가 계속 돌게 한다
        except OSError:
            pass
    return False
