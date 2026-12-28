"""저장소 폴더 삭제. 폴더는 휴지통으로 보내고, 원하면 GitHub 저장소도 지운다."""
from __future__ import annotations

import os
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QFile

from . import github as GH
from . import journal
from .batch import PARALLEL
from .git import IN_PROGRESS_LABEL, GitError, git, git_dir, git_run, has_head, in_progress, parse_status
from .lock import Busy, delete_lock
from .repos import holds
from .sync import OS_JUNK, Outcome, SyncResult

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


# 다시 만들 수 있어 이름을 보일 때 뒤로 미루는 폴더. 앞에는 .env 처럼 되살릴 수 없는 것이 나오게 한다
_REBUILT = {"node_modules", "__pycache__", "venv", ".venv", "site-packages", ".pytest_cache", "build", "dist"}
# 안에 든 저장소의 종류. 앞의 둘은 잃을 것이 없어도 알린다
_REGISTERED, _CLONE, _WORKTREE, _SUBMODULE, _STORE = (
    "함께 지워지는 등록 저장소", "안에 든 저장소", "안에 든 worktree", "서브모듈", "작업 폴더에 없는 서브모듈")


def _some(names: list[str], limit: int = 5) -> str:
    return ", ".join(names[:limit] + ([f"외 {len(names) - limit}개"] if len(names) > limit else []))


@dataclass
class Info:
    """지우기 전에 알려 줄 것."""
    slug: str | None = None  # origin 의 GitHub 저장소(owner/repo)
    changes: int = 0
    in_progress: str | None = None  # 병합·리베이스 등
    hidden: list[str] = field(default_factory=list)  # skip-worktree·assume-unchanged 로 변경을 숨긴 파일
    unpushed: int = 0
    branches: list[str] = field(default_factory=list)  # push 하지 않은 커밋이 있는 브랜치
    tagged: int = 0  # 브랜치에는 없고 태그에만 있는 커밋
    stashes: int = 0
    worktrees: int = 0
    ignored: list[str] = field(default_factory=list)
    hooks: list[str] = field(default_factory=list)
    inner: list[tuple[str, str, Info]] = field(default_factory=list)  # 안에 든 저장소(종류, 이름, 정보)
    error: str = ""

    def local_only(self) -> list[str]:
        """폴더를 지우면 잃는 것. 없으면 빈 목록."""
        out = []
        if self.error:
            out.append(f"저장소 상태를 읽지 못해, push 하지 않은 내용이 있는지 알 수 없습니다: {self.error}")
        if self.changes:
            out.append(f"커밋하지 않은 변경 {self.changes}개")
        if self.in_progress:
            out.append(IN_PROGRESS_LABEL[self.in_progress])
        if self.hidden:
            out.append(f"변경을 숨긴 파일 {len(self.hidden)}개 ({_some(self.hidden)}. 바뀌었는지는 확인하지 않음)")
        if self.unpushed:
            out.append(f"push 하지 않은 커밋 {self.unpushed}개" + (f" ({_some(self.branches)})" if self.branches else ""))
        if self.tagged:
            out.append(f"태그에만 있는 커밋 {self.tagged}개 (push 했는지는 알 수 없음)")
        if self.stashes:
            out.append(f"임시 보관(stash) {self.stashes}개")
        if self.worktrees:
            out.append(f"연결된 worktree {self.worktrees}개 (저장소를 지우면 쓸 수 없게 됨)")
        if self.ignored:
            out.append(f"Git 이 무시하는 파일·폴더 {len(self.ignored)}개 ({_some(self.ignored)})")
        if self.hooks:
            out.append(f"이 저장소에만 있는 Git 훅 {len(self.hooks)}개 ({_some(self.hooks)})")
        for kind, name, info in self.inner:
            if (lost := info.local_only()) or kind in (_REGISTERED, _CLONE):
                out.append(f"{kind} {name}: " + (", ".join(lost) or "이 컴퓨터에만 있는 것 없음"))
        return out


@dataclass
class _Found:
    """저장소 하나를 읽은 것과, 이어서 읽을 곳."""
    info: Info = field(default_factory=Info)
    gitdir: Path | None = None
    nested: list[tuple[Path, str]] = field(default_factory=list)  # 바로 안에 든 저장소(폴더, 종류)
    modules: list[Path] = field(default_factory=list)  # .git 안에 받아 둔 서브모듈 저장소


def linked_worktrees(repo: Path) -> list[tuple[Path, str | None]]:
    """연결된 worktree 의 (폴더, 브랜치 없이 있으면 그 커밋)."""
    out = []
    for block in git(repo, "worktree", "list", "--porcelain").strip().split("\n\n")[1:]:  # 첫 묶음은 저장소 자신
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        out.append((Path(fields["worktree"]), fields["HEAD"] if "detached" in fields else None))
    return out


def _key(path: Path):
    """같은 폴더면 적은 모습(대소문자, 한글 조합, 윈도우의 짧은 이름)이 달라도 같은 값."""
    try:
        st = os.stat(path)
    except OSError:
        return path
    return st.st_dev, st.st_ino


def _modules(gitdir: Path) -> list[Path]:
    """.git 안에 받아 둔 서브모듈 저장소. 지금 작업 폴더에 없는 것(deinit, 다른 브랜치의 것)과 worktree 의 것도 든다."""
    out, pending = [], [gitdir / "modules", *gitdir.glob("worktrees/*/modules")]
    while pending:
        folder = pending.pop()
        for child in folder.iterdir() if folder.is_dir() else ():
            if (child / "HEAD").is_file():
                out.append(child)
                pending += [child / "modules", *child.glob("worktrees/*/modules")]
            else:  # 이름에 / 가 든 서브모듈
                pending.append(child)
    return out


def _read_commits(info: Info, repo: Path, *where: str, detached: tuple[str, ...] = ()) -> None:
    """원격에 없는 커밋과 임시 보관을 센다. where 는 작업 폴더 없이 .git 만 읽을 때의 git 옵션."""
    local = ["--branches", *(["HEAD"] if has_head(repo, *where) else []), *detached]
    unpushed = set(git(repo, *where, "rev-list", *local, "--not", "--remotes").split())
    info.unpushed = len(unpushed)
    if unpushed:
        heads = git(repo, *where, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads").splitlines()
        info.branches = [ref.removeprefix("refs/heads/") for sha, ref in map(str.split, heads) if sha in unpushed]
    info.tagged = int(git(repo, *where, "rev-list", "--count", "--tags", "--not", *local, "--remotes"))
    info.stashes = len(git_run(repo, *where, "log", "-g", "--format=%H", "refs/stash", "--").text.split())


def _own_hooks(gitdir: Path) -> list[str]:
    """직접 넣은 훅. git 이 넣는 견본과 클론할 때 git-lfs 가 저절로 넣는 것은 뺀다."""
    folder = gitdir / "hooks"
    return sorted(h.name for h in (folder.iterdir() if folder.is_dir() else ())
                  if h.is_file() and h.suffix != ".sample" and h.name not in OS_JUNK and b"git lfs" not in h.read_bytes())


def _read(repo: Path) -> _Found:
    """저장소 하나에서 잃을 것. 안에 든 저장소는 어디 있는지만 찾는다."""
    found = _Found()
    info = found.info
    try:
        # 통째로 무시하는 폴더는 안을 훑지 않고 「이름/」 하나로 나온다
        text = git(repo, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all", "--ignored=matching")
        st = parse_status(repo, text)
        ignored = [t[2:] for t in text.split("\0") if t.startswith("! ")]
        info.in_progress = in_progress(repo)
        found.gitdir = git_dir(repo)
        found.modules = _modules(found.gitdir)
        if not (found.gitdir / "commondir").exists():  # worktree 의 커밋·stash·훅은 원래 저장소의 것이다
            trees = linked_worktrees(repo)
            info.worktrees = len(trees)
            found.nested += [(p, _WORKTREE) for p, _sha in trees if p.exists() and holds(repo, p)]
            _read_commits(info, repo, detached=tuple(sha for _p, sha in trees if sha))
            info.hooks = _own_hooks(found.gitdir)
        for entry in git(repo, "ls-files", "-s", "-v", "-z").split("\0"):
            meta, _, name = entry.partition("\t")
            if " 160000 " in meta and (repo / name / ".git").exists():
                found.nested.append((repo / name, _SUBMODULE))
            elif meta and (meta[0] == "S" or meta[0].islower()) and os.path.lexists(repo / name):
                info.hidden.append(name)
        clones = {n for n in st.untracked + ignored if n.endswith("/") and (repo / n / ".git").exists()}
        found.nested += [(repo / n, _CLONE) for n in sorted(clones)]
        info.changes = st.change_count - len(clones.intersection(st.untracked))
        names = [n for n in ignored if n not in clones and Path(n).name not in OS_JUNK]
        info.ignored = sorted(names, key=lambda n: (Path(n).name in _REBUILT, n))
    except (GitError, OSError) as e:
        info.error = str(e)
    return found


def _read_store(store: Path) -> Info:
    """작업 폴더에 없는 서브모듈의 저장소에서 잃을 것."""
    info = Info()
    try:
        # 설정에 적힌 작업 폴더가 없어졌으면 git 이 멈추므로 .git 만 보게 한다
        _read_commits(info, store, "--git-dir=.", "--work-tree=.")
    except GitError as e:
        info.error = str(e)
    return info


def inspect(repo: Path, registered: list[Path]) -> Info:
    """repo 폴더를 지우면 잃는 것. 창·명령줄·AI 도구가 함께 쓴다. registered 는 그 안에 든 다른 등록 저장소.

    안에 든 저장소(등록 저장소, 서브모듈, 따로 클론한 것, worktree)도 하나씩 읽는다. 통째로 무시하는 폴더 안은
    이름만 보이고 들어가지 않으므로, 그 안의 저장소는 등록한 것만 찾는다. 원격에는 닿지 않는다.
    """
    seen = {_key(repo)}

    def first(path: Path) -> bool:
        """처음 보는 폴더인지. 한 폴더가 여러 까닭으로 나오면 먼저 나온 종류만 쓴다."""
        key = _key(path)
        new = key not in seen
        seen.add(key)
        return new

    top = _read(repo)
    info = top.info
    info.slug = GH.repo_slug(repo)
    found = [top]
    layer = [(r, _REGISTERED) for r in registered if r.exists()] + top.nested
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        while layer:
            fresh = [(path, kind) for path, kind in layer if first(path)]
            layer = []
            for (path, kind), inner in zip(fresh, pool.map(lambda e: _read(e[0]), fresh)):
                shown = path.relative_to(repo).as_posix() if kind != _REGISTERED and path.is_relative_to(repo) else path
                info.inner.append((kind, str(shown), inner.info))
                found.append(inner)
                layer += inner.nested
        seen.update(_key(f.gitdir) for f in found if f.gitdir)
        stores = [m for f in found for m in f.modules if first(m)]
        info.inner += [(_STORE, m.name, left) for m, left in zip(stores, pool.map(_read_store, stores))]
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


def delete(repo: Path, slug: str | None, related: list[Path]) -> SyncResult:
    """폴더를 휴지통으로 옮기고, slug 를 주면 그 GitHub 저장소도 지운다.

    이 저장소나 related(Config.related)를 다른 곳에서 작업 중이면 건너뛰고, 지우는 동안에는 새 작업을 시작하지 못하게 한다.
    """
    try:
        with delete_lock([repo, *related]):
            return _delete(repo, slug)
    except Busy as e:
        return SyncResult(repo, Outcome.SKIPPED, f"아무것도 지우지 않았습니다. {e}")


def _delete(repo: Path, slug: str | None) -> SyncResult:
    """잠근 뒤에 하는 삭제.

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


def delete_folder(repo: Path, related: list[Path]) -> SyncResult:
    """창 밖(명령줄·AI 도구)에서 폴더만 휴지통으로 옮기고 작업 기록에 남긴다. 성공이 아니면 폴더는 그대로다."""
    result = delete(repo, None, related) if can_delete(repo) else SyncResult(repo, Outcome.SKIPPED, NOT_DELETABLE)
    journal.record(ACTION, result)
    return result
