"""서브모듈 찾기, 따라갈 가지 정하기, 가지에 올리기. 받기·올리기 순서는 sync 가 정한다."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .git import NET_TIMEOUT, git, git_run


@dataclass
class Submodule:
    dir: Path  # 서브모듈 폴더
    path: str  # 상위 저장소 기준 경로(/ 로 구분)
    recorded: str  # 상위 저장소(index)에 기록된 커밋
    branch: str | None  # .gitmodules 의 branch. "." 이면 상위 저장소와 같은 이름

    @property
    def initialized(self) -> bool:
        """받아서 저장소가 된 서브모듈인지. 아직 받지 않았으면 빈 폴더(또는 무시된 파일만 남은 폴더)다."""
        return (self.dir / ".git").exists()


def listing(repo: Path | str) -> list[Submodule]:
    """저장소에 기록된 서브모듈. .gitmodules 에 적히지 않아 받을 주소를 모르는 것은 뺀다."""
    repo = Path(repo)
    if not (repo / ".gitmodules").is_file():
        return []
    r = git_run(repo, "config", "-f", ".gitmodules", "-z", "--get-regexp", r"^submodule\..*\.path$")
    names = {}
    for entry in r.text.split("\0") if r.ok else []:
        key, _, path = entry.partition("\n")
        if path:
            names[path] = key.removeprefix("submodule.").removesuffix(".path")
    out = []
    for line in git(repo, "ls-files", "-s", "-z").split("\0"):
        if not line.startswith("160000 "):
            continue
        meta, path = line.split("\t", 1)
        _mode, sha, stage = meta.split()
        if stage != "0" or path not in names:  # 충돌 중인 포인터는 병합이 끝난 뒤에 다룬다
            continue
        b = git_run(repo, "config", "-f", ".gitmodules", "--get", f"submodule.{names[path]}.branch")
        out.append(Submodule(repo / path, path, sha, (b.text.strip() or None) if b.ok else None))
    return out


def target_branch(sub: Submodule, parent: Path, learn: bool = False) -> str | None:
    """서브모듈이 따라갈 가지. .gitmodules 의 branch, 없으면 원격(origin)의 기본 가지. 모르면 None.

    learn 이 참이면 기본 가지를 아직 모를 때 원격에 물어본다.
    """
    if sub.branch == ".":
        r = git_run(parent, "symbolic-ref", "--short", "-q", "HEAD")
        return (r.text.strip() or None) if r.ok else None
    if sub.branch:
        return sub.branch
    r = git_run(sub.dir, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")
    if not r.ok and learn:
        git_run(sub.dir, "remote", "set-head", "origin", "--auto", timeout=NET_TIMEOUT)
        r = git_run(sub.dir, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")
    return (r.text.strip().removeprefix("origin/") or None) if r.ok else None


def attach_target(sub: Submodule, parent: Path, learn: bool = False) -> tuple[str | None, str | None]:
    """따라갈 가지(target_branch)를 정해 attach 한다. (가지, 실패 까닭) — 성공하면 까닭이 None."""
    branch = target_branch(sub, parent, learn)
    return branch, (attach(sub, branch) if branch else "따라갈 가지를 알 수 없음")


def attach(sub: Submodule, branch: str) -> str | None:
    """가지 없이(분리된 HEAD) 있는 서브모듈을 branch 가지에 올리고 origin 의 같은 가지를 추적하게 한다. 실패하면 까닭.

    가지가 이미 있으면 그 가지로 옮기고, 없으면 지금 커밋에서 새로 만든다. 지금 커밋은 버리지 않는다.
    커밋 안 된 변경과 겹쳐 옮길 수 없으면 git 이 거부하고, 그 까닭을 돌려준다.
    """
    remote = f"origin/{branch}"
    if not git_run(sub.dir, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}").ok:
        return f"원격에 {branch} 가지가 없음"
    exists = git_run(sub.dir, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").ok
    r = git_run(sub.dir, "switch", "-q", *([] if exists else ["-c"]), branch)
    if not r.ok:
        return r.message
    if not git_run(sub.dir, "rev-parse", "-q", "--verify", "@{u}").ok:
        r = git_run(sub.dir, "branch", "-q", f"--set-upstream-to={remote}")
        if not r.ok:
            return r.message
    return None
