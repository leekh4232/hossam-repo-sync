"""외부 명령: 시간 초과로 끊을 때와, 명령이 뒤에 남긴 프로그램이 출력을 쥐고 있을 때."""
import sys
import threading
import time

import pytest
from conftest import g, write

from repo_sync.core import git as G
from repo_sync.core import proc
from repo_sync.core.proc import run

# 출력을 물려받은 채 오래 도는 프로그램을 띄우고 자신은 끝난다
LEAVES_CHILD = ("import subprocess,sys\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
                "print('done')\nsys.stdout.flush()\n")


@pytest.mark.parametrize("on_err", [None, lambda _d: None])
def test_finished_command_is_not_held_by_what_it_left_running(monkeypatch, on_err):
    monkeypatch.setattr(proc, "_STOP_WAIT", 0.5)
    began = time.monotonic()
    r = run([sys.executable, "-c", LEAVES_CHILD], timeout=15, on_err=on_err)
    assert (r.code, r.text.strip()) == (0, "done") and time.monotonic() - began < 10


@pytest.mark.parametrize("on_err", [None, lambda _d: None])
def test_time_limit_holds_even_when_a_child_keeps_the_output(monkeypatch, on_err):
    monkeypatch.setattr(proc, "_STOP_WAIT", 0.5)
    began = time.monotonic()
    r = run([sys.executable, "-c", LEAVES_CHILD + "import time; time.sleep(20)"], timeout=2, on_err=on_err)
    assert r.code == 124 and time.monotonic() - began < 10


def test_readers_that_end_right_after_the_check(monkeypatch):
    """읽기 스레드가 살아 있는 것을 본 바로 뒤에 모두 끝나도, 명령이 끝나기를 기다려 결과를 돌려준다."""
    checked = []

    class EndsAfterFirstCheck(threading.Thread):
        def is_alive(self):
            if not checked:
                checked.append(self)
                return True
            self.join()  # 다음에 볼 때는 이미 끝나 있다
            return False
    monkeypatch.setattr(proc.threading, "Thread", EndsAfterFirstCheck)
    # 출력을 먼저 닫고 조금 더 돌아, 읽기가 끝난 뒤에도 명령은 살아 있다
    r = run([sys.executable, "-c", "import os, time; os.write(1, b'done'); os.close(1); os.close(2); time.sleep(1); os._exit(0)"],
            timeout=30)
    assert checked and (r.code, r.text) == (0, "done")


def test_input_and_output_larger_than_the_pipes():
    data = b"x" * 3_000_000
    r = run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"], input=data, timeout=30)
    assert r.ok and r.out == data
    assert run([sys.executable, "-c", "raise SystemExit(3)"], input=data, timeout=30).code == 3  # 읽지 않고 끝난 명령


def test_stopped_commit_leaves_no_lock_or_says_which(world, monkeypatch):
    """훅이 느려 커밋이 시간을 넘기면, 다음 작업이 막히지 않거나 무엇을 지울지 알 수 있다."""
    hook = world.mine / ".git" / "hooks" / "pre-commit"
    write(world.mine, ".git/hooks/pre-commit", "#!/bin/sh\nsleep 8\n")
    hook.chmod(0o755)
    write(world.mine, "a.txt", "two\n")
    g(world.mine, "add", "-A")
    r = G.git_run(world.mine, "commit", "-m", "느림", timeout=2)
    lock = world.mine / ".git" / "index.lock"
    assert r.code == 124 and lock.exists() == (str(lock) in r.message)
    if sys.platform != "win32":
        assert not lock.exists()
    lock.touch()
    with pytest.raises(G.GitError, match="지우고 다시") as e:
        G.stage(world.mine, ["a.txt"])
    assert "index.lock" in str(e.value)
