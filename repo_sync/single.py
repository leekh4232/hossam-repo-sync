"""프로그램이 한 번만 실행되게 한다.

- 실행 중인지는 잠금 파일(QLockFile)로 판단한다. 운영체제가 보장하는 잠금이라 거의 동시에 두 번 켜도 하나만 남는다.
  강제로 끝난 프로그램이 남긴 잠금은 그 프로세스가 없으면 Qt 가 알아서 무시한다.
- 맥은 잠금과 소켓을 설정 폴더에 둔다. 임시 폴더에 두면 맥이 며칠 쓰지 않은 파일로 보고 지워, 켜 둔 채로도 막기가 풀린다.
  설정 폴더는 다른 맥으로 옮겨지기도 해, 파일 내용으로 판단하는 QLockFile 대신 프로세스와 함께 사라지는 flock 을 쓴다.
- 이미 실행 중이면 새로 켠 쪽은 사용자별 로컬 소켓(QLocalServer)으로 기존 프로그램에 알리고 끝난다.
"""
from __future__ import annotations

import getpass
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QDir, QLockFile
from PySide6.QtNetwork import QLocalServer, QLocalSocket


def default_name(app: str) -> str:
    try:
        user = getpass.getuser()
    except Exception:  # 사용자 이름을 못 읽는 환경에서도 실행은 되어야 한다
        user = "user"
    return f"{app}-" + re.sub(r"[^A-Za-z0-9_.-]", "_", user)


def notify(name: str, message: bytes, wait: float = 3.0) -> bool:
    """실행 중인 프로그램에 message 를 보낸다. 상대가 막 켜져 소켓을 열기 전이면 wait 초까지 다시 시도한다."""
    if sys.platform == "win32":
        # 사용자가 방금 켠 이쪽이 앞 창 권한을 가졌으므로, 기존 프로그램이 창을 맨 앞으로 올릴 수 있게 넘겨준다
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
    end = time.monotonic() + wait
    while True:
        sock = QLocalSocket()
        sock.connectToServer(name)
        if sock.waitForConnected(500):
            sock.write(message)
            sock.waitForBytesWritten(1000)
            sock.disconnectFromServer()
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.2)


class _FileLock:
    """맥의 잠금. 파일은 남지만 잠금은 프로세스가 끝나면 풀린다."""

    def __init__(self, path: Path) -> None:
        self._fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)

    def tryLock(self, _wait: int) -> bool:
        import fcntl
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def unlock(self) -> None:
        os.close(self._fd)


class Instance:
    """첫 실행이 쥐고 있는 자리. 프로그램이 끝날 때까지 살려 둔다."""

    def __init__(self, name: str, lock: QLockFile | _FileLock) -> None:
        self._lock = lock
        self._handler: Callable[[bytes], None] | None = None
        QLocalServer.removeServer(name)  # 강제로 끝난 프로그램이 남긴 소켓 파일(맥)
        self._server = QLocalServer()
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._accept)
        self._server.listen(name)  # 실패해도 잠금은 쥐었으므로 중복 실행은 막힌다

    def on_message(self, handler: Callable[[bytes], None]) -> None:
        self._handler = handler

    def close(self) -> None:
        """자리를 내놓는다(시험용). 보통은 프로그램이 끝날 때 저절로 풀린다."""
        self._server.close()
        self._lock.unlock()

    def _accept(self) -> None:
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            # 보낸 쪽은 쓰자마자 끊으므로, 연결을 받을 때 이미 와 있는 글도 읽는다
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(sock.deleteLater)
            self._read(sock)

    def _read(self, sock: QLocalSocket) -> None:
        data = bytes(sock.readAll().data()).strip()
        if data and self._handler is not None:
            self._handler(data)


def acquire(name: str, message: bytes = b"open", folder: Path | None = None) -> Instance | None:
    """첫 실행이면 Instance 를 돌려준다. 이미 실행 중이면 그쪽에 message 를 보내고 None 을 돌려준다.

    folder 는 맥에서 잠금과 소켓을 둘 폴더. Windows 는 쓰지 않음
    """
    if folder and sys.platform == "darwin":
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = _FileLock(folder / f"{name}.lock")
        path = str(folder / f"{name}.sock")
        if len(path.encode()) < 104:  # 유닉스 소켓 경로의 한계. 넘으면 임시 폴더를 씀
            name = path
    else:
        lock = QLockFile(QDir(QDir.tempPath()).filePath(name + ".lock"))
        lock.setStaleLockTime(0)  # 오래됐다는 이유로는 풀지 않음. 잠근 프로세스가 없을 때만 풂
    if not lock.tryLock(0):
        notify(name, message)
        return None
    return Instance(name, lock)
