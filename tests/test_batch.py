import threading

from conftest import commit, g, write

from repo_sync.core import batch as B


def _repo(path, origin=None):
    g(path.parent, "init", "-q", str(path))
    commit(path, "a.txt", "a\n")
    if origin:
        g(path, "remote", "add", "origin", origin)
    return path


def test_url_key_treats_same_remote_alike():
    keys = {B._url_key(u) for u in ("git@github.com:Owner/Repo.git", "https://github.com/owner/repo/",
                                     "ssh://git@github.com/owner/repo.git", "https://user@github.com/owner/repo")}
    assert keys == {"github.com/owner/repo"}
    assert B._url_key("ssh://git@host:2222/a/b.git") == "host:2222/a/b"  # 포트는 주소의 일부로 남는다


def test_groups_tie_worktrees_same_remote_and_submodules(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    remotes = tmp_path / "remotes"
    a = _repo(home / "a", "https://github.com/me/a.git")
    a2 = _repo(home / "a2", "git@github.com:me/a")  # a 와 같은 원격
    b = _repo(home / "b")
    bw = home / "bw"
    g(b, "worktree", "add", "-q", "-b", "side", str(bw))  # b 의 워크트리
    c = _repo(home / "c", str(remotes / "c.git"))
    p = _repo(home / "p", str(remotes / "p.git"))
    write(p, ".gitmodules", '[submodule "s"]\n\tpath = s\n\turl = ../c.git\n')  # 상위 저장소 원격 기준 주소 → c
    q = _repo(home / "q")
    write(q, ".gitmodules", '[submodule "s"]\n\tpath = s\n\turl = https://github.com/me/a\n')  # a 와 이어짐
    solo = _repo(home / "solo")
    assert B.groups([a, b, c, p, solo, a2, bw, q]) == [[a, a2, q], [b, bw], [c, p], [solo]]


def test_run_many_runs_groups_at_once_keeps_order_and_stops(tmp_path):
    repos = [_repo(tmp_path / n) for n in ("x", "y", "z")]  # 서로 상관없는 저장소
    together = threading.Barrier(3, timeout=20)  # 셋이 동시에 돌지 않으면 시간이 지나 실패한다
    started = []

    def job(repo):
        together.wait()
        return repo.name

    assert B.run_many(repos, job, started.append) == ["x", "y", "z"]  # 끝난 순서와 상관없이 저장소 순서
    assert sorted(started) == repos

    first, second = _repo(tmp_path / "s1", "https://h/o/s"), _repo(tmp_path / "s2", "https://h/o/s")
    stop, ran = threading.Event(), []

    def stopping(repo):
        ran.append(repo)
        stop.set()  # 첫 저장소를 하는 동안 중지를 누른 셈
        return repo.name

    assert B.run_many([first, second], stopping, stop=stop) == ["s1"] and ran == [first]
