"""저장소 폴더 삭제. 폴더는 휴지통으로 보내고, 원하면 GitHub 저장소도 지운다."""
from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QFile

from . import github as GH
from . import journal
from .git import GitError, get_status, git, has_head, stash_list
from .lock import Busy, repo_lock
from .sync import Outcome, SyncResult

ACTION = "폴더 삭제"
WARNING = ("폴더 안의 모든 파일(무시 규칙에 걸린 파일 포함)을 휴지통으로 옮기고 등록을 풉니다. "
           "휴지통을 비우기 전에는 되살릴 수 있습니다.\n"
           "원격(GitHub) 저장소는 지우지 않습니다.")
NOT_DELETABLE = "Git 워크트리·서브모듈이거나 저장소가 아님(.git 이 폴더가 아님)"  # can_delete 가 거짓인 까닭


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


def linked_worktrees(repo: Path) -> int:
    listed = git(repo, "worktree", "list", "--porcelain").splitlines()
    return sum(line.startswith("worktree ") for line in listed) - 1  # 첫 줄은 저장소 자신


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
        info.worktrees = linked_worktrees(repo)
    except GitError as e:
        info.error = str(e)
    return info


def _set_attributes(path: str, attributes: int) -> bool:
    import ctypes
    return bool(ctypes.windll.kernel32.SetFileAttributesW(ctypes.c_wchar_p(path), attributes))


def _clear_readonly(root: Path) -> list[tuple[str, int]]:
    """Windows 의 읽기 전용 속성을 풀고, 되돌릴 수 있게 (경로, 원래 속성) 목록을 돌려준다.

    링크 너머는 이 폴더의 것이 아니므로 들어가지 않는다. 읽지 못한 곳은 셸이 옮길 수 있는지 판단하게 둔다.
    """
    cleared, pending = [], [(str(root), os.lstat(root))]
    while pending:
        path, st = pending.pop()
        attributes = st.st_file_attributes
        if attributes & stat.FILE_ATTRIBUTE_READONLY:
            if _set_attributes(path, attributes & ~stat.FILE_ATTRIBUTE_READONLY or stat.FILE_ATTRIBUTE_NORMAL):
                cleared.append((path, attributes))
        if (attributes & stat.FILE_ATTRIBUTE_DIRECTORY
                and st.st_reparse_tag not in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)):
            try:
                pending += [(e.path, e.stat(follow_symlinks=False)) for e in os.scandir(path)]
            except OSError:
                pass
    return cleared


def move_to_trash(path: Path) -> None:
    """휴지통으로 옮긴다. 옮길 수 없으면 OSError 를 내고 폴더는 그대로 둔다. 영구 삭제로 바꾸지 않는다.

    Windows 에서는 Qt 가 셸에 휴지통으로만 보내게 하고, 휴지통을 끄거나 폴더가 휴지통보다 크면 거절한다.
    다만 읽기 전용 파일이 하나라도 들어 있으면 셸이 폴더 전체를 거절하는데(0x80270021), git 이 만드는
    .git/objects 의 파일이 모두 읽기 전용이다. 그래서 속성을 잠시 풀고, 실패하면 되돌린다.
    """
    cleared = _clear_readonly(path) if sys.platform == "win32" else []
    file = QFile(str(path))
    if not file.moveToTrash():
        for name, attributes in cleared:
            _set_attributes(name, attributes)
        raise OSError(f"휴지통으로 옮기지 못했습니다: {file.errorString()}\n"
                      "폴더를 옮길 권한이 없거나, 다른 프로그램이 쓰고 있거나, 휴지통이 없거나 꺼진 드라이브이거나, "
                      "폴더가 휴지통보다 크거나, 안쪽 경로가 너무 길 수 있습니다.")


def delete(repo: Path, slug: str | None) -> SyncResult:
    """폴더를 휴지통으로 옮기고, slug 를 주면 그 GitHub 저장소도 지운다.

    되살릴 수 있는 폴더를 먼저 옮긴다. 그래야 중간에 실패해도 되돌릴 수 없는 것을 잃지 않는다.
    GitHub 가 거절할 것이 뻔하면 폴더만 사라지지 않도록, 지울 수 있는지부터 확인한다.
    GitHub 에 저장소가 없거나 폴더가 이미 없으면 그 일은 건너뛰고 성공으로 본다.
    """
    done = []
    gone = False  # GitHub 에서 찾지 못함
    if slug:
        try:
            GH.check_deletable(slug)
        except GH.RepoNotFound:
            gone = True
        except GH.GitHubError as e:
            return SyncResult(repo, Outcome.FAILED, f"아무것도 지우지 않았습니다. {e}")
    if repo.exists():
        try:
            move_to_trash(repo)
        except OSError as e:
            left = "폴더와 GitHub 저장소는 그대로 있습니다." if slug and not gone else "폴더는 그대로 있습니다."
            return SyncResult(repo, Outcome.FAILED, f"{e}\n{left}")
        done.append("폴더를 휴지통으로 옮김")
    else:
        done.append("폴더는 이미 없음")
    if slug and not gone:
        try:
            GH.delete_repo(slug)
        except GH.RepoNotFound:
            gone = True
        except GH.GitHubError as e:
            return SyncResult(repo, Outcome.FAILED, f"{done[0]}. {e}")
    if slug:
        done.append(f"GitHub 저장소 {slug} 는 GitHub 에 없어 건너뜀" if gone else f"GitHub 저장소 {slug} 삭제")
    return SyncResult(repo, Outcome.SUCCESS, " · ".join(done))


def delete_folder(repo: Path, containers: list[Path]) -> SyncResult:
    """창 밖(명령줄·AI 도구)에서 폴더만 휴지통으로 옮기고 작업 기록에 남긴다. 성공이 아니면 폴더는 그대로다.

    창의 is_busy 처럼 이 저장소나 이 저장소가 들어 있는 저장소(containers)를 다른 곳에서 작업 중이면 건너뛴다.
    잠금 파일이 .git 안에 열려 있으면 윈도우가 폴더를 옮기지 못하므로, 확인만 하고 푼 뒤에 옮긴다.
    """
    try:
        for r in (repo, *containers):
            with repo_lock(r):
                pass
        result = delete(repo, None) if can_delete(repo) else SyncResult(repo, Outcome.SKIPPED, NOT_DELETABLE)
    except Busy as e:
        result = SyncResult(repo, Outcome.SKIPPED, str(e))
    journal.record(ACTION, result)
    return result
