"""Claude Code·Codex 가 표준 입출력으로 부르는 MCP 서버. 한 줄에 JSON-RPC 메시지 하나.

표준 출력에는 JSON-RPC 답만 쓴다. git 출력은 core 가 모두 받아 두므로 섞이지 않는다.
"""
from __future__ import annotations

import json
import sys

from . import __version__
from .tools import TOOLS, ToolError, call

INSTRUCTIONS = (
    "이 컴퓨터의 홈 폴더(Hossam Repo Sync 가 관리하는 폴더) 아래 git 저장소의 상태를 보고 동기화(pull → 커밋 → push), "
    "pull, 커밋, push 를 함. 사용자가 이런 저장소 일을 시키면 git 명령을 직접 치지 않고 이 도구를 씀. "
    "먼저 status 로 할 일을 보고, 바꾸는 도구(sync, pull, commit, push, commit_push)는 사용자가 시킨 저장소에만 씀. "
    "결과의 outcome 이 conflict 이면 충돌을 직접 풀지 말고 사용자에게 Hossam Repo Sync 창의 충돌 처리에서 풀도록 알림. "
    "강제 push, 변경 버리기, 되돌리기, 저장소 삭제는 이 도구에 없음. 그런 요청은 사용자에게 창에서 하도록 안내함"
)


def _use(name: str, args: dict) -> str:
    return json.dumps(call(name, args), ensure_ascii=False, indent=2)


def _answer(method: str, params: dict) -> dict | None:
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "hossam-repo-sync", "version": __version__},
                "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": list(TOOLS.values())}
    if method == "tools/call":
        try:
            return {"content": [{"type": "text", "text": _use(params.get("name", ""), params.get("arguments") or {})}]}
        except ToolError as e:
            return {"isError": True, "content": [{"type": "text", "text": str(e)}]}
        except Exception as e:  # 뜻밖의 오류에도 서버는 계속 답한다
            return {"isError": True, "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}]}
    return None


def serve() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        out: dict = {"jsonrpc": "2.0", "id": None}
        try:
            m = json.loads(line)
        except ValueError:
            out["error"] = {"code": -32700, "message": "JSON 이 아님"}
        else:
            if "id" not in m:
                continue  # 답하지 않는 알림
            out["id"] = m["id"]
            result = _answer(m.get("method", ""), m.get("params") or {})
            if result is None:
                out["error"] = {"code": -32601, "message": f"없는 메서드: {m.get('method')}"}
            else:
                out["result"] = result
        print(json.dumps(out, ensure_ascii=False), flush=True)
