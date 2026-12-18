"""관리 대상: 관리 폴더(여러 곳), 개별 저장소, 관리 제외 경로, 그룹.

settings.json 의 키
  roots    관리 폴더. 이 아래에서 저장소를 찾는다
  repos    개별로 등록한 저장소
  excludes 관리 제외 경로. 이 경로와 그 아래는 찾지 않고 목록에서도 뺀다
  groups   [{name, repos, sync_mode, sync_minutes, sync_time}]. 그룹마다 자동 동기화를 따로 둔다(기본 끔)

roots 키가 없으면 예전 판이 쓰던 "home" 하나를 관리 폴더로 본다. "home" 은 읽기만 하고 바꾸지 않으므로
옛 판으로 되돌려도 그대로 쓸 수 있다. 화면에서 등록하는 경로는 실경로(심볼릭 링크를 푼 경로)로 저장하고,
목록을 만들 때는 실경로가 같은 저장소를 한 번만 넣는다. 등록을 풀어도 파일은 지우지 않는다.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

from . import settings
from .git import find_repos
from .schedule import SYNC_MODES


def real(path: Path | str) -> Path:
    """심볼릭 링크를 푼 실경로. 같은 폴더를 가리키는 경로는 모두 같은 값이 된다."""
    return Path(path).expanduser().resolve()


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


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
    roots: list[Path] = field(default_factory=list)
    repos: list[Path] = field(default_factory=list)
    excludes: list[Path] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)

    @classmethod
    def single(cls, home: Path) -> Config:
        """폴더 하나만 보는 관리 대상(명령줄 --home, 처음 실행)."""
        return cls([Path(home)])

    # ---------------------------------------------------------------- 관리 폴더·개별 저장소·제외

    def covered(self, path: Path) -> bool:
        """관리 폴더 안에 있어 따로 등록하지 않아도 찾는 경로인지."""
        p = real(path)
        return any(_inside(p, real(r)) for r in self.roots)

    def add_root(self, path: Path | str) -> None:
        p = real(path)
        if all(real(r) != p for r in self.roots):
            self.roots.append(p)
        self.excludes = [e for e in self.excludes if e != p]

    def remove_root(self, path: Path) -> None:
        p = real(path)
        self.roots = [r for r in self.roots if real(r) != p]

    def add_repo(self, path: Path | str) -> None:
        """저장소 하나를 관리 대상에 넣는다. 제외해 두었으면 제외를 푼다."""
        p = real(path)
        self.excludes = [e for e in self.excludes if e != p]
        if not self.covered(p) and p not in self.repos:
            self.repos.append(p)

    def register(self, path: Path, known: set[Path]) -> str | None:
        """끌어다 놓은 폴더를 개별 저장소로 넣는다. 넣지 못하면 그 까닭을 돌려준다.

        known 은 지금 목록에 있는 저장소의 실경로다. 관리 폴더 안에서 이미 찾은 저장소는 다시 넣지 않는다.
        """
        p = real(path)
        if not p.is_dir():
            return "폴더가 아님"
        if not (p / ".git").exists():
            return "Git 저장소(맨 위 폴더)가 아님. 여러 저장소를 담은 폴더는 「관리 대상」 창에서 관리 폴더로 넣음"
        if p in known:
            return "이미 관리 대상임"
        if any(e != p and _inside(p, e) for e in self.excludes):
            return "관리 제외한 폴더 안에 있음. 「관리 대상」 창의 「관리 제외」 탭에서 풀 수 있음"
        self.add_repo(p)
        return None

    def unregister(self, repo: Path) -> None:
        """저장소를 관리 대상에서 뺀다. 관리 폴더 안의 저장소는 관리 제외에 넣어 다시 찾지 않게 한다.

        그룹 소속도 함께 지운다. 파일은 건드리지 않는다.
        """
        p = real(repo)
        self.repos = [r for r in self.repos if r != p]
        self.leave_groups(p)
        if self.covered(p):
            self.add_exclude(p)

    def add_exclude(self, path: Path | str) -> None:
        p = real(path)
        if p not in self.excludes:
            self.excludes.append(p)

    def remove_exclude(self, path: Path) -> None:
        self.excludes = [e for e in self.excludes if e != path]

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
        """관리 대상 저장소. 관리 폴더를 매번 다시 훑으므로 새로 받은 저장소도 바로 들어온다.

        관리 폴더 순서, 그다음 개별 저장소 순서다. 실경로가 같은 저장소는 처음 것만 둔다.
        """
        skip = set(self.excludes)
        seen: set[Path] = set()
        out: list[Path] = []

        def add(repo: Path) -> None:
            key = real(repo)
            if key not in seen and not any(_inside(key, e) for e in skip):
                seen.add(key)
                out.append(repo)

        for root in self.roots:
            if root.is_dir():
                for repo in find_repos(root, skip):
                    add(repo)
        for repo in self.repos:
            if (repo / ".git").exists():
                add(repo)
        return out

    def missing(self) -> list[tuple[str, Path]]:
        """폴더가 없어(지웠거나 옮겼거나 외장 디스크를 뺐거나) managed() 가 건너뛰는 관리 폴더·개별 저장소.

        (종류, 경로) 목록. 등록은 그대로 두고 화면에 알리기만 하며, 경로가 다시 생기면 빠진다.
        """
        return ([("관리 폴더", r) for r in self.roots if not r.is_dir()]
                + [("개별 저장소", r) for r in self.repos if not r.is_dir()])

    def targets(self, groups: list[str] | None = None) -> list[Path]:
        """작업할 저장소. groups 가 None 이면 관리 대상 전부, 아니면 그 그룹들의 합집합(한 저장소는 한 번만)."""
        repos = self.managed()
        return repos if groups is None else self.group_repos(groups, repos)

    def name(self, repo: Path) -> str:
        """저장소 이름. 관리 폴더 안이면 그 폴더 기준 경로(group/repo 처럼 / 로 잇는다), 아니면 폴더 이름."""
        for root in self.roots:
            if root in repo.parents:
                return repo.relative_to(root).as_posix()
        return repo.name

    def summary(self) -> str:
        parts = [f"관리 폴더 {len(self.roots)}곳"]
        if self.repos:
            parts.append(f"개별 저장소 {len(self.repos)}개")
        if self.groups:
            parts.append(f"그룹 {len(self.groups)}개")
        return " · ".join(parts)

    def describe(self) -> str:
        """말풍선에 보일 경로 목록."""
        lines = [f"관리 폴더  {r}" for r in self.roots] + [f"개별 저장소  {r}" for r in self.repos]
        lines += [f"관리 제외  {e}" for e in self.excludes]
        return "\n".join(lines) or "관리 대상이 없습니다"


def _paths(raw) -> list[Path]:
    return [Path(p) for p in raw if isinstance(p, str) and p] if isinstance(raw, list) else []


def load(fallback: Path | None = None) -> Config:
    """저장된 관리 대상. roots 를 저장한 적이 없으면 예전의 홈 폴더(없으면 fallback) 하나를 관리 폴더로 본다."""
    data = settings.load()
    if isinstance(data.get("roots"), list):
        roots = _paths(data["roots"])
    else:
        home = settings.get_home() or fallback
        roots = [home] if home else []
    groups = [g for g in (_group(r) for r in data.get("groups") or []) if g is not None]
    return Config(roots, _paths(data.get("repos")), _paths(data.get("excludes")), groups)


def save(c: Config) -> None:
    data = settings.load()  # 다른 설정(home, automation 등)은 그대로 둔다
    data["roots"] = [str(r) for r in c.roots]
    data["repos"] = [str(r) for r in c.repos]
    data["excludes"] = [str(e) for e in c.excludes]
    data["groups"] = [asdict(g) for g in c.groups]
    settings.save(data)
