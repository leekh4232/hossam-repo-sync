"""저장소·파일을 프로그램 밖(파일 관리자, 터미널, GitHub)에서 열기."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from . import github as GH
from .proc import build_env

REVEAL_LABEL = {"darwin": "Finder 에서 열기", "win32": "탐색기에서 열기"}.get(sys.platform, "파일 관리자에서 열기")


def _spawn(args: list[str]) -> None:
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    subprocess.Popen(args, env=build_env(), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)


def reveal_command(path: Path, platform: str = sys.platform) -> list[str]:
    """파일 관리자에서 그 항목을 고른 채로 여는 명령."""
    if platform == "darwin":
        return ["open", "-R", str(path)]
    if platform == "win32":
        return ["explorer", f"/select,{path}"]
    return ["xdg-open", str(path if path.is_dir() else path.parent)]


def terminal_command(folder: Path, platform: str = sys.platform) -> list[str]:
    """그 폴더에서 터미널을 여는 명령."""
    if platform == "darwin":
        return ["open", "-a", "Terminal", str(folder)]
    if platform == "win32":
        if shutil.which("wt"):
            return ["wt", "-d", str(folder)]
        return ["cmd", "/c", "start", "", "/D", str(folder), "cmd"]
    return ["x-terminal-emulator", f"--working-directory={folder}"]


def reveal(path: Path) -> None:
    _spawn(reveal_command(Path(path)))


def open_terminal(path: Path) -> None:
    path = Path(path)
    _spawn(terminal_command(path if path.is_dir() else path.parent))


def vscode_command(folder: Path, platform: str = sys.platform) -> list[str] | None:
    """VS Code 로 그 폴더를 여는 명령. 설치되어 있지 않으면 None."""
    if platform == "darwin":
        for apps in (Path("/Applications"), Path.home() / "Applications"):
            if (apps / "Visual Studio Code.app").is_dir():
                return ["open", "-a", str(apps / "Visual Studio Code.app"), str(folder)]
    if platform == "win32":
        # code.cmd 는 cmd 창을 거치므로, 옆에 있는 Code.exe 를 바로 띄운다
        found = [Path(p).parent.parent / "Code.exe" for p in [shutil.which("code")] if p]
        found += [Path(os.environ.get(k, "")) / sub / "Microsoft VS Code" / "Code.exe"
                  for k, sub in (("LOCALAPPDATA", "Programs"), ("ProgramFiles", ""), ("ProgramFiles(x86)", ""))
                  if os.environ.get(k)]
        for exe in found:
            if exe.is_file():
                return [str(exe), str(folder)]
    code = shutil.which("code")
    return [code, str(folder)] if code else None


def claude_desktop_installed(platform: str = sys.platform) -> bool:
    """Claude 데스크탑 앱이 깔려 있는지. 앱이 claude:// 링크를 맡는지로 판단한다."""
    if platform == "darwin":
        return any((apps / "Claude.app").is_dir() for apps in (Path("/Applications"), Path.home() / "Applications"))
    if platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"claude\shell\open\command"):
                return True
        except OSError:
            return False
    return False


def claude_desktop_url(folder: Path) -> str:
    """Claude 데스크탑의 Code 탭을 그 폴더에서 여는 링크. 앱이 폴더를 쓸지 한 번 확인한다."""
    return f"claude://code/new?folder={quote(str(folder), safe='')}"


def claude_terminal_command(folder: Path, platform: str = sys.platform) -> list[str]:
    """그 폴더에서 터미널을 열고 claude 를 실행하는 명령."""
    if platform == "darwin":
        script = f"cd {_sh_quote(str(folder))} && claude"
        return ["osascript", "-e", f'tell application "Terminal" to do script "{_as_quote(script)}"',
                "-e", 'tell application "Terminal" to activate']
    if platform == "win32":
        if shutil.which("wt"):
            return ["wt", "-d", str(folder), "cmd", "/k", "claude"]
        return ["cmd", "/c", "start", "", "/D", str(folder), "cmd", "/k", "claude"]
    return ["x-terminal-emulator", f"--working-directory={folder}", "-e", "claude"]


def _sh_quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _as_quote(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def claude_cli_installed() -> bool:
    return bool(shutil.which("claude") or (Path.home() / ".local" / "bin" / ("claude.exe" if sys.platform == "win32"
                                                                             else "claude")).is_file())


def open_vscode(path: Path) -> bool:
    """VS Code 로 연다. 설치되어 있지 않으면 False."""
    path = Path(path)
    args = vscode_command(path if path.is_dir() else path.parent)
    if args is None:
        return False
    _spawn(args)
    return True


def open_claude(path: Path) -> str:
    """Claude 데스크탑이 있으면 Code 탭으로, 없으면 터미널에서 claude 를 연다. 쓴 방법(desktop / terminal)을 돌려준다."""
    path = Path(path)
    folder = path if path.is_dir() else path.parent
    if claude_desktop_installed():
        url = claude_desktop_url(folder)
        if sys.platform == "win32":
            os.startfile(url)  # noqa: S606 - 등록된 claude:// 처리기에 맡긴다
        else:
            _spawn(["open", url])
        return "desktop"
    _spawn(claude_terminal_command(folder))
    return "terminal"


def github_url(repo: Path) -> str | None:
    """origin 이 GitHub 저장소면 그 웹 주소."""
    slug = GH.repo_slug(repo)
    return f"https://github.com/{slug}" if slug else None
