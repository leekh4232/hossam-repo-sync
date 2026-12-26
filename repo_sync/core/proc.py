"""외부 명령(git, gh) 실행. 화면 코드와 분리해 테스트에서 바꿔 끼울 수 있게 한다."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

# Finder 에서 띄운 맥 앱은 PATH 가 /usr/bin:/bin 뿐이라 Homebrew 의 gh·git 을 못 찾는다.
_MAC_EXTRA_PATHS = ["/opt/homebrew/bin", "/usr/local/bin"]

# 저장소의 위치나 내용을 다른 저장소의 것으로 바꾸는 환경 변수(git rev-parse --local-env-vars). git 훅 안에서는 git 이
# 스스로 넣으므로, 물려주면 고른 저장소가 아니라 훅이 도는 저장소에 커밋된다. git -c 로 준 설정(GIT_CONFIG_PARAMETERS,
# GIT_CONFIG_COUNT)은 위치가 아니라 사용자 설정이고, git 도 서브모듈로 넘어갈 때 남기므로 지우지 않는다.
_OUTER_REPO_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE",
    "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE",
)


def forget_outer_repo(env) -> None:
    for name in _OUTER_REPO_VARS:
        env.pop(name, None)


@dataclass
class Result:
    code: int
    out: bytes
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def text(self) -> str:
        return self.out.decode("utf-8", errors="replace")

    @property
    def message(self) -> str:
        """실패 이유로 보여 줄 글. git 은 이유를 stdout 에 쓰기도 한다."""
        return (self.err.strip() or self.text.strip() or f"종료 코드 {self.code}")


def build_env(extra: dict[str, str | None] | None = None) -> dict[str, str]:
    """이 프로그램이 띄우는 명령의 환경. extra 의 값이 None 인 변수는 지운다."""
    env = os.environ.copy()
    forget_outer_repo(env)
    if sys.platform == "darwin":
        parts = env.get("PATH", "").split(os.pathsep)
        env["PATH"] = os.pathsep.join(parts + [p for p in _MAC_EXTRA_PATHS if p not in parts])
    for key, value in (extra or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


_STOP_WAIT = 5  # 초. 끝내라고 한 명령이 잠금 파일 등을 치우고 끝날 시간, 끝난 명령의 남은 출력을 읽을 시간


def run(args: list[str], cwd: str | None = None, input: bytes | None = None,
        timeout: float | None = None, env: dict[str, str | None] | None = None, on_err=None) -> Result:
    """명령을 돌리고 끝나기를 기다린다. on_err 를 주면 도는 동안 stderr 조각(bytes)이 나올 때마다 부른다."""
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW  # 콘솔 창이 깜빡이지 않게
    try:
        p = subprocess.Popen(args, cwd=cwd, env=build_env(env), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL if input is None else subprocess.PIPE, **kwargs)
    except OSError as e:
        # 작업 폴더가 없을 때도 명령이 없을 때와 같은 오류가 난다
        if cwd is not None and not os.path.isdir(cwd):
            return Result(127, b"", f"폴더가 없습니다: {cwd}")
        if isinstance(e, FileNotFoundError):
            return Result(127, b"", f"{args[0]} 명령을 찾을 수 없습니다")
        return Result(126, b"", f"{args[0]} 명령을 실행하지 못했습니다: {e}")
    out, err = [], []
    # 파이프를 모두 함께 다뤄야 한쪽이 가득 차 명령이 멈추는 일이 없다
    readers = [threading.Thread(target=_drain, args=a, daemon=True)
               for a in ((p.stdout, out), (p.stderr, err, on_err))]
    for t in readers:
        t.start()
    if input is not None:
        threading.Thread(target=_feed, args=(p.stdin, input), daemon=True).start()
    end = None if timeout is None else time.monotonic() + timeout
    # 출력이 닫히면 끝난 것이다. 명령이 뒤에 남긴 프로그램(훅이 띄운 것 등)이 출력을 쥐고 있을 수 있어 명령이 끝났는지도 본다
    while p.poll() is None and any(t.is_alive() for t in readers) and (end is None or time.monotonic() < end):
        next(t for t in readers if t.is_alive()).join(0.1)
    try:
        p.wait(None if end is None else max(end - time.monotonic(), 0))
    except subprocess.TimeoutExpired:
        _stop(p)
        return Result(124, b"", f"{args[0]} 명령이 {int(timeout or 0)}초 안에 끝나지 않았습니다")
    end = time.monotonic() + _STOP_WAIT
    for t in readers:
        t.join(max(end - time.monotonic(), 0))
    return Result(p.returncode, b"".join(tuple(out)), b"".join(tuple(err)).decode("utf-8", errors="replace"))


def _drain(pipe, parts: list[bytes], callback=None) -> None:
    with pipe:
        while data := pipe.read1(65536):  # 버퍼가 찰 때까지 기다리지 않고 온 만큼 바로 받는다
            parts.append(data)
            if callback:
                callback(data)


def _feed(pipe, data: bytes) -> None:
    try:
        with pipe:
            pipe.write(data)
    except OSError:
        pass  # 명령이 다 읽지 않고 끝났다. 까닭은 종료 코드와 오류 글에 있다


def _stop(p: subprocess.Popen) -> None:
    """끝내라고 하고, 그래도 끝나지 않으면 바로 끊는다. 바로 끊으면 git 이 잠금 파일을 남긴다(윈도우는 끊는 방법뿐이다)."""
    p.terminate()
    try:
        p.wait(_STOP_WAIT)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
