"""원격 전송 진행률: git 의 진행 줄 해석, 실제 git 으로 한 전송, 화면의 막대."""
import os
import sys
import threading
import time

import pytest
from conftest import commit, g, remote_change

from repo_sync.core import create as C
from repo_sync.core import git as G
from repo_sync.core import progress as P
from repo_sync.core import sync as S
from repo_sync.core.proc import run
from repo_sync.core.sync import Outcome


@pytest.fixture
def seen():
    """전송 상태의 변화를 모두 적어 둔다. 마지막에는 남은 전송이 없어야 한다."""
    log = []
    P.subscribe(log.append)
    yield log
    P._listeners.remove(log.append)
    assert not P._active


def feed(*chunks, action="클론"):
    """조각들을 차례로 넣고 그때마다의 (글, %) 를 돌려준다."""
    out = []
    with P.transfer("repo", action) as t:
        for c in chunks:
            t.feed(c)
            out.append((t.state.stage, t.state.percent))
    return out


def test_clone_phases_never_go_back():
    states = feed(
        b"Cloning into 'x'...\n",
        b"remote: Enumerating objects: 1802, done.        \n",
        b"remote: Counting objects:  50% (901/1802)        \r",
        b"remote: Compressing objects: 100% (1802/1802), done.        \n",
        b"Receiving objects:   0% (1/1802)\r",
        b"Receiving objects:  50% (901/1802), 20.00 MiB | 4.00 MiB/s\r",
        b"Receiving objects: 100% (1802/1802), 40.98 MiB | 4.00 MiB/s, done.\n",
        b"Resolving deltas:   0% (0/10)\r",
        b"Resolving deltas: 100% (10/10), done.\n",
        b"Updating files:   1% (1/100)\r",
        b"Updating files: 100% (100/100), done.\n")
    assert [p for _s, p in states] == [None] * 4 + [0, 42, 85, 85, 95, 95, 100]
    assert states[0][0] == "원격에 연결하는 중" and states[2][0] == "원격에서 준비하는 중"


def test_push_phases():
    states = feed(
        b"Counting objects: 100% (5/5), done.\n",
        b"Compressing objects: 100% (5/5), done.\n",
        b"Writing objects:  50% (1/2)\r",
        b"Writing objects: 100% (2/2), done.\n",
        b"remote: Resolving deltas:  50% (1/2)        \r",
        action="Push")
    assert [p for _s, p in states] == [None, 15, 55, 95, 97]


def test_split_chunks_and_korean_git():
    data = "오브젝트를 받는 중:  40% (4/10), 1.00 MiB | 2.00 MiB/s\r".encode()
    assert feed(data[:5], data[5:30], data[30:])[-1] == ("받는 중", 34)
    with P.transfer("repo", "Pull") as t:
        t.feed("오브젝트를 받는 중: 100% (10/10), 1.00 MiB | 2.00 MiB/s, 완료.\n".encode())
        assert t.state.amount == "1.00 MiB | 2.00 MiB/s"


def test_second_round_does_not_rewind():
    """서브모듈까지 받으면 단계가 처음부터 되풀이된다."""
    assert feed(b"Receiving objects: 100% (9/9), done.\n", b"Receiving objects:  10% (1/9)\r")[-1][1] == 85


def test_other_lines_are_ignored():
    assert feed(b"remote: warning: 50% of quota used\r\n", b"From github.com:a/b\n",
                b"fatal: something: 12% (1/2)\n")[-1] == ("원격에 연결하는 중", None)


def test_transfers_get_an_hour(world, monkeypatch):
    used = {}
    monkeypatch.setattr(G, "run", lambda args, **k: used.setdefault(args[3], k["timeout"]) and run(args, **k))
    remote_change(world, "r.txt", "r\n")
    commit(world.mine, "l.txt", "l\n")
    assert S.sync_repo(world.mine, "m").outcome is Outcome.SUCCESS
    assert {used[c] for c in ("fetch", "merge", "push")} == {3600} and used["status"] == 60


def test_clean_keeps_only_errors():
    err = ("Cloning into 'x'...\nremote: Enumerating objects: 5, done.        \n"
           "Receiving objects:  10% (1/9)\rReceiving objects:  20% (2/9), 1.00 MiB | 1.00 MiB/s\r"
           "error: RPC failed\nfatal: early EOF\n")
    assert P.clean(err).strip() == "error: RPC failed\nfatal: early EOF"


def test_transfer_is_removed_on_error_and_not_revived(seen):
    with pytest.raises(ValueError):
        with P.transfer("repo", "Push") as t:
            raise ValueError
    t.feed(b"Writing objects:  50% (1/2)\r")
    assert seen[0] and all(not s for s in seen[1:])


def test_run_streams_stderr_and_times_out():
    code = ("import sys,time\nsys.stdout.write('o' * 200000)\nsys.stderr.write('a\\r')\nsys.stderr.flush()\n"
            "time.sleep(0.5)\nsys.stderr.write('b')\nsys.exit(3)")
    got = []
    r = run([sys.executable, "-c", code], on_err=lambda d: got.append((time.monotonic(), d)))
    assert (r.code, len(r.out), r.err) == (3, 200000, "a\rb")
    assert got[-1][0] - got[0][0] > 0.3  # 끝난 뒤 한꺼번에가 아니라 나오는 대로 받았다
    assert run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5, on_err=got.append).code == 124
    assert run(["no-such-command-xyz"], on_err=got.append).code == 127


def percents(seen, action):
    return [s.percent for snap in seen for s in snap if s.action == action and s.percent is not None]


def add_files(repo, prefix, n=400):
    for i in range(n):
        (repo / f"{prefix}{i}.bin").write_bytes(os.urandom(2000))
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", prefix)


def test_real_push_pull_clone_report_progress(world, seen):
    add_files(world.mine, "p")
    assert S.push_repo(world.mine).outcome is Outcome.SUCCESS
    add_files(world.other, "q")
    g(world.other, "pull", "-q", "--no-rebase", "--no-edit")
    g(world.other, "push", "-q")
    assert S.pull_repo(world.mine).outcome is Outcome.SUCCESS
    # 로컬 경로를 그대로 주면 git 이 파일을 복사해 버리므로 file:// 로 실제 전송을 하게 한다
    C.clone_repo(world.home, world.remote.as_uri(), "copy")
    for action in ("Push", "Pull", "클론"):
        found = percents(seen, action)
        assert len(set(found)) > 10, action
        assert found == sorted(found), action


def test_errors_have_no_progress_text(world, seen):
    remote_change(world, "a.txt", "two\n")
    commit(world.mine, "b.txt", "b\n")
    r = S.push_repo(world.mine)
    assert r.outcome is Outcome.FAILED and "[rejected]" in r.detail and "%" not in r.detail
    with pytest.raises(G.GitError) as e:
        C.clone_repo(world.home, (world.tmp / "none.git").as_uri(), "none")
    assert str(e.value).startswith("fatal:")


# ---------------------------------------------------------------- 화면

@pytest.fixture
def bar():
    from PySide6.QtWidgets import QApplication, QDialog, QVBoxLayout

    from repo_sync.ui.transfer_bar import TransferBar
    app = QApplication.instance() or QApplication([])
    w = QDialog()
    b = TransferBar(w)
    QVBoxLayout(w).addWidget(b)
    w.show()

    def settle(cond):
        end = time.time() + 5
        while not cond():
            assert time.time() < end
            app.processEvents()
            time.sleep(0.01)

    b.settle = settle
    yield b
    w.close()


def test_bar_shows_percent_then_hides(bar):
    with P.transfer("repo", "Pull") as t:
        bar.settle(lambda: not bar.isHidden())
        assert bar.bar.maximum() == 0 and "repo" in bar.text.text() and "Pull" in bar.text.text()
        # 작업 스레드에서 온 진행률도 화면 스레드에서 그려진다
        worker = threading.Thread(target=t.feed, args=(b"Receiving objects:  50% (1/2), 1.00 MiB | 1.00 MiB/s\r",))
        worker.start()
        worker.join()
        bar.settle(lambda: bar.percent.text() == "42%")
        assert (bar.bar.maximum(), bar.bar.value()) == (100, 42) and "1.00 MiB" in bar.text.text()
    assert bar.isHidden()


def test_bar_does_not_mix_repos(bar):
    with P.transfer("one", "Pull") as one, P.transfer("two", "Pull") as two:
        two.feed(b"Receiving objects:  40% (4/10)\r")
        bar.settle(lambda: not bar.isHidden())
        assert "two" in bar.text.text() and "외 1개" in bar.text.text()
        one.feed(b"Receiving objects:  10% (1/10)\r")
        assert "two" in bar.text.text() and bar.bar.value() == 34
    assert bar.isHidden()


def test_bar_skips_instant_transfers(bar):
    from repo_sync.ui import transfer_bar
    with P.transfer("repo", "원격 확인"):
        pass
    assert bar.isHidden() and not transfer_bar._get_hub().delay.isActive()


def test_bar_shows_whole_job_and_tells_transfer_in_text(bar):
    """전체 개수를 아는 작업이면 막대는 전체 진행이고, 전송 중인 저장소와 % 는 글로 보인다."""
    from repo_sync.ui.transfer_bar import Task
    job = Task("정기작업")
    job.update()
    assert not bar.isHidden() and bar.bar.maximum() == 0  # 전체를 모르면 움직이는 막대
    job.update(2, 5, "alpha")
    assert bar.text.text() == "정기작업 3/5  ·  alpha"
    with P.transfer("alpha", "Push") as t:
        t.feed(b"Writing objects:  50% (1/2), 1.00 MiB | 2.00 MiB/s\r")
        assert (bar.bar.value(), bar.bar.maximum()) == (2, 5) and bar.percent.isHidden()
        assert bar.text.text() == "정기작업 3/5  ·  alpha  ·  Push  ·  올리는 중 55%  1.00 MiB | 2.00 MiB/s"
        job.end()  # 개수를 아는 작업이 없으면 전송의 % 가 막대가 된다
        assert (bar.bar.value(), bar.bar.maximum(), bar.percent.text()) == (55, 100, "55%")
    assert bar.isHidden()
