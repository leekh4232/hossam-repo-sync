"""커밋 메시지를 이 컴퓨터에 설치·로그인된 Claude Code(claude -p)에게 쓰게 한다.

API 키는 쓰지 않는다. 자식 프로세스 환경에서 ANTHROPIC_API_KEY 등을 빼서 로그인한 계정으로만 부른다.
설정이 꺼져 있거나 claude 를 찾지 못하거나 실패·시간 초과면 None 을 돌려주고, 부르는 쪽이 기본 메시지로 커밋한다.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

from . import schedule
from .git import git_run
from .proc import build_env, run

TIMEOUT = 90  # 초. 넘으면 기본 메시지로 커밋한다
_LOG_COUNT = 8  # 말투를 따라 하도록 보여 줄 최근 커밋 수
_LOG_LIMIT = 600  # 커밋 메시지 하나에서 보여 줄 글자 수
_STAT_LIMIT = 3000
_DIFF_LIMIT = 12000
_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def _known_places() -> list[Path]:
    """앱으로 실행되면 PATH 가 짧아 못 찾으므로, 설치 프로그램이 흔히 두는 자리도 본다."""
    home = Path.home()
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        return [home / ".local" / "bin" / "claude.exe", appdata / "npm" / "claude.cmd"]
    return [home / ".local" / "bin" / "claude", home / ".claude" / "local" / "claude",
            home / ".npm-global" / "bin" / "claude", Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude"),
            *sorted(home.glob(".nvm/versions/node/*/bin/claude"), reverse=True)]


def find() -> Path | None:
    """claude 실행 파일. 없으면 None."""
    found = shutil.which("claude", path=build_env()["PATH"])
    if found:
        return Path(found)
    return next((p for p in _known_places() if p.is_file()), None)


def enabled() -> bool:
    """환경설정에서 켰고 claude 를 찾을 수 있을 때만 참."""
    return schedule.load().claude_message and find() is not None


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n…(뒤는 줄임)"


def _prompt(repo: Path | str, staged: list[str]) -> str:
    from .sync import secret_candidates  # sync 가 이 모듈을 불러 쓰므로 여기서 불러온다
    hidden = secret_candidates(staged)
    log = git_run(repo, "log", f"-{_LOG_COUNT}", "--no-merges", "--format=%B%x1e")
    recent = [_cut(m.strip(), _LOG_LIMIT) for m in log.text.split("\x1e") if m.strip()] if log.ok else []
    stat = git_run(repo, "diff", "--cached", "--stat", "--no-color").text
    # 비밀 파일로 보이는 파일은 내용을 보내지 않는다
    diff = git_run(repo, "diff", "--cached", "--no-color", "--no-ext-diff", "--", ".",
                   *(f":(exclude,literal){f}" for f in hidden)).text
    parts = [
        "아래 git 변경에 붙일 커밋 메시지를 써 주세요.",
        "- 최근 커밋 메시지의 언어, 말투, 형식(접두어, 길이, 본문 유무)을 그대로 따르세요.",
        "- 커밋 메시지만 출력하세요. 설명, 따옴표, 코드 블록은 붙이지 마세요.",
        "- 도구를 쓰거나 파일을 읽지 말고 아래 내용만 보고 쓰세요.",
        "",
        "## 최근 커밋 메시지",
        "\n---\n".join(recent) or "(아직 커밋 없음)",
        "",
        "## 바뀐 파일",
        _cut(stat.strip(), _STAT_LIMIT),
    ]
    if hidden:
        parts.append("(내용을 보내지 않은 비밀 파일: " + ", ".join(hidden) + ")")
    parts += ["", "## 변경 내용 (diff)", _cut(diff.strip(), _DIFF_LIMIT)]
    return "\n".join(parts)


def _clean(text: str) -> str:
    lines = text.strip().splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:-1] if lines[-1].strip() == "```" else lines[1:]
    return "\n".join(lines).strip()


def commit_message(repo: Path | str) -> str | None:
    """스테이지에 올린 변경에 붙일 메시지를 Claude Code 에게 받는다. 쓸 수 없으면 None."""
    exe = find() if schedule.load().claude_message else None
    if exe is None:
        return None
    staged = [f for f in git_run(repo, "diff", "--cached", "--name-only", "-z").text.split("\0") if f]
    if not staged:
        return None
    env: dict[str, str | None] = {k: None for k in _KEY_VARS}
    # npm 으로 설치한 claude 는 같은 폴더의 node 를 찾아야 한다
    env["PATH"] = os.pathsep.join([str(exe.parent), build_env()["PATH"]])
    # 저장소 밖에서 불러 그 저장소의 지침 파일이나 훅이 끼어들지 않게 한다
    r = run([str(exe), "-p"], cwd=tempfile.gettempdir(), input=_prompt(repo, staged).encode("utf-8"),
            timeout=TIMEOUT, env=env)
    return (_clean(r.text) or None) if r.ok else None
