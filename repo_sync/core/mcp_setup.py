"""AI 도구(Claude Code·Codex)에 이 앱의 MCP 서버를 등록하거나 등록을 푼다.

등록 상태는 각 도구의 설정 파일을 읽어서 보고, 바꾸는 일은 각 도구의 등록 명령(claude mcp add·remove,
codex mcp add·remove)에 맡긴다. 설정 파일을 직접 고치지 않으므로 그 파일의 다른 내용은 건드리지 않는다.
Orca 는 Claude Code·Codex 의 설정 폴더를 따로 두므로(CLAUDE_CONFIG_DIR, CODEX_HOME) 그 폴더도 대상으로 찾는다.
다른 AI 도구는 _TOOLS 에 한 줄을 더하면 늘릴 수 있다.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import appname
from .proc import Result, build_env, run

NAME = "mallang-repo-sync"
_OLD_NAME = "hrs"  # 0.26.3 까지의 등록 이름
REGISTERED, DIFFERENT, MISSING, UNREADABLE, ABSENT = "등록됨", "경로가 다름", "등록 안 됨", "읽지 못함", "없음"


@dataclass(frozen=True)
class Tool:
    key: str  # 명령 이름(claude, codex)
    title: str
    env_var: str  # 설정 폴더를 바꾸는 환경 변수
    default_dir: Path  # 환경 변수를 주지 않을 때 쓰는 설정 폴더
    orca_folder: str  # Orca 설정 폴더 안에서 이 도구의 설정 폴더들을 두는 곳
    add: tuple[str, ...]  # 등록 명령. 뒤에 <이름> -- <실행 파일> mcp 가 붙는다
    remove: tuple[str, ...]  # 뒤에 <이름> 이 붙는다

    def read(self, folder: Path, name: str = NAME) -> dict | None:
        """설정 폴더에 name 으로 등록된 항목. 없으면 None, 설정 파일을 읽지 못하면 ValueError·OSError."""
        if self.key == "claude":
            # 사용자 범위 등록은 설정 폴더(기본은 홈 폴더)의 .claude.json 맨 위 mcpServers 에 있다
            path = (Path.home() if folder == self.default_dir else folder) / ".claude.json"
            if not path.exists():
                return None
            data, key = json.loads(path.read_text(encoding="utf-8")), "mcpServers"
        else:
            path = folder / "config.toml"
            if not path.exists():
                return None
            data, key = tomllib.loads(path.read_text(encoding="utf-8")), "mcp_servers"
        servers = (data.get(key) or {}) if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            raise ValueError("뜻밖의 모양")
        entry = servers.get(name)
        return entry if isinstance(entry, dict) else None


_TOOLS = (
    Tool("claude", "Claude Code", "CLAUDE_CONFIG_DIR", Path.home() / ".claude", "claude-profiles",
         ("mcp", "add", "--scope", "user"), ("mcp", "remove", "--scope", "user")),
    Tool("codex", "Codex", "CODEX_HOME", Path.home() / ".codex", "codex-accounts",
         ("mcp", "add"), ("mcp", "remove")),
)


@dataclass(frozen=True)
class Target:
    tool: Tool
    title: str
    folder: Path  # 설정 폴더
    orca: bool  # Orca 가 따로 둔 설정 폴더인지
    program: str | None  # 등록 명령의 실행 파일. 못 찾으면 None
    state: str
    detail: str = ""

    @property
    def usable(self) -> bool:
        return self.state != ABSENT

    def env(self) -> dict[str, str | None]:
        """등록 명령에 줄 환경 변수. 기본 설정 폴더는 변수를 빼야(None) 이 프로그램을 띄운 쪽의 값을 물려받지 않는다."""
        return {self.tool.env_var: str(self.folder) if self.orca else None}


def app_command() -> str | None:
    """등록할 실행 파일(지금 실행 중인 이 앱). 소스로 실행 중이거나 맥의 임시 위치에서 돌면 None."""
    if not getattr(sys, "frozen", False):
        return None
    exe = appname.program()
    return None if "AppTranslocation" in Path(exe).parts else exe


def orca_dir() -> Path:
    """Orca 의 설정 폴더. 윈도우는 Electron 앱 설정 폴더 관례(%APPDATA%\\orca)를 따른다고 보고 찾는다."""
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "orca"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "orca"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "orca"


def _search_path() -> str:
    """화면 앱은 PATH 가 짧아 claude·codex 를 못 찾을 수 있으므로, 흔히 설치되는 폴더를 더해 찾는다."""
    home = Path.home()
    if sys.platform == "win32":
        extra = [home / ".local" / "bin", Path(os.environ.get("APPDATA", home / "AppData" / "Roaming")) / "npm"]
    else:
        extra = [home / ".local" / "bin", home / ".claude" / "local", home / ".npm-global" / "bin",
                 Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    parts = build_env().get("PATH", "").split(os.pathsep)
    return os.pathsep.join(parts + [str(p) for p in extra if str(p) not in parts])


def _args(entry: dict) -> list[str]:
    args = entry.get("args")
    return [str(a) for a in args] if isinstance(args, list) else []


def _state(tool: Tool, folder: Path, command: str | None) -> tuple[str, str]:
    try:
        entry = tool.read(folder)
    except (OSError, ValueError) as e:
        return UNREADABLE, f"설정 파일을 읽지 못함: {e}"
    if entry is None:
        return MISSING, ""
    now = " ".join([str(entry.get("command", "")), *_args(entry)])
    if command and entry.get("command") == command and _args(entry) == ["mcp"]:
        return REGISTERED, now
    return DIFFERENT, now


def find_targets(command: str | None = None) -> list[Target]:
    """이 컴퓨터의 등록 대상과 지금 상태. 도구가 없거나 설정 폴더가 없으면 상태가 「없음」이다."""
    command = command if command is not None else app_command()
    path = _search_path()
    orca = orca_dir()
    out = []
    for tool in _TOOLS:
        program = shutil.which(tool.key, path=path)
        folders = [(tool.default_dir, f"{tool.title} (기본)", False)]
        base = orca / tool.orca_folder
        if base.is_dir():
            folders += [(d / "home", f"{tool.title} (Orca {d.name[:8]})", True)
                        for d in sorted(base.iterdir()) if (d / "home").is_dir()]
        for folder, title, is_orca in folders:
            exists = folder.is_dir() or (tool.key == "claude" and not is_orca and (Path.home() / ".claude.json").exists())
            if program is None:
                state, detail = ABSENT, f"{tool.key} 명령을 찾지 못함"
            elif not exists:
                state, detail = ABSENT, "설정 폴더가 없음"
            else:
                state, detail = _state(tool, folder, command)
            out.append(Target(tool, title, folder, is_orca, program, state, detail))
    return out


def _run(target: Target, args: list[str]) -> Result:
    return run([target.program, *args], cwd=str(Path.home()), timeout=60, env=target.env())


def _check(target: Target, args: list[str]) -> None:
    r = _run(target, args)
    if not r.ok:
        raise RuntimeError(r.message)


def register(target: Target, command: str) -> None:
    """MCP 서버를 지금 실행 파일로 등록한다. 다른 경로로 등록돼 있으면 풀고 다시 등록한다. 실패하면 RuntimeError.

    푼 뒤 등록에 실패하면 전에 되던 등록이 없어지지 않게 되돌린다.
    """
    if target.program is None or not target.usable:
        raise RuntimeError(target.detail or "등록할 수 없는 대상")
    before = None
    if target.state in (DIFFERENT, REGISTERED):
        try:
            before = target.tool.read(target.folder)
        except (OSError, ValueError):
            pass  # 되돌릴 것을 모를 뿐, 등록은 그대로 해 본다
        _check(target, [*target.tool.remove, NAME])
    try:
        _check(target, [*target.tool.add, NAME, "--", command, "mcp"])
    except RuntimeError as e:
        if not before or not before.get("command"):
            raise
        try:
            _check(target, [*target.tool.add, NAME, "--", str(before["command"]), *_args(before)])
        except RuntimeError:
            raise RuntimeError(f"{e}\n이전 등록({before['command']})도 되돌리지 못해 지금은 등록이 없습니다.") from e
        raise RuntimeError(f"{e}\n이전 등록({before['command']})으로 되돌려 두었습니다.") from e


def unregister(target: Target) -> None:
    """MCP 서버의 등록을 푼다. 등록돼 있지 않으면 아무것도 하지 않는다. 실패하면 RuntimeError."""
    if target.program is None or not target.usable:
        raise RuntimeError(target.detail or "등록을 풀 수 없는 대상")
    if target.state in (DIFFERENT, REGISTERED, UNREADABLE):
        _check(target, [*target.tool.remove, NAME])


def adopt_old() -> None:
    """옛 이름(hrs)의 등록을 지금 이름으로 바꾼다. 새 등록이 되는 것을 본 뒤에 옛것을 지우고, 안 된 것은 다음에 켤 때 다시 한다.

    설정만 바꾸므로 열려 있는 AI 대화의 서버는 계속 돈다.
    """
    command = app_command()
    if command is None or _by_old_app(command):
        return  # 앱이 아직 옛 자리에 있으면(Homebrew) 경로가 또 바뀌므로 그 뒤에 한다
    left = [t for t in find_targets(command) if t.state in (MISSING, REGISTERED) and _old_entry(t)]
    if not left or not _answers(command):
        return
    for target in left:
        try:
            if target.state == MISSING:
                register(target, command)
            if _state(target.tool, target.folder, command)[0] == REGISTERED:
                _check(target, [*target.tool.remove, _OLD_NAME])
        except RuntimeError:
            pass


def _by_old_app(command: str) -> bool:
    return "hossam-repo-sync" in command.lower().replace(" ", "-")


def _old_entry(target: Target) -> bool:
    """이 앱이 옛 이름으로 한 등록이 있는지. 사용자가 고친 것이나 다른 프로그램의 것이면 거짓."""
    try:
        entry = target.tool.read(target.folder, _OLD_NAME) or {}
    except (OSError, ValueError):
        return False
    return _by_old_app(str(entry.get("command"))) and _args(entry) == ["mcp"] and not entry.get("env")


def _answers(command: str) -> bool:
    """등록할 명령이 MCP 서버로 답하는지."""
    hello = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
    return f'"{NAME}"' in run([command, "mcp"], input=hello.encode(), timeout=60).text
