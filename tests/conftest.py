import os
import subprocess
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(autouse=True)
def git_env(tmp_path_factory, monkeypatch):
    """사용자의 git 설정에 기대지 않게 한다."""
    cfg = tmp_path_factory.mktemp("cfg") / "gitconfig"
    cfg.write_text(
        "[user]\n\tname = 테스트\n\temail = test@example.com\n"
        "[init]\n\tdefaultBranch = main\n"
        # 전역 무시 파일(~/.config/git/ignore)도 쓰지 않게, 없는 파일을 가리킨다
        f"[core]\n\tautocrlf = false\n\texcludesFile = {(cfg.parent / 'ignore').as_posix()}\n"
        "[protocol \"file\"]\n\tallow = always\n"
        "[commit]\n\tgpgsign = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("REPO_SYNC_CONFIG_DIR", str(tmp_path_factory.mktemp("appcfg")))


def g(repo, *args):
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, f"git {args}: {r.stderr}{r.stdout}"
    return r.stdout.strip()


def write(repo, name, text):
    p = Path(repo) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def commit(repo, name, text, msg="c"):
    write(repo, name, text)
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def world(tmp_path):
    """원격(bare) 하나와 그것을 받은 저장소 둘. mine 이 앱이 다루는 쪽, other 는 다른 컴퓨터 역할."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    home = tmp_path / "home"
    home.mkdir()
    mine = home / "mine"
    g(tmp_path, "clone", "-q", str(remote), str(mine))
    commit(mine, "a.txt", "one\n", "first")
    g(mine, "push", "-q", "-u", "origin", "main")
    other = tmp_path / "other"
    g(tmp_path, "clone", "-q", str(remote), str(other))

    class W:
        pass

    w = W()
    w.remote, w.home, w.mine, w.other, w.tmp = remote, home, mine, other, tmp_path
    return w


def register(*repos):
    """저장소를 앱 설정에 등록한다(창·명령줄·MCP 가 읽는 관리 대상)."""
    from repo_sync.core import repos as R
    config = R.load()
    for repo in repos:
        config.add_repo(repo)
    R.save(config)


def registered():
    from repo_sync.core import repos as R
    return R.load().repos


def remote_change(w, name, text, msg="remote change"):
    commit(w.other, name, text, msg)
    g(w.other, "push", "-q")


def add_lib(world):
    """원격(bare) lib.git 을 mine 의 서브모듈 lib 로 넣고 올린다. lib 에 커밋하는 다른 컴퓨터 역할 폴더를 돌려준다."""
    remote = world.tmp / "lib.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    work = world.tmp / "libwork"
    g(world.tmp, "clone", "-q", str(remote), str(work))
    commit(work, "l.txt", "1\n", "lib1")
    g(work, "push", "-q", "-u", "origin", "main")
    g(world.mine, "submodule", "add", "-q", str(remote), "lib")
    g(world.mine, "commit", "-q", "-m", "add lib")
    g(world.mine, "push", "-q")
    world.lib_remote = remote
    return work
