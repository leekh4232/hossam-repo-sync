"""한 번만 실행: 두 번째 실행은 자리를 얻지 못하고 첫 실행에 창 띄우기를 알린다."""
import subprocess
import sys
import uuid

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
