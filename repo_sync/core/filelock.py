"""운영체제의 파일 잠금. 프로그램이 강제로 끝나도 함께 풀린다."""
from __future__ import annotations

import errno
import os
import sys


def try_lock(fd: int, at: int = 0) -> bool | None:
    """잠갔으면 True, 다른 곳에서 잠갔으면 False, 잠금이 없는 디스크(일부 네트워크 드라이브)면 None.

    at 은 윈도우에서 잠글 자리(바이트). 맥·리눅스는 늘 파일 전체를 잠근다.
    """
    if sys.platform == "win32":
        import msvcrt
        try:
            os.lseek(fd, at, os.SEEK_SET)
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


def close(fd: int, locked: bool | None, at: int = 0) -> None:
    """잠금을 풀고 닫는다."""
    if locked and sys.platform == "win32":
        import msvcrt
        os.lseek(fd, at, os.SEEK_SET)  # 윈도우는 잠근 자리에서 풀어야 하고, 닫기만 하면 늦게 풀릴 수 있다
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    os.close(fd)  # 맥·리눅스는 닫으면 잠금도 풀린다
