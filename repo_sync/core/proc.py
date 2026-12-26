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


def run(args: list[str], cwd: str | None = None, input: bytes | None = None,
        timeout: float | None = None, env: dict[str, str | None] | None = None, on_err=None) -> Result:
    """on_err 를 주면 명령이 도는 동안 stderr 조각(bytes)이 나올 때마다 부른다. 이때 input 은 쓸 수 없다."""
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW  # 콘솔 창이 깜빡이지 않게
    if input is None:
        kwargs["stdin"] = subprocess.DEVNULL
    try:
        if on_err is not None:
            return _run_streaming(args, on_err, timeout, cwd=cwd, env=build_env(env), **kwargs)
        p = subprocess.run(args, cwd=cwd, input=input, capture_output=True,
                           timeout=timeout, env=build_env(env), **kwargs)
    except OSError as e:
        # 작업 폴더가 없을 때도 명령이 없을 때와 같은 오류가 난다
        if cwd is not None and not os.path.isdir(cwd):
            return Result(127, b"", f"폴더가 없습니다: {cwd}")
        if isinstance(e, FileNotFoundError):
            return Result(127, b"", f"{args[0]} 명령을 찾을 수 없습니다")
        return Result(126, b"", f"{args[0]} 명령을 실행하지 못했습니다: {e}")
    except subprocess.TimeoutExpired:
        return Result(124, b"", f"{args[0]} 명령이 {int(timeout or 0)}초 안에 끝나지 않았습니다")
    return Result(p.returncode, p.stdout, p.stderr.decode("utf-8", errors="replace"))


def _run_streaming(args: list[str], on_err, timeout: float | None, **kwargs) -> Result:
    """subprocess.run 과 같되 stderr 를 나오는 대로 on_err 에 넘긴다."""
    out, err = [], []

    def drain(pipe, parts, callback=None):
        with pipe:
            while data := pipe.read1(65536):  # 버퍼가 찰 때까지 기다리지 않고 온 만큼 바로 받는다
                parts.append(data)
                if callback:
                    callback(data)

    deadline = None if timeout is None else time.monotonic() + timeout

    def left() -> float | None:
        return None if deadline is None else max(deadline - time.monotonic(), 0)

    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    # 두 파이프를 함께 비워야 한쪽이 가득 차 명령이 멈추는 일이 없다
    threads = [threading.Thread(target=drain, args=a, daemon=True)
               for a in ((p.stdout, out), (p.stderr, err, on_err))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(left())
    try:
        p.wait(left())
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
        raise
    if any(t.is_alive() for t in threads):  # 명령은 끝났지만 그 자식이 파이프를 쥐고 있다
        raise subprocess.TimeoutExpired(args, timeout)
    return Result(p.returncode, b"".join(out), b"".join(err).decode("utf-8", errors="replace"))
