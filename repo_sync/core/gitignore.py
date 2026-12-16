"""저장소 맨 위의 .gitignore 를 줄 단위로 읽고 고친다.

고치지 않은 줄은 글자·순서·줄바꿈 방식(LF·CRLF)까지 그대로 둔다.
UTF-8 로 읽지 못하는 바이트도 surrogateescape 로 그대로 되돌려 쓴다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_LINE = re.compile(r"([^\r\n]*)(\r\n|\n|\r|$)")


class GitignoreError(Exception):
    pass


@dataclass(frozen=True)
class Line:
    text: str
    end: str  # 줄바꿈 글자. 파일 끝의 마지막 줄은 빈 글자일 수 있다

    @property
    def commented(self) -> bool:
        return self.text.lstrip().startswith("#")


def path_of(repo: Path | str) -> Path:
    return Path(repo) / ".gitignore"


def parse(data: bytes) -> list[Line]:
    text = data.decode("utf-8", "surrogateescape")
    out = []
    for m in _LINE.finditer(text):
        if m.group(0) == "":
            break  # 파일 끝
        out.append(Line(m.group(1), m.group(2)))
    return out


def dump(lines: list[Line]) -> bytes:
    return "".join(line.text + line.end for line in lines).encode("utf-8", "surrogateescape")


def read(repo: Path | str) -> list[Line]:
    """줄 목록. 파일이 없으면 빈 목록."""
    file = path_of(repo)
    try:
        return parse(file.read_bytes()) if file.exists() else []
    except OSError as e:
        raise GitignoreError(f".gitignore 를 읽지 못했습니다: {e}") from e


def write(repo: Path | str, lines: list[Line]) -> None:
    try:
        path_of(repo).write_bytes(dump(lines))
    except OSError as e:
        raise GitignoreError(f".gitignore 에 쓰지 못했습니다: {e}") from e


def _newline(lines: list[Line]) -> str:
    """새 줄에 붙일 줄바꿈. 파일에서 처음 나온 방식을 따르고, 없으면 LF."""
    return next((line.end for line in lines if line.end), "\n")


def appended(lines: list[Line], text: str) -> list[Line]:
    """맨 끝에 한 줄을 더한 목록. 마지막 줄에 줄바꿈이 없으면 붙인 뒤 더한다."""
    nl = _newline(lines)
    out = list(lines)
    if out and not out[-1].end:
        out[-1] = Line(out[-1].text, nl)
    out.append(Line(text, nl))
    return out


def edited(lines: list[Line], index: int, text: str) -> list[Line]:
    out = list(lines)
    out[index] = Line(text, out[index].end)
    return out


def commented(lines: list[Line], indexes: set[int]) -> list[Line]:
    """고른 줄 앞에 `# ` 를 붙인 목록. 빈 줄과 이미 주석인 줄은 그대로 둔다."""
    return [Line("# " + line.text, line.end) if i in indexes and line.text.strip() and not line.commented else line
            for i, line in enumerate(lines)]


def removed(lines: list[Line], indexes: set[int]) -> list[Line]:
    out = [line for i, line in enumerate(lines) if i not in indexes]
    if out and lines and lines[-1].end == "" and out[-1].end:
        out[-1] = Line(out[-1].text, "")  # 원래 파일처럼 마지막 줄바꿈 없이 끝낸다
    return out


def add(repo: Path | str, pattern: str) -> bool:
    """한 줄을 더한다. 같은 줄이 이미 있으면 두지 않고 False."""
    lines = read(repo)
    if any(line.text.strip() == pattern for line in lines):
        return False
    write(repo, appended(lines, pattern))
    return True


def file_pattern(repo: Path | str, file: Path | str) -> str:
    """파일 하나를 무시하는 줄. 저장소 기준 경로를 `/` 로 잇고 맨 앞에 `/` 를 붙여 그 파일만 가리킨다."""
    rel = Path(file).relative_to(Path(repo)).as_posix() if Path(file).is_absolute() else str(file).replace("\\", "/")
    # 이름에 든 와일드카드 글자와 끝 공백은 글자 그대로 맞추도록 \ 로 막는다
    rel = re.sub(r"([*?\[\\])", r"\\\1", rel.lstrip("/"))
    stripped = rel.rstrip(" ")
    return "/" + stripped + "\\ " * (len(rel) - len(stripped))
