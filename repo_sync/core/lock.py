"""저장소 하나를 두 곳(창과 명령줄, 또는 명령줄 둘)에서 동시에 바꾸지 않게 하는 잠금.

잠금 파일은 저장소의 .git 안(repo-sync.lock)에 두어 커밋되지 않는다. 운영체제의 파일 잠금을 쓰므로
프로그램이 강제로 끝나도 잠금은 함께 풀린다. 파일은 남지만 내용으로 판단하지 않는다.
같은 프로세스 안에서도 따로 연 잠금끼리는 서로 막는다.
"""
from __future__ import annotations

import errno
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from .git import GitError, git_dir

LOCK_FILE = "repo-sync.lock"


class Busy(Exception):
    """다른 곳에서 이 저장소를 작업하는 중."""


def _try_lock(fd: int) -> bool | None:
    """잠갔으면 True, 다른 곳에서 잠갔으면 False, 잠금이 없는 디스크(일부 네트워크 드라이브)면 None."""
    if sys.platform == "win32":
        import msvcrt
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as e:
            return False if e.errno in (errno.EACCES, errno.EDEADLK) else None
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError:
        return None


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
        locked = _try_lock(fd)
        if locked is False:
            raise Busy("다른 곳(창 또는 명령줄)에서 이 저장소를 작업하는 중")
        yield
    finally:
        if locked and sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)  # 윈도우는 잠근 자리에서 풀어야 하고, 닫기만 하면 늦게 풀릴 수 있다
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)  # 맥·리눅스는 닫으면 잠금도 풀린다
