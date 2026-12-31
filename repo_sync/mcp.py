"""Claude Code·Codex 가 표준 입출력으로 부르는 MCP 서버. 한 줄에 JSON-RPC 메시지 하나.

표준 출력에는 JSON-RPC 답만 쓴다. git 출력은 core 가 모두 받아 두므로 섞이지 않는다.

앱이 업데이트되어 같은 경로의 번들이 다른 판으로 바뀌어도 떠 있던 서버가 깨진 채 남지 않게 한다.
PyInstaller 로 묶은 프로그램은 처음 쓰는 모듈을 그때 번들 파일(base_library.zip, 실행 파일 안의 PYZ)에서 읽는데,
파일이 바뀌면 기억해 둔 위치와 어긋나 ZipImportError 같은 오류가 난다. Claude Code 의 대화형 세션은 끝난 stdio
서버를 스스로 다시 띄우지 않으므로, 서버를 끝내는 대신 아래처럼 계속 답한다.
- 맥·리눅스: 요청을 받을 때 실행 파일이 바뀌었으면 같은 프로세스(같은 표준 입출력)에서 새 판으로 다시 실행하고,
  받은 요청은 새 판이 처리한다. 서버는 상태를 들고 있지 않으므로(initialize 를 기억하지 않음) 이어받을 것이 없다
- 윈도우: 다시 실행하면 프로세스가 바뀌어 연결이 끊기므로, 나중에 쓸 모듈을 시작할 때 불러 두어 옛 판으로 계속 답한다
- 그래도 오류가 나면 앱이 바뀌었다는 것을 알리는 글을 돌려준다
"""
from __future__ import annotations

import errno
import itertools
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from . import __version__
from .core.settings import SettingsError
from .tools import TOOLS, ToolError, call

INSTRUCTIONS = (
    "이 컴퓨터에서 말랑말랑 Repo Sync 가 관리하는 git 저장소(등록한 저장소)의 상태를 보고 "
    "동기화(pull → 커밋 → push), pull, 커밋, push 를 함. 저장소를 묶은 그룹 단위로도 고를 수 있음. "
    "저장소 폴더를 관리 대상에 등록(register)·등록 해제(unregister)하고, 원격 저장소를 받아 바로 등록(clone)할 수도 있음. "
    "사용자가 이런 저장소 일을 시키면 git 명령을 직접 치지 않고 이 도구를 씀. "
    "먼저 status 로 할 일을 보고, 바꾸는 도구(sync, pull, commit, push, commit_push, register, unregister, clone)는 "
    "사용자가 시킨 저장소·폴더·주소에만 씀. "
    "결과의 outcome 이 conflict 이면 충돌을 직접 풀지 말고 사용자에게 말랑말랑 Repo Sync 창의 충돌 처리에서 풀도록 알림. "
    "unregister 는 관리 대상에서 빼기만 하고 폴더와 파일, 원격 저장소는 지우지 않음. "
    "delete_folder 는 저장소 하나의 폴더를 휴지통으로 옮기고 등록을 풂. 사용자가 폴더 삭제를 분명히 시킨 저장소에만 쓰고, "
    "confirm 없이 먼저 불러 사라질 것(detail 의 모든 줄. 안에 든 다른 저장소와 Git 이 무시하는 파일도 나옴)을 사용자에게 보여 준 뒤 확인을 받고 나서만 confirm 으로 부름. "
    "reset_history 는 커밋 이력을 지우고 원격까지 덮어써 되돌릴 수 없으므로, 사용자가 이력 초기화를 분명히 시킨 저장소에만 쓰고 "
    "confirm 없이 먼저 불러 지워질 것을 사용자에게 확인받음. "
    "그 밖의 강제 push, 변경 버리기, 되돌리기, GitHub 저장소 삭제는 이 도구에 없음. 그런 요청은 사용자에게 창에서 하도록 안내함"
)


# 다시 실행한 새 판이 이어서 처리할 요청 한 줄. 0.26.3 까지의 서버도 이 이름으로 넘기므로 바꾸지 않는다
_PENDING = "HOSSAM_REPO_SYNC_MCP_PENDING"
REPLACED = ("말랑말랑 Repo Sync 앱이 이 MCP 서버가 뜬 뒤에 업데이트되어 이 요청을 처리하지 못했습니다. "
            "AI 대화를 새로 시작하거나(Claude Code 는 /mcp 에서 mallang-repo-sync 다시 연결) 명령줄 mallang-repo-sync <명령> --json 을 쓰세요.")


def _fingerprint() -> tuple | None:
    """실행 파일의 식별값. 같은 경로의 앱이 다른 판으로 바뀌면 달라진다. 소스로 실행 중이면 None."""
    if not getattr(sys, "frozen", False):
        return None
    try:
        s = os.stat(sys.executable)
    except OSError:
        return ()  # 바꾸는 도중이라 파일이 없음
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)


_START = _fingerprint()


def replaced() -> bool:
    return _START is not None and _fingerprint() != _START


def _preload() -> None:
    """요청을 처리하다 처음 불러오는 모듈을 미리 불러 둔다. 번들이 바뀐 뒤에도 옛 판으로 답할 수 있게 한다."""
    if sys.platform == "win32":
        import ctypes  # noqa: F401  core.remove 가 읽기 전용 속성을 풀 때 불러옴
        import msvcrt  # noqa: F401  core.lock 이 처음 잠글 때 불러옴
    else:
        import fcntl  # noqa: F401


def _restart(line: str) -> None:
    """새 판의 실행 파일로 이 프로세스를 바꾼다. 성공하면 돌아오지 않고, 할 수 없으면 그대로 돌아온다."""
    if sys.platform == "win32":
        return  # 윈도우의 exec 는 새 프로세스를 띄우고 이 프로세스를 끝내므로 AI 도구와의 연결이 끊긴다
    exe = sys.executable
    if not os.access(exe, os.X_OK):
        return  # 바꾸는 도중이거나 앱이 다른 곳으로 옮겨짐
    env = dict(os.environ)
    env[_PENDING] = line
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # 새 판이 이 프로세스의 PyInstaller 실행 환경을 물려받지 않게 한다
    sys.stdout.flush()
    try:
        os.execve(exe, [exe, "mcp"], env)
    except OSError:
        return


def _lines():
    """표준 입력의 줄. 다시 실행할 때 읽어 두기만 한 요청을 잃지 않게, 미리 당겨 읽지 않고 한 줄씩 읽는다."""
    raw = getattr(getattr(sys.stdin, "buffer", None), "raw", None)
    if raw is None:  # 시험처럼 글자 스트림을 준 경우
        yield from sys.stdin
        return
    while line := raw.readline():
        yield line.decode("utf-8", errors="replace")


def _use(name: str, args: dict) -> str:
    return json.dumps(call(name, args), ensure_ascii=False, indent=2)


def _answer(method: str, params: dict) -> dict | None:
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "mallang-repo-sync", "version": __version__},
                "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": list(TOOLS.values())}
    if method == "tools/call":
        try:
            return {"content": [{"type": "text", "text": _use(params.get("name", ""), params.get("arguments") or {})}]}
        except (ToolError, SettingsError) as e:
            return {"isError": True, "content": [{"type": "text", "text": str(e)}]}
        except Exception as e:  # 뜻밖의 오류에도 서버는 계속 답한다
            text = f"{type(e).__name__}: {e}"
            if replaced():
                text = f"{REPLACED}\n({text})"
            return {"isError": True, "content": [{"type": "text", "text": text}]}
    return None


_NOT_JSON = object()  # JSON 으로 읽지 못한 줄


def _reply(m) -> dict:
    """요청 하나의 답(result 나 error). 형식이 틀린 요청에도 오류로 답하고 서버는 계속 돈다."""
    if m is _NOT_JSON:
        return {"error": {"code": -32700, "message": "JSON 이 아님"}}
    if not isinstance(m, dict):
        return {"error": {"code": -32600, "message": "요청이 JSON 객체가 아님"}}
    params = m.get("params") or {}
    if not isinstance(params, dict):
        return {"id": m["id"], "error": {"code": -32602, "message": "params 가 JSON 객체가 아님"}}
    result = _answer(m.get("method", ""), params)
    if result is None:
        return {"id": m["id"], "error": {"code": -32601, "message": f"없는 메서드: {m.get('method')}"}}
    return {"id": m["id"], "result": result}


def _send(text: str) -> bool:
    """답 한 줄을 쓴다. 윈도우에서 AI 도구가 이미 연결을 닫아 쓸 수 없으면 False."""
    try:
        print(text, flush=True)
    except OSError as e:
        # 윈도우는 상대가 닫은 파이프에 쓰면 EPIPE 대신 EINVAL 을 내기도 한다
        if sys.platform != "win32" or e.errno not in (errno.EINVAL, errno.EPIPE):
            raise
        # 못 쓴 답이 버퍼에 남아 있어, 끝날 때 파이썬이 다시 쓰다 같은 오류를 내지 않게 버린다
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return False
    return True


def serve() -> None:
    """표준 입력이 닫힐 때까지 답한다.

    도구는 작업 스레드 하나에서 받은 순서대로 한다. 클론처럼 오래 걸리는 도구가 도는 동안에도 ping 같은
    나머지 요청에 바로 답해, AI 도구가 서버가 죽은 것으로 보고 연결을 끊지 않게 한다.
    """
    _preload()
    pending = os.environ.pop(_PENDING, None)
    closed = threading.Event()  # AI 도구가 연결을 닫았다
    writing = threading.Lock()

    def answer(m) -> None:
        text = json.dumps({"jsonrpc": "2.0", "id": None} | _reply(m), ensure_ascii=False)
        with writing:
            if not _send(text):
                closed.set()

    with ThreadPoolExecutor(max_workers=1) as tools:
        for line in itertools.chain([pending] if pending else [], _lines()):
            if closed.is_set():
                return
            if not line.strip():
                continue
            if replaced():
                tools.submit(int).result()  # 하던 도구를 마치고 답한 뒤에 바꾼다
                _restart(line)
            try:
                m = json.loads(line)
            except ValueError:
                m = _NOT_JSON
            if isinstance(m, dict) and "id" not in m:
                continue  # 답하지 않는 알림
            if isinstance(m, dict) and m.get("method") == "tools/call":
                tools.submit(answer, m)
            else:
                answer(m)
