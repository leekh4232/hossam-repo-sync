"""명령줄(cli)과 AI 도구(MCP)가 함께 쓰는 저장소 명령. 결과는 JSON 으로 바꿀 수 있는 dict 다.

화면(GUI)과 같은 core 함수를 부른다. GitHub 저장소를 지우거나 강제로 덮어쓰는 동작(강제 push, 변경 버리기,
되돌리기, 충돌 취소)은 일부러 두지 않는다. 그런 일은 창에서 사람이 직접 한다. 예외인 이력 초기화(reset_history)와
폴더 삭제(delete_folder, 휴지통으로만)는 confirm 없이는 무엇이 지워지는지만 알려 준다. 등록 해제(unregister)는
관리 대상에서 빼기만 하고 파일은 지우지 않는다.
"""
from __future__ import annotations

from pathlib import Path

from .core import remove
from .core import repos as R
from .core import reset
from .core import ssh
from .core import sync as S
from .core.batch import run_many
from .core.create import clone_repo, name_from_url
from .core.git import GitError
from .core.settings import SettingsError


class ToolError(Exception):
    """잘못 부름(없는 저장소·그룹, 등록한 저장소 없음, 빠진 항목). 명령줄 종료 코드 2."""


def load_config() -> R.Config:
    """다룰 관리 대상(등록한 저장소와 그룹)."""
    config = R.load()
    if not config.repos:
        raise ToolError("등록한 저장소가 없음. 프로그램 창에서 저장소를 등록함")
    return config


def pick(config: R.Config, repos: list[Path], names: list[str], all_repos: bool,
         groups: list[str] | None = None) -> list[Path]:
    """이름(폴더 이름)·경로·그룹으로 저장소를 고른다. 여러 번 골라도 한 번만 든다."""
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
        if (found := _find_one(repos, n)) not in out:
            out.append(found)
    return out


def _find_one(repos: list[Path], n: str) -> Path:
    """이름(폴더 이름)이나 경로로 저장소 하나를 찾는다. 절대 경로는 폴더가 없어진 저장소도 찾는다."""
    found = [r for r in repos if r.name == n]
    p = Path(n).expanduser()
    if not found and (p.is_absolute() or p.exists()):
        target = R.real(p)
        found = [r for r in repos if R.same(R.real(r), target)]
    if not found:
        raise ToolError(f"관리 대상에 없는 저장소: {n}")
    if len(found) > 1:
        raise ToolError(f"이름이 같은 저장소가 여럿임: {n} → " + ", ".join(str(r) for r in found))
    return found[0]


def list_repos(config: R.Config) -> dict:
    repos = config.managed()
    return {"repos": [{"name": r.name, "path": str(r), "groups": config.groups_of(r)} for r in repos],
            "groups": [{"name": g.name, "repos": [r.name for r in config.group_repos([g.name], repos)]}
                       for g in config.groups]}


_IGNORED_LIMIT = 20  # 결과가 길어지지 않게 이름은 이만큼만 싣고, 전체 수는 따로 준다


def _not_found(config: R.Config, all_repos: bool, groups: list[str] | None = None) -> list[str]:
    """전체나 그룹으로 고를 때 폴더가 없거나 git 저장소가 아니어서 빠지는 저장소의 경로."""
    chosen = set(groups or [])
    return [str(r) for r in config.repos
            if not R.has_git(r) and (all_repos or chosen & set(config.groups_of(r)))]


def _check_dict(c: S.Check) -> dict:
    st = c.status
    return {
        "name": c.path.name, "path": str(c.path), "state": c.state, "detail": c.detail,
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
    ssh.load_saved()  # 창에서 지정한 SSH 키로 원격을 확인한다
    checks = S.check_all(repos, fetch)
    return {"fetched": fetch, "up_to_date": S.nothing_to_sync(checks), "repos": [_check_dict(c) for c in checks],
            "not_found": _not_found(config, not names and not groups, groups)}


def _result_dict(r: S.SyncResult) -> dict:
    return {"name": r.path.name, "path": str(r.path), "outcome": r.outcome.name.lower(),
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
    ssh.load_saved()  # 창에서 지정한 SSH 키로 fetch·push 한다
    shown = (lambda r: on_result(_result_dict(r))) if on_result else None
    done = run_many(repos, lambda repo: S.run_action(repo, action, message or ""), on_result=shown)
    return {"action": action, "message": (message or "(Claude Code 가 저장소마다 씀)") if needs_message else None,
            **_results(done), "not_found": _not_found(config, all_repos, groups)}


def _results(done: list[S.SyncResult]) -> dict:
    results = [_result_dict(r) for r in done]
    summary = {o: sum(r["outcome"] == o for r in results) for o in (x.name.lower() for x in S.Outcome)}
    return {"summary": summary, "results": results}


def reset_history(config: R.Config, names: list[str], confirm: bool = False) -> dict:
    """저장소의 커밋 이력을 지우고 지금 파일로 최초 커밋을 만들어 원격까지 덮어쓴다(core.reset).

    confirm 이 참이 아니면 아무것도 바꾸지 않고, 저장소마다 무엇이 지워지는지만 돌려준다.
    """
    repos = pick(config, config.managed(), names, False)
    if not confirm:
        return {"action": "reset_history", "executed": False, "warning": reset.WARNING,
                "targets": [{"name": p.repo.name, "path": str(p.repo), "blocked": p.blocked, "detail": p.lines()}
                            for p in map(reset.inspect, repos)]}
    ssh.load_saved()  # 창에서 지정한 SSH 키로 push 한다
    return {"action": "reset_history", "executed": True, **_results(run_many(repos, reset.reset_history))}


def delete_folder(config: R.Config, names: list[str], confirm: bool = False) -> dict:
    """저장소 하나의 폴더를 휴지통으로 옮기고, 그 저장소와 안에 든 저장소의 등록을 푼다. 창의 「아니요, 폴더만 삭제」와 같다(core.remove).

    confirm 이 참이 아니면 아무것도 바꾸지 않고 무엇이 사라지는지만 돌려준다.
    """
    if len(names) != 1:
        raise ToolError("폴더 삭제는 한 번에 저장소 하나만 함")
    repo = _find_one(config.repos, names[0])
    if not repo.exists():
        raise ToolError(f"폴더가 없음: {repo}. 등록만 풀려면 unregister 를 씀")
    inside = config.inside(repo)
    if not confirm:
        blocked = None if remove.can_delete(repo) else remove.NOT_DELETABLE
        lost = [f"삭제할 수 없음: {blocked}"] if blocked else remove.inspect(repo, inside).local_only()
        return {"action": "delete_folder", "executed": False, "warning": remove.WARNING,
                "targets": [{"name": repo.name, "path": str(repo), "blocked": blocked,
                             "detail": [f"폴더: {repo}", *(lost or ["이 컴퓨터에만 있는 것: 없음"])]}]}
    result = remove.delete_folder(repo, [*inside, *(r for r in config.repos if R.holds(r, repo))])
    if not repo.exists():
        try:
            with R.edit() as saved:
                for r in (repo, *inside):
                    saved.unregister(r)
        except SettingsError as e:
            result = S.SyncResult(repo, S.Outcome.FAILED, f"{result.detail}. 등록은 풀지 못함: {e}")
        else:
            if inside:
                result.detail += f" · 안에 든 저장소의 등록도 풂: {', '.join(map(str, inside))}"
    return {"action": "delete_folder", "executed": True, **_results([result])}


# confirm 없이는 무엇이 지워지는지만 알려 주는 도구
CONFIRMED = {"reset_history": reset_history, "delete_folder": delete_folder}


# ---------------------------------------------------------------- 관리 대상 바꾸기

def _absolute(path: str, what: str) -> Path:
    """AI 도구는 어느 폴더에서 떴는지 모르므로 상대 경로를 받지 않는다. 명령줄은 미리 절대 경로로 바꿔 준다."""
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ToolError(f"{what}는 절대 경로여야 함: {path}")
    return p


def _refusal(p: Path) -> str | None:
    """창의 등록(Config.register)이 받더라도 이 도구로는 등록하지 않는 폴더의 까닭."""
    if any(part.startswith(".") for part in p.parts[1:]):
        return "숨김 폴더(이름이 . 으로 시작) 안이라 등록하지 않음"
    if (p / ".git").is_file():
        return "Git 워크트리·서브모듈(.git 이 파일)이라 등록하지 않음. 저장소의 기본 폴더를 등록함"
    return None


def register(paths: list[str]) -> dict:
    """폴더를 저장소로 등록한다. 창에서 끌어다 놓거나 「저장소 추가」로 고를 때와 같은 Config.register 를 쓴다."""
    if not paths:
        raise ToolError("등록할 폴더 경로를 하나 이상 줌")
    registered, skipped = [], []
    with R.edit() as config:
        for raw in paths:
            p = R.real(_absolute(raw, "경로"))
            reason = (_refusal(p) if p.is_dir() else None) or config.register(p)
            if reason:
                skipped.append({"path": str(p), "reason": reason})
            else:
                registered.append({"name": p.name, "path": str(p)})
    return {"registered": registered, "skipped": skipped}


def unregister(names: list[str]) -> dict:
    """저장소의 등록을 풀고 그룹 소속도 지운다(Config.unregister). 폴더·파일·원격은 건드리지 않는다.

    하나라도 못 찾거나 이름이 겹치면 아무것도 풀지 않는다. 폴더가 없어진 저장소도 경로로 풀 수 있다.
    """
    if not names:
        raise ToolError("등록을 풀 저장소 이름이나 경로를 하나 이상 줌")
    chosen: list[Path] = []
    with R.edit() as config:
        for n in names:
            if (found := _find_one(config.repos, n)) not in chosen:  # 폴더가 없어진 저장소도 고른다
                chosen.append(found)
        done = [{"name": r.name, "path": str(r), "groups": config.groups_of(r)} for r in chosen]
        for r in chosen:
            config.unregister(r)
    return {"unregistered": done, "detail": "관리 대상에서만 뺌. 폴더와 파일, 원격 저장소는 그대로임"}


def clone(url: str, parent: str, name: str = "") -> dict:
    """원격 저장소를 parent 안으로 받고 바로 등록한다. 창의 「저장소 클론」과 같은 clone_repo 와 앱의 SSH 키를 쓴다."""
    url = url.strip()
    home = R.real(_absolute(parent, "parent"))
    if not home.is_dir():
        raise ToolError(f"받을 부모 폴더가 없음: {home}")
    target = home / (name.strip() or name_from_url(url))
    if not target.exists() and (reason := _refusal(target)):  # 이미 있는 폴더는 clone_repo 가 실패로 알린다
        raise ToolError(f"{reason}: {target}")
    R.load()  # 설정을 읽지 못해 등록할 수 없으면 받기 전에 멈춘다
    ssh.load_saved()  # 창에서 지정한 SSH 키. 없으면 시스템 기본값(ssh 설정·ssh-agent)
    try:
        path = clone_repo(home, url, name)
    except GitError as e:
        return {"outcome": "failed", "url": url, "detail": str(e)}
    with R.edit() as config:
        config.add_repo(path)  # 창에서 받은 저장소를 등록할 때와 같다
    return {"outcome": "success", "url": url, "name": path.name, "path": str(path), "registered": True}


# ---------------------------------------------------------------- AI 도구(MCP) 설명

def _repos(what: str) -> dict:
    return {"type": "array", "items": {"type": "string"},
            "description": f"{what}. 저장소 이름(list 의 name, 폴더 이름. 예: hossam-blog)이나 절대 경로"}


_GROUPS = {"type": "array", "items": {"type": "string"},
           "description": "그룹 이름(list 의 groups). 그 그룹들에 든 저장소를 함께 고름. repos 와 같이 줄 수 있고, "
           "여러 그룹에 든 저장소도 한 번만 함"}
_ALL = {"type": "boolean", "description": "true 면 등록한 모든 저장소. repos·groups 와 함께 주지 않음"}
_MESSAGE = {"type": "string", "description": "커밋 메시지. 빼면 auto commit <날짜 시각> (<컴퓨터 이름>). "
            "환경설정에서 「Claude Code로 커밋 메시지 쓰기」를 켰고 claude 가 설치되어 있으면 Claude Code 가 씀"}

_CONFIRM = {"type": "boolean", "description": "true 여야 실행함. 빼거나 false 면 아무것도 바꾸지 않고 지워질 것만 알려 줌"}


def _tool(name: str, description: str, props: dict, read_only: bool = False, required: tuple = (), **hints) -> dict:
    schema = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return {
        "name": name, "description": description, "inputSchema": schema,
        "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": read_only,
                        "openWorldHint": not read_only or name == "status", **hints},
    }


_AFTER = ("서로 상관없는 저장소는 동시에 하고(같은 저장소의 워크트리·같은 원격·서브모듈로 얽힌 저장소는 차례로), "
          "결과는 저장소 순서로 돌려줌. 등록했으나 폴더가 없거나 git 저장소가 아니어서 하지 않은 저장소는 not_found 에 경로로 적음. 다른 곳(Hossam Repo Sync 창 등)에서 작업 중인 저장소는 기다리지 않고 건너뜀(skipped). "
          "충돌이 나면 그 저장소는 병합 중으로 멈춰 두고 conflict 를 돌려줌. 충돌은 이 도구로 풀지 않고 사용자에게 창에서 풀도록 알림. "
          "상위 저장소는 받았으나 서브모듈 일부를 받지 못하면(서브모듈의 커밋 안 된 변경과 겹침, 받지 않은 서브모듈 폴더에 남은 파일 등) "
          "그 서브모듈은 손대지 않고 partial 을 돌려주며 동기화는 커밋·push 하지 않음. 받지 않은 서브모듈 폴더에 OS 부산물(.DS_Store, Thumbs.db, desktop.ini)과 "
          "빈 폴더만 있으면 그것만 지우고 받으며 detail 에 적음. detail 을 사용자에게 그대로 전함")

TOOLS = {t["name"]: t for t in (
    _tool("list", "등록한 git 저장소의 이름·경로·소속 그룹과 그룹 목록을 봄. 저장소 이름이나 그룹을 모를 때 먼저 씀. 아무것도 바꾸지 않음", {},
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
    _tool("register", "로컬 폴더를 관리 대상 저장소로 등록함(창의 「저장소 추가」·끌어다 놓기와 같음). 사용자가 저장소 폴더 등록·추가를 시킬 때 씀. "
          "심볼릭 링크는 실경로로 풀어 저장함. git 저장소의 맨 위 폴더가 아니거나, 이미 등록됐거나, 숨김 폴더(. 으로 시작) 안이거나, "
          "Git 워크트리·서브모듈(.git 이 파일)이면 등록하지 않고 skipped 에 까닭을 적음. 파일과 git 은 바꾸지 않음",
          {"paths": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                     "description": "등록할 저장소 폴더의 절대 경로. 예: /Users/me/workspace/hossam-blog"}},
          required=("paths",), idempotentHint=True, openWorldHint=False),
    _tool("unregister", "저장소를 관리 대상에서 빼고(등록 해제) 그룹 소속도 지움. 폴더와 파일, 원격 저장소는 지우지 않음. "
          "사용자가 저장소를 목록·관리 대상에서 빼라고 할 때 씀. 폴더까지 지우라고 분명히 시켰으면 delete_folder 를 씀. "
          "하나라도 못 찾거나 이름이 겹치면 아무것도 풀지 않음. 폴더가 없어진 저장소도 경로로 풀 수 있음",
          {"repos": _repos("등록을 풀 저장소")}, required=("repos",), idempotentHint=True, openWorldHint=False),
    _tool("clone", "원격 저장소를 parent 폴더 안으로 받고(git clone) 바로 관리 대상에 등록함(창의 「저장소 클론」과 같음). "
          "창에서 지정한 SSH 키가 있으면 그것을 씀. 받을 폴더가 이미 있으면 덮어쓰지 않고 실패함. 비밀번호를 묻지 않으므로 인증이 필요하면 실패함. "
          "큰 저장소는 끝날 때까지 오래 걸릴 수 있음. outcome 이 failed 면 detail 을 사용자에게 그대로 전함",
          {"url": {"type": "string", "minLength": 1, "description": "받을 원격 주소. 예: git@github.com:me/repo.git, https://github.com/me/repo.git"},
           "parent": {"type": "string", "minLength": 1, "description": "받을 부모 폴더의 절대 경로(이미 있어야 함). 예: /Users/me/workspace"},
           "name": {"type": "string", "description": "만들 폴더 이름. 빼면 주소의 저장소 이름(.git 뺌)"}},
          required=("url", "parent")),
    _tool("reset_history", "되돌릴 수 없음. 저장소의 커밋 이력을 모두 지우고(git init) 지금 파일을 담은 최초 커밋 하나로 다시 시작한 뒤, "
          "원래 원격에 다시 연결해 강제 push 로 원격 브랜치의 이력까지 덮어씀. 원격이 없으면 최초 커밋까지만 함. "
          "사용자가 이력 초기화를 분명히 시킨 저장소에만 쓰고, 다른 저장소로 넓히거나 동기화·push 실패를 풀려고 쓰지 않음. "
          "먼저 confirm 없이 불러 폴더·원격 주소·지워질 이력을 사용자에게 보여 주고, 사용자가 확인한 뒤에만 confirm: true 로 다시 부름. "
          "로컬의 다른 브랜치·태그·임시 보관(stash)은 없어지고, 원격의 다른 브랜치·태그·릴리스는 그대로 남음. "
          "다른 컴퓨터의 사본은 동기화되지 않아 다시 클론해야 함. "
          "이전 .git 은 휴지통(쓸 수 없으면 새 .git 안)에 두고 자리를 detail 에 적음. 병합 중·충돌, 연결된 worktree, 숨긴 파일(sparse-checkout 등), "
          "비밀 파일로 보이는 새 파일, 동기화할 것이 남은 서브모듈이 있으면 건너뜀(skipped). 원격에만 있는 커밋이 있거나 push 가 거절되면 "
          "이력을 그대로 두고 failed 를 돌려줌. detail 을 사용자에게 그대로 전함",
          {"repos": {**_repos("이력을 초기화할 저장소"), "minItems": 1},
           "confirm": _CONFIRM},
          required=("repos",), destructiveHint=True),
    _tool("delete_folder", "등록한 저장소 하나의 폴더를 운영체제 휴지통으로 옮기고 등록을 풂(창의 「폴더 삭제」에서 폴더만 지울 때와 같음). "
          "원격(GitHub) 저장소는 지우지 않음. 사용자가 폴더 삭제를 분명히 시킨 저장소에만 쓰고, 다른 저장소로 넓히거나 정리·오류 해결을 위해 스스로 쓰지 않음. "
          "먼저 confirm 없이 불러 폴더 경로와 사라질 것(커밋하지 않은 변경, push 하지 않은 커밋, stash, 연결된 worktree, .env 처럼 Git 이 무시하는 파일·폴더, 서브모듈과 안에 든 다른 저장소의 것)을 빠짐없이 "
          "사용자에게 보여 주고, 사용자가 확인한 뒤에만 confirm: true 로 다시 부름. "
          "폴더 안에 다른 등록 저장소가 있으면 함께 지워지고 그 등록도 풀리므로, detail 에 나온 경로를 꼭 알림. 한 번에 저장소 하나만 받고 그룹·전체는 받지 않음. 이름이 겹치면 거절하므로 절대 경로로 다시 부름. "
          "이 저장소나 안에 든 등록 저장소를 다른 곳(Hossam Repo Sync 창 등)에서 작업 중이거나 워크트리·서브모듈이면 건너뜀(skipped). "
          "휴지통으로 옮기지 못하면 영구 삭제하지 않고 폴더와 등록을 그대로 둔 채 failed 를 돌려줌. detail 을 사용자에게 그대로 전함",
          {"repos": {**_repos("폴더를 지울 저장소. 하나만 줌"), "minItems": 1, "maxItems": 1}, "confirm": _CONFIRM},
          required=("repos",), destructiveHint=True, openWorldHint=False),
)}

# 등록한 저장소가 없어도 쓰는 도구(관리 대상 자체를 바꿈)
_CHANGE_TARGETS = {"register": lambda a: register(a.get("paths") or []),
                   "unregister": lambda a: unregister(a.get("repos") or []),
                   "clone": lambda a: clone(a["url"], a["parent"], a.get("name") or "")}


def call(name: str, args: dict) -> dict:
    """도구 하나를 부른다. MCP 와 명령줄이 같은 길을 지난다."""
    if name not in TOOLS:
        raise ToolError(f"없는 명령: {name}")
    props = TOOLS[name]["inputSchema"]["properties"]
    if unknown := args.keys() - props.keys():
        raise ToolError(f"받지 않는 항목: {', '.join(sorted(unknown))}")
    if missing := [k for k in TOOLS[name]["inputSchema"].get("required", []) if not args.get(k)]:
        raise ToolError(f"빠진 항목: {', '.join(missing)}")
    for key in ("repos", "groups", "paths"):
        value = args.get(key) or []
        if not isinstance(value, list) or not all(isinstance(n, str) for n in value):
            raise ToolError(f"{key} 는 글자 목록이어야 함")
    for key in ("all", "fetch", "confirm"):
        if not isinstance(args.get(key, False), bool):  # "false" 라는 글자는 참으로 읽힌다
            raise ToolError(f"{key} 는 true 나 false 여야 함")
    for key in ("message", "url", "parent", "name"):
        if not isinstance(args.get(key, ""), str):
            raise ToolError(f"{key} 는 글자여야 함")
    if name in _CHANGE_TARGETS:
        return _CHANGE_TARGETS[name](args)
    config = load_config()
    names, groups = args.get("repos") or [], args.get("groups") or []
    if name == "list":
        return list_repos(config)
    if name == "status":
        return status(config, names, args.get("fetch", True), groups)
    if name in CONFIRMED:
        return CONFIRMED[name](config, names, args.get("confirm") is True)
    return run(config, name, names, args.get("all", False), args.get("message"), groups=groups)
