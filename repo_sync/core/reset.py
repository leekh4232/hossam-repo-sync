"""저장소 이력 초기화. .git 을 새로 만들어 지금 파일만 담은 최초 커밋 하나로 다시 시작하고, 원격 이력도 덮어쓴다.

도중에 실패해도 잃는 것이 없게 하는 순서
  1. 막을 까닭이 없는지 보고, 원격에만 있는 커밋이 없는지와 push 권한을 확인한다
  2. 새 .git 을 저장소 안의 임시 폴더에 만들고, 지금 파일을 담은 부모 없는 커밋과 옛 설정을 옮겨 담는다
  3. 옛 .git 을 옆으로 옮기고 새 .git 을 제자리에 놓은 뒤 push 한다. 실패하면 옛 .git 을 되돌려 놓는다
  4. 옛 .git 을 휴지통으로 옮긴다. 휴지통을 쓸 수 없으면 새 .git 안에 둔다(git 은 모르는 폴더를 무시한다)

작업 폴더에서 새로 git add 하지 않고 옛 저장소에서 만든 커밋을 옮기는 까닭: 무시 규칙에 걸렸지만 추적 중인 파일,
실행 권한, 심볼릭 링크, 서브모듈 포인터, LFS 포인터가 그대로 남는다.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import journal, remove
from .git import (_GIT_ENV, NET_TIMEOUT, TRANSFER_TIMEOUT, GitError, RepoStatus, get_status, git, git_run,
                  git_transfer, skip_reason, stash_list)
from .lock import Busy, repo_lock
from .proc import run
from .progress import transfer
from .sync import Outcome, SyncResult, secret_candidates, submodule_blocker, submodule_todo

ACTION = "이력 초기화"
MESSAGE = "Initial commit"
WARNING = ("커밋 이력이 모두 지워지고 원격 브랜치의 이력도 덮어써집니다(강제 push). 되돌릴 수 없습니다.\n"
           "원격의 다른 브랜치·태그·릴리스는 지우지 않으므로 그쪽에 남은 이력은 그대로입니다.\n"
           "다른 컴퓨터에 받아 둔 사본은 이력이 달라져 동기화되지 않으므로 다시 클론해야 합니다.\n"
           "이전 .git 폴더는 휴지통으로 옮깁니다.")

# 새 .git 으로 옮겨 담는 것: 원격·SSH 키·사용자 같은 저장소 설정, 훅, 제외 목록, LFS 파일, 서브모듈 저장소
_KEPT = ("config", "config.worktree", "hooks", "info", "lfs", "modules")


@dataclass
class Plan:
    """초기화하기 전에 알려 줄 것."""
    repo: Path
    blocked: str | None = None  # 초기화할 수 없는 까닭
    branch: str = ""
    remotes: list[tuple[str, str]] = field(default_factory=list)  # (이름, 주소)
    target: tuple[str, str] | None = None  # push 할 (원격 이름, refs/heads/브랜치). 원격이 없으면 None
    commits: int = 0
    lost: list[str] = field(default_factory=list)  # 이력과 함께 이 컴퓨터에서 없어지는 것

    def lines(self) -> list[str]:
        out = [f"폴더: {self.repo}"]
        if self.blocked:
            return out + [f"초기화할 수 없음: {self.blocked}"]
        out += [f"원격 {name}: {url}" for name, url in self.remotes] or ["원격: 없음 (최초 커밋까지만 함)"]
        if self.target:
            out.append(f"덮어쓸 원격 브랜치: {self.target[0]} {self.target[1].removeprefix('refs/heads/')}")
        out.append(f"지워질 이력: {self.branch} 브랜치의 커밋 {self.commits}개")
        if self.lost:
            out.append(f"함께 없어지는 것: {', '.join(self.lost)}")
        return out


def _shown_url(url: str) -> str:
    """화면과 AI 에 보일 주소. https 주소에 든 토큰·비밀번호는 뺀다."""
    return re.sub(r"^(https?://)[^/@]*@", r"\1", url)


def _blocker(repo: Path, st: RepoStatus) -> str | None:
    if not remove.can_delete(repo):
        return "Git 워크트리·서브모듈이거나 저장소가 아님(.git 이 폴더가 아님)"
    if st.error:
        return st.error
    if st.in_progress or st.conflicted or st.branch is None:
        return skip_reason(st)
    if not st.has_commits:
        return "커밋이 없어 지울 이력이 없음"
    if secrets := secret_candidates(st.new_files):
        return "비밀 파일로 보이는 새 파일이 있어 커밋하지 않음: " + ", ".join(secrets)
    if remove.linked_worktrees(repo):
        return "연결된 worktree 가 있음. 초기화하면 쓸 수 없게 되므로 먼저 지움(git worktree remove)"
    if (repo / ".git" / "reftable").exists():
        return "reftable 형식의 저장소는 다루지 못함"
    # 작업 폴더에 없거나(sparse-checkout) 바뀐 것을 숨긴 파일은 지금 모습을 알 수 없다
    if any(not e.startswith("H ") for e in git(repo, "ls-files", "-v", "-z").split("\0") if e):
        return "sparse-checkout·skip-worktree·assume-unchanged 로 숨긴 파일이 있음. 먼저 풂"
    if stopped := submodule_blocker(repo, repo, secrets=True):
        return stopped.detail
    if todo := submodule_todo(repo, repo, False):
        return f"{', '.join(todo)}. 먼저 동기화함"
    return None


def _target(repo: Path, branch: str, names: list[str]) -> tuple[str, str] | None:
    """추적하던 원격 브랜치. 없으면 origin(그것도 없으면 첫 원격)의 같은 이름 브랜치."""
    def config(key: str) -> str:
        return git_run(repo, "config", "--get", f"branch.{branch}.{key}").text.strip()
    if not names:
        return None
    if (remote := config("remote")) in names and (ref := config("merge")):
        return remote, ref
    return "origin" if "origin" in names else names[0], f"refs/heads/{branch}"


def inspect(repo: Path) -> Plan:
    """무엇이 지워지는지와 초기화할 수 있는지. 원격에는 닿지 않는다."""
    plan = Plan(repo)
    try:
        st = get_status(repo)
        plan.blocked = _blocker(repo, st)
        if plan.blocked:
            return plan
        plan.branch = st.branch
        names = git(repo, "remote").split()
        plan.remotes = [(n, _shown_url(git(repo, "remote", "get-url", n).strip())) for n in names]
        plan.target = _target(repo, plan.branch, names)
        plan.commits = int(git(repo, "rev-list", "--count", "HEAD"))
        others = len(git(repo, "for-each-ref", "--format=%(refname)", "refs/heads").split()) - 1
        counts = (("다른 로컬 브랜치", others), ("로컬 태그", len(git(repo, "tag").split())),
                  ("임시 보관(stash)", len(stash_list(repo))))
        plan.lost = [f"{name} {n}개" for name, n in counts if n]
    except GitError as e:
        plan.blocked = str(e)
    return plan


def _remote_tip(repo: Path, remote: str, ref: str) -> str:
    """덮어쓸 원격 브랜치의 지금 커밋(없으면 빈 글자). 덮어쓰면 안 되거나 덮어쓸 수 없으면 GitError."""
    r = git_run(repo, "ls-remote", remote, ref, timeout=NET_TIMEOUT)
    if not r.ok:
        raise GitError(f"원격을 확인하지 못함: {r.message}")
    tip = r.text.partition("\t")[0]
    if tip and not git_run(repo, "merge-base", "--is-ancestor", tip, "HEAD").ok:
        raise GitError("원격에만 있는 커밋이 있음. 먼저 받은 뒤(pull·동기화) 다시 함")
    r = git_run(repo, "push", "--dry-run", "--no-verify", "--no-recurse-submodules", "--force", remote, f"HEAD:{ref}",
                timeout=NET_TIMEOUT)
    if not r.ok:
        raise GitError(f"원격에 push 할 수 없음: {r.message}")
    return tip


def _root_commit(repo: Path) -> str:
    """지금 파일(커밋 안 된 변경 포함)을 담은 부모 없는 커밋을 만든다. 실패해도 스테이지가 그대로이게 index 사본을 쓴다."""
    index = repo / ".git" / "repo-sync-reset.index"
    env = {**_GIT_ENV, "GIT_INDEX_FILE": str(index)}
    shutil.copyfile(repo / ".git" / "index", index)
    try:
        for args in (["add", "-A"], ["write-tree"]):
            r = run(["git", *args], cwd=str(repo), timeout=TRANSFER_TIMEOUT, env=env)
            if not r.ok:
                raise GitError(r.message)
    finally:
        for left in (index, index.with_name(f"{index.name}.lock")):  # .lock 은 git 을 도중에 끊었을 때 남는다
            left.unlink(missing_ok=True)
    return git(repo, "commit-tree", r.text.strip(), "-m", MESSAGE).strip()


def _build(repo: Path, new: Path, branch: str) -> None:
    """최초 커밋 하나와 옛 설정이 든 새 .git 을 new 에 만든다."""
    commit = _root_commit(repo)
    form = git(repo, "rev-parse", "--show-object-format").strip()
    git(repo, "init", "-q", "--bare", f"--object-format={form}", "-b", branch, str(new))
    git(repo, "push", "-q", "--no-verify", "--no-recurse-submodules", str(new), f"{commit}:refs/heads/{branch}",
        timeout=TRANSFER_TIMEOUT)
    for name in _KEPT:
        old = repo / ".git" / name
        if old.is_dir():
            shutil.copytree(old, new / name, symlinks=True, dirs_exist_ok=True)
        elif old.exists():
            shutil.copy2(old, new / name)
    git(repo, f"--git-dir={new}", "cat-file", "-e", "HEAD^{commit}")  # 옮긴 설정으로도 읽히는지 바꾸기 전에 확인한다


def _push(repo: Path, plan: Plan, tip: str) -> None:
    remote, ref = plan.target
    # 확인한 뒤에 다른 곳에서 올린 커밋은 덮어쓰지 않게, 확인한 커밋일 때만 강제로 올린다
    with transfer(repo.name, "Push") as t:
        r = git_transfer(t, repo, "push", "--no-recurse-submodules", f"--force-with-lease={ref}:{tip}", "-u", remote,
                         f"refs/heads/{plan.branch}:{ref}")
    if r.ok:
        return
    # 시간 초과나 끊긴 연결로 실패했어도 원격은 이미 받았을 수 있다. 그때 되돌리면 원격과 어긋난 채 「그대로」라고 알리게 된다
    now = git_run(repo, "ls-remote", remote, ref, timeout=NET_TIMEOUT)
    if not now.ok:
        raise GitError(f"push 실패: {r.message}\n원격에 올라갔는지 확인하지 못했습니다. 원격의 이력이 이미 바뀌었을 수 있으니 "
                       "연결된 뒤 GitHub 에서 확인하세요.")
    if now.text.partition("\t")[0] != git(repo, "rev-parse", "HEAD").strip():
        raise GitError(f"push 실패: {r.message}")


def _put_away(repo: Path, backup: Path) -> str:
    """옛 .git 을 치우고 어디 두었는지 알려 준다."""
    try:
        remove.move_to_trash(backup)
        return f"휴지통의 「{backup.name}」"
    except OSError:
        pass
    try:
        return str(backup.rename(repo / ".git" / backup.name))
    except OSError:
        return f"{backup} (옮기지 못함. 커밋되지 않게 저장소 밖으로 직접 옮기세요)"


def _reset(repo: Path) -> SyncResult:
    dot_git, tip = repo / ".git", ""
    with tempfile.TemporaryDirectory(prefix=".git-reset-", dir=repo, ignore_cleanup_errors=True) as tmp:
        new = Path(tmp) / "new"
        with repo_lock(repo):
            plan = inspect(repo)
            if plan.blocked:
                return SyncResult(repo, Outcome.SKIPPED, plan.blocked)
            if plan.target:
                tip = _remote_tip(repo, *plan.target)
            _build(repo, new, plan.branch)
        # 잠금 파일이 .git 안에 열려 있으면 윈도우가 폴더를 옮기지 못하므로, 잠금을 푼 뒤에 바꾼다
        backup = repo / f"{repo.name}-git-backup-{datetime.now():%Y%m%d-%H%M%S}"
        os.rename(dot_git, backup)
        try:
            os.rename(new, dot_git)
            with repo_lock(repo):
                git(repo, "reset", "-q", timeout=TRANSFER_TIMEOUT)  # 새 .git 에 index 를 만든다. 파일은 그대로다
                if plan.target:
                    _push(repo, plan, tip)
        except BaseException as e:
            try:
                if dot_git.exists():
                    os.rename(dot_git, Path(tmp) / "failed")
                os.rename(backup, dot_git)
            except OSError:
                return SyncResult(repo, Outcome.FAILED, f"{e}\n원래 .git 을 되돌려 놓지 못했습니다. {dot_git} 이 있으면 "
                                  f"치우고 「{backup.name}」 폴더의 이름을 .git 으로 바꾸세요.")
            raise
    steps = ["이력 초기화", "최초 커밋"] + (["push"] if plan.target else [])
    return SyncResult(repo, Outcome.SUCCESS, f"{' → '.join(steps)}. 이전 .git: {_put_away(repo, backup)}", steps)


def reset_history(repo: Path) -> SyncResult:
    """저장소 하나의 이력을 초기화하고 작업 기록에 남긴다. 성공이 아니면 이력은 처음 그대로다."""
    try:
        result = _reset(repo)
    except Busy as e:
        result = SyncResult(repo, Outcome.SKIPPED, str(e))
    except (GitError, OSError) as e:
        result = SyncResult(repo, Outcome.FAILED, f"초기화하지 않고 이력을 그대로 두었습니다. {e}")
    journal.record(ACTION, result)
    return result
