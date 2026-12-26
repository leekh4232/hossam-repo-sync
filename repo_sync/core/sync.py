"""동기화(pull → 커밋 → push)와 충돌 처리.

충돌은 기본으로는 자동으로 풀지 않는다. 병합이 충돌로 멈추면 그 상태로 두고 CONFLICT 를 돌려준다.
환경설정에서 충돌 자동 처리 수준을 올리면 pull 에서 난 충돌을 그 수준까지만 스스로 푼다.
pull 전 HEAD 는 .git 안의 상태 파일에 적어 두어, 앱을 껐다 켜도 되돌릴 수 있다.
"""
from __future__ import annotations

import fnmatch
import json
import os
import platform
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path

from . import claude, journal, lock, schedule, submodule, textfile
from .batch import PARALLEL, run_many
from .git import (LITERAL, TRANSFER_TIMEOUT, GitError, RepoStatus, get_status, git, git_dir, git_run, git_transfer,
                  has_commit, in_progress, is_ancestor, is_binary, on_remote, repo_ssh_command, short_ref,
                  skip_reason)
from .proc import Result, run
from .progress import Transfer, transfer

STATE_FILE = "repo-sync-state.json"

# 자동 커밋(git add -A)에 휩쓸려 올라가면 안 되는 새 파일 이름
_SECRET_PATTERNS = [".env", ".env.*", "credentials.json", "token.json", "*.pem",
                    "id_rsa", "id_ed25519", "*.p12", "*.pfx"]
_SECRET_FOUND = "비밀 파일로 보이는 새 파일이 있어 자동 커밋하지 않음: "
_SECRET_ALLOWED = [".env.example", ".env.sample", ".env.template"]

# 운영체제가 폴더에 저절로 만드는 파일. 받지 않은 서브모듈 폴더에 이것과 빈 폴더만 남았으면 지우고 받는다
_OS_JUNK = {".DS_Store", "Thumbs.db", "desktop.ini"}
_JUNK_STEP = "OS 부산물"  # 부산물을 지운 단계 글에 들어가는 말. pull 결과 글에 그 단계를 옮겨 적을 때 찾는다


class Outcome(Enum):
    SUCCESS = "성공"
    SKIPPED = "건너뜀"
    FAILED = "실패"
    CONFLICT = "충돌"
    PARTIAL = "부분 성공"  # 상위 저장소는 받았으나 서브모듈 일부를 받지 못함


@dataclass
class SyncResult:
    path: Path
    outcome: Outcome
    detail: str = ""
    steps: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)


def machine_name() -> str:
    if sys.platform == "darwin":
        r = run(["scutil", "--get", "ComputerName"], timeout=5)
        if r.ok and r.text.strip():
            return r.text.strip()
    name = os.environ.get("COMPUTERNAME") or platform.node() or "unknown"
    return name.removesuffix(".local")


def default_commit_message(now: datetime | None = None) -> str:
    now = now or datetime.now()
    return f"auto commit {now:%Y-%m-%d %H:%M} ({machine_name()})"


def new_commit_message() -> str:
    """메시지를 따로 주지 않은 커밋에 넘길 값.

    Claude Code 로 쓰기를 켰고 claude 가 있으면 빈 글자를 돌려준다. 빈 메시지는 commit_all 이 커밋할 때
    Claude Code 에게 받고, 받지 못하면 기본 메시지로 채운다.
    """
    return "" if claude.enabled() else default_commit_message()


# ---------------------------------------------------------------- 상태 파일

def _state_path(repo: Path | str) -> Path:
    return git_dir(repo) / STATE_FILE


def load_state(repo: Path | str) -> dict | None:
    try:
        return json.loads(_state_path(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_state(repo: Path | str, state: dict) -> None:
    _state_path(repo).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _clear_state(repo: Path | str) -> None:
    _state_path(repo).unlink(missing_ok=True)


# ---------------------------------------------------------------- 작은 도구

def head_sha(repo: Path | str) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def _count(repo: Path | str, rng: str) -> int:
    return int(git(repo, "rev-list", "--count", rng).strip())


def unmerged_files(repo: Path | str) -> list[str]:
    out = git(repo, "diff", "--name-only", "--diff-filter=U", "-z")
    return [f for f in out.split("\0") if f]


def secret_candidates(new_files: list[str]) -> list[str]:
    """새 파일 중 비밀 파일로 보이는 것."""
    hits = []
    for f in new_files:
        name = f.rsplit("/", 1)[-1]
        if name in _SECRET_ALLOWED:
            continue
        if any(fnmatch.fnmatch(name, p) for p in _SECRET_PATTERNS):
            hits.append(f)
    return hits


def stale_submodules(repo: Path | str) -> list[str]:
    """저장소에 기록된 커밋보다 뒤처졌거나, 그 커밋을 아직 받지 않아 견줄 수 없는 서브모듈 폴더.

    그대로 git add -A 하면 포인터를 과거로 되돌리는 커밋이 만들어진다.
    """
    stale = []
    for line in git(repo, "ls-files", "-s", "-z").split("\0"):
        if not line.startswith("160000 "):
            continue
        meta, path = line.split("\t", 1)
        recorded = meta.split()[1]
        sub = Path(repo) / path
        if not (sub / ".git").exists():
            continue
        r = git_run(sub, "rev-parse", "HEAD")
        if not r.ok or r.text.strip() == recorded:
            continue
        if not has_commit(sub, recorded) or is_ancestor(sub, "HEAD", recorded):
            stale.append(path)
    return stale


def commit_all(repo: Path | str, message: str) -> bool:
    """변경을 모두 커밋한다. 커밋할 것이 없었으면 False. message 가 비어 있으면 new_commit_message 를 본다.

    부르는 쪽이 _commit_blocker 로 미리 보지만, 그 뒤에 비밀 파일이 생겼더라도 커밋하지 않게 여기서 한 번 더 막는다.
    """
    st = get_status(repo)
    if st.error:
        raise GitError(st.error)
    if secrets := secret_candidates(st.new_files):
        raise GitError(_SECRET_FOUND + ", ".join(secrets))
    stale = stale_submodules(repo)
    git(repo, "add", "-A")
    if stale:
        git_run(repo, LITERAL, "reset", "-q", "--", *stale)
    if git_run(repo, "diff", "--cached", "--quiet").ok:
        return False
    if not message:
        message = claude.commit_message(repo) or default_commit_message()
    git(repo, "commit", "-q", "-m", message)
    return True


# ---------------------------------------------------------------- 서브모듈
#
# 받을 때: 상위 저장소를 병합한 뒤 서브모듈마다 받지 않았으면 받고(submodule update --init), fetch 하고,
#   분리된 HEAD 이면 따라갈 가지에 올리고, 상위 저장소가 가리키는 커밋과 원격 가지의 최신 커밋을 병합한다.
#   그래서 서브모듈은 늘 가지 위에 있고 원격의 최신을 담는다. 포인터가 바뀌면 상위 저장소의 변경이 된다.
#   서브모듈 하나를 받지 못하면(커밋 안 된 변경과 겹침, 받지 않은 폴더에 남은 파일 등) 그 서브모듈은 손대지 않고
#   나머지를 이어 받은 뒤 결과를 부분 성공으로 알린다. 동기화는 그때 커밋·push 하지 않는다.
#   fetch 는 --no-recurse-submodules 로 한다. submodule.recurse 설정이 켜져 있으면 git 이 서브모듈까지 받으려다
#   받지 않은 서브모듈 폴더에 파일이 남아 있을 때 fetch 전체를 실패로 끝내기 때문이다. 서브모듈은 여기서 하나씩 받는다.
# 올릴 때: 안쪽 서브모듈부터 변경을 커밋하고 올릴 커밋을 push 한 뒤에 상위 저장소를 커밋·push 한다.
#   서브모듈 push 가 실패하면 상위 저장소는 커밋·push 하지 않는다. 가리키는 서브모듈 커밋이 원격에 없어도 push 하지 않는다.


def sub_name(top: Path, folder: Path) -> str:
    """맨 위 저장소 기준의 서브모듈 경로. 결과 글과 충돌 파일 이름에 쓴다."""
    return folder.relative_to(top).as_posix()


def submodule_blocker(top: Path, repo: Path, secrets: bool) -> SyncResult | None:
    """서브모듈 때문에 작업을 시작하지 않을 까닭. 없으면 None. 안쪽 서브모듈까지 본다.

    병합 충돌로 멈춘 서브모듈이 있으면 CONFLICT, 그 밖의 진행 중 작업·충돌 파일·비밀 파일(secrets 가 참일 때)은 SKIPPED.
    """
    for sub in submodule.listing(repo):
        if not sub.initialized:
            continue
        name = sub_name(top, sub.dir)
        st = get_status(sub.dir)
        if st.error:
            return SyncResult(top, Outcome.FAILED, f"서브모듈 {name}: {st.error}")
        if st.in_progress == "merge":
            files = unmerged_files(sub.dir)
            return SyncResult(top, Outcome.CONFLICT, f"서브모듈 {name}: 충돌 파일 {len(files)}개", [],
                              [f"{name}/{f}" for f in files])
        if st.in_progress or st.conflicted:
            return SyncResult(top, Outcome.SKIPPED, f"서브모듈 {name}: {skip_reason(st)}")
        found = secret_candidates(st.new_files) if secrets else []
        if found:
            return SyncResult(top, Outcome.SKIPPED,
                              f"서브모듈 {name}: {_SECRET_FOUND}" + ", ".join(found))
        stopped = submodule_blocker(top, sub.dir, secrets)
        if stopped:
            return stopped
    return None


def _commit_blocker(repo: Path, st: RepoStatus) -> SyncResult | None:
    """자동 커밋을 시작하지 않을 까닭(비밀 파일, 서브모듈의 비밀 파일·진행 중 작업). 없으면 None."""
    if secrets := secret_candidates(st.new_files):
        return SyncResult(repo, Outcome.SKIPPED, _SECRET_FOUND + ", ".join(secrets))
    return submodule_blocker(repo, repo, secrets=True)


def _from_submodule(top: Path, name: str, r: SyncResult, steps: list[str]) -> SyncResult:
    """서브모듈에서 멈춘 결과를 맨 위 저장소의 결과로 바꾼다."""
    return SyncResult(top, r.outcome, f"서브모듈 {name}: {r.detail}", steps, [f"{name}/{c}" for c in r.conflicts])


def _pull_submodules(top: Path, repo: Path, message: str | None, steps: list[str],
                     t: Transfer) -> SyncResult | None:
    """repo 의 서브모듈을 받고 원격 가지의 최신으로 올린다. 안쪽 서브모듈까지 차례로. 문제없이 끝나면 None.

    충돌이 나면 바로 멈추고 CONFLICT 를 돌려준다. 그 밖의 문제는 그 서브모듈(과 안쪽)만 두고 나머지를 이어 받은 뒤
    문제를 모은 FAILED 를 돌려준다.
    """
    problems = []
    for sub in submodule.listing(repo):
        name = sub_name(top, sub.dir)
        stopped = (_init_submodule(top, repo, sub, name, steps)
                   or _pull_submodule(top, repo, sub, name, message, steps, t)
                   or _pull_submodules(top, sub.dir, message, steps, t))
        if stopped and stopped.outcome is Outcome.CONFLICT:
            return stopped
        if stopped:
            problems.append(stopped.detail)
    return SyncResult(top, Outcome.FAILED, "; ".join(problems), steps) if problems else None


def _init_submodule(top: Path, parent: Path, sub: submodule.Submodule, name: str,
                    steps: list[str]) -> SyncResult | None:
    """받지 않은 서브모듈을 받는다. 폴더에 파일이 남아 있으면 git 이 받지 못한다.

    남은 것이 OS 부산물(_OS_JUNK)과 빈 폴더뿐이면 그것만 지우고 받는다. 다른 파일이 하나라도 있으면 아무것도 지우지 않고 알린다.
    """
    if sub.initialized:
        return None
    junk = _clear_os_junk(sub.dir)
    if junk:
        steps.append(f"서브모듈 {name} 폴더의 {_JUNK_STEP} {junk}개 지움")
    left = _leftovers(sub.dir)
    if left:
        shown = ", ".join(left[:3]) + (f" 외 {len(left) - 3}개" if len(left) > 3 else "")
        return SyncResult(top, Outcome.FAILED,
                          f"서브모듈 {name}: 받지 않은 폴더에 파일이 남아 있어 받지 않음({shown}). "
                          "지우지 않았으니 직접 정리한 뒤 다시 하세요", steps)
    args = (LITERAL, "submodule", "update", "--init", "--", sub.path)
    r = git_run(parent, *args, timeout=TRANSFER_TIMEOUT)
    if not r.ok and (key := repo_ssh_command(parent)):  # 상위 저장소에만 지정한 키로 한 번 더. git 은 이것을 서브모듈에 쓰지 않는다
        again = git_run(parent, *args, timeout=TRANSFER_TIMEOUT, env={"GIT_SSH_COMMAND": key})
        if again.ok:
            git(sub.dir, "config", "core.sshCommand", key)  # 다음에 받고 올릴 때도 쓰게
            r = again
    if not r.ok:
        return SyncResult(top, Outcome.FAILED, f"서브모듈 {name} 받기 실패: {r.message}", steps)
    steps.append(f"서브모듈 {name} 받기")
    return None


def _clear_os_junk(folder: Path) -> int:
    """폴더에 OS 부산물과 빈 폴더만 있으면 모두 지우고 지운 파일 수를 돌려준다. 다른 파일이 있으면 아무것도 지우지 않고 0."""
    if not folder.is_dir():
        return 0
    entries = list(folder.rglob("*"))
    files = [p for p in entries if p.is_symlink() or not p.is_dir()]  # 바로가기(심볼릭 링크)는 부산물이 아니다
    if not entries or any(p.name not in _OS_JUNK for p in files):
        return 0
    try:
        for f in files:
            f.unlink()
        for d in sorted((p for p in entries if p not in files), key=lambda p: len(p.parts), reverse=True):
            d.rmdir()  # 안쪽부터. 그사이 새 파일이 생겨 비어 있지 않으면 멈추고, 남은 것은 _leftovers 가 알린다
    except OSError:
        pass
    return len(files)


def _junk_notes(steps: list[str]) -> str:
    """OS 부산물을 지운 단계를 결과 글 끝에 붙일 꼴로. 없으면 빈 글."""
    return "".join(f" ({s})" for s in steps if _JUNK_STEP in s)


def _leftovers(folder: Path) -> list[str]:
    """폴더 안에 남은 파일(숨김 파일 포함, 폴더 기준 경로). 파일 없이 빈 폴더만 있으면 그 폴더 이름."""
    if not folder.is_dir():
        return []
    files = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if not p.is_dir())
    return files or sorted(p.name for p in folder.iterdir())


def _pull_submodule(top: Path, parent: Path, sub: submodule.Submodule, name: str, message: str | None,
                    steps: list[str], t: Transfer) -> SyncResult | None:
    """받아 둔 서브모듈 하나를 fetch 하고, 가지에 올리고, 기록된 커밋과 원격 최신을 병합한다."""
    r = git_transfer(t, sub.dir, "fetch", "--no-recurse-submodules")
    if not r.ok:
        return SyncResult(top, Outcome.FAILED, f"서브모듈 {name} fetch 실패: {r.message}", steps)
    st = get_status(sub.dir)
    if st.error:
        return SyncResult(top, Outcome.FAILED, f"서브모듈 {name}: {st.error}", steps)
    before = head_sha(sub.dir)
    keep = [sub.recorded]  # 병합 뒤에도 담고 있어야 할 커밋
    if st.branch is None:
        branch, err = submodule.attach_target(sub, parent, learn=True)
        if err:
            return SyncResult(top, Outcome.FAILED, f"서브모듈 {name} 가지 연결 실패: {err}", steps)
        steps.append(f"서브모듈 {name} 가지({branch}) 연결")
        keep.insert(0, before)  # 원래 있던 가지가 뒤처져 있었어도 보던 커밋을 잃지 않게
        st = get_status(sub.dir)
    if st.upstream is None:
        return None  # 원격 가지를 추적하지 않는 가지: 어디서 받을지 모르므로 건드리지 않는다
    if not has_commit(sub.dir, sub.recorded):
        return SyncResult(top, Outcome.FAILED,
                          f"서브모듈 {name}: 상위 저장소가 가리키는 커밋({sub.recorded[:7]})이 서브모듈 원격에 없음", steps)
    sub_steps: list[str] = []
    for target in keep:
        if not git_run(sub.dir, "merge-base", "--is-ancestor", target, "HEAD").ok:
            stopped = _pull(sub.dir, message, sub_steps, t, target)
            if stopped:
                return _from_submodule(top, name, stopped, steps)
    if _count(sub.dir, "HEAD..@{u}") > 0:
        stopped = _pull(sub.dir, message, sub_steps, t)
        if stopped:
            return _from_submodule(top, name, stopped, steps)
    if head_sha(sub.dir) != before:
        steps.extend(f"서브모듈 {name} {s}" for s in dict.fromkeys(sub_steps))
    return None


def _commit_submodules(top: Path, repo: Path, message: str | None, push: bool,
                       steps: list[str]) -> SyncResult | None:
    """repo 의 서브모듈에서 커밋 안 된 변경을 커밋(message 가 있을 때)하고, push 가 참이면 올릴 커밋을 push 한다.

    안쪽 서브모듈부터 한다. 문제없이 끝나면 None. 올릴 것이 없는 서브모듈은 push 하지 않는다.
    """
    for sub in submodule.listing(repo):
        if not sub.initialized:
            continue
        stopped = _commit_submodules(top, sub.dir, message, push, steps)
        if stopped:
            return stopped
        name = sub_name(top, sub.dir)
        st = get_status(sub.dir)
        if st.error:
            return SyncResult(top, Outcome.FAILED, f"서브모듈 {name}: {st.error}", steps)
        if not is_ancestor(sub.dir, sub.recorded, "HEAD"):
            if push and message is not None and not is_ancestor(sub.dir, "HEAD", sub.recorded):
                return SyncResult(top, Outcome.FAILED, f"서브모듈 {name}: 상위 저장소가 가리키는 커밋과 갈라져 있어 올리지 않음. "
                                  "먼저 pull 이나 동기화로 맞추세요. 상위 저장소는 커밋·push 하지 않음", steps)
            if push or not has_commit(sub.dir, sub.recorded) or is_ancestor(sub.dir, "HEAD", sub.recorded):
                continue  # 가리키는 커밋보다 뒤처짐: 받기(pull·동기화)에서 맞춘다. 포인터도 commit_all 이 되돌리지 않는다
        commit = message is not None and st.dirty
        if st.branch is None:
            if not commit and (not push or on_remote(sub.dir)):
                continue  # 원격에 있는 커밋을 보고만 있다. 할 일 없음
            _branch, err = submodule.attach_target(sub, repo)
            if err:
                return SyncResult(top, Outcome.FAILED, f"서브모듈 {name} 가지 연결 실패: {err}", steps)
            st = get_status(sub.dir)
        if push and st.upstream is None:
            if not commit and on_remote(sub.dir):
                continue
            return SyncResult(top, Outcome.FAILED,
                              f"서브모듈 {name}: 원격 가지를 추적하지 않아 올릴 수 없음. 상위 저장소는 커밋·push 하지 않음", steps)
        if commit and commit_all(sub.dir, message):
            steps.append(f"서브모듈 {name} 커밋")
        if push and _count(sub.dir, "@{u}..HEAD") > 0:
            stopped = _pointer_blocker(top, sub.dir, steps)
            if stopped:
                return stopped
            with transfer(f"{top.name}/{name}", "Push") as t:
                r = git_transfer(t, sub.dir, "push")
            if not r.ok:
                return SyncResult(top, Outcome.FAILED,
                                  f"서브모듈 {name} push 실패: {_push_error(sub.dir, r)} (상위 저장소는 커밋·push 하지 않음)", steps)
            steps.append(f"서브모듈 {name} push")
    return None


def _gitlinks(repo: Path, ref: str) -> set[tuple[str, str]]:
    """그 커밋에 기록된 서브모듈의 (경로, 가리키는 커밋). ref 가 없으면 빈 집합."""
    out = set()
    for line in git_run(repo, "ls-tree", "-r", "-z", ref).text.split("\0"):
        if line.startswith("160000 "):
            meta, path = line.split("\t", 1)
            out.add((path, meta.split()[2]))
    return out


def _pointer_blocker(top: Path, repo: Path, steps: list[str]) -> SyncResult | None:
    """push 할 repo 가 새로 가리키는 서브모듈 커밋이 원격에 없으면 FAILED. 그대로 올리면 다른 컴퓨터가 받지 못한다.

    이 컴퓨터에 없는 커밋은 판단할 수 없어 막지 않는다.
    """
    missing = []
    for path, sha in sorted(_gitlinks(repo, "HEAD") - _gitlinks(repo, "@{u}")):
        sub = repo / path
        if ((sub / ".git").exists() and has_commit(sub, sha)
                and not on_remote(sub, sha)):
            missing.append(f"{sub_name(top, sub)}({sha[:7]})")
    if not missing:
        return None
    return SyncResult(top, Outcome.FAILED, f"서브모듈 {', '.join(missing)}: 가리키는 커밋이 서브모듈 원격에 없어 "
                      "상위 저장소를 push 하지 않음. 서브모듈의 커밋을 먼저 push 하세요", steps)


def _merging(repo: Path) -> Path | None:
    if in_progress(repo) == "merge":
        return repo
    for sub in submodule.listing(repo):
        found = _merging(sub.dir) if sub.initialized else None
        if found:
            return found
    return None


def conflict_repo(repo: Path | str) -> Path:
    """충돌을 풀 저장소. repo 가 병합 중이 아니고 서브모듈 하나가 병합 충돌로 멈춰 있으면 그 서브모듈 폴더."""
    return _merging(Path(repo)) or Path(repo)


# ---------------------------------------------------------------- pull

def _merge_upstream(repo: Path | str, t: Transfer, target: str | None = None) -> tuple[str, str]:
    """추적 브랜치(target 을 주면 그 커밋)를 병합한다. ('ok' | 'conflict' | 'refused', 메시지)"""
    # 충돌 표시에 @{u} 대신 origin/main 같은 이름이 찍히도록 이름을 풀어서 넘긴다
    target = target or git(repo, "rev-parse", "--abbrev-ref", "@{u}").strip()
    r = git_transfer(t, repo, "merge", "--no-edit", target)
    if r.ok:
        return "ok", ""
    if in_progress(repo) == "merge":
        return "conflict", r.message
    return "refused", r.message  # 커밋 안 된 변경과 겹쳐 git 이 병합을 시작하지 않음


def merge_branch(repo: Path | str, name: str, remote: bool = False) -> SyncResult:
    """다른 브랜치를 지금 브랜치로 병합한다. 충돌하면 pull 충돌과 같은 방식으로 멈춰 둔다."""
    repo = Path(repo)
    try:
        st = get_status(repo)
        if st.error:
            return SyncResult(repo, Outcome.FAILED, st.error)
        if st.in_progress or st.conflicted:
            return SyncResult(repo, Outcome.SKIPPED, skip_reason(st))
        state = {"pre_head": head_sha(repo), "auto_commit": False, "files": [], "choices": {}}
        # 이름이 같은 태그가 있으면 git 은 태그를 병합한다
        r = git_run(repo, "merge", "--no-edit", short_ref(repo, f"refs/{'remotes' if remote else 'heads'}/{name}"))
        if r.ok:
            done = "이미 병합되어 있음" if head_sha(repo) == state["pre_head"] else f"{name} 병합 완료"
            return SyncResult(repo, Outcome.SUCCESS, done)
        if in_progress(repo) == "merge":
            state["files"] = unmerged_files(repo)
            _save_state(repo, state)
            return SyncResult(repo, Outcome.CONFLICT, f"충돌 파일 {len(state['files'])}개", [], state["files"])
        return SyncResult(repo, Outcome.FAILED, f"병합 실패: {r.message}")
    except GitError as e:
        return SyncResult(repo, Outcome.FAILED, str(e))


def _pull(repo: Path, message: str | None, steps: list[str], t: Transfer,
          target: str | None = None) -> SyncResult | None:
    """fetch 가 끝난 저장소에 원격 변경(target 을 주면 그 커밋)을 병합한다. 문제없이 끝나면 None.

    message 가 있으면, 커밋 안 된 변경이 원격 변경과 겹쳐 병합이 거부될 때
    그 변경을 먼저 커밋한 뒤 다시 병합한다.
    """
    state = {"pre_head": head_sha(repo), "auto_commit": False, "files": [], "choices": {}}
    kind, msg = _merge_upstream(repo, t, target)
    if kind == "refused" and message is not None and commit_all(repo, message):
        state["auto_commit"] = True
        steps.append("커밋")
        kind, msg = _merge_upstream(repo, t, target)
    if kind == "ok":
        steps.append("pull")
        return None
    if kind == "conflict":
        state["files"] = unmerged_files(repo)
        _save_state(repo, state)
        a = schedule.load()
        solved = auto_resolve(repo, a.conflict_auto, a.conflict_prefer) if a.conflict_auto != "off" else []
        left = unmerged_files(repo)
        if solved and not left:
            git(repo, "commit", "-q", "--no-edit")
            _clear_state(repo)
            steps.append(f"pull(충돌 {len(solved)}개 자동 해결)")
            return None
        detail = f"충돌 파일 {len(left)}개" + (f" (그 밖의 {len(solved)}개는 자동 해결)" if solved else "")
        return SyncResult(repo, Outcome.CONFLICT, detail, steps, left)
    if state["auto_commit"]:
        git(repo, "reset", "--mixed", "-q", state["pre_head"])
        steps.remove("커밋")
    return SyncResult(repo, Outcome.FAILED, f"pull 실패: {msg}", steps)


def _fetch_and_pull(repo: Path, message: str | None, steps: list[str]) -> SyncResult | None:
    """원격 변경을 받아 병합하고 서브모듈도 받아 최신으로 올린다. 문제없이 끝나면 None.

    받기와 병합을 하나의 Pull 진행률로 잇는다. 상위 저장소에 받을 커밋이 없어도 서브모듈은 받는다.
    서브모듈 일부를 받지 못하면 PARTIAL 을 돌려준다(서브모듈 충돌은 CONFLICT).
    """
    with transfer(repo.name, "Pull") as t:
        r = git_transfer(t, repo, "fetch", "--no-recurse-submodules")
        if not r.ok:
            return SyncResult(repo, Outcome.FAILED, f"fetch 실패: {r.message}")
        if _count(repo, "HEAD..@{u}") > 0:
            stopped = _pull(repo, message, steps, t)
            if stopped:
                return stopped
        stopped = _pull_submodules(repo, repo, message, steps, t)
    if stopped is None or stopped.outcome is Outcome.CONFLICT:
        return stopped
    tail = ". 커밋·push 는 하지 않음" if message is not None else ""
    return SyncResult(repo, Outcome.PARTIAL,
                      f"상위 저장소는 받았으나 서브모듈은 다 받지 못함 — {stopped.detail}{tail}{_junk_notes(steps)}",
                      steps)


def _push_error(repo: Path, r: Result) -> str:
    """push 가 실패한 까닭. git 은 추적하는 원격 가지의 이름이 다르면 기본 설정에서 올리지 않는데, 그때 할 일을 알린다."""
    def config(key: str) -> str:
        return git_run(repo, "config", "--get", key).text.strip()
    branch = git_run(repo, "symbolic-ref", "-q", "HEAD").text.strip().removeprefix("refs/heads/")
    remote, target = config(f"branch.{branch}.remote"), config(f"branch.{branch}.merge").removeprefix("refs/heads/")
    if not target or target == branch or config("push.default") not in ("", "simple"):
        return r.message
    return (f"이 컴퓨터의 가지({branch})와 추적하는 원격 가지({remote}/{target})의 이름이 달라 git 이 올리지 않음. "
            f"{target} 가지에 올리려면 이 저장소에서 「git config push.default upstream」을, "
            f"{branch} 가지를 원격에 새로 만들려면 「git push -u {remote} {branch}」를 터미널에서 한 번 실행한 뒤 다시 하세요")


def _commit_and_push(repo: Path, message: str | None, steps: list[str]) -> SyncResult:
    # 받기나 충돌 해결에 걸린 동안 비밀 파일이 생기거나 무시 규칙에서 빠졌을 수 있어, 커밋하기 바로 전에 본다
    stopped = _commit_blocker(repo, get_status(repo)) if message is not None else None
    if stopped:
        if steps:
            stopped.detail = f"{' → '.join(steps)} 까지 하고 멈춤. {stopped.detail}"
            stopped.steps = steps
        return stopped
    # 서브모듈을 먼저 올린다. 상위 저장소가 원격에 없는 서브모듈 커밋을 가리키지 않게
    stopped = _commit_submodules(repo, repo, message, True, steps)
    if stopped:
        return stopped
    if message is not None and commit_all(repo, message):
        steps.append("커밋")
    if _count(repo, "@{u}..HEAD") > 0:
        stopped = _pointer_blocker(repo, repo, steps)
        if stopped:
            return stopped
        with transfer(repo.name, "Push") as t:
            r = git_transfer(t, repo, "push")
        if not r.ok:
            return SyncResult(repo, Outcome.FAILED, f"push 실패: {_push_error(repo, r)}", steps)
        steps.append("push")
    return SyncResult(repo, Outcome.SUCCESS, " → ".join(steps) or "변경 없음", steps)


def sync_repo(repo: Path | str, message: str) -> SyncResult:
    """저장소 하나를 pull → 커밋 → push 한다."""
    repo = Path(repo)
    steps: list[str] = []
    try:
        st = get_status(repo)
        if st.error:
            return SyncResult(repo, Outcome.FAILED, st.error)
        reason = skip_reason(st)
        if reason:
            return SyncResult(repo, Outcome.SKIPPED, reason)
        stopped = _commit_blocker(repo, st) or _fetch_and_pull(repo, message, steps)
        if stopped:
            return stopped
        return _commit_and_push(repo, message, steps)
    except GitError as e:
        return SyncResult(repo, Outcome.FAILED, str(e), steps)


def pull_repo(repo: Path | str) -> SyncResult:
    """pull 만 한다. 커밋 안 된 변경은 건드리지 않는다."""
    repo = Path(repo)
    steps: list[str] = []
    try:
        st = get_status(repo)
        if st.error:
            return SyncResult(repo, Outcome.FAILED, st.error)
        reason = skip_reason(st)
        if reason:
            return SyncResult(repo, Outcome.SKIPPED, reason)
        stopped = submodule_blocker(repo, repo, secrets=False) or _fetch_and_pull(repo, None, steps)
        if stopped:
            return stopped
        done = "pull 완료" if steps else "이미 최신"
        return SyncResult(repo, Outcome.SUCCESS, done + _junk_notes(steps), steps)
    except GitError as e:
        return SyncResult(repo, Outcome.FAILED, str(e), steps)


def push_repo(repo: Path | str) -> SyncResult:
    """push 한다. 추적 브랜치가 없으면 origin 에 같은 이름으로 올리고 추적을 건다."""
    repo = Path(repo)
    steps: list[str] = []
    try:
        with lock.repo_lock(repo):
            st = get_status(repo)
            if st.error:
                return SyncResult(repo, Outcome.FAILED, st.error)
            if st.branch is None:
                return SyncResult(repo, Outcome.SKIPPED, "분리된 HEAD")
            stopped = (submodule_blocker(repo, repo, secrets=False)
                       or _commit_submodules(repo, repo, None, True, steps)
                       or _pointer_blocker(repo, repo, steps))
            if stopped:
                return stopped
            args = [] if st.upstream else ["-u", "origin", f"refs/heads/{st.branch}"]
            with transfer(repo.name, "Push") as t:
                r = git_transfer(t, repo, "push", *args)
    except lock.Busy as e:
        return SyncResult(repo, Outcome.SKIPPED, str(e))
    except GitError as e:
        return SyncResult(repo, Outcome.FAILED, str(e), steps)
    if not r.ok:
        return SyncResult(repo, Outcome.FAILED, f"push 실패: {_push_error(repo, r)}", steps)
    steps.append("push")
    return SyncResult(repo, Outcome.SUCCESS, " → ".join(steps) if len(steps) > 1 else "push 완료", steps)


def commit_repo(repo: Path | str, message: str, push: bool = False) -> SyncResult:
    """변경을 모두 커밋한다. push 가 참이면 이어서 push 한다. pull 은 하지 않는다."""
    repo = Path(repo)
    steps: list[str] = []
    try:
        st = get_status(repo)
        if st.error:
            return SyncResult(repo, Outcome.FAILED, st.error)
        reason = skip_reason(st)
        # 커밋만 할 때는 추적 브랜치가 없어도 된다
        if reason and (push or st.in_progress or st.conflicted or st.branch is None):
            return SyncResult(repo, Outcome.SKIPPED, reason)
        if push:
            return _commit_and_push(repo, message, steps)
        stopped = _commit_blocker(repo, st) or _commit_submodules(repo, repo, message, False, steps)
        if stopped:
            return stopped
        if commit_all(repo, message):
            steps.append("커밋")
        return SyncResult(repo, Outcome.SUCCESS, " → ".join(steps) or "변경 없음", steps)
    except GitError as e:
        return SyncResult(repo, Outcome.FAILED, str(e), steps)


def push_only(repo: Path | str) -> SyncResult:
    """이미 만든 커밋만 push 한다. 일괄 작업용이라 추적 브랜치가 없는 저장소는 건너뛴다."""
    repo = Path(repo)
    try:
        st = get_status(repo)
        if st.error:
            return SyncResult(repo, Outcome.FAILED, st.error)
        reason = skip_reason(st)
        if reason:
            return SyncResult(repo, Outcome.SKIPPED, reason)
        result = submodule_blocker(repo, repo, secrets=False) or _commit_and_push(repo, None, [])
        if result.outcome is Outcome.SUCCESS and not result.steps:
            result.detail = "올릴 커밋 없음"
        return result
    except GitError as e:
        return SyncResult(repo, Outcome.FAILED, str(e))


# 일괄 작업의 종류: (이름, 커밋 메시지가 필요한지)
ACTIONS = {
    "sync": ("동기화 (pull → 커밋 → push)", True),
    "pull": ("Pull 만", False),
    "commit": ("커밋만", True),
    "push": ("Push 만", False),
    "commit_push": ("커밋 + Push", True),
}


def run_action(repo: Path | str, action: str, message: str, auto: bool = False) -> SyncResult:
    """작업 하나를 하고 결과를 작업 기록에 남긴다. auto 는 정기작업이 부른 것.

    다른 곳(창 또는 명령줄)에서 같은 저장소를 작업하는 중이면 기다리지 않고 건너뛴다.
    """
    jobs = {
        "sync": lambda: sync_repo(repo, message),
        "pull": lambda: pull_repo(repo),
        "commit": lambda: commit_repo(repo, message),
        "push": lambda: push_only(repo),
        "commit_push": lambda: commit_repo(repo, message, push=True),
    }
    if action not in jobs:
        raise ValueError(action)
    try:
        with lock.repo_lock(repo):
            result = jobs[action]()
    except lock.Busy as e:
        result = SyncResult(Path(repo), Outcome.SKIPPED, str(e))
    except OSError as e:  # 권한 등으로 접근할 수 없는 저장소 하나가 함께 하던 나머지까지 멈추지 않게 한다
        result = SyncResult(Path(repo), Outcome.FAILED, str(e))
    journal.record(ACTIONS[action][0], result, auto)
    return result


def sync_all(repos: list[Path], progress=None, stop=None, only: set[Path] | None = None) -> list[SyncResult]:
    """저장소들을 동기화한다(정기작업). 커밋 메시지는 기본값(또는 Claude Code)을 쓴다.

    repos 는 관리 대상(또는 때가 된 그룹들의 합집합)이고 한 저장소는 한 번만 든다.
    only 가 있으면 그 안에 든 저장소만 한다(정기작업 전 확인에서 최신이 아니던 저장소).
    서로 상관없는 저장소는 동시에 한다(core.batch).
    progress((끝낸 수, 전체 수, 이제 시작한 저장소)) 로 진행 상황을 알린다. 다 끝나면 저장소 자리는 None.
    stop(threading.Event) 이 켜지면 새 저장소는 시작하지 않고 하던 저장소들까지만 마치고 멈춘다.
    """
    message = new_commit_message()
    repos = [r for r in repos if only is None or r in only]
    finished = 0

    def started(repo: Path) -> None:
        if progress:
            progress((finished, len(repos), repo))

    def ended(_result: SyncResult) -> None:
        nonlocal finished
        finished += 1

    results = run_many(repos, lambda repo: run_action(repo, "sync", message, auto=True), started, ended, stop)
    if progress:
        progress((len(results), len(repos), None))
    return results


def fetch_error(repo: Path | str) -> str:
    """원격을 확인(fetch)한다. 실패한 까닭을 돌려주고, 성공하면 빈 글이다."""
    with transfer(Path(repo).name, "원격 확인") as t:
        r = git_transfer(t, repo, "fetch", "--no-recurse-submodules")
    return "" if r.ok else r.message


def fetch_repo(repo: Path | str) -> bool:
    """원격을 확인(fetch)한다. 실패하면 False."""
    return not fetch_error(repo)


# ---------------------------------------------------------------- 할 일 확인

@dataclass
class Check:
    """동기화(pull → 커밋 → push)로 할 일이 있는지 본 결과.

    state
      clean:   올릴 것도 받을 것도 없음
      pending: 커밋 안 된 변경, 올리지 않은 커밋, 원격에만 있는 커밋 중 하나라도 있음
      skip:    동기화가 어차피 건너뛰는 저장소(병합 중, 충돌, 분리된 HEAD, 추적 브랜치 없음, 비밀 파일).
               서브모듈이 병합 중·충돌·비밀 파일이어도 skip
      unknown: 상태를 읽지 못했거나 원격 확인(fetch)에 실패함. 서브모듈의 원격 확인 실패도 같음. 최신인지 알 수 없음
    submodules 는 할 일이 있는 서브모듈마다 「서브모듈 경로(할 일)」 한 줄. detail 에도 들어간다.
    """
    path: Path
    state: str
    detail: str
    status: RepoStatus | None = None
    submodules: list[str] = field(default_factory=list)


class _FetchFailed(Exception):
    pass


def _own_changes(repo: Path, st: RepoStatus) -> int:
    """저장소 자신의 커밋 안 된 변경 수. 작업 폴더에서만 달라진 서브모듈 포인터는 빼고 센다.

    서브모듈 쪽 변경(안쪽 파일, 바뀌거나 뒤처진 포인터)은 submodule_todo 가 서브모듈마다 따로 센다.
    """
    gitlinks = {sub.path for sub in submodule.listing(repo)}
    unstaged = {c.path for c in st.unstaged} - gitlinks
    return len({c.path for c in st.staged} | unstaged | set(st.conflicted))


def submodule_todo(top: Path, repo: Path, fetch: bool) -> list[str]:
    """동기화가 서브모듈에서 할 일. 안쪽 서브모듈까지. fetch 가 참이면 서브모듈마다 원격을 먼저 확인한다.

    동기화가 하는 일(받기, 원격 최신으로 올리기, 커밋, push, 포인터 커밋)과 같은 기준으로 센다.
    """
    out = []
    for sub in submodule.listing(repo):
        name = sub_name(top, sub.dir)
        if not sub.initialized:
            out.append(f"서브모듈 {name}(받지 않음)")
            continue
        if fetch and not fetch_repo(sub.dir):
            raise _FetchFailed(name)
        st = get_status(sub.dir)
        if st.error:
            raise GitError(f"서브모듈 {name}: {st.error}")
        ahead, behind = st.ahead, st.behind
        if st.branch is None:  # 동기화가 따라갈 가지에 올린 뒤 받을 것·올릴 것
            branch = submodule.target_branch(sub, repo)
            remote = f"refs/remotes/origin/{branch}"
            if branch and git_run(sub.dir, "rev-parse", "-q", "--verify", remote).ok:
                behind = _count(sub.dir, f"HEAD..{remote}")
            ahead = int(git(sub.dir, "rev-list", "--count", "HEAD", "--not", "--remotes").strip())
        parts = []
        if head_sha(sub.dir) != sub.recorded:
            stale = git_run(sub.dir, "merge-base", "--is-ancestor", "HEAD", sub.recorded).ok
            if not stale:
                parts.append("포인터 바뀜")
            elif st.upstream or st.branch is None:  # 추적하지 않는 가지는 동기화가 받지 않으므로 할 일이 아니다
                parts.append("가리키는 커밋보다 뒤처짐")
        changes = _own_changes(sub.dir, st)
        if changes:
            parts.append(f"커밋 안 된 변경 {changes}개")
        if ahead:
            parts.append(f"올릴 커밋 {ahead}개")
        if behind:
            parts.append(f"받을 커밋 {behind}개")
        if parts:
            out.append(f"서브모듈 {name}({', '.join(parts)})")
        out += submodule_todo(top, sub.dir, fetch)
    return out


def check_repo(repo: Path | str, fetch: bool = True) -> Check:
    """저장소 하나에 동기화할 것이 있는지 본다. sync_repo 가 건너뛰는 조건을 그대로 따른다.

    fetch 가 참이면 원격을 먼저 확인해 원격에만 있는 커밋까지 센다. 거짓이면 마지막으로 확인한 원격 기준이다.
    """
    repo = Path(repo)
    st = get_status(repo)
    if st.error:
        return Check(repo, "unknown", f"상태를 읽지 못함: {st.error}", st)
    reason = skip_reason(st)
    if reason:
        return Check(repo, "skip", reason, st)
    if fetch:
        if not fetch_repo(repo):
            return Check(repo, "unknown", "원격 확인(fetch) 실패", st)
        st = get_status(repo)
        if st.error:
            return Check(repo, "unknown", f"상태를 읽지 못함: {st.error}", st)
        reason = skip_reason(st)
        if reason:
            return Check(repo, "skip", reason, st)
    secrets = secret_candidates(st.new_files)
    if secrets:
        return Check(repo, "skip", "비밀 파일로 보이는 새 파일 있음: " + ", ".join(secrets), st)
    try:
        blocked = submodule_blocker(repo, repo, secrets=True)
        if blocked:
            return Check(repo, "unknown" if blocked.outcome is Outcome.FAILED else "skip", blocked.detail, st)
        subs = submodule_todo(repo, repo, fetch)
        changes = _own_changes(repo, st)
    except _FetchFailed as e:
        return Check(repo, "unknown", f"서브모듈 {e} 원격 확인(fetch) 실패", st)
    except (GitError, OSError) as e:
        return Check(repo, "unknown", f"상태를 읽지 못함: {e}", st)
    parts = []
    if changes:
        parts.append(f"커밋 안 된 변경 {changes}개")
    if st.ahead:
        parts.append(f"올릴 커밋 {st.ahead}개")
    if st.behind:
        parts.append(f"받을 커밋 {st.behind}개")
    parts += subs
    return Check(repo, "pending" if parts else "clean", ", ".join(parts) or "최신", st, subs)


def check_all(repos: list[Path], fetch: bool = True) -> list[Check]:
    """여러 저장소를 한꺼번에 확인한다. 순서는 repos 와 같다."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        return list(pool.map(lambda r: check_repo(r, fetch), repos))


def nothing_to_sync(checks: list[Check]) -> bool:
    """정기작업을 건너뛰어도 되는지. 확인에 실패한 저장소가 하나라도 있으면 거짓."""
    return all(c.state in ("clean", "skip") for c in checks)


def all_clean(checks: list[Check]) -> bool:
    """확인한 저장소가 모두 최신인지(일괄 작업 단추). 건너뛸 저장소나 확인에 실패한 저장소가 있으면 거짓."""
    return bool(checks) and all(c.state == "clean" for c in checks)


def pending_summary(checks: list[Check], limit: int = 3) -> str:
    """할 일이 있거나 확인에 실패한 저장소를 한두 줄로 줄인다. 정기작업을 묻는 창에 왜 묻는지 보여 준다."""
    lines = []
    for state, title in (("pending", "할 일 있음"), ("unknown", "확인 실패")):
        hits = [c for c in checks if c.state == state]
        if hits:
            names = ", ".join(f"{c.path.name}({c.detail})" for c in hits[:limit])
            more = f" 외 {len(hits) - limit}개" if len(hits) > limit else ""
            lines.append(f"{title}: {names}{more}")
    return "\n".join(lines)


def record_schedule_skipped(where: Path | str, checks: list[Check]) -> None:
    """모든 저장소가 최신이라 정기작업을 건너뛴 것을 작업 기록에 남긴다. where 는 기록의 저장소 칸(대상 이름)."""
    detail = f"모든 저장소가 최신이라 건너뜀 (저장소 {len(checks)}개)"
    journal.record("정기작업", SyncResult(Path(where), Outcome.SKIPPED, detail), auto=True)


# ---------------------------------------------------------------- 충돌 처리

@dataclass
class ConflictFile:
    path: str
    resolved: bool
    choice: str | None  # ours / theirs / manual / auto


def conflict_files(repo: Path | str) -> list[ConflictFile]:
    """충돌이 났던 파일 전부. 이미 고른 파일도 다시 고를 수 있게 남겨 둔다."""
    state = load_state(repo) or {}
    open_now = unmerged_files(repo)
    names = list(dict.fromkeys(list(state.get("files", [])) + open_now))
    choices = state.get("choices", {})
    return [ConflictFile(n, n not in open_now, choices.get(n)) for n in names]


def read_side(repo: Path | str, file: str, side: str) -> bytes | None:
    """충돌 파일의 한쪽 내용. ours=내 것, theirs=원격 것, result=작업 폴더. 그쪽에 파일이 없으면 None."""
    if side == "result":
        try:
            return (Path(repo) / file).read_bytes()
        except OSError:
            return None
    ref = "HEAD" if side == "ours" else "MERGE_HEAD"
    r = git_run(repo, "show", f"{ref}:{file}")
    return r.out if r.ok else None


def _remember_choice(repo: Path | str, file: str, choice: str) -> None:
    state = load_state(repo) or {"files": [], "choices": {}}
    state.setdefault("choices", {})[file] = choice
    if file not in state.setdefault("files", []):
        state["files"].append(file)
    _save_state(repo, state)


def resolve_with(repo: Path | str, file: str, side: str) -> None:
    """충돌 파일을 한쪽(ours / theirs) 것으로 정한다. 그쪽에서 지운 파일이면 지운다."""
    ref = "HEAD" if side == "ours" else "MERGE_HEAD"
    if git_run(repo, "cat-file", "-e", f"{ref}:{file}").ok:
        git(repo, LITERAL, "checkout", ref, "--", file)
    else:
        git(repo, LITERAL, "rm", "-q", "-f", "--ignore-unmatch", "--", file)
    _remember_choice(repo, file, side)


def _manual(repo: Path | str, file: str) -> tuple[str, str, str | None]:
    """직접 편집할 (글, 인코딩, 막는 까닭). 까닭이 None 일 때만 원래 모양대로 되돌려 적을 수 있다.

    병합 결과에는 양쪽 글이 함께 들어가므로, 양쪽 인코딩이 서로 다르면 한 가지로 풀렸더라도 믿지 않는다.
    """
    data = read_side(repo, file, "result")
    if data is None or is_binary(data):
        return "", "", "글 파일이 아니거나 작업 폴더에 없어 직접 편집할 수 없습니다."
    found = textfile.decode(data)
    sides = [d for d in (data, read_side(repo, file, "ours"), read_side(repo, file, "theirs"))
             if d and not d.isascii() and not is_binary(d)]  # ASCII 만 든 쪽은 어느 인코딩과도 맞는다
    encodings = {d and d[1].removesuffix("-sig") for d in map(textfile.decode, sides)}
    if found is None or None in encodings or len(encodings) > 1:
        return "", "", ("글자 인코딩을 확실히 알 수 없어(UTF-8·CP949 가 아니거나 서로 섞임) 글자가 깨지지 않게 직접 편집을 막았습니다. "
                        "「내 것 사용」이나 「원격 것 사용」을 고르세요.")
    text, encoding = found
    return text, "cp949" if encodings == {"cp949"} else encoding, None


def manual_text(repo: Path | str, file: str) -> tuple[str, str | None]:
    """직접 편집 칸에 보일 (글, 편집을 막는 까닭)."""
    text, _encoding, blocked = _manual(repo, file)
    return decode_for_view(read_side(repo, file, "result")) if blocked else textfile.shown(text), blocked


def resolve_manual(repo: Path | str, file: str, text: str) -> None:
    """직접 고친 내용을 원래 인코딩·BOM·줄바꿈대로 저장하고 해결된 것으로 표시한다. 그대로 적을 수 없으면 저장하지 않는다."""
    original, encoding, blocked = _manual(repo, file)
    if blocked:
        raise GitError(blocked)
    try:
        data = textfile.with_endings(original, text).encode(encoding)
    except UnicodeEncodeError as e:
        raise GitError(f"이 파일의 인코딩({encoding.upper()})으로 적을 수 없는 글자가 있어 저장하지 않았습니다: "
                       f"{e.object[e.start:e.end]}\n그 글자를 지우거나 바꾼 뒤 다시 저장하세요.") from e
    (Path(repo) / file).write_bytes(data)
    git(repo, LITERAL, "add", "--", file)
    _remember_choice(repo, file, "manual")


def _stages(repo: Path | str, file: str) -> dict[int, tuple[str, str]]:
    """충돌 파일의 단계별 (모드, sha). 1=공통 조상, 2=내 것, 3=원격 것."""
    out = {}
    for line in git(repo, LITERAL, "ls-files", "-u", "-z", "--", file).split("\0"):
        if line:
            mode, sha, stage = line.split("\t", 1)[0].split()
            out[int(stage)] = (mode, sha)
    return out


def _hunk_merge(repo: Path | str, stages: dict[int, tuple[str, str]]) -> dict[str, bytes] | None:
    """겹친 부분만 한쪽 것으로 정한 병합 결과 {"ours": …, "theirs": …}. 겹치지 않은 변경은 양쪽 것이 다 들어간다.

    양쪽에 다 있는 글 파일끼리의 충돌이 아니면(바이너리, 한쪽에서 삭제 등) None.
    """
    if any(n not in stages or stages[n][0] not in ("100644", "100755") for n in (2, 3)):
        return None
    blobs = {n: git_run(repo, "cat-file", "blob", stages[n][1]).out for n in stages}
    if any(is_binary(data) for data in blobs.values()):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for name, data in (("ours", blobs[2]), ("base", blobs.get(1, b"")), ("theirs", blobs[3])):
            paths.append(str(Path(tmp) / name))
            Path(paths[-1]).write_bytes(data)
        out = {}
        for side in ("ours", "theirs"):
            r = git_run(repo, "merge-file", "-p", f"--{side}", *paths)
            if not r.ok:
                return None
            out[side] = r.out
    return out


def _loose(data: bytes) -> bytes:
    """줄 끝 공백과 줄바꿈 종류를 무시하고 견주기 위한 모양."""
    return b"\n".join(line.rstrip() for line in data.splitlines())


def auto_resolve(repo: Path | str, level: str, prefer: str) -> list[str]:
    """충돌 파일을 level 까지만 스스로 풀고, 푼 파일을 돌려준다. 못 푼 파일은 충돌 상태로 남는다.

    safe: 겹친 부분이 공백·줄 끝만 다른 글 파일
    text: 글 파일은 모두. 겹친 부분을 prefer(ours / theirs) 쪽 것으로 정한다
    all:  바이너리나 한쪽에서 지운 파일도 prefer 쪽 것으로 정한다
    """
    solved = []
    for file in unmerged_files(repo):
        merged = _hunk_merge(repo, _stages(repo, file))
        if merged is None:
            if level != "all":
                continue
            resolve_with(repo, file, prefer)
        else:
            if level == "safe" and _loose(merged["ours"]) != _loose(merged["theirs"]):
                continue
            data = merged["ours" if level == "safe" else prefer]
            if b"\r\n" in (read_side(repo, file, "result") or b"") and b"\r\n" not in data:
                data = data.replace(b"\n", b"\r\n")  # 작업 폴더의 줄바꿈 방식을 지킨다
            (Path(repo) / file).write_bytes(data)
            git(repo, LITERAL, "add", "--", file)
            _remember_choice(repo, file, "auto")
        solved.append(file)
    return solved


def decode_for_view(data: bytes | None) -> str:
    if data is None:
        return "(이쪽에는 파일이 없음 — 삭제됨)"
    if is_binary(data):
        return "(바이너리 파일)"
    found = textfile.decode(data)
    return found[0] if found else data.decode("utf-8", errors="replace")


def continue_after_conflict(repo: Path | str, message: str | None, push: bool = True) -> SyncResult:
    """충돌을 다 고른 뒤 병합을 마무리한다.

    message 가 있으면 남은 변경도 커밋하고, push 가 참이면 push 까지 한다.
    """
    repo = Path(repo)
    steps = ["pull(충돌 해결)"]
    try:
        with lock.repo_lock(repo):
            work = conflict_repo(repo)  # 서브모듈에서 난 충돌이면 그 서브모듈
            if work != repo:
                steps = [f"서브모듈 {sub_name(repo, work)} pull(충돌 해결)"]
            left = unmerged_files(work)
            if left:
                return SyncResult(repo, Outcome.CONFLICT, f"아직 고르지 않은 충돌 파일 {len(left)}개",
                                  conflicts=left)
            if in_progress(work) == "merge":
                git(work, "commit", "-q", "--no-edit")
            _clear_state(work)
            if not push:
                return SyncResult(repo, Outcome.SUCCESS, "병합 완료", steps)
            return _commit_and_push(repo, message, steps)
    except lock.Busy as e:
        return SyncResult(repo, Outcome.SKIPPED, str(e))
    except GitError as e:
        return SyncResult(repo, Outcome.FAILED, str(e), steps)


def abort_sync(repo: Path | str) -> None:
    """충돌로 멈춘 pull 을 취소하고 pull 전 상태로 돌아간다."""
    state = load_state(repo)
    if in_progress(repo) == "merge":
        git(repo, "merge", "--abort")
    if state and state.get("auto_commit"):
        # pull 전에 앱이 만든 자동 커밋을 풀어 변경을 커밋 전 상태로 돌려놓는다
        parent = git_run(repo, "rev-parse", "HEAD^")
        if parent.ok and parent.text.strip() == state["pre_head"]:
            git(repo, "reset", "--mixed", "-q", state["pre_head"])
    _clear_state(repo)
