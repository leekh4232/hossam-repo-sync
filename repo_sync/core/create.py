"""새 저장소 만들기."""
from __future__ import annotations

import shutil
from pathlib import Path

from . import github
from .git import GitError, git, git_transfer
from .progress import transfer

GITIGNORE = """\
# OS
.DS_Store
Thumbs.db

# 편집기
.idea/
.vscode/

# Python
__pycache__/
*.pyc
.venv/

# Node
node_modules/

# 비밀 파일
.env
"""

_BAD_CHARS = set('/\\:*?"<>|')


def create_local(home: Path | str, name: str, readme: bool, gitignore: bool,
                 description: str = "") -> tuple[Path, bool]:
    """홈 폴더에 새 폴더를 만들고 git init 한다. (경로, 첫 커밋을 만들었는지)"""
    name = name.strip()
    if not name or name in (".", "..") or any(c in _BAD_CHARS for c in name):
        raise GitError("폴더 이름으로 쓸 수 없는 이름입니다")
    path = Path(home) / name
    if path.exists():
        raise GitError(f"이미 있는 폴더입니다: {path}")
    path.mkdir(parents=True)
    committed = readme or gitignore
    try:
        git(path, "init", "-q", "-b", "main")
        if readme:
            body = f"# {name}\n" + (f"\n{description.strip()}\n" if description.strip() else "")
            (path / "README.md").write_text(body, encoding="utf-8")
        if gitignore:
            (path / ".gitignore").write_text(GITIGNORE, encoding="utf-8")
        if committed:
            git(path, "add", "-A")
            git(path, "commit", "-q", "-m", "Initial commit")
    except (GitError, OSError):
        _discard_new(path)
        raise
    return path, committed


def _discard_new(path: Path) -> None:
    """만들다 실패한 새 폴더를 치운다. 남겨 두면 등록도 되지 않고 같은 이름으로 다시 만들 수도 없다."""
    for p in path.rglob("*"):
        p.chmod(0o700)  # 윈도우는 읽기 전용인 git 객체 파일을 지우지 못한다
    shutil.rmtree(path, ignore_errors=True)


def create_repo(home: Path | str, name: str, readme: bool, gitignore: bool, *,
                on_github: bool = False, github_name: str = "", description: str = "",
                private: bool = True) -> tuple[Path, str]:
    """저장소를 만들고, 원하면 GitHub 저장소도 만들어 연결한다. (경로, GitHub 주소)"""
    path, committed = create_local(home, name, readme, gitignore, description)
    url = ""
    if on_github:
        # 커밋이 없으면 올릴 것이 없으므로 원격 연결까지만 한다
        url = github.create_remote(path, github_name.strip() or name.strip(), description,
                                   private, push=committed)
    return path, url


def name_from_url(url: str) -> str:
    """원격 주소에서 폴더 이름으로 쓸 저장소 이름을 뽑는다."""
    tail = url.strip().rstrip("/").replace("\\", "/")
    tail = tail.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return tail.removesuffix(".git")


def clone_repo(home: Path | str, url: str, name: str = "") -> Path:
    """원격 저장소를 홈 폴더 안으로 받는다. 폴더 이름을 비우면 저장소 이름을 쓴다."""
    url = url.strip()
    if not url:
        raise GitError("받을 저장소 주소를 입력하세요")
    name = name.strip() or name_from_url(url)
    if not name or name in (".", "..") or any(c in _BAD_CHARS for c in name):
        raise GitError("폴더 이름으로 쓸 수 없는 이름입니다")
    path = Path(home) / name
    if path.exists():
        raise GitError(f"이미 있는 폴더입니다: {path}")
    with transfer(name, "클론") as t:
        r = git_transfer(t, home, "clone", "--", url, str(path))
    if not r.ok:
        raise GitError(r.message)
    return path
