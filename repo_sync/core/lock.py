"""저장소 하나를 두 곳(창과 명령줄, 또는 명령줄 둘)에서 동시에 바꾸지 않게 하는 잠금.

잠금 파일은 저장소의 .git 안(repo-sync.lock)에 두어 커밋되지 않는다. 운영체제의 파일 잠금을 쓰므로
프로그램이 강제로 끝나도 잠금은 함께 풀린다. 파일은 남지만 내용으로 판단하지 않는다.
같은 프로세스 안에서도 따로 연 잠금끼리는 서로 막는다.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

from . import filelock
from .git import GitError, git_dir

LOCK_FILE = "repo-sync.lock"


class Busy(Exception):
    """다른 곳에서 이 저장소를 작업하는 중."""


@contextmanager
def repo_lock(repo: Path | str):
    """블록이 도는 동안 저장소를 잠근다. 이미 잠겨 있으면 기다리지 않고 Busy 를 낸다.

    .git 폴더를 찾지 못하거나(저장소가 아님 등) 디스크에 잠금 기능이 없으면 잠그지 않고 그대로 진행한다. 그 오류는 뒤의 git 명령이 알린다.
    """
    try:
        path = git_dir(repo) / LOCK_FILE
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except (GitError, OSError):
        yield
        return
    locked = False
    try:
        locked = filelock.try_lock(fd)
        if locked is False:
            raise Busy("다른 곳(창 또는 명령줄)에서 이 저장소를 작업하는 중")
        yield
    finally:
        filelock.close(fd, locked)
