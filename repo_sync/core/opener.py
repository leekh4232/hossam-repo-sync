"""저장소·파일을 프로그램 밖(파일 관리자, 터미널, GitHub)에서 열기."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from . import claude
from . import github as GH
from .proc import build_env

REVEAL_LABEL = {"darwin": "Finder 에서 열기", "win32": "탐색기에서 열기"}.get(sys.platform, "파일 관리자에서 열기")


def _spawn(args: list[str] | str, cwd: Path | None = None) -> None:
    kwargs = {}
    if sys.platform == "win32" and args[0] == "cmd":
        # 새 콘솔 창에서 입력을 받아야 하므로 표준 입출력을 막지 않는다
        kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
    else:
        kwargs["stdin"] = kwargs["stdout"] = kwargs["stderr"] = subprocess.DEVNULL
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    subprocess.Popen(args, cwd=cwd, env=build_env(), **kwargs)


def _which(name: str) -> str | None:
    """Finder 에서 켠 맥 앱의 짧은 PATH 밖(Homebrew 등)까지 찾는다."""
    return shutil.which(name, path=build_env().get("PATH"))


def reveal_command(path: Path, platform: str = sys.platform) -> list[str] | str:
    """파일 관리자에서 그 항목을 고른 채로 여는 명령."""
    if platform == "darwin":
        return ["open", "-R", str(path)]
    if platform == "win32":
        return f'explorer /select,"{path}"'  # 경로만 따옴표로 묶어야 쉼표·공백이 든 경로도 하나로 읽힌다
    return ["xdg-open", str(path if path.is_dir() else path.parent)]


def terminal_command(folder: Path, platform: str = sys.platform) -> list[str]:
    """그 폴더에서 터미널을 여는 명령. 폴더를 작업 폴더(cwd)로 두고 실행한다.

    윈도우에서는 폴더 이름을 명령에 넣지 않는다. cmd 와 wt 가 이름에 든 & % ; 를 명령으로 풀기 때문이다.
    """
    if platform == "darwin":
        return ["open", "-a", "Terminal", str(folder)]
    if platform == "win32":
        return ["wt", "-d", "."] if shutil.which("wt") else ["cmd"]
    return ["x-terminal-emulator", f"--working-directory={folder}"]


def reveal(path: Path) -> None:
    _spawn(reveal_command(Path(path)))


def open_terminal(path: Path) -> None:
    path = Path(path)
    folder = path if path.is_dir() else path.parent
    _spawn(terminal_command(folder), cwd=folder)


def vscode_command(folder: Path, platform: str = sys.platform) -> list[str] | None:
    """VS Code 로 그 폴더를 여는 명령. 설치되어 있지 않으면 None."""
    if platform == "darwin":
        for apps in (Path("/Applications"), Path.home() / "Applications"):
            if (apps / "Visual Studio Code.app").is_dir():
                return ["open", "-a", str(apps / "Visual Studio Code.app"), str(folder)]
    if platform == "win32":
        # code.cmd 는 cmd 창을 거치므로, 옆에 있는 Code.exe 를 바로 띄운다
        found = [Path(p).parent.parent / "Code.exe" for p in [_which("code")] if p]
        found += [Path(os.environ.get(k, "")) / sub / "Microsoft VS Code" / "Code.exe"
                  for k, sub in (("LOCALAPPDATA", "Programs"), ("ProgramFiles", ""), ("ProgramFiles(x86)", ""))
                  if os.environ.get(k)]
        for exe in found:
            if exe.is_file():
                return [str(exe), str(folder)]
    code = _which("code")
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
    """그 폴더에서 터미널을 열고 claude 를 실행하는 명령. terminal_command 처럼 폴더를 작업 폴더로 두고 실행한다."""
    if platform == "darwin":
        script = f"cd {_sh_quote(str(folder))} && claude"
        return ["osascript", "-e", f'tell application "Terminal" to do script "{_as_quote(script)}"',
                "-e", 'tell application "Terminal" to activate']
    if platform == "win32":
        return [*terminal_command(folder, platform), *(["cmd"] if shutil.which("wt") else []), "/k", "claude"]
    return ["x-terminal-emulator", f"--working-directory={folder}", "-e", "claude"]


def _sh_quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _as_quote(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def claude_cli_installed() -> bool:
    return claude.find() is not None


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
    _spawn(claude_terminal_command(folder), cwd=folder)
    return "terminal"


def github_url(repo: Path) -> str | None:
    """origin 이 GitHub 저장소면 그 웹 주소."""
    slug = GH.repo_slug(repo)
    return f"https://github.com/{slug}" if slug else None


# 경로는 argv 로 넘겨 따옴표·한글이 섞여도 스크립트가 깨지지 않게 한다
_FINDER_INFO = ["-e", "on run argv", "-e", "set f to (item 1 of argv as POSIX file) as alias",
                "-e", 'tell application "Finder"', "-e", "activate", "-e", "open information window of f",
                "-e", "end tell", "-e", "end run"]


def show_properties(path: Path) -> None:
    """운영체제의 속성 창(macOS Finder 「정보 가져오기」, Windows 탐색기 「속성」)을 연다. 못 열면 RuntimeError.

    macOS 는 Finder 를 부르는 동안(처음이면 자동화 허용을 묻는 동안) 기다리므로 화면 스레드 밖에서 부른다.
    Windows 는 창을 띄우고 곧바로 돌아오므로 COM 이 준비된 화면 스레드에서 부른다.
    """
    if sys.platform == "darwin":
        try:
            done = subprocess.run(["osascript", *_FINDER_INFO, str(path)], env=build_env(), stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(f"Finder 를 부르지 못했습니다: {e}") from e
        if done.returncode:
            if "-1743" in done.stderr:  # 자동화 허용을 거절함
                raise RuntimeError("Finder 를 다룰 권한이 없습니다. 시스템 설정 → 개인정보 보호 및 보안 → 자동화에서 "
                                   "Hossam Repo Sync 의 Finder 를 켠 뒤 다시 해 보세요.")
            raise RuntimeError(done.stderr.strip() or f"osascript 가 {done.returncode} 로 끝났습니다.")
    elif sys.platform == "win32":
        import ctypes
        # SHObjectProperties(hwnd, SHOP_FILEPATH, 경로, 첫 탭 이름)
        if not ctypes.windll.shell32.SHObjectProperties(None, 0x2, ctypes.c_wchar_p(str(path)), None):
            raise RuntimeError("탐색기 속성 창을 열지 못했습니다.")
    else:
        raise RuntimeError("이 운영체제에서는 속성 창을 열 수 없습니다. 파일 관리자에서 열어 확인해 주세요.")
