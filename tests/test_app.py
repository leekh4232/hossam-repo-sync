"""프로그램 시작점: 띄우는 프로그램이 PyInstaller 실행 환경을 물려받지 않게 하기."""
import os
import sys

from repo_sync import app


def test_isolate_children_sets_reset_when_frozen(monkeypatch):
    monkeypatch.delenv("PYINSTALLER_RESET_ENVIRONMENT", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    app.isolate_children()
    assert os.environ["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_isolate_children_leaves_source_run_alone(monkeypatch):
    monkeypatch.delenv("PYINSTALLER_RESET_ENVIRONMENT", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    app.isolate_children()
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in os.environ
