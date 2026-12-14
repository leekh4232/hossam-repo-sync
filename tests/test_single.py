"""한 번만 실행: 두 번째 실행은 자리를 얻지 못하고 첫 실행에 창 띄우기를 알린다."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from repo_sync import single

# 시험이 끝나도 자리를 살려 둔다. 파이썬이 먼저 지우면 Qt 가 늦게 오는 신호를 지운 객체에 보낼 수 있다
_kept = []


def _app():
    return QApplication.instance() or QApplication([])


def _pump(app, until, tries=50):
    for _ in range(tries):
        app.processEvents()
        if until():
            return True
        QThread.msleep(20)
    return False


def _first():
    name = "hossam-repo-sync-test-" + uuid.uuid4().hex[:8]
    inst = single.acquire(name)
    assert inst is not None
    _kept.append(inst)
    got = []
    inst.on_message(got.append)
    return name, inst, got


def _second(name, message=b"open"):
    """다른 프로세스에서 두 번째로 실행한다. 자리를 얻으면 1, 못 얻으면 0 을 출력한다."""
    code = ("from PySide6.QtCore import QCoreApplication; from repo_sync import single; "
            "app = QCoreApplication([]); "
            f"print(0 if single.acquire({name!r}, {message!r}) is None else 1)")
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)


def _result(app, p):
    assert _pump(app, lambda: p.poll() is not None, tries=500)
    return p.stdout.read().strip()


def test_두번째_실행은_자리를_얻지_못하고_창을_띄우게_알림():
    app = _app()
    name, _, got = _first()
    assert _result(app, _second(name)) == "0"
    assert _pump(app, lambda: got)
    assert got == [b"open"]


def test_자동시작으로_켠_두번째_실행은_tray_를_알림():
    app = _app()
    name, _, got = _first()
    assert _result(app, _second(name, b"tray")) == "0"
    assert _pump(app, lambda: got)
    assert got == [b"tray"]


def test_앞의_실행이_끝나면_다시_실행됨():
    app = _app()
    name, inst, _ = _first()
    inst.close()
    assert _result(app, _second(name)) == "1"


def test_이름은_사용자별():
    assert single.default_name("hossam-repo-sync").startswith("hossam-repo-sync-")


def test_강제로_끝난_실행의_잠금은_무시함():
    app = _app()
    name = "hossam-repo-sync-test-" + uuid.uuid4().hex[:8]
    code = ("import sys, time; from PySide6.QtCore import QCoreApplication; from repo_sync import single; "
            f"app = QCoreApplication([]); i = single.acquire({name!r}); print(1, flush=True); time.sleep(60)")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "1"
    p.kill()
    p.wait()
    inst = single.acquire(name)
    assert inst is not None
    _kept.append(inst)


@pytest.mark.skipif(sys.platform != "darwin", reason="맥은 며칠 쓰지 않은 임시 파일을 지움")
def test_임시_폴더가_청소돼도_하나만_남고_창을_띄움():
    root = Path(tempfile.mkdtemp(prefix="hrs-", dir="/tmp"))  # 유닉스 소켓 경로가 길면 열리지 않아 짧은 곳에 만듦
    for name in ("tmp", "cfg", "home"):
        (root / name).mkdir()
    (root / "cfg/settings.json").write_text(json.dumps(
        {"home": str(root / "home"), "automation": {"update_check": False, "remote_minutes": 0}}))
    env = {**os.environ, "REPO_SYNC_CONFIG_DIR": str(root / "cfg"), "TMPDIR": str(root / "tmp"),
           "HOME": str(root / "home"), "QT_QPA_PLATFORM": "offscreen"}
    code = ("import sys; from PySide6.QtCore import QTimer; from repo_sync import app; "
            "from repo_sync.ui.main_window import MainWindow as W; "
            "W.ready = W._apply_home; "
            "W._apply_home = lambda s: (s.ready(), QTimer.singleShot(0, lambda: print('떴음', flush=True))); "
            "W.show_window = lambda s: print('창', flush=True); sys.argv = ['x', *sys.argv[1:]]; app.main()")

    def launch(*args):
        return subprocess.Popen([sys.executable, "-c", code, *args], env=env, stdout=subprocess.PIPE, text=True)

    first = launch("--tray")
    try:
        assert first.stdout.readline().strip() == "떴음"
        for p in (root / "tmp").iterdir():
            p.unlink() if not p.is_dir() else shutil.rmtree(p)
        second = launch()
        try:
            assert second.communicate(timeout=10)[0] == ""
        finally:
            second.kill()
        assert first.stdout.readline().strip() == "창"
        first.kill()  # 강제로 끝난 뒤에는 다시 켜짐
        first.wait()
        first = launch()
        assert first.stdout.readline().strip() == "떴음"
    finally:
        first.kill()
        first.wait()
        shutil.rmtree(root)
