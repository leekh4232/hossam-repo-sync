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

from . import journal, lock, schedule
from .git import (GitError, RepoStatus, get_status, git, git_dir, git_run, git_transfer, in_progress,
                  is_binary, skip_reason)
from .proc import run
from .progress import Transfer, transfer

STATE_FILE = "repo-sync-state.json"

# 자동 커밋(git add -A)에 휩쓸려 올라가면 안 되는 새 파일 이름
_SECRET_PATTERNS = [".env", ".env.*", "credentials.json", "token.json", "*.pem",
                    "id_rsa", "id_ed25519", "*.p12", "*.pfx"]
_SECRET_ALLOWED = [".env.example", ".env.sample", ".env.template"]


class Outcome(Enum):
    SUCCESS = "성공"
    SKIPPED = "건너뜀"
    FAILED = "실패"
    CONFLICT = "충돌"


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


def secret_candidates(untracked: list[str]) -> list[str]:
    """새 파일 중 비밀 파일로 보이는 것."""
    hits = []
    for f in untracked:
        name = f.rsplit("/", 1)[-1]
        if name in _SECRET_ALLOWED:
            continue
        if any(fnmatch.fnmatch(name, p) for p in _SECRET_PATTERNS):
            hits.append(f)
    return hits


def stale_submodules(repo: Path | str) -> list[str]:
    """저장소에 기록된 커밋보다 뒤처진 서브모듈 폴더.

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
        if git_run(sub, "merge-base", "--is-ancestor", "HEAD", recorded).ok:
            stale.append(path)
    return stale


def commit_all(repo: Path | str, message: str) -> bool:
    """변경을 모두 커밋한다. 커밋할 것이 없었으면 False."""
    stale = stale_submodules(repo)
    git(repo, "add", "-A")
    if stale:
        git_run(repo, "reset", "-q", "--", *stale)
    if git_run(repo, "diff", "--cached", "--quiet").ok:
        return False
    git(repo, "commit", "-q", "-m", message)
    return True


# ---------------------------------------------------------------- pull

def _merge_upstream(repo: Path | str, t: Transfer) -> tuple[str, str]:
    """추적 브랜치를 병합한다. ('ok' | 'conflict' | 'refused', 메시지)"""
    # 충돌 표시에 @{u} 대신 origin/main 같은 이름이 찍히도록 이름을 풀어서 넘긴다
    upstream = git(repo, "rev-parse", "--abbrev-ref", "@{u}").strip()
    r = git_transfer(t, repo, "merge", "--no-edit", upstream)
    if r.ok:
        return "ok", ""
    if in_progress(repo) == "merge":
        return "conflict", r.message
    return "refused", r.message  # 커밋 안 된 변경과 겹쳐 git 이 병합을 시작하지 않음


def merge_branch(repo: Path | str, name: str) -> SyncResult:
    """다른 브랜치를 지금 브랜치로 병합한다. 충돌하면 pull 충돌과 같은 방식으로 멈춰 둔다."""
    repo = Path(repo)
    try:
        st = get_status(repo)
        if st.error:
            return SyncResult(repo, Outcome.FAILED, st.error)
        if st.in_progress or st.conflicted:
            return SyncResult(repo, Outcome.SKIPPED, skip_reason(st))
        state = {"pre_head": head_sha(repo), "auto_commit": False, "files": [], "choices": {}}
        r = git_run(repo, "merge", "--no-edit", name)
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


def _pull(repo: Path, message: str | None, steps: list[str], t: Transfer) -> SyncResult | None:
    """fetch 가 끝난 저장소에 원격 변경을 병합한다. 문제없이 끝나면 None.

    message 가 있으면, 커밋 안 된 변경이 원격 변경과 겹쳐 병합이 거부될 때
    그 변경을 먼저 커밋한 뒤 다시 병합한다.
    """
    state = {"pre_head": head_sha(repo), "auto_commit": False, "files": [], "choices": {}}
    kind, msg = _merge_upstream(repo, t)
    if kind == "refused" and message is not None and commit_all(repo, message):
        state["auto_commit"] = True
        steps.append("커밋")
        kind, msg = _merge_upstream(repo, t)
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
    """원격 변경을 받아 병합한다. 문제없이 끝나면 None. 받기와 병합을 하나의 Pull 진행률로 잇는다."""
    with transfer(repo.name, "Pull") as t:
        r = git_transfer(t, repo, "fetch")
        if not r.ok:
            return SyncResult(repo, Outcome.FAILED, f"fetch 실패: {r.message}")
        return _pull(repo, message, steps, t) if _count(repo, "HEAD..@{u}") > 0 else None


def _commit_and_push(repo: Path, message: str | None, steps: list[str]) -> SyncResult:
    if message is not None and commit_all(repo, message):
        steps.append("커밋")
    if _count(repo, "@{u}..HEAD") > 0:
        with transfer(repo.name, "Push") as t:
            r = git_transfer(t, repo, "push")
        if not r.ok:
            return SyncResult(repo, Outcome.FAILED, f"push 실패: {r.message}", steps)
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
        secrets = secret_candidates(st.untracked)
        if secrets:
            return SyncResult(repo, Outcome.SKIPPED,
                              "비밀 파일로 보이는 새 파일이 있어 자동 커밋하지 않음: " + ", ".join(secrets))
        stopped = _fetch_and_pull(repo, message, steps)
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
        reason = skip_reason(get_status(repo))
        if reason:
            return SyncResult(repo, Outcome.SKIPPED, reason)
        stopped = _fetch_and_pull(repo, None, steps)
        if stopped:
            return stopped
        return SyncResult(repo, Outcome.SUCCESS, "pull 완료" if steps else "이미 최신", steps)
    except GitError as e:
        return SyncResult(repo, Outcome.FAILED, str(e), steps)


def push_repo(repo: Path | str) -> SyncResult:
    """push 한다. 추적 브랜치가 없으면 origin 에 같은 이름으로 올리고 추적을 건다."""
    repo = Path(repo)
    try:
        with lock.repo_lock(repo):
            st = get_status(repo)
            if st.branch is None:
                return SyncResult(repo, Outcome.SKIPPED, "분리된 HEAD")
            args = [] if st.upstream else ["-u", "origin", st.branch]
            with transfer(repo.name, "Push") as t:
                r = git_transfer(t, repo, "push", *args)
    except lock.Busy as e:
        return SyncResult(repo, Outcome.SKIPPED, str(e))
    if not r.ok:
        return SyncResult(repo, Outcome.FAILED, f"push 실패: {r.message}")
    return SyncResult(repo, Outcome.SUCCESS, "push 완료", ["push"])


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
        secrets = secret_candidates(st.untracked)
        if secrets:
            return SyncResult(repo, Outcome.SKIPPED,
                              "비밀 파일로 보이는 새 파일이 있어 자동 커밋하지 않음: " + ", ".join(secrets))
        if push:
            return _commit_and_push(repo, message, steps)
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
        result = _commit_and_push(repo, None, [])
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
    journal.record(ACTIONS[action][0], result, auto)
    return result


def sync_all(home: Path | str, progress=None, stop=None) -> list[SyncResult]:
    """홈 폴더의 모든 저장소를 동기화한다(정기작업). 커밋 메시지는 기본값을 쓴다.

    progress((끝낸 수, 전체 수, 이제 할 저장소)) 로 진행 상황을 알린다. 다 끝나면 저장소 자리는 None.
    stop(threading.Event) 이 켜지면 하던 저장소까지만 마치고 멈춘다.
    """
    from .git import find_repos
    message = default_commit_message()
    repos = find_repos(home)
    results = []
    for repo in repos:
        if stop is not None and stop.is_set():
            break
        if progress:
            progress((len(results), len(repos), repo))
        results.append(run_action(repo, "sync", message, auto=True))
    if progress:
        progress((len(results), len(repos), None))
    return results


def fetch_repo(repo: Path | str) -> bool:
    """원격을 확인(fetch)한다. 실패하면 False."""
    with transfer(Path(repo).name, "원격 확인") as t:
        return git_transfer(t, repo, "fetch").ok


# ---------------------------------------------------------------- 할 일 확인

@dataclass
class Check:
    """동기화(pull → 커밋 → push)로 할 일이 있는지 본 결과.

    state
      clean:   올릴 것도 받을 것도 없음
      pending: 커밋 안 된 변경, 올리지 않은 커밋, 원격에만 있는 커밋 중 하나라도 있음
      skip:    동기화가 어차피 건너뛰는 저장소(병합 중, 충돌, 분리된 HEAD, 추적 브랜치 없음, 비밀 파일)
      unknown: 상태를 읽지 못했거나 원격 확인(fetch)에 실패함. 최신인지 알 수 없음
    """
    path: Path
    state: str
    detail: str
    status: RepoStatus | None = None


def _committable_count(repo: Path, st: RepoStatus) -> int:
    """동기화가 실제로 커밋할 변경 수. commit_all 이 커밋하지 않는 서브모듈 변경은 빼고 센다.

    안쪽 파일만 바뀐 서브모듈과 뒤처진 서브모듈은 상태에는 변경으로 보이지만 동기화하면 「변경 없음」으로 끝난다.
    이것을 할 일로 세면 할 일이 없는데도 정기작업을 묻게 된다.
    """
    if not st.change_count:
        return 0
    skipped = set(st.inner_submodules)
    try:
        skipped |= set(stale_submodules(repo))
    except GitError:
        pass  # 못 읽으면 그대로 센다. 할 일이 없는데 묻는 쪽이 할 일을 놓치는 쪽보다 낫다
    return len({c.path for c in st.staged + st.unstaged} - skipped)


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
    secrets = secret_candidates(st.untracked)
    if secrets:
        return Check(repo, "skip", "비밀 파일로 보이는 새 파일 있음: " + ", ".join(secrets), st)
    parts = []
    changes = _committable_count(repo, st)
    if changes:
        parts.append(f"커밋 안 된 변경 {changes}개")
    if st.ahead:
        parts.append(f"올릴 커밋 {st.ahead}개")
    if st.behind:
        parts.append(f"받을 커밋 {st.behind}개")
    return Check(repo, "pending" if parts else "clean", ", ".join(parts) or "최신", st)


def check_all(repos: list[Path], fetch: bool = True) -> list[Check]:
    """여러 저장소를 한꺼번에 확인한다. 순서는 repos 와 같다."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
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


def record_schedule_skipped(home: Path | str, checks: list[Check]) -> None:
    """모든 저장소가 최신이라 정기작업을 건너뛴 것을 작업 기록에 남긴다."""
    detail = f"모든 저장소가 최신이라 건너뜀 (저장소 {len(checks)}개)"
    journal.record("정기작업", SyncResult(Path(home), Outcome.SKIPPED, detail), auto=True)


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
        git(repo, "checkout", ref, "--", file)
    else:
        git(repo, "rm", "-q", "-f", "--ignore-unmatch", "--", file)
    _remember_choice(repo, file, side)


def resolve_manual(repo: Path | str, file: str, text: str) -> None:
    """직접 고친 내용으로 저장하고 해결된 것으로 표시한다."""
    target = Path(repo) / file
    old = read_side(repo, file, "result") or b""
    if b"\r\n" in old:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))
    git(repo, "add", "--", file)
    _remember_choice(repo, file, "manual")


def _stages(repo: Path | str, file: str) -> dict[int, tuple[str, str]]:
    """충돌 파일의 단계별 (모드, sha). 1=공통 조상, 2=내 것, 3=원격 것."""
    out = {}
    for line in git(repo, "ls-files", "-u", "-z", "--", file).split("\0"):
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
            git(repo, "add", "--", file)
            _remember_choice(repo, file, "auto")
        solved.append(file)
    return solved


def decode_for_view(data: bytes | None) -> tuple[str, bool]:
    """(보여 줄 글, 편집 가능 여부)"""
    if data is None:
        return "(이쪽에는 파일이 없음 — 삭제됨)", False
    if is_binary(data):
        return "(바이너리 파일)", False
    return data.decode("utf-8", errors="replace"), True


def continue_after_conflict(repo: Path | str, message: str | None, push: bool = True) -> SyncResult:
    """충돌을 다 고른 뒤 병합을 마무리한다.

    message 가 있으면 남은 변경도 커밋하고, push 가 참이면 push 까지 한다.
    """
    repo = Path(repo)
    steps = ["pull(충돌 해결)"]
    try:
        left = unmerged_files(repo)
        if left:
            return SyncResult(repo, Outcome.CONFLICT, f"아직 고르지 않은 충돌 파일 {len(left)}개",
                              conflicts=left)
        if in_progress(repo) == "merge":
            git(repo, "commit", "-q", "--no-edit")
        _clear_state(repo)
        if not push:
            return SyncResult(repo, Outcome.SUCCESS, "병합 완료", steps)
        return _commit_and_push(repo, message, steps)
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
