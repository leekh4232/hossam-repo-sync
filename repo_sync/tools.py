"""명령줄(cli)과 AI 도구(MCP)가 함께 쓰는 저장소 명령. 결과는 JSON 으로 바꿀 수 있는 dict 다.

화면(GUI)과 같은 core 함수를 부른다. 저장소를 지우거나 강제로 덮어쓰는 동작(강제 push, 변경 버리기,
되돌리기, 충돌 취소)은 일부러 두지 않는다. 그런 일은 창에서 사람이 직접 한다.
"""
from __future__ import annotations

from pathlib import Path

from .core import repos as R
from .core import sync as S
from .core.batch import run_many


class ToolError(Exception):
    """잘못 부름(없는 저장소·그룹, 관리 대상 없음, 빠진 항목). 명령줄 종료 코드 2."""


def load_config(home: str | Path | None = None) -> R.Config:
    """다룰 관리 대상. home 을 주면 예전처럼 그 폴더 하나만 보고, 그룹은 저장된 것을 쓴다."""
    if home:
        path = Path(home).expanduser()
        if not path.is_dir():
            raise ToolError(f"홈 폴더가 없음: {path}")
        config = R.Config.single(path)
        config.groups = R.load().groups
        return config
    config = R.load()
    if not config.roots and not config.repos:
        raise ToolError("관리 대상이 정해지지 않음. 프로그램을 한 번 켜서 고르거나 --home 으로 줌")
    if not any(r.is_dir() for r in config.roots) and not config.repos:
        raise ToolError("관리 폴더가 없음: " + ", ".join(str(r) for r in config.roots))
    return config


def pick(config: R.Config, repos: list[Path], names: list[str], all_repos: bool,
         groups: list[str] | None = None) -> list[Path]:
    """이름(관리 폴더 기준 경로 또는 폴더 이름)·경로·그룹으로 저장소를 고른다. 여러 번 골라도 한 번만 든다."""
    groups = groups or []
    if all_repos:
        if names or groups:
            raise ToolError("저장소 이름·그룹과 전체(--all, all)는 함께 줄 수 없음")
        return repos
    if not names and not groups:
        raise ToolError("작업할 저장소 이름이나 그룹을 주거나 전체(--all, all)를 고름")
    for g in groups:
        if config.group(g) is None:
            raise ToolError(f"없는 그룹: {g}. 있는 그룹: " + (", ".join(x.name for x in config.groups) or "(없음)"))
    out = config.group_repos(groups, repos)
    for n in names:
        key = n.replace("\\", "/").strip("/")
        found = [r for r in repos if config.name(r) == key] or [r for r in repos if r.name == key]
        if not found and Path(n).expanduser().exists():
            target = R.real(n)
            found = [r for r in repos if R.real(r) == target]
        if not found:
            raise ToolError(f"관리 대상에 없는 저장소: {n}")
        if len(found) > 1:
            raise ToolError(f"이름이 같은 저장소가 여럿임: {n} → " + ", ".join(str(r) for r in found))
        if found[0] not in out:
            out.append(found[0])
    return out


def list_repos(config: R.Config) -> dict:
    repos = config.managed()
    return {"roots": [str(r) for r in config.roots],
            "repos": [{"name": config.name(r), "path": str(r), "groups": config.groups_of(r)} for r in repos],
            "groups": [{"name": g.name, "repos": [config.name(r) for r in config.group_repos([g.name], repos)]}
                       for g in config.groups]}


_IGNORED_LIMIT = 20  # 결과가 길어지지 않게 이름은 이만큼만 싣고, 전체 수는 따로 준다


def _check_dict(config: R.Config, c: S.Check) -> dict:
    st = c.status
    return {
        "name": config.name(c.path), "path": str(c.path), "state": c.state, "detail": c.detail,
        "branch": st.branch if st else None, "upstream": st.upstream if st else None,
        "changes": st.change_count if st else 0, "ahead": st.ahead if st else 0, "behind": st.behind if st else 0,
        "conflicts": list(st.conflicted) if st else [], "in_progress": st.in_progress if st else None,
        "submodules": c.submodules,
        "ignored_tracked": st.ignored_tracked[:_IGNORED_LIMIT] if st else [],
        "ignored_tracked_count": len(st.ignored_tracked) if st else 0,
    }


def status(config: R.Config, names: list[str] | None = None, fetch: bool = True,
           groups: list[str] | None = None) -> dict:
    """저장소마다 올릴 것·받을 것이 있는지. 이름·그룹을 주지 않으면 전부."""
    repos = config.managed()
    if names or groups:
        repos = pick(config, repos, names or [], False, groups)
    checks = S.check_all(repos, fetch)
    return {"roots": [str(r) for r in config.roots], "fetched": fetch, "up_to_date": S.nothing_to_sync(checks),
            "repos": [_check_dict(config, c) for c in checks]}


def _result_dict(config: R.Config, r: S.SyncResult) -> dict:
    return {"name": config.name(r.path), "path": str(r.path), "outcome": r.outcome.name.lower(),
            "detail": r.detail, "steps": r.steps, "conflicts": r.conflicts}


def run(config: R.Config, action: str, names: list[str] | None = None, all_repos: bool = False,
        message: str | None = None, on_result=None, groups: list[str] | None = None) -> dict:
    """저장소마다 작업 하나를 한다. 서로 상관없는 저장소는 동시에 한다(core.batch). 결과는 저장소 순서이고,
    창의 작업과 똑같이 작업 기록에 남는다.

    action 은 core.sync.ACTIONS 의 열쇠(sync, pull, commit, push, commit_push).
    on_result(dict) 를 주면 저장소 하나가 끝날 때마다(끝난 순서로) 부른다(명령줄이 바로바로 보여 줄 때).
    """
    needs_message = S.ACTIONS[action][1]
    repos = pick(config, config.managed(), names or [], all_repos, groups)
    if needs_message:
        message = (message or "").strip() or S.new_commit_message()
    shown = (lambda r: on_result(_result_dict(config, r))) if on_result else None
    done = run_many(repos, lambda repo: S.run_action(repo, action, message or ""), on_result=shown)
    results = [_result_dict(config, r) for r in done]
    summary = {o: sum(r["outcome"] == o for r in results) for o in (x.name.lower() for x in S.Outcome)}
    return {"action": action, "message": (message or "(Claude Code 가 저장소마다 씀)") if needs_message else None,
            "summary": summary, "results": results}


# ---------------------------------------------------------------- AI 도구(MCP) 설명

def _repos(what: str) -> dict:
    return {"type": "array", "items": {"type": "string"},
            "description": f"{what}. 관리 폴더 기준 이름(list 의 name, 예: hossam-blog 또는 group/repo)이나 절대 경로"}


_GROUPS = {"type": "array", "items": {"type": "string"},
           "description": "그룹 이름(list 의 groups). 그 그룹들에 든 저장소를 함께 고름. repos 와 같이 줄 수 있고, "
           "여러 그룹에 든 저장소도 한 번만 함"}
_ALL = {"type": "boolean", "description": "true 면 관리 대상의 모든 저장소. repos·groups 와 함께 주지 않음"}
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
    _tool("list", "관리 대상(관리 폴더 아래에서 찾은 저장소와 개별 등록 저장소, 관리 제외 경로는 뺌)의 git 저장소 이름·경로·소속 그룹과 "
          "그룹 목록을 봄. 저장소 이름이나 그룹을 모를 때 먼저 씀. 아무것도 바꾸지 않음", {},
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
          {"repos": _repos("볼 저장소. repos·groups 를 모두 빼면 전부"), "groups": _GROUPS,
           "fetch": {"type": "boolean", "description": "원격을 먼저 확인(git fetch)함. 기본 true. false 면 마지막으로 확인한 원격 기준"}},
          read_only=True),
    _tool("sync", "동기화: pull → 커밋 안 된 변경을 모두 커밋(git add -A) → push. 사용자가 저장소를 동기화·맞추기·올리고 받기를 시킬 때 씀. "
          "서브모듈이 있으면 서브모듈도 받아 원격 가지의 최신으로 올리고, 서브모듈 안의 변경은 서브모듈 저장소에 커밋·push 한 뒤 "
          "상위 저장소의 포인터를 커밋·push 함. "
          "커밋과 push 는 원격에 남아 되돌리기 어려움. 비밀 파일(.env, *.pem 등)로 보이는 새 파일이 있으면 그 저장소는 커밋하지 않고 건너뜀. "
          + _AFTER, {"repos": _repos("동기화할 저장소"), "groups": _GROUPS, "all": _ALL, "message": _MESSAGE}),
    _tool("pull", "원격 변경만 받아 병합함(fetch 뒤 merge). 서브모듈도 받아(비어 있으면 채움) 원격 가지의 최신으로 올림. "
          "커밋 안 된 변경은 건드리지 않고, 겹쳐서 병합이 안 되면 실패(서브모듈이면 partial)로 알림. "
          "사용자가 받기·내려받기·pull 을 시킬 때 씀. " + _AFTER, {"repos": _repos("받을 저장소"), "groups": _GROUPS, "all": _ALL}),
    _tool("commit", "커밋 안 된 변경을 모두 커밋함(git add -A). 서브모듈 안의 변경은 서브모듈 저장소에 먼저 커밋함. pull·push 는 하지 않음. 로컬에만 남고 push 전까지는 원격에 영향 없음. "
          "비밀 파일로 보이는 새 파일이 있으면 건너뜀", {"repos": _repos("커밋할 저장소"), "groups": _GROUPS, "all": _ALL, "message": _MESSAGE}),
    _tool("push", "이미 만든 커밋만 push 함. 서브모듈에 올릴 커밋이 있으면 서브모듈을 먼저 push 함. "
          "커밋 안 된 변경은 올리지 않음. 추적 브랜치가 없는 저장소는 건너뜀. "
          "강제 push 는 하지 않으므로 원격이 앞서 있으면 실패하고, 그때는 pull 이나 sync 를 먼저 함. 원격에 올라간 커밋은 되돌리기 어려움",
          {"repos": _repos("올릴 저장소"), "groups": _GROUPS, "all": _ALL}),
    _tool("commit_push", "커밋 안 된 변경을 모두 커밋하고 push 함. 서브모듈은 sync 처럼 먼저 커밋·push 함. pull 은 하지 않으므로 원격이 앞서 있으면 push 가 실패함. "
          "보통은 sync 를 씀. 원격에 올라간 커밋은 되돌리기 어려움",
          {"repos": _repos("커밋하고 올릴 저장소"), "groups": _GROUPS, "all": _ALL, "message": _MESSAGE}),
)}


def call(name: str, args: dict, home: str | Path | None = None) -> dict:
    """도구 하나를 부른다. MCP 와 명령줄이 같은 길을 지난다."""
    if name not in TOOLS:
        raise ToolError(f"없는 명령: {name}")
    props = TOOLS[name]["inputSchema"]["properties"]
    if unknown := args.keys() - props.keys():
        raise ToolError(f"받지 않는 항목: {', '.join(sorted(unknown))}")
    config = load_config(home)
    names, groups = args.get("repos") or [], args.get("groups") or []
    for key, value in (("repos", names), ("groups", groups)):
        if not isinstance(value, list) or not all(isinstance(n, str) for n in value):
            raise ToolError(f"{key} 는 글자 목록이어야 함")
    if not isinstance(args.get("message", ""), str):
        raise ToolError("message 는 글자여야 함")
    if name == "list":
        return list_repos(config)
    if name == "status":
        return status(config, names, bool(args.get("fetch", True)), groups)
    return run(config, name, names, bool(args.get("all", False)), args.get("message"), groups=groups)
