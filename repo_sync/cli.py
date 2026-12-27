"""명령줄 시작점. 창 없이 저장소 목록·상태를 보고 동기화·pull·커밋·push 와 등록·등록 해제·클론·이력 초기화·폴더 삭제를 한다.

창과 같은 core 함수와 같은 작업 기록을 쓴다. 묻거나 기다리며 멈추지 않는다. 바꾸는 명령은 저장소 이름이나
--all 을 꼭 받는다. 창이 같은 저장소를 작업하는 중이면 그 저장소는 기다리지 않고 건너뛴다.

종료 코드
  0  문제 없음 (status 는 모든 저장소가 최신이거나 동기화가 건너뛸 저장소뿐)
  1  실패하거나 부분 성공(서브모듈 일부를 받지 못함)한 저장소, 또는 상태·원격 확인에 실패한 저장소가 있음
     (register 는 등록하지 못한 폴더가 있음, clone 은 받지 못함), 또는 설정 파일을 읽거나 쓰지 못함
  2  잘못 부름 (없는 명령·옵션·저장소·그룹, 등록한 저장소 없음, --yes 없이 부른 reset-history·delete-folder)
  3  충돌로 멈춘 저장소가 있음 (바꾸는 명령)
  4  올리거나 받을 것이 있는 저장소가 있음 (status)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .core.git import ignored_tracked_text
from .core.settings import SettingsError
from .tools import CONFIRMED, TOOLS, ToolError, clone, list_repos, load_config, register, run, status, unregister

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_CONFLICT, EXIT_PENDING = 0, 1, 2, 3, 4

_STATE_TEXT = {"clean": "최신", "pending": "할 일 있음", "skip": "건너뜀", "unknown": "확인 실패"}
_OUTCOME_TEXT = {"success": "성공", "skipped": "건너뜀", "failed": "실패", "conflict": "충돌", "partial": "부분 성공"}


class _Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        # 줄여 쓴 옵션(--y → --yes)은 받지 않는다. 되돌릴 수 없는 명령이 오타로 실행되지 않게 한다
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message: str):
        raise ToolError(message)


def _parser() -> _Parser:
    common = _Parser(add_help=False)
    common.add_argument("--json", action="store_true", help="결과를 JSON 으로 출력")
    group = _Parser(add_help=False)
    group.add_argument("--group", action="append", default=[], metavar="그룹",
                       help="이 그룹에 든 저장소. 여러 번 줄 수 있고, 여러 그룹에 든 저장소도 한 번만 함")
    p = _Parser(prog="hossam-repo-sync", description="Hossam Repo Sync 명령줄. 인자 없이 실행하면 창을 엶",
                epilog="종료 코드: 0 문제 없음, 1 실패, 2 잘못 부름, 3 충돌, 4 할 일 있음(status)")
    sub = p.add_subparsers(dest="command", metavar="명령")
    sub.add_parser("list", parents=[common], help="등록한 저장소의 이름·경로와 그룹")
    st = sub.add_parser("status", parents=[common, group], help="저장소마다 올릴 것·받을 것이 있는지")
    st.add_argument("repos", nargs="*", metavar="저장소", help="볼 저장소. 저장소·그룹을 모두 빼면 전부")
    st.add_argument("--no-fetch", action="store_true", help="원격을 확인하지 않고 마지막으로 확인한 원격 기준으로 봄")
    for name in ("sync", "pull", "commit", "push", "commit-push"):
        tool = TOOLS[name.replace("-", "_")]
        a = sub.add_parser(name, parents=[common, group], help=tool["description"].split(". ")[0])
        a.add_argument("repos", nargs="*", metavar="저장소", help="작업할 저장소 이름(폴더 이름) 또는 경로")
        a.add_argument("--all", action="store_true", help="등록한 모든 저장소")
        if "message" in tool["inputSchema"]["properties"]:
            a.add_argument("-m", "--message", help="커밋 메시지. 빼면 auto commit <날짜 시각> (<컴퓨터 이름>), "
                           "환경설정에서 Claude Code 로 쓰기를 켰으면 Claude Code 가 씀")
    reg = sub.add_parser("register", parents=[common], help="폴더를 저장소로 등록")
    reg.add_argument("paths", nargs="+", metavar="폴더", help="등록할 저장소 폴더")
    unreg = sub.add_parser("unregister", parents=[common], help="저장소를 관리 대상에서 뺌(파일은 지우지 않음)")
    unreg.add_argument("repos", nargs="+", metavar="저장소", help="등록을 풀 저장소 이름(폴더 이름) 또는 경로")
    cl = sub.add_parser("clone", parents=[common], help="원격 저장소를 받아 바로 등록")
    cl.add_argument("url", metavar="주소", help="받을 원격 주소")
    cl.add_argument("parent", metavar="부모폴더", help="받을 부모 폴더(이미 있어야 함)")
    cl.add_argument("--name", default="", metavar="이름", help="만들 폴더 이름. 빼면 주소의 저장소 이름")
    rs = sub.add_parser("reset-history", parents=[common],
                        help="커밋 이력을 지우고 최초 커밋부터 다시 시작해 원격까지 덮어씀(되돌릴 수 없음)")
    rs.add_argument("repos", nargs="+", metavar="저장소", help="이력을 초기화할 저장소 이름(폴더 이름) 또는 경로")
    rs.add_argument("--yes", action="store_true", help="실제로 실행함. 빼면 지워질 것만 보여 줌")
    df = sub.add_parser("delete-folder", parents=[common],
                        help="저장소 하나의 폴더를 휴지통으로 옮기고 등록을 풂(원격 저장소는 그대로)")
    df.add_argument("repos", nargs=1, metavar="저장소", help="폴더를 지울 저장소 이름(폴더 이름) 또는 경로")
    df.add_argument("--yes", action="store_true", help="실제로 실행함. 빼면 사라질 것만 보여 줌")
    sub.add_parser("mcp", help="Claude Code·Codex 가 연결하는 MCP 서버(표준 입출력)")
    sub.add_parser("help", help="이 도움말")
    return p


def _absolute(path: str) -> str:
    """명령줄의 상대 경로는 지금 폴더 기준이다. 도구(tools)는 절대 경로만 받는다."""
    return str(Path(path).expanduser().absolute())


def _print(data: dict, as_json: bool, text: str) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2) if as_json else text)


def _not_found_lines(data: dict) -> list[str]:
    return [f"{Path(p).name}  건너뜀  폴더가 없거나 git 저장소가 아님: {p}" for p in data["not_found"]]


def _result_line(r: dict) -> str:
    return f"{r['name']}  {_OUTCOME_TEXT[r['outcome']]}  {r['detail']}"


def _run(argv: list[str]) -> int:
    parser = _parser()
    a = parser.parse_args(argv)
    if a.command in (None, "help"):
        parser.print_help()
        return EXIT_OK
    if a.command == "mcp":
        from .mcp import serve
        serve()
        return EXIT_OK
    if a.command == "register":
        data = register([_absolute(p) for p in a.paths])
        lines = [f"{r['name']}  등록함  {r['path']}" for r in data["registered"]]
        lines += [f"{r['path']}  건너뜀  {r['reason']}" for r in data["skipped"]]
        _print(data, a.json, "\n".join(lines))
        return EXIT_FAILED if data["skipped"] else EXIT_OK
    if a.command == "unregister":
        data = unregister(a.repos)
        lines = [f"{r['name']}  등록 해제함  {r['path']}" for r in data["unregistered"]]
        _print(data, a.json, "\n".join(lines + [data["detail"]]))
        return EXIT_OK
    if a.command == "clone":
        data = clone(a.url, _absolute(a.parent), a.name)
        ok = data["outcome"] == "success"
        _print(data, a.json, f"{data['name']}  받고 등록함  {data['path']}" if ok else f"실패  {data['detail']}")
        return EXIT_OK if ok else EXIT_FAILED
    config = load_config()
    if a.command == "list":
        data = list_repos(config)
        lines = [r["name"] for r in data["repos"]] or ["(저장소 없음)"]
        lines += [f"[그룹] {g['name']}: {', '.join(g['repos']) or '(비어 있음)'}" for g in data["groups"]]
        _print(data, a.json, "\n".join(lines))
        return EXIT_OK
    if a.command == "status":
        data = status(config, a.repos, not a.no_fetch, a.group)
        width = max((len(r["name"]) for r in data["repos"]), default=0)
        lines = []
        for r in data["repos"]:
            state = _STATE_TEXT[r["state"]]
            detail = "" if r["detail"] == state else r["detail"]  # 최신인 저장소는 둘 다 「최신」이라 한 번만 적는다
            lines.append(f"{r['name']:<{width}}  {state}  {detail}".rstrip())
            if r["ignored_tracked_count"]:
                lines.append(f"{'':<{width}}  {ignored_tracked_text(r['ignored_tracked'], r['ignored_tracked_count'])}")
        _print(data, a.json, "\n".join(lines + _not_found_lines(data)) or "(저장소 없음)")
        states = {r["state"] for r in data["repos"]}
        return EXIT_FAILED if "unknown" in states else EXIT_PENDING if "pending" in states else EXIT_OK
    if confirmed := CONFIRMED.get(a.command.replace("-", "_")):
        data = confirmed(config, a.repos, a.yes)
        if not data["executed"]:
            lines = ["\n".join(t["detail"]) for t in data["targets"]]
            _print(data, a.json, "\n\n".join(lines + [data["warning"], "아무것도 바꾸지 않음. 실행하려면 --yes 를 붙임"]))
            return EXIT_USAGE
        _print(data, a.json, "\n".join(_result_line(r) for r in data["results"]))
        return EXIT_OK if data["summary"]["success"] == len(data["results"]) else EXIT_FAILED

    def show(r: dict) -> None:  # 사람이 볼 때는 저장소 하나가 끝날 때마다 바로 보여 준다
        if not a.json:
            print(_result_line(r), flush=True)

    data = run(config, a.command.replace("-", "_"), a.repos, a.all, getattr(a, "message", None), show, a.group)
    if a.json:
        _print(data, True, "")
    elif data["results"] or data["not_found"]:
        for line in _not_found_lines(data):
            print(line)
    else:
        print("(저장소 없음)")
    s = data["summary"]
    return (EXIT_FAILED if s["failed"] or s["partial"] else EXIT_CONFLICT if s["conflict"]
            else EXIT_OK)


def _console() -> None:
    """표준 입출력을 UTF-8 로 맞춘다. 윈도우 콘솔은 기본이 UTF-8 이 아니다.

    윈도우의 창용 실행 파일(.exe)은 터미널에서 실행하면 표준 출력이 없다(None). 그때는 실행한 터미널에 붙어 쓴다.
    파이프로 부를 때(AI 도구, | Out-String 등)는 처음부터 표준 출력이 있다.
    """
    if sys.platform == "win32" and sys.stdout is None:
        import ctypes
        if ctypes.windll.kernel32.AttachConsole(-1):  # ATTACH_PARENT_PROCESS
            sys.stdout = open("CONOUT$", "w", encoding="utf-8")
            sys.stderr = open("CONOUT$", "w", encoding="utf-8")
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _console()
    try:
        return _run(sys.argv[1:] if argv is None else argv)
    except (ToolError, SettingsError) as e:
        if sys.stderr is not None:
            print(f"오류: {e}", file=sys.stderr)
        return EXIT_USAGE if isinstance(e, ToolError) else EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
