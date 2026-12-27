"""git 명령 래퍼: 저장소 찾기, 상태 판정, 히스토리, 스테이지, 브랜치."""
from __future__ import annotations

import io
import os
import re
import shlex
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from . import gitignore
from .progress import Transfer, clean, transfer
from .proc import Result, run

NET_TIMEOUT = 300  # gh 처럼 네트워크를 쓰지만 큰 전송은 하지 않는 명령
TRANSFER_TIMEOUT = 3600  # clone·fetch·pull·push. 큰 저장소는 오래 걸린다
LOCAL_TIMEOUT = 60

_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",  # 비밀번호를 물으며 멈춰 서지 않게
    "GIT_EDITOR": "true",
    "GIT_MERGE_AUTOEDIT": "no",
    "GIT_OPTIONAL_LOCKS": "0",
}

# 결과 글로 까닭을 가리는 명령에 준다. 번역이 든 git 도 영어로 답하고, 글자 인코딩은 바뀌지 않는다
_ENGLISH = {"LANGUAGE": "en"}

# 훑을 때 들어가지 않는 폴더. 저장소가 있을 곳이 아니고 파일 수만 많다.
_SCAN_SKIP = {"node_modules", "venv", "__pycache__", "site-packages"}


# 앱에서 지정한 SSH 개인 키. None 이면 시스템 기본값(ssh 설정·ssh-agent)을 쓴다. core.ssh 가 바꾼다.
SSH_KEY: Path | None = None


class GitError(Exception):
    pass


# 원격과 통신하는 명령. 저장소에 따로 지정한 키가 있는지 이 명령들에서만 확인한다.
_REMOTE_COMMANDS = {"fetch", "pull", "push", "ls-remote", "remote"}


def ssh_command(key: Path | str) -> str:
    """git 이 이 키만 쓰게 하는 ssh 명령. GIT_SSH_COMMAND 와 core.sshCommand 에 쓴다."""
    quoted = "'" + Path(key).as_posix().replace("'", "'\\''") + "'"
    return f"ssh -i {quoted} -o IdentitiesOnly=yes"


def repo_ssh_command(repo: Path | str) -> str | None:
    """저장소에 따로 지정된 ssh 명령(.git/config 의 core.sshCommand). 없으면 None."""
    r = run(["git", "config", "--local", "--get", "core.sshCommand"], cwd=str(repo),
            timeout=LOCAL_TIMEOUT, env=_GIT_ENV)
    return (r.text.strip() or None) if r.ok else None


def _env(repo: Path | str, args: tuple[str, ...]) -> dict[str, str]:
    if SSH_KEY is None:
        return _GIT_ENV
    # 환경 변수는 저장소 설정보다 먼저 적용된다. 저장소에 지정한 키가 있으면 앱의 키를 넘기지 않는다.
    if args and args[0] in _REMOTE_COMMANDS and repo_ssh_command(repo):
        return _GIT_ENV
    return {**_GIT_ENV, "GIT_SSH_COMMAND": ssh_command(SSH_KEY)}


def git_run(repo: Path | str, *args: str, input: bytes | None = None,
            timeout: float = LOCAL_TIMEOUT, env: dict[str, str] | None = None) -> Result:
    return _with_lock_note(repo, run(["git", "-c", "core.quotepath=false", *args], cwd=str(repo),
                                     input=input, timeout=timeout, env={**_env(repo, args), **(env or {})}))


def _with_lock_note(repo: Path | str, r: Result) -> Result:
    """시간이 넘어 끊은 git 이나 다른 git 이 남긴 잠금 파일 때문에 실패했으면, 무엇을 지울지 오류 글에 덧붙인다."""
    if r.code != 124 and ".lock" not in r.err:
        return r
    where = run(["git", "rev-parse", "--absolute-git-dir"], cwd=str(repo), timeout=LOCAL_TIMEOUT, env=_GIT_ENV)
    left = [p for name in ("index.lock", "HEAD.lock") if (p := Path(where.text.strip()) / name).exists()] if where.ok else []
    if left:
        r.err = (f"{r.err.strip()}\n\ngit 이 남긴 잠금 파일이 있어 다음 작업도 실패할 수 있습니다. 이 저장소에서 도는 다른 git 이 "
                 f"없으면 지우고 다시 하세요: {', '.join(map(str, left))}")
    return r


def git_transfer(t: Transfer, repo: Path | str, command: str, *args: str, timeout: float = TRANSFER_TIMEOUT,
                 env: dict[str, str] | None = None) -> Result:
    """원격 전송 명령을 돌리며 진행률을 t 에 알린다. 결과의 오류 글에는 진행률이 섞이지 않는다.

    git 은 stderr 가 터미널이 아니면 진행률을 내보내지 않으므로 --progress 를 준다. -q 는 받기 진행률까지 끄므로 쓰지 않는다.
    """
    r = run(["git", "-c", "core.quotepath=false", command, "--progress", *args], cwd=str(repo), timeout=timeout,
            env={**_env(repo, (command, *args)), "GIT_PROGRESS_DELAY": "0", **(env or {})}, on_err=t.feed)
    r.err = clean(r.err)
    return r


# 경로를 받는 명령 앞에 붙인다. 없으면 git 이 이름의 [ ] * ? 를 글롭으로 풀어 고르지 않은 파일까지 건드린다
LITERAL = "--literal-pathspecs"


def git(repo: Path | str, *args: str, input: bytes | None = None,
        timeout: float = LOCAL_TIMEOUT) -> str:
    r = git_run(repo, *args, input=input, timeout=timeout)
    if not r.ok:
        raise GitError(r.message)
    return r.text


def lines(text: str) -> list[str]:
    """git 출력의 줄들(빈 줄 제외). splitlines 는 커밋 제목에 든 U+2028 등에서도 줄을 나눈다."""
    return [line for line in text.split("\n") if line]


def short_ref(repo: Path | str, ref: str) -> str:
    """refs/heads/x 같은 전체 이름을, 같은 이름의 태그 등과 헷갈리지 않는 가장 짧은 이름으로."""
    return git(repo, "rev-parse", "--abbrev-ref", ref).strip()


# ---------------------------------------------------------------- 저장소 찾기

def find_repos(home: Path | str, skip: set[Path] | frozenset[Path] = frozenset()) -> list[Path]:
    """홈 폴더 아래의 git 저장소를 모두 찾는다(예전 판의 관리 폴더를 등록 목록으로 옮길 때). 저장소 안쪽과 숨김 폴더는 들어가지 않는다.

    skip 은 들어가지 않을 폴더의 실경로(관리 제외). 심볼릭 링크 폴더는 따라가지 않으므로 홈 폴더 아래의
    실경로는 홈 폴더의 실경로에 이름을 이어 붙인 것과 같다. 그래서 폴더마다 경로를 풀지 않고 비교한다.
    """
    found: list[Path] = []

    def walk(folder: Path, real: Path) -> None:
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name.lower())
        except OSError:
            return
        for e in entries:
            if e.name.startswith(".") or e.name in _SCAN_SKIP:
                continue
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            path, inner = Path(e.path), real / e.name
            if inner in skip:
                continue
            if (path / ".git").exists():
                found.append(path)
            else:
                walk(path, inner)

    walk(Path(home), Path(home).resolve() if skip else Path(home))
    return found


def repo_of(path: Path, repos: list[Path]) -> Path | None:
    """path 가 들어 있는 저장소(가장 안쪽 것)."""
    best = None
    for r in repos:
        if path == r or r in path.parents:
            if best is None or len(r.parts) > len(best.parts):
                best = r
    return best


def git_name(repo: Path, path: Path, known=()) -> str:
    """탐색기에서 고른 파일·폴더를 git 이 부르는 이름(저장소 기준 경로).

    맥의 git 은 자모가 풀린(NFD) 한글 이름을 모아 쓴 것(NFC)으로 바꿔 알려 주므로 디스크의 이름과 글자가 다를 수 있다.
    known(git 이 알려 준 이름들)에 있는 쪽을 쓰고, 어느 쪽도 없으면 맥에서만 모아 쓴 것을 쓴다.
    """
    rel = path.relative_to(repo).as_posix()
    composed = unicodedata.normalize("NFC", rel)
    if rel in known:
        return rel
    return composed if composed in known or sys.platform == "darwin" else rel


# ---------------------------------------------------------------- 상태

@dataclass
class FileChange:
    path: str
    code: str  # M 수정, A 추가, D 삭제, R 이름 변경, ? 새 파일, U 충돌
    orig: str | None = None


@dataclass
class RepoStatus:
    path: Path
    branch: str | None = None  # None 이면 분리된 HEAD
    upstream: str | None = None  # 원격에 실제로 있는 추적 브랜치
    ahead: int = 0
    behind: int = 0
    has_commits: bool = True
    staged: list[FileChange] = field(default_factory=list)
    unstaged: list[FileChange] = field(default_factory=list)  # 새 파일 포함
    conflicted: list[str] = field(default_factory=list)
    in_progress: str | None = None  # merge / rebase / cherry-pick / revert
    error: str | None = None
    ssh_command: str | None = None  # 이 저장소에만 지정된 ssh 명령(core.sshCommand)
    ahead_files: frozenset[str] = frozenset()  # 아직 원격에 없는 커밋이 바꾼 파일
    behind_files: frozenset[str] = frozenset()  # 원격에만 있는 커밋이 바꾼 파일
    ignored_tracked: list[str] = field(default_factory=list)  # 추적 중인데 무시 규칙에 걸린 파일

    @property
    def push_files(self) -> frozenset[str]:
        """원격으로 올려야 할 파일: 커밋하지 않은 변경 + 올리지 않은 커밋의 파일."""
        return self.ahead_files | {c.path for c in self.staged + self.unstaged} | set(self.conflicted)

    @property
    def ssh_key(self) -> str | None:
        """이 저장소에만 지정된 SSH 키 파일. 키 파일을 알 수 없는 명령이면 명령 전체."""
        if not self.ssh_command:
            return None
        try:
            words = shlex.split(self.ssh_command)
        except ValueError:
            return self.ssh_command
        if "-i" in words[:-1]:
            return words[words.index("-i") + 1]
        return self.ssh_command

    @property
    def untracked(self) -> list[str]:
        return [c.path for c in self.unstaged if c.code == "?"]

    @property
    def new_files(self) -> list[str]:
        """지금 커밋하면 새로 올라갈 파일. 이미 스테이지한 것(A 추가, R 이름 변경, C 복사)도 든다."""
        return sorted({c.path for c in self.staged + self.unstaged if c.code in "?ARC"})

    @property
    def dirty(self) -> bool:
        return bool(self.staged or self.unstaged or self.conflicted)

    @property
    def change_count(self) -> int:
        return len({c.path for c in self.staged + self.unstaged} | set(self.conflicted))


IN_PROGRESS_LABEL = {
    "merge": "병합 진행 중",
    "rebase": "리베이스 진행 중",
    "cherry-pick": "체리픽 진행 중",
    "revert": "되돌리기(revert) 진행 중",
}


def git_dir(repo: Path | str) -> Path:
    return Path(git(repo, "rev-parse", "--absolute-git-dir").strip())


def in_progress(repo: Path | str) -> str | None:
    gd = git_dir(repo)
    if (gd / "MERGE_HEAD").exists():
        return "merge"
    if (gd / "rebase-merge").exists() or (gd / "rebase-apply").exists():
        return "rebase"
    if (gd / "CHERRY_PICK_HEAD").exists():
        return "cherry-pick"
    if (gd / "REVERT_HEAD").exists():
        return "revert"
    return None


def parse_status(repo: Path, text: str) -> RepoStatus:
    """`git status --porcelain=v2 --branch -z` 출력을 읽는다."""
    st = RepoStatus(path=repo)
    tokens = text.split("\0")
    i = 0
    while i < len(tokens):
        t = tokens[i]
        i += 1
        if not t:
            continue
        if t.startswith("# branch.oid "):
            st.has_commits = t.split(" ", 2)[2] != "(initial)"
        elif t.startswith("# branch.head "):
            name = t.split(" ", 2)[2]
            st.branch = None if name == "(detached)" else name
        elif t.startswith("# branch.ab "):
            # 원격에 추적 브랜치가 실제로 있을 때만 나오는 줄
            _, _, a, b = t.split(" ")
            st.ahead, st.behind = int(a), -int(b)
        elif t.startswith("# branch.upstream "):
            st.upstream = t.split(" ", 2)[2]
        elif t[0] in "12":
            if t[0] == "1":
                parts = t.split(" ", 8)
                path, orig = parts[8], None
            else:
                parts = t.split(" ", 9)
                path, orig = parts[9], tokens[i]
                i += 1
            x, y = parts[1][0], parts[1][1]
            if x != ".":
                st.staged.append(FileChange(path, x, orig))
            if y != ".":
                st.unstaged.append(FileChange(path, y))
        elif t[0] == "u":
            st.conflicted.append(t.split(" ", 10)[10])
        elif t[0] == "?":
            st.unstaged.append(FileChange(t[2:], "?"))
    if "# branch.ab " not in text:
        st.upstream = None  # 설정만 있고 원격 브랜치가 없으면 추적 브랜치 없음으로 본다
    return st


def _changed_files(repo: Path | str, span: str) -> frozenset[str]:
    """`a...b`(공통 조상에서 b 까지)에서 바뀐 파일. 읽지 못하면 빈 집합 — 화살표만 빠지고 나머지는 그대로다."""
    r = git_run(repo, "diff", "--name-only", "--no-renames", "-z", span)
    return frozenset(t for t in r.text.split("\0") if t) if r.ok else frozenset()


def get_status(repo: Path | str) -> RepoStatus:
    repo = Path(repo)
    try:
        text = git(repo, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all")
        st = parse_status(repo, text)
        st.in_progress = in_progress(repo)
        st.ssh_command = repo_ssh_command(repo)
        if st.ahead:
            st.ahead_files = _changed_files(repo, f"{st.upstream}...HEAD")
        if st.behind:
            st.behind_files = _changed_files(repo, f"HEAD...{st.upstream}")
        st.ignored_tracked = ignored_tracked(repo)
        return st
    except (GitError, OSError) as e:
        return RepoStatus(path=repo, error=str(e))


def skip_reason(st: RepoStatus) -> str | None:
    """일괄 동기화에서 이 저장소를 건너뛸 이유. 없으면 None."""
    if st.in_progress:
        return IN_PROGRESS_LABEL[st.in_progress]
    if st.conflicted:  # 병합 중이 아닌 충돌(임시 보관을 꺼내다 난 충돌 등). 충돌 표시째 커밋되지 않게 한다
        return "충돌 파일 있음"
    if st.branch is None:
        return "분리된 HEAD"
    if st.upstream is None:
        return "추적 브랜치 없음"
    return None


def status_text(st: RepoStatus) -> str:
    """트리에 보여 줄 한 줄 상태."""
    if st.error:
        return "읽기 실패"
    parts = []
    if st.conflicted:
        parts.append(f"충돌 {len(st.conflicted)}")
    elif st.in_progress:
        parts.append(IN_PROGRESS_LABEL[st.in_progress])
    if st.change_count and not st.conflicted:
        parts.append(f"변경 {st.change_count}")
    if st.ahead:
        parts.append(f"↑{st.ahead}")
    if st.behind:
        parts.append(f"↓{st.behind}")
    if st.branch is None:
        parts.append("분리된 HEAD")
    elif st.upstream is None:
        parts.append("추적 없음")
    return "  ".join(parts) or "최신"


# ---------------------------------------------------------------- 히스토리

@dataclass
class Commit:
    graph: str
    sha: str
    short: str
    subject: str
    author: str
    date: str
    refs: str


def log(repo: Path | str, limit: int = 300, skip: int = 0) -> list[Commit]:
    fmt = "%x1f".join(["", "%H", "%h", "%an", "%ad", "%D", "%s"])  # 제목에는 구분 글자가 들었을 수 있어 맨 뒤에 둔다
    r = git_run(repo, "log", "--graph", "--date-order", "--branches", "--remotes", "--tags", "HEAD",
                f"--max-count={limit}", f"--skip={skip}",
                "--date=format:%Y-%m-%d %H:%M", f"--pretty=format:{fmt}")
    if not r.ok:
        return []  # 커밋이 하나도 없는 저장소
    commits = []
    for line in lines(r.text):
        if "\x1f" not in line:
            continue  # 그래프의 연결선만 있는 줄
        graph, sha, short, author, date, refs, subject = line.split("\x1f", 6)
        commits.append(Commit(graph.rstrip(), sha, short, subject, author, date, refs))
    return commits


def _parents(repo: Path | str, sha: str) -> list[str]:
    return git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]


def _parse_name_status(text: str) -> list[FileChange]:
    tokens = [t for t in text.split("\0") if t]
    out, i = [], 0
    while i < len(tokens):
        code = tokens[i][0]
        if code in "RC":
            out.append(FileChange(tokens[i + 2], code, tokens[i + 1]))
            i += 3
        else:
            out.append(FileChange(tokens[i + 1], code))
            i += 2
    return out


def commit_files(repo: Path | str, sha: str) -> list[FileChange]:
    """커밋에서 바뀐 파일. 병합 커밋은 첫 번째 부모와 비교한다."""
    parents = _parents(repo, sha)
    if parents:
        text = git(repo, "diff", "--name-status", "-z", parents[0], sha)
    else:
        text = git(repo, "diff-tree", "--root", "-r", "--no-commit-id", "--name-status", "-z", sha)
    return _parse_name_status(text)


def commit_diff(repo: Path | str, sha: str, file: str | None = None) -> str:
    tail = ["--", file] if file else []
    parents = _parents(repo, sha)
    if parents:
        return git(repo, LITERAL, "diff", parents[0], sha, *tail)
    return git(repo, LITERAL, "show", "--format=", sha, *tail)


@dataclass
class FileVersion:
    sha: str
    short: str
    subject: str
    author: str
    date: str
    path: str  # 그 커밋 시점의 파일 경로 (이름이 바뀌었으면 지금과 다르다)


def file_log(repo: Path | str, file: str, limit: int = 300) -> list[FileVersion]:
    """파일 하나가 바뀐 커밋들. 이름이 바뀌기 전의 이력까지 따라간다."""
    fmt = "%x1e" + "%x1f".join(["%H", "%h", "%an", "%ad", "%s"])
    r = git_run(repo, LITERAL, "log", "-z", "--follow", "--name-only", f"--max-count={limit}",
                "--date=format:%Y-%m-%d %H:%M", f"--pretty=format:{fmt}", "--", file)
    if not r.ok:
        return []
    out = []
    for block in re.split(r"\x1e(?=[0-9a-f]{40,64}\x1f)", r.text)[1:]:
        head, _, names = block.partition("\n")
        sha, short, author, date, subject = head.split("\x1f", 4)
        path = names.split("\0")[0] or file
        out.append(FileVersion(sha, short, subject, author, date, path))
    return out


def file_at(repo: Path | str, sha: str, path: str) -> str:
    """그 커밋 시점의 파일 전체 내용."""
    r = git_run(repo, "show", f"{sha}:{path}")
    if not r.ok:
        return "(이 커밋에서 삭제된 파일)"
    return "(바이너리 파일)" if is_binary(r.out) else r.text


# ---------------------------------------------------------------- 특정 버전으로 되돌리기

def _ensure_revertible(repo: Path | str) -> None:
    st = get_status(repo)
    if st.error:
        raise GitError(st.error)
    if st.in_progress:
        raise GitError(f"{IN_PROGRESS_LABEL[st.in_progress]}이라 되돌릴 수 없습니다")
    if st.dirty:
        raise GitError("커밋하지 않은 변경이 있어 되돌릴 수 없습니다. 먼저 커밋하거나 변경을 정리하세요.")


def restore_to(repo: Path | str, sha: str) -> bool:
    """저장소 내용을 그 커밋 시점으로 되돌리는 새 커밋을 만든다. 히스토리는 그대로 남는다.

    이미 같은 내용이라 커밋할 것이 없으면 False.
    """
    _ensure_revertible(repo)
    short = git(repo, "rev-parse", "--short", sha).strip()
    git(repo, "restore", f"--source={sha}", "--staged", "--worktree", "--", ":/")
    if git_run(repo, "diff", "--cached", "--quiet").ok:
        return False
    git(repo, "commit", "-q", "-m", f"되돌리기: {short} 시점의 내용으로 복원")
    return True


def head_position(repo: Path | str) -> tuple[str, str]:
    """지금 브랜치(분리된 HEAD 면 빈 글자)와 커밋. 화면을 그린 뒤 다른 곳에서 바뀌었는지 견줄 때 쓴다."""
    return (git_run(repo, "symbolic-ref", "-q", "HEAD").text.strip(),
            git_run(repo, "rev-parse", "-q", "--verify", "HEAD").text.strip())


def reset_to(repo: Path | str, sha: str, seen: tuple[str, str] | None = None) -> None:
    """브랜치를 그 커밋으로 옮긴다(reset --hard). 그 뒤의 커밋은 히스토리에서 사라진다.

    seen(화면을 그릴 때의 head_position)을 주면, 그 뒤로 브랜치나 커밋이 바뀌었을 때 옮기지 않는다.
    """
    _ensure_revertible(repo)
    if seen is not None and head_position(repo) != seen:
        raise GitError("그사이 다른 곳에서 브랜치를 바꾸거나 커밋해 되돌리지 않았습니다. 새로 읽은 히스토리를 보고 다시 고르세요.")
    git(repo, "reset", "--hard", "-q", sha)


def restore_file(repo: Path | str, sha: str, path: str, target: str | None = None) -> None:
    """파일 하나만 그 커밋 시점의 내용으로 되돌린다. 작업 폴더의 파일만 바꾸고 커밋하지는 않는다.

    path 는 그 커밋 시점의 경로, target 은 지금의 경로다(이름이 바뀐 파일은 둘이 다르다).
    """
    target = target or path
    # --filters: 지금 경로의 줄바꿈 변환·필터 설정을 거친, 작업 폴더에 놓일 모양 그대로 받는다
    r = git_run(repo, "cat-file", "--filters", f"--path={target}", f"{sha}:{path}")
    if not r.ok:
        raise GitError("그 커밋에는 이 파일이 없어(삭제된 시점) 되돌릴 내용이 없습니다.")
    dest = Path(repo) / target
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.out)
    except OSError as e:
        raise GitError(str(e)) from e


# ---------------------------------------------------------------- 변경 파일

def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8000]


def working_diff(repo: Path | str, file: str, staged: bool, untracked: bool = False) -> str:
    if untracked:
        try:
            data = (Path(repo) / file).read_bytes()
        except OSError as e:
            return str(e)
        if is_binary(data):
            return "(바이너리 파일)"
        return "".join("+" + line for line in io.StringIO(data.decode("utf-8", errors="replace"), newline="\n"))
    args = ["diff", "--cached"] if staged else ["diff"]
    return git(repo, LITERAL, *args, "--", file)


def has_head(repo: Path | str, *options: str) -> bool:
    """커밋이 있는지. options 는 git 명령 앞에 붙일 옵션(--git-dir 등)."""
    return git_run(repo, *options, "rev-parse", "--verify", "-q", "HEAD").ok


def _git_files(repo: Path | str, files: list[str], *args: str) -> None:
    """파일들에 git 명령을 한다. 경로는 표준 입력으로 준다. 인자로 늘어놓으면 파일이 많을 때 명령줄 길이를 넘는다."""
    git(repo, LITERAL, *args, "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(files).encode("utf-8"))


def stage(repo: Path | str, files: list[str]) -> None:
    if files:
        _git_files(repo, files, "add", "-A")


def unstage(repo: Path | str, files: list[str]) -> None:
    if not files:
        return
    if has_head(repo):
        _git_files(repo, files, "reset", "-q", "HEAD")
    else:
        _git_files(repo, files, "rm", "--cached", "-q", "-r")


def commit(repo: Path | str, message: str) -> None:
    if not message.strip():
        raise GitError("커밋 메시지를 입력하세요")
    git(repo, "commit", "-q", "-m", message)


def discard(repo: Path | str, changes: list[FileChange]) -> None:
    """스테이지하지 않은 변경을 버린다. 추적 중인 파일은 스테이지(없으면 마지막 커밋) 상태로 되돌리고, 새 파일은 지운다."""
    if any(c.code == "U" for c in changes):
        raise GitError("충돌 파일은 버릴 수 없습니다. 충돌을 먼저 해결하세요.")
    tracked = [c.path for c in changes if c.code != "?"]
    if tracked:
        _git_files(repo, tracked, "checkout", "-q")
    for c in changes:
        if c.code == "?":
            try:
                (Path(repo) / c.path).unlink(missing_ok=True)
            except OSError as e:
                raise GitError(str(e)) from e


def last_message(repo: Path | str) -> str:
    return git(repo, "log", "-1", "--format=%B").strip()


def head_pushed(repo: Path | str) -> bool:
    """지금 커밋이 이미 원격 브랜치에 올라가 있는지."""
    return bool(git(repo, "branch", "-r", "--contains", "HEAD").strip())


def on_remote(repo: Path | str, sha: str = "HEAD") -> bool:
    """다른 컴퓨터가 원격에서 받을 수 있는 커밋인지. 원격 가지에 없으면, 이 컴퓨터의 태그 중 원격에도 있는 것에 들었는지 본다."""
    if not git(repo, "rev-list", "-n", "1", sha, "--not", "--remotes").strip():
        return True
    tags = lines(git(repo, "for-each-ref", f"--contains={sha}", "--format=%(objectname)%09%(refname)", "refs/tags"))
    if not tags:
        return False
    r = git_run(repo, "ls-remote", "--tags", "origin", timeout=NET_TIMEOUT)
    return r.ok and not set(tags).isdisjoint(lines(r.text))


def is_ancestor(repo: Path | str, old: str, new: str) -> bool:
    return git_run(repo, "merge-base", "--is-ancestor", old, new).ok


def has_commit(repo: Path | str, sha: str) -> bool:
    """이 컴퓨터에 받아 둔 커밋인지."""
    return git_run(repo, "cat-file", "-e", f"{sha}^{{commit}}").ok


def ensure_amendable(repo: Path | str) -> None:
    if not has_head(repo):
        raise GitError("고칠 커밋이 아직 없습니다")
    if head_pushed(repo):
        raise GitError("이미 push 한 커밋은 고칠 수 없습니다. 고치면 원격과 히스토리가 달라져 push 가 막힙니다.")


def amend(repo: Path | str, subject: str, seen: tuple[str, str] | None = None) -> None:
    """직전 커밋 메시지의 첫 줄을 바꾸고, 스테이지한 변경이 있으면 그 커밋에 더한다. 메시지의 본문은 그대로 둔다.

    seen(고치려는 커밋을 보여 준 때의 head_position)을 주면, 그 뒤로 브랜치나 커밋이 바뀌었을 때 고치지 않는다.
    """
    if not subject.strip():
        raise GitError("커밋 메시지를 입력하세요")
    ensure_amendable(repo)
    if seen is not None and head_position(repo) != seen:
        raise GitError("그사이 다른 곳에서 브랜치를 바꾸거나 커밋해 고치지 않았습니다. "
                       "「직전 커밋 고치기」를 껐다가 다시 켜면 지금의 직전 커밋을 고칩니다.")
    old, sep, body = last_message(repo).partition("\n")
    same = subject.strip() == old.strip()
    git(repo, "commit", "--amend", "-q", *(["--no-edit"] if same else ["-m", subject.strip() + sep + body]))


# ---------------------------------------------------------------- 임시 보관(stash)

@dataclass
class Stash:
    sha: str  # 보관마다 다르고 바뀌지 않는다. 순번(stash@{0})은 다른 곳에서 보관을 더하거나 지우면 밀린다
    message: str
    date: str


def stash_list(repo: Path | str) -> list[Stash]:
    r = git_run(repo, "stash", "list", "--date=format:%Y-%m-%d %H:%M", "--format=%H%x1f%cd%x1f%gs")
    if not r.ok:
        return []
    return [Stash(sha, message, date) for sha, date, message in (line.split("\x1f", 2) for line in lines(r.text))]


def _stash_ref(repo: Path | str, sha: str) -> str:
    """고른 보관의 지금 순번. 지우기와 꺼내기는 순번으로만 할 수 있어 실행 직전에 다시 찾는다."""
    for i, s in enumerate(stash_list(repo)):
        if s.sha == sha:
            return f"stash@{{{i}}}"
    raise GitError("고른 보관이 이미 없습니다. 다른 곳에서 꺼냈거나 지웠습니다. 목록을 새로 읽었으니 다시 고르세요.")


def stash_save(repo: Path | str, message: str = "") -> None:
    """커밋하지 않은 변경(새 파일 포함)을 모두 치워 보관한다."""
    if not get_status(repo).dirty:
        raise GitError("보관할 변경이 없습니다")
    args = ["stash", "push", "-q", "--include-untracked"]
    git(repo, *args, *(["-m", message.strip()] if message.strip() else []))


def stash_pop(repo: Path | str, sha: str) -> None:
    """보관한 변경을 다시 꺼낸다. 충돌이 나면 보관한 것은 목록에 남는다."""
    r = git_run(repo, "stash", "pop", "-q", _stash_ref(repo, sha))
    if r.ok:
        return
    if get_status(repo).conflicted:
        raise GitError("꺼내는 중 충돌이 났습니다. 충돌 표시(<<<<<<<)가 들어간 파일을 직접 고친 뒤 스테이지하세요. "
                       "보관한 내용은 목록에 그대로 남아 있습니다.")
    raise GitError(r.message)


def stash_drop(repo: Path | str, sha: str) -> None:
    git(repo, "stash", "drop", "-q", _stash_ref(repo, sha))


def stash_diff(repo: Path | str, sha: str) -> str:
    r = git_run(repo, "stash", "show", "-p", "--include-untracked", sha)
    if not r.ok:  # 오래된 git 은 --include-untracked 를 모른다
        r = git_run(repo, "stash", "show", "-p", sha)
    return r.text if r.ok else r.message


# ---------------------------------------------------------------- 버전 비교

def diff_versions(repo: Path | str, old: FileVersion, new: FileVersion) -> str:
    """파일의 두 시점 사이의 차이."""
    return git(repo, "diff", f"{old.sha}:{old.path}", f"{new.sha}:{new.path}")


def diff_with_working(repo: Path | str, v: FileVersion, target: str) -> str:
    """고른 시점과 지금 작업 폴더의 파일 사이의 차이."""
    if not (Path(repo) / target).is_file():
        raise GitError("지금은 이 파일이 없습니다")
    return git(repo, LITERAL, "diff", f"{v.sha}:{v.path}", "--", target)


# ---------------------------------------------------------------- 브랜치

@dataclass
class Branch:
    name: str
    remote: bool
    current: bool
    upstream: str
    sha: str
    short: str
    subject: str


def branches(repo: Path | str) -> list[Branch]:
    # :short 는 같은 이름의 태그가 있으면 heads/ 를 붙여, 그 이름으로 만들거나 지울 때 다른 브랜치가 된다
    fmt = "%1f".join(["%(refname)", "%(refname:lstrip=2)", "%(HEAD)", "%(upstream:lstrip=2)",
                      "%(objectname)", "%(objectname:short)", "%(subject)"])
    out = []
    for line in lines(git(repo, "for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes")):
        ref, name, head, upstream, sha, short, subject = line.split("\x1f", 6)
        if ref.startswith("refs/remotes/") and ref.endswith("/HEAD"):
            continue
        out.append(Branch(name, ref.startswith("refs/remotes/"), head == "*", upstream, sha, short, subject))
    return out


def switch_branch(repo: Path | str, branch: Branch) -> None:
    if not branch.remote:
        git(repo, "switch", branch.name)
        return
    local = branch.name.split("/", 1)[1]
    if any(b.name == local and not b.remote for b in branches(repo)):
        git(repo, "switch", local)
    else:
        git(repo, "switch", "-c", local, "--track", f"refs/remotes/{branch.name}")


def create_branch(repo: Path | str, name: str, switch: bool = True) -> None:
    name = name.strip()
    if not name:
        raise GitError("브랜치 이름을 입력하세요")
    if switch:
        git(repo, "switch", "-c", name)
    else:
        git(repo, "branch", name)


def delete_branch(repo: Path | str, branch: Branch, force: bool = False) -> None:
    """브랜치를 지운다. 원격 브랜치는 원격 저장소에서 지운다.

    병합되지 않은 커밋이 있는 로컬 브랜치는 force 없이는 지우지 않는다(NotMergedError).
    branch 를 읽은 뒤 다른 곳에서 새 커밋이 붙었으면 그 커밋을 잃지 않게 지우지 않는다.
    """
    moved = GitError(f"{branch.name} 가 그사이 다른 곳에서 바뀌어(새 커밋이 붙거나 지워짐) 지우지 않았습니다. 새로 고친 뒤 확인하고 다시 지우세요.")
    if branch.remote:
        remote, name = branch.name.split("/", 1)
        with transfer(Path(repo).name, "원격 브랜치 삭제") as t:
            r = git_transfer(t, repo, "push", f"--force-with-lease=refs/heads/{name}:{branch.sha}", remote, f":refs/heads/{name}",
                             env=_ENGLISH)
        if not r.ok:
            if "stale info" in r.message:
                raise moved
            raise GitError(r.message)
        return
    if branch.current:
        raise GitError("지금 쓰고 있는 브랜치는 지울 수 없습니다. 다른 브랜치로 전환한 뒤 지우세요.")
    if git_run(repo, "rev-parse", "-q", "--verify", f"refs/heads/{branch.name}").text.strip() != branch.sha:
        raise moved
    r = git_run(repo, "branch", "-D" if force else "-d", branch.name, env=_ENGLISH)
    if not r.ok:
        if "not fully merged" in r.message:
            raise NotMergedError(f"{branch.name} 에는 아직 병합되지 않은 커밋이 있습니다.")
        raise GitError(r.message)


class NotMergedError(GitError):
    pass


# ---------------------------------------------------------------- 태그

def create_tag(repo: Path | str, name: str, sha: str, message: str = "") -> None:
    """커밋에 태그를 붙인다. 설명을 주면 설명이 달린 태그(annotated)로 만든다."""
    name = name.strip()
    if not name:
        raise GitError("태그 이름을 입력하세요")
    if git_run(repo, "rev-parse", "-q", "--verify", f"refs/tags/{name}").ok:
        raise GitError(f"이미 있는 태그입니다: {name}")
    git(repo, "tag", *(["-a", "-m", message.strip()] if message.strip() else []), name, sha)


def tags(repo: Path | str, at: str | None = None) -> list[str]:
    """태그 이름들, 최근에 만든 것이 먼저. at 을 주면 그 커밋에 붙은 태그만."""
    args = ["--points-at", at] if at else []
    return lines(git(repo, "tag", "--sort=-creatordate", *args))


def tag_sha(repo: Path | str, name: str) -> str:
    """태그가 가리키는 것(설명이 달린 태그는 태그 개체). 없으면 빈 글자."""
    return git_run(repo, "rev-parse", "-q", "--verify", f"refs/tags/{name}").text.strip()


def delete_tag(repo: Path | str, name: str, remote: bool = False, seen: str | None = None) -> None:
    """태그를 지운다. remote 가 참이면 원격(origin)에서 먼저 지운다. 원격에 없던 태그는 문제 삼지 않는다.

    seen 은 지울 태그를 고를 때의 tag_sha. 이 컴퓨터나 원격의 태그가 그것과 다르면(그사이 옮겨 붙였으면) 아무것도 지우지 않는다.
    """
    ref = f"refs/tags/{name}"
    sha = tag_sha(repo, name)
    if not sha or sha != (seen or sha):
        raise GitError(f"태그 {name} 이(가) 그사이 다른 곳에서 바뀌거나 지워져 지우지 않았습니다. 확인하고 다시 지우세요.")
    if remote:
        _delete_remote_tag(repo, name, sha)
    git(repo, "update-ref", "-d", ref, sha)


def _delete_remote_tag(repo: Path | str, name: str, sha: str) -> None:
    ref, kept = f"refs/tags/{name}", "이 컴퓨터의 태그도 그대로 두었습니다"
    moved = GitError(f"원격의 태그 {name} 이(가) 이 컴퓨터의 것과 다른 것을 가리켜 지우지 않았습니다. {kept}. "
                     "다른 컴퓨터에서 옮겨 붙였을 수 있으니 확인한 뒤 원격의 태그는 GitHub 에서 지우세요.")
    r = git_run(repo, "ls-remote", "origin", ref, timeout=NET_TIMEOUT)
    if not r.ok:
        raise GitError(f"원격의 태그를 확인하지 못해 지우지 않았습니다. {kept}: {r.message}")
    found = dict(reversed(line.split("\t", 1)) for line in lines(r.text)).get(ref)
    if found is None:
        return
    if found != sha:
        raise moved
    with transfer(Path(repo).name, "원격 태그 삭제") as t:
        r = git_transfer(t, repo, "push", f"--force-with-lease={ref}:{sha}", "origin", f":{ref}", env=_ENGLISH)
    if not r.ok:
        raise moved if "stale info" in r.message else GitError(f"원격에서 지우지 못했습니다. {kept}: {r.message}")


def push_tag(repo: Path | str, name: str) -> None:
    with transfer(Path(repo).name, "태그 Push") as t:
        r = git_transfer(t, repo, "push", "origin", f"refs/tags/{name}")
    if not r.ok:
        raise GitError(f"태그는 만들었지만 원격에 올리지 못했습니다: {r.message}")


# ---------------------------------------------------------------- .gitignore

def ignore_choices(path: str) -> list[tuple[str, str]]:
    """새 파일 하나를 무시하는 방법들. (메뉴에 보일 글, .gitignore 에 적을 줄)"""
    name = path.rsplit("/", 1)[-1]
    out = [(f"이 파일 무시 ({path})", gitignore.file_pattern("", path))]
    if "." in name.strip("."):
        ext = gitignore.extension(path)
        out.append((f"이 확장자 모두 무시 (*.{ext})", gitignore.browse_pattern(path, every_ext=True, here_only=False)))
    if "/" in path:
        folder = path.rsplit("/", 1)[0]
        out.append((f"이 폴더 무시 ({folder}/)", gitignore.folder_pattern(folder)))
    return out


def add_ignore(repo: Path | str, pattern: str) -> bool:
    """저장소 맨 위의 .gitignore 에 한 줄을 더한다. 같은 줄이 이미 있으면 두지 않고 False. 다른 줄의 줄바꿈 방식은 그대로 둔다."""
    try:
        return gitignore.add(repo, pattern)
    except gitignore.GitignoreError as e:
        raise GitError(str(e)) from e


def ignored_tracked(repo: Path | str) -> list[str]:
    """이미 추적 중인데 무시 규칙(.gitignore·.git/info/exclude·전역 제외 파일)에 걸린 파일. 읽지 못하면 빈 목록.

    git 은 추적 중인 파일에는 무시 규칙을 적용하지 않으므로, 이런 파일은 바뀔 때마다 변경으로 잡혀 커밋된다.
    """
    r = git_run(repo, "ls-files", "-z", "--cached", "--ignored", "--exclude-standard")
    # 충돌 중인 파일은 단계마다 한 번씩 나오므로 한 번만 남긴다
    return list(dict.fromkeys(t for t in r.text.split("\0") if t)) if r.ok else []


def ignored_tracked_text(files: list[str], total: int, limit: int = 3) -> str:
    """명령줄과 변경 사항 탭이 같은 말로 알리는 한 줄. files 는 앞부분만 있어도 되고, total 이 전체 수다."""
    more = f" 외 {total - limit}개" if total > limit else ""
    return f"추적 중인데 무시 규칙에 걸린 파일 {total}개: {', '.join(files[:limit])}{more}"


def is_tracked(repo: Path | str, file: str) -> bool:
    return git_run(repo, LITERAL, "ls-files", "--error-unmatch", "--", file).ok


def untrack(repo: Path | str, files: list[str]) -> None:
    """파일을 추적에서 뺀다(git rm --cached). 작업 폴더의 파일은 그대로 남고, 삭제로 스테이지된다.

    이름에 [ ] * 같은 글자가 있어도 그 이름 그대로 다룬다. 파일이 많아도 명령 줄 길이에 걸리지 않게 이름은 표준 입력으로 넘긴다.
    """
    if files:
        git(repo, LITERAL, "rm", "--cached", "-q", "--pathspec-from-file=-", "--pathspec-file-nul",
            input="\0".join(files).encode())
