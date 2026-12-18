"""명령줄(cli)과 AI 도구(MCP)가 함께 쓰는 저장소 명령. 결과는 JSON 으로 바꿀 수 있는 dict 다.

화면(GUI)과 같은 core 함수를 부른다. 저장소를 지우거나 강제로 덮어쓰는 동작(강제 push, 변경 버리기,
되돌리기, 충돌 취소)은 일부러 두지 않는다. 그런 일은 창에서 사람이 직접 한다.
"""
from __future__ import annotations

from pathlib import Path

from .core import settings
from .core import sync as S
from .core.batch import run_many
from .core.git import find_repos


class ToolError(Exception):
    """잘못 부름(없는 저장소, 홈 폴더 없음, 빠진 항목). 명령줄 종료 코드 2."""


def home_folder(home: str | Path | None = None) -> Path:
    path = Path(home).expanduser() if home else settings.get_home()
    if path is None:
        raise ToolError("홈 폴더가 정해지지 않음. 프로그램을 한 번 켜서 고르거나 --home 으로 줌")
    if not path.is_dir():
        raise ToolError(f"홈 폴더가 없음: {path}")
    return path


def _name(home: Path, repo: Path) -> str:
    """홈 폴더 기준의 저장소 이름. 하위 폴더에 있으면 group/repo 처럼 / 로 잇는다."""
    return repo.relative_to(home).as_posix()


def pick(home: Path, names: list[str], all_repos: bool) -> list[Path]:
    """이름(홈 폴더 기준 경로 또는 폴더 이름)이나 경로로 저장소를 고른다."""
    repos = find_repos(home)
    if all_repos:
        if names:
            raise ToolError("저장소 이름과 전체(--all, all)는 함께 줄 수 없음")
        return repos
    if not names:
        raise ToolError("작업할 저장소 이름을 주거나 전체(--all, all)를 고름")
    out: list[Path] = []
    for n in names:
        key = n.replace("\\", "/").strip("/")
        found = [r for r in repos if _name(home, r) == key] or [r for r in repos if r.name == key]
        if not found and Path(n).expanduser().exists():
            target = Path(n).expanduser().resolve()
            found = [r for r in repos if r.resolve() == target]
        if not found:
            raise ToolError(f"홈 폴더({home})에 없는 저장소: {n}")
        if len(found) > 1:
            raise ToolError(f"이름이 같은 저장소가 여럿임: {n} → " + ", ".join(_name(home, r) for r in found))
        if found[0] not in out:
            out.append(found[0])
    return out


def list_repos(home: Path) -> dict:
    return {"home": str(home), "repos": [{"name": _name(home, r), "path": str(r)} for r in find_repos(home)]}


_IGNORED_LIMIT = 20  # 결과가 길어지지 않게 이름은 이만큼만 싣고, 전체 수는 따로 준다


def _check_dict(home: Path, c: S.Check) -> dict:
    st = c.status
    return {
        "name": _name(home, c.path), "path": str(c.path), "state": c.state, "detail": c.detail,
        "branch": st.branch if st else None, "upstream": st.upstream if st else None,
        "changes": st.change_count if st else 0, "ahead": st.ahead if st else 0, "behind": st.behind if st else 0,
        "conflicts": list(st.conflicted) if st else [], "in_progress": st.in_progress if st else None,
        "submodules": c.submodules,
        "ignored_tracked": st.ignored_tracked[:_IGNORED_LIMIT] if st else [],
        "ignored_tracked_count": len(st.ignored_tracked) if st else 0,
    }


def status(home: Path, names: list[str] | None = None, fetch: bool = True) -> dict:
    """저장소마다 올릴 것·받을 것이 있는지. 이름을 주지 않으면 전부."""
    repos = pick(home, names, False) if names else find_repos(home)
    checks = S.check_all(repos, fetch)
    return {"home": str(home), "fetched": fetch, "up_to_date": S.nothing_to_sync(checks),
            "repos": [_check_dict(home, c) for c in checks]}


def _result_dict(home: Path, r: S.SyncResult) -> dict:
    return {"name": _name(home, r.path), "path": str(r.path), "outcome": r.outcome.name.lower(),
            "detail": r.detail, "steps": r.steps, "conflicts": r.conflicts}


def run(home: Path, action: str, names: list[str] | None = None, all_repos: bool = False,
        message: str | None = None, on_result=None) -> dict:
    """저장소마다 작업 하나를 한다. 서로 상관없는 저장소는 동시에 한다(core.batch). 결과는 저장소 순서이고,
    창의 작업과 똑같이 작업 기록에 남는다.

    action 은 core.sync.ACTIONS 의 열쇠(sync, pull, commit, push, commit_push).
    on_result(dict) 를 주면 저장소 하나가 끝날 때마다(끝난 순서로) 부른다(명령줄이 바로바로 보여 줄 때).
    """
    needs_message = S.ACTIONS[action][1]
    repos = pick(home, names or [], all_repos)
    if needs_message:
        message = (message or "").strip() or S.new_commit_message()
    shown = (lambda r: on_result(_result_dict(home, r))) if on_result else None
    done = run_many(repos, lambda repo: S.run_action(repo, action, message or ""), on_result=shown)
    results = [_result_dict(home, r) for r in done]
    summary = {o: sum(r["outcome"] == o for r in results) for o in (x.name.lower() for x in S.Outcome)}
    return {"action": action, "message": (message or "(Claude Code 가 저장소마다 씀)") if needs_message else None,
            "summary": summary, "results": results}


# ---------------------------------------------------------------- AI 도구(MCP) 설명

def _repos(what: str) -> dict:
    return {"type": "array", "items": {"type": "string"},
            "description": f"{what}. 홈 폴더 기준 이름(list 의 name, 예: hossam-blog 또는 group/repo)이나 절대 경로"}


_ALL = {"type": "boolean", "description": "true 면 홈 폴더의 모든 저장소. repos 와 함께 주지 않음"}
_MESSAGE = {"type": "string", "description": "커밋 메시지. 빼면 auto commit <날짜 시각> (<컴퓨터 이름>). "
            "환경설정에서 「Claude Code로 커밋 메시지 쓰기」를 켰고 claude 가 설치되어 있으면 Claude Code 가 씀"}


def _tool(name: str, description: str, props: dict, read_only: bool = False) -> dict:
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": props, "additionalProperties": False},
        "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": read_only,
                        "openWorldHint": not read_only or name == "status"},
    }


_AFTER = ("서로 상관없는 저장소는 동시에 하고(같은 저장소의 워크트리·같은 원격·서브모듈로 얽힌 저장소는 차례로), "
          "결과는 저장소 순서로 돌려줌. 다른 곳(Hossam Repo Sync 창 등)에서 작업 중인 저장소는 기다리지 않고 건너뜀(skipped). "
          "충돌이 나면 그 저장소는 병합 중으로 멈춰 두고 conflict 를 돌려줌. 충돌은 이 도구로 풀지 않고 사용자에게 창에서 풀도록 알림. "
          "상위 저장소는 받았으나 서브모듈 일부를 받지 못하면(서브모듈의 커밋 안 된 변경과 겹침, 받지 않은 서브모듈 폴더에 남은 파일 등) "
          "그 서브모듈은 손대지 않고 partial 을 돌려주며 동기화는 커밋·push 하지 않음. 받지 않은 서브모듈 폴더에 OS 부산물(.DS_Store, Thumbs.db, desktop.ini)과 "
          "빈 폴더만 있으면 그것만 지우고 받으며 detail 에 적음. detail 을 사용자에게 그대로 전함")

TOOLS = {t["name"]: t for t in (
    _tool("list", "홈 폴더 아래의 git 저장소 이름과 경로를 봄. 저장소 이름을 모를 때 먼저 씀. 아무것도 바꾸지 않음", {},
          read_only=True),
    _tool("status", "저장소마다 올릴 것(커밋 안 된 변경, 올리지 않은 커밋)과 받을 것(원격에만 있는 커밋)이 있는지 봄. "
          "사용자가 저장소 상태·동기화 필요 여부를 물을 때, 그리고 작업 도구를 쓰기 전에 씀. "
          "state: clean(최신), pending(할 일 있음), skip(병합 중·충돌·분리된 HEAD·추적 브랜치 없음·비밀 파일로 동기화가 건너뜀), "
          "unknown(상태나 원격 확인 실패). 서브모듈의 할 일(받지 않음, 받을·올릴 커밋, 커밋 안 된 변경, 포인터 바뀜)도 pending 으로 보고 "
          "submodules 에 서브모듈마다 한 줄로 적음. "
          f"ignored_tracked 에는 이미 추적 중이라 무시 규칙(.gitignore 등)이 듣지 않는 파일을 {_IGNORED_LIMIT}개까지, ignored_tracked_count 에 "
          "그 수를 적음. 이런 파일은 바뀔 때마다 커밋되므로, 있으면 사용자에게 알리고 Hossam Repo Sync 창의 「추적 그만하기」로 "
          "정리하도록 안내함. "
          "파일과 커밋은 바꾸지 않음. fetch 가 true 면 원격 추적 정보(origin/*)만 새로 받음(서브모듈 포함)",
          {"repos": _repos("볼 저장소. 빼면 전부"),
           "fetch": {"type": "boolean", "description": "원격을 먼저 확인(git fetch)함. 기본 true. false 면 마지막으로 확인한 원격 기준"}},
          read_only=True),
    _tool("sync", "동기화: pull → 커밋 안 된 변경을 모두 커밋(git add -A) → push. 사용자가 저장소를 동기화·맞추기·올리고 받기를 시킬 때 씀. "
          "서브모듈이 있으면 서브모듈도 받아 원격 가지의 최신으로 올리고, 서브모듈 안의 변경은 서브모듈 저장소에 커밋·push 한 뒤 "
          "상위 저장소의 포인터를 커밋·push 함. "
          "커밋과 push 는 원격에 남아 되돌리기 어려움. 비밀 파일(.env, *.pem 등)로 보이는 새 파일이 있으면 그 저장소는 커밋하지 않고 건너뜀. "
          + _AFTER, {"repos": _repos("동기화할 저장소"), "all": _ALL, "message": _MESSAGE}),
    _tool("pull", "원격 변경만 받아 병합함(fetch 뒤 merge). 서브모듈도 받아(비어 있으면 채움) 원격 가지의 최신으로 올림. "
          "커밋 안 된 변경은 건드리지 않고, 겹쳐서 병합이 안 되면 실패(서브모듈이면 partial)로 알림. "
          "사용자가 받기·내려받기·pull 을 시킬 때 씀. " + _AFTER, {"repos": _repos("받을 저장소"), "all": _ALL}),
    _tool("commit", "커밋 안 된 변경을 모두 커밋함(git add -A). 서브모듈 안의 변경은 서브모듈 저장소에 먼저 커밋함. pull·push 는 하지 않음. 로컬에만 남고 push 전까지는 원격에 영향 없음. "
          "비밀 파일로 보이는 새 파일이 있으면 건너뜀", {"repos": _repos("커밋할 저장소"), "all": _ALL, "message": _MESSAGE}),
    _tool("push", "이미 만든 커밋만 push 함. 서브모듈에 올릴 커밋이 있으면 서브모듈을 먼저 push 함. "
          "커밋 안 된 변경은 올리지 않음. 추적 브랜치가 없는 저장소는 건너뜀. "
          "강제 push 는 하지 않으므로 원격이 앞서 있으면 실패하고, 그때는 pull 이나 sync 를 먼저 함. 원격에 올라간 커밋은 되돌리기 어려움",
          {"repos": _repos("올릴 저장소"), "all": _ALL}),
    _tool("commit_push", "커밋 안 된 변경을 모두 커밋하고 push 함. 서브모듈은 sync 처럼 먼저 커밋·push 함. pull 은 하지 않으므로 원격이 앞서 있으면 push 가 실패함. "
          "보통은 sync 를 씀. 원격에 올라간 커밋은 되돌리기 어려움",
          {"repos": _repos("커밋하고 올릴 저장소"), "all": _ALL, "message": _MESSAGE}),
)}


def call(name: str, args: dict, home: str | Path | None = None) -> dict:
    """도구 하나를 부른다. MCP 와 명령줄이 같은 길을 지난다."""
    if name not in TOOLS:
        raise ToolError(f"없는 명령: {name}")
    props = TOOLS[name]["inputSchema"]["properties"]
    if unknown := args.keys() - props.keys():
        raise ToolError(f"받지 않는 항목: {', '.join(sorted(unknown))}")
    folder = home_folder(home)
    names = args.get("repos") or []
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ToolError("repos 는 글자 목록이어야 함")
    if not isinstance(args.get("message", ""), str):
        raise ToolError("message 는 글자여야 함")
    if name == "list":
        return list_repos(folder)
    if name == "status":
        return status(folder, names, bool(args.get("fetch", True)))
    return run(folder, name, names, bool(args.get("all", False)), args.get("message"))
