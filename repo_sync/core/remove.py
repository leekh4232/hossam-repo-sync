"""저장소 폴더 삭제. 폴더는 휴지통으로 보내고, 원하면 GitHub 저장소도 지운다."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QFile

from . import github as GH
from .git import GitError, get_status, git, has_head, stash_list
from .sync import Outcome, SyncResult


def can_delete(path: Path) -> bool:
    """삭제 메뉴를 보일 저장소 폴더인지.

    worktree 와 서브모듈은 .git 이 폴더가 아니라 파일이고 커밋이 다른 저장소에 들어 있으므로 뺀다.
    """
    dot_git = Path(path) / ".git"
    return dot_git.is_dir() and not dot_git.is_symlink()


@dataclass
class Info:
    """지우기 전에 알려 줄 것."""
    slug: str | None = None  # origin 의 GitHub 저장소(owner/repo)
    changes: int = 0
    unpushed: int = 0
    branches: list[str] = field(default_factory=list)  # push 하지 않은 커밋이 있는 브랜치
    stashes: int = 0
    worktrees: int = 0
    error: str = ""

    def local_only(self) -> list[str]:
        """폴더를 지우면 잃는 것. 없으면 빈 목록."""
        if self.error:
            return [f"저장소 상태를 읽지 못해, push 하지 않은 내용이 있는지 알 수 없습니다: {self.error}"]
        out = []
        if self.changes:
            out.append(f"커밋하지 않은 변경 {self.changes}개")
        if self.unpushed:
            names = self.branches[:5] + ([f"외 {len(self.branches) - 5}개"] if len(self.branches) > 5 else [])
            out.append(f"push 하지 않은 커밋 {self.unpushed}개" + (f" ({', '.join(names)})" if names else ""))
        if self.stashes:
            out.append(f"임시 보관(stash) {self.stashes}개")
        if self.worktrees:
            out.append(f"연결된 worktree {self.worktrees}개 (저장소를 지우면 쓸 수 없게 됨)")
        return out


def _unpushed(repo: Path, *revs: str) -> int:
    return int(git(repo, "rev-list", "--count", *revs, "--not", "--remotes"))


def inspect(repo: Path) -> Info:
    info = Info(GH.repo_slug(repo))
    st = get_status(repo)
    if st.error:
        info.error = st.error
        return info
    try:
        info.changes = st.change_count
        info.unpushed = _unpushed(repo, "--branches", *(["HEAD"] if has_head(repo) else []))
        if info.unpushed:
            heads = git(repo, "for-each-ref", "--format=%(refname)", "refs/heads").split()
            info.branches = [h.removeprefix("refs/heads/") for h in heads if _unpushed(repo, h)]
        info.stashes = len(stash_list(repo))
        listed = git(repo, "worktree", "list", "--porcelain").splitlines()
        info.worktrees = sum(line.startswith("worktree ") for line in listed) - 1  # 첫 줄은 저장소 자신
    except GitError as e:
        info.error = str(e)
    return info


def move_to_trash(path: Path) -> None:
    """휴지통으로 옮긴다. 옮길 수 없으면 OSError 를 내고 폴더는 그대로 둔다. 영구 삭제로 바꾸지 않는다."""
    file = QFile(str(path))
    if not file.moveToTrash():
        raise OSError(f"휴지통으로 옮기지 못했습니다: {file.errorString()}\n"
                      "폴더를 옮길 권한이 없거나, 휴지통이 없는 드라이브이거나, 다른 프로그램이 쓰고 있을 수 있습니다.")


def delete(repo: Path, slug: str | None) -> SyncResult:
    """폴더를 휴지통으로 옮기고, slug 를 주면 그 GitHub 저장소도 지운다.

    되살릴 수 있는 폴더를 먼저 옮긴다. 그래야 중간에 실패해도 되돌릴 수 없는 것을 잃지 않는다.
    GitHub 가 거절할 것이 뻔하면 폴더만 사라지지 않도록, 지울 수 있는지부터 확인한다.
    """
    if slug:
        try:
            GH.check_deletable(slug)
        except GH.GitHubError as e:
            return SyncResult(repo, Outcome.FAILED, f"아무것도 지우지 않았습니다. {e}")
    try:
        move_to_trash(repo)
    except OSError as e:
        left = "폴더와 GitHub 저장소는 그대로 있습니다." if slug else "폴더는 그대로 있습니다."
        return SyncResult(repo, Outcome.FAILED, f"{e}\n{left}")
    if slug:
        try:
            GH.delete_repo(slug)
        except GH.GitHubError as e:
            return SyncResult(repo, Outcome.FAILED, f"폴더는 휴지통으로 옮겼습니다. {e}")
    return SyncResult(repo, Outcome.SUCCESS,
                      "폴더를 휴지통으로 옮김" + (f" · GitHub 저장소 {slug} 삭제" if slug else ""))
