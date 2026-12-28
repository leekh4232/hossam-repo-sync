"""관리 대상: 하나씩 등록한 git 저장소와 그룹.

settings.json 의 키
  repos    등록한 저장소
  groups   [{name, repos, sync_mode, sync_minutes, sync_time}]. 그룹마다 자동 동기화를 따로 둔다(기본 끔)

예전 판의 관리 폴더(roots, home)와 관리 제외(excludes)는 load() 가 한 번 등록 목록으로 옮기고 지운다.
등록하는 경로는 실경로(심볼릭 링크를 푼 경로)로 저장하고, 목록을 만들 때는 실경로가 같은 저장소를 한 번만 넣는다.
등록을 풀어도 파일은 지우지 않는다.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

from . import settings
from .git import find_repos
from .schedule import SYNC_MODES


def real(path: Path | str) -> Path:
    """심볼릭 링크를 푼 실경로. 같은 폴더를 가리키는 경로는 모두 같은 값이 된다."""
    return Path(path).expanduser().resolve()


def same(a: Path, b: Path) -> bool:
    """같은 폴더인지. 맥·윈도우에서는 대소문자나 한글 조합 방식(NFC·NFD)만 다른 경로도 같은 폴더다."""
    try:
        return a == b or a.samefile(b)
    except OSError:
        return False  # 하나라도 폴더가 없으면 글자로만 견준다


def holds(outer: Path, inner: Path) -> bool:
    """inner 가 outer 폴더 안에 있는지. 같은 폴더면 거짓."""
    return any(same(outer, p) for p in real(inner).parents)


def has_git(repo: Path) -> bool:
    """폴더에 .git 이 있는지. 권한이 없어 볼 수 없으면 있는 것으로 보아, 말없이 빠지지 않고 그 저장소의 실패로 알려지게 한다."""
    try:
        (repo / ".git").stat()
    except OSError as e:
        # 윈도우의 21 은 드라이브에 디스크가 없음(errno 로는 권한 없음과 같다)
        return isinstance(e, PermissionError) and getattr(e, "winerror", None) != 21
    return True


@dataclass
class Group:
    name: str
    repos: list[str] = field(default_factory=list)  # 실경로
    sync_mode: str = "off"  # 자동 동기화는 사용자가 직접 켜야만 동작한다
    sync_minutes: int = 60
    sync_time: str = "09:00"

    def members(self) -> set[Path]:
        return {Path(p) for p in self.repos}


def _group(raw) -> Group | None:
    if not isinstance(raw, dict) or not str(raw.get("name") or "").strip():
        return None
    known = {f.name for f in fields(Group)}
    try:
        g = Group(**{k: v for k, v in raw.items() if k in known})
        g.repos = [str(p) for p in g.repos]
        datetime.strptime(g.sync_time, "%H:%M")
        if g.sync_mode not in SYNC_MODES or int(g.sync_minutes) < 1:
            raise ValueError
    except (TypeError, ValueError):
        # 손으로 고쳐 망가진 일정은 끔으로 두되, 그룹과 소속은 잃지 않는다
        g = Group(str(raw["name"]), [str(p) for p in raw.get("repos") or [] if isinstance(p, str)])
    return g


@dataclass
class Config:
    repos: list[Path] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)

    # ---------------------------------------------------------------- 등록한 저장소

    def _has(self, p: Path) -> bool:
        return any(same(p, r) for r in self.repos)

    def add_repo(self, path: Path | str) -> None:
        p = real(path)
        if not self._has(p):
            self.repos.append(p)

    def register(self, path: Path) -> str | None:
        """끌어다 놓거나 고른 폴더를 저장소로 등록한다. 넣지 못하면 그 까닭을 돌려준다."""
        p = real(path)
        if not p.is_dir():
            return "폴더가 아님"
        if not (p / ".git").exists():
            return "Git 저장소(맨 위 폴더)가 아님. 여러 저장소를 담은 폴더는 저장소 폴더를 하나씩 등록함"
        if self._has(p):
            return "이미 관리 대상임"
        self.add_repo(p)
        return None

    def unregister(self, repo: Path) -> None:
        """저장소의 등록을 풀고 그룹 소속도 지운다. 파일은 건드리지 않는다."""
        p = real(repo)
        self.repos = [r for r in self.repos if r != p]
        self.leave_groups(p)

    # ---------------------------------------------------------------- 그룹

    def group(self, name: str) -> Group | None:
        return next((g for g in self.groups if g.name == name), None)

    def group_repos(self, names: list[str], repos: list[Path]) -> list[Path]:
        """그룹들에 든 저장소. 여러 그룹에 든 저장소도 한 번만, repos 순서로."""
        wanted: set[Path] = set()
        for name in names:
            g = self.group(name)
            if g is not None:
                wanted |= g.members()
        return [r for r in repos if real(r) in wanted]

    def set_member(self, name: str, repo: Path, on: bool) -> None:
        g = self.group(name)
        if g is None:
            return
        p = str(real(repo))
        if on and p not in g.repos:
            g.repos.append(p)
        elif not on and p in g.repos:
            g.repos.remove(p)

    def leave_groups(self, repo: Path) -> None:
        p = str(real(repo))
        for g in self.groups:
            g.repos = [r for r in g.repos if r != p]

    def groups_of(self, repo: Path) -> list[str]:
        p = real(repo)
        return [g.name for g in self.groups if p in g.members()]

    # ---------------------------------------------------------------- 목록

    def managed(self) -> list[Path]:
        """관리 대상 저장소. 등록한 순서이고, 폴더가 없거나 git 저장소가 아니면 건너뛴다. 같은 폴더면 처음 것만 둔다."""
        out: list[Path] = []
        for repo in self.repos:
            if has_git(repo) and not any(same(repo, r) for r in out):
                out.append(repo)
        return out

    def inside(self, repo: Path) -> list[Path]:
        """repo 폴더 안에 든 다른 등록 저장소. 폴더를 지우면 함께 없어진다."""
        return [r for r in self.repos if holds(repo, r)]

    def related(self, repo: Path) -> list[Path]:
        """repo 안에 들었거나 repo 가 들어 있는 다른 등록 저장소. 이 중 하나라도 작업 중이면 repo 폴더를 지우지 않는다."""
        return [r for r in self.repos if holds(repo, r) or holds(r, repo)]

    def missing(self) -> list[Path]:
        """폴더가 없어(지웠거나 옮겼거나 외장 디스크를 뺐거나) managed() 가 건너뛰는 저장소.

        등록은 그대로 두고 화면에 알리기만 하며, 경로가 다시 생기면 빠진다.
        """
        return [r for r in self.repos if not r.is_dir()]

    def targets(self, groups: list[str] | None = None) -> list[Path]:
        """작업할 저장소. groups 가 None 이면 관리 대상 전부, 아니면 그 그룹들의 합집합(한 저장소는 한 번만)."""
        repos = self.managed()
        return repos if groups is None else self.group_repos(groups, repos)

    def summary(self) -> str:
        parts = [f"저장소 {len(self.repos)}개"]
        if self.groups:
            parts.append(f"그룹 {len(self.groups)}개")
        return " · ".join(parts)

    def describe(self) -> str:
        """말풍선에 보일 경로 목록."""
        return "\n".join(str(r) for r in self.repos) or "등록한 저장소가 없습니다"


def _paths(raw) -> list[Path]:
    return [Path(p) for p in raw if isinstance(p, str) and p] if isinstance(raw, list) else []


_OLD_KEYS = ("roots", "home", "excludes")


def _migrate(data: dict) -> None:
    """예전 판의 관리 폴더 아래에서 지금 찾아지는 저장소를 등록 목록으로 옮긴다. 다시 불러도 결과가 같다.

    관리 폴더(roots, 그보다 옛 판은 roots 대신 home 하나)와 관리 제외(excludes)는 지우고, 관리 제외에 든 저장소는
    옮기지 않는다. 이미 등록한 저장소와 그룹은 그대로 두며, 옮긴 저장소도 실경로로 넣으므로 그룹 소속이 이어진다.
    폴더가 없는(외장 디스크를 뺀) 관리 폴더만 roots 에 남겨 두어 폴더가 다시 생긴 뒤에 옮긴다.
    """
    if not any(k in data for k in _OLD_KEYS):
        return
    roots = _paths(data["roots"]) if isinstance(data.get("roots"), list) else _paths([data.get("home")])
    if "home" not in data and roots and not any(r.is_dir() for r in roots):
        return  # 남겨 둔 관리 폴더가 아직 없으면 할 일이 없다
    excludes = [real(e) for e in _paths(data.get("excludes"))]
    registered = _paths(data.get("repos"))
    have = {real(r) for r in registered}
    moved: list[Path] = []
    skip = set(excludes)
    for root in (r for r in roots if r.is_dir()):
        for repo in find_repos(root, skip):
            p = real(repo)
            if p not in have:
                have.add(p)
                moved.append(p)
    for k in _OLD_KEYS:
        data.pop(k, None)
    data["repos"] = [str(r) for r in moved + registered]
    if left := [r for r in roots if not r.is_dir()]:
        data["roots"] = [str(r) for r in left]
        data["excludes"] = [str(e) for e in excludes]


def _config(data: dict) -> Config:
    saved = data.get("groups")
    groups = [g for g in map(_group, saved if isinstance(saved, list) else []) if g is not None]
    return Config(_paths(data.get("repos")), groups)


def load() -> Config:
    """저장된 관리 대상. 예전 판의 관리 폴더가 남아 있으면 먼저 등록 목록으로 옮겨 저장한다."""
    data = settings.load()
    if any(k in data for k in _OLD_KEYS):
        with settings.edit() as data:
            _migrate(data)
    return _config(data)


@contextmanager
def edit():
    """설정 파일을 잠근 채 지금의 관리 대상을 읽어 넘기고, 블록에서 고친 것을 저장한다. 다른 설정(automation 등)은 그대로 둔다."""
    with settings.edit() as data:
        _migrate(data)
        config = _config(data)
        before = copy.deepcopy(config)
        yield config
        if config != before:
            data["repos"] = [str(r) for r in config.repos]
            data["groups"] = [asdict(g) for g in config.groups]


def apply_changes(saved: Config, before: Config, after: Config, same_groups: list[tuple[Group, Group]]) -> None:
    """before 를 after 로 고친 것(더하고 뺀 저장소, 그룹의 이름·일정·소속)만 saved 에 옮긴다.

    before 를 읽은 뒤 다른 곳에서 바꾼 것은 saved 에 그대로 남는다.
    same_groups 는 before 의 그룹과 그것을 옮겨 고친 그룹의 짝이다(이름을 바꿨어도 같은 그룹인지 안다).
    """
    for repo in before.repos:
        if repo not in after.repos:
            saved.unregister(repo)
    for repo in after.repos:
        if repo not in before.repos:
            saved.add_repo(repo)
    old_of = {id(new): old for old, new in same_groups}
    pairs = [(old_of.get(id(g)) or Group(g.name), g) for g in after.groups]
    gone = {g.name for g in before.groups} - {old.name for old, _new in pairs}
    saved.groups = [g for g in saved.groups if g.name not in gone]
    # 이름을 서로 맞바꿨을 수 있어, 고칠 그룹을 모두 찾은 뒤에 고친다
    for old, new, target in [(old, new, saved.group(old.name)) for old, new in pairs]:
        if target is None:  # 새 그룹이거나, 다른 곳에서 지운 그룹. 지운 그룹은 여기서 고쳤을 때만 되살린다
            if new != old or old not in before.groups:
                saved.groups.append(copy.deepcopy(new))
            continue
        for name in ("name", "sync_mode", "sync_minutes", "sync_time"):
            if getattr(new, name) != getattr(old, name):
                setattr(target, name, getattr(new, name))
        target.repos = [r for r in target.repos if r in new.repos or r not in old.repos]
        target.repos += [r for r in new.repos if r not in old.repos and r not in target.repos]


def save(c: Config) -> None:
    """관리 대상을 통째로 바꾼다. 읽은 것을 고쳐 저장할 때는 edit() 를 쓴다."""
    with edit() as config:
        config.repos, config.groups = c.repos, c.groups
