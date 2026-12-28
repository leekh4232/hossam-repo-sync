"""저장소 하나를 두 곳(창과 명령줄, 또는 명령줄 둘)에서 동시에 바꾸지 않게 하는 잠금.

잠금 파일은 저장소의 .git 안(repo-sync.lock)에 두어 커밋되지 않는다. 운영체제의 파일 잠금을 쓰므로
프로그램이 강제로 끝나도 잠금은 함께 풀린다. 파일은 남지만 내용으로 판단하지 않는다.
같은 프로세스 안에서도 따로 연 잠금끼리는 서로 막는다.
"""
from __future__ import annotations

import os
import sys
import zlib
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from pathlib import Path

from . import filelock
from .git import GitError, git_dir
from .repos import real
from .settings import config_dir

LOCK_FILE = "repo-sync.lock"


class Busy(Exception):
    """다른 곳에서 이 저장소를 작업하는 중."""


@contextmanager
def _hold(path: Path, at: int = 0):
    """블록이 도는 동안 잠금 파일 하나를 잠근다. 이미 잠겨 있으면 Busy 를 내고, 파일을 열 수 없으면 잠그지 않고 진행한다."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        yield
        return
    locked = False
    try:
        locked = filelock.try_lock(fd, at)
        if locked is False:
            raise Busy("다른 곳(창 또는 명령줄)에서 이 저장소를 작업하는 중")
        yield
    finally:
        filelock.close(fd, locked, at)


def _lock_file(repo: Path | str) -> Path | None:
    """저장소의 잠금 파일. .git 폴더를 찾지 못하면(저장소가 아님 등) None."""
    try:
        return git_dir(repo) / LOCK_FILE
    except (GitError, OSError):
        return None


def _gate(repo: Path | str):
    """윈도우에서만 저장소 밖(설정 폴더)에도 함께 잡는 잠금.

    윈도우는 안에 열린 파일이 있는 폴더를 옮기지 못해, 폴더를 지우는 동안에는 .git 안의 잠금을 쥐고 있을 수 없다.
    저장소마다 파일을 만들지 않고 한 파일에서 경로로 정한 자리 하나를 잠근다.
    """
    if sys.platform != "win32":
        return nullcontext()
    with suppress(OSError):
        config_dir().mkdir(parents=True, exist_ok=True)
    key = os.path.normcase(real(repo)).encode("utf-8", "surrogatepass")
    return _hold(config_dir() / LOCK_FILE, zlib.crc32(key) & 0x3FFFFFFF)  # msvcrt 가 다루는 자리는 2GB 까지


@contextmanager
def repo_lock(repo: Path | str):
    """블록이 도는 동안 저장소를 잠근다. 이미 잠겨 있으면 기다리지 않고 Busy 를 낸다.

    .git 폴더를 찾지 못하거나(저장소가 아님 등) 디스크에 잠금 기능이 없으면 잠그지 않고 그대로 진행한다. 그 오류는 뒤의 git 명령이 알린다.
    """
    with _gate(repo):
        path = _lock_file(repo)
        with _hold(path) if path else nullcontext():
            yield


@contextmanager
def delete_lock(repos: list[Path]):
    """폴더를 지우는 동안 관련된 저장소를 모두 잠근다. 하나라도 작업 중이면 어느 저장소인지 적어 Busy 를 낸다.

    윈도우에서는 .git 안의 잠금은 비어 있는지만 보고 풀며, 새 작업은 _gate 가 막는다.
    """
    seen = {None}  # 깨진 저장소는 상위 저장소와 같은 잠금 파일이 나온다. 두 번 잡으면 스스로 막힌다
    with ExitStack() as held:
        for repo in repos:
            try:
                held.enter_context(_gate(repo))
                path = _lock_file(repo)
                if path in seen:
                    continue
                seen.add(path)
                if sys.platform == "win32":
                    with _hold(path):
                        pass
                else:
                    held.enter_context(_hold(path))
            except Busy:
                raise Busy("다른 곳(명령줄, AI 연결, 창)에서 작업하는 중입니다. 끝난 뒤 다시 시도하세요.\n"
                           f"작업 중인 저장소: {repo}") from None
        yield
