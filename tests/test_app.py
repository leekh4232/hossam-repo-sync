"""프로그램 시작점: 띄우는 프로그램이 PyInstaller 실행 환경을 물려받지 않게 하기."""
import os
import sys

import pytest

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


@pytest.mark.parametrize("args, opens_window", [
    (["status"], False), (["--help"], False), (["nope"], False),  # 없는 명령도 창을 열지 않고 명령줄이 알린다
    ([], True), (["--tray"], True), ([os.path.abspath("folder")], True),
])
def test_only_command_calls_go_to_cli(monkeypatch, args, opens_window):
    from repo_sync import cli
    from repo_sync.core import appname
    monkeypatch.setattr(sys, "argv", ["app", *args])
    monkeypatch.setattr(app, "isolate_children", lambda: None)
    monkeypatch.setattr(cli, "main", lambda argv: ("cli", argv))
    monkeypatch.setattr(appname, "migrate", lambda _argv: True)  # 창을 여는 길로 들어섰으면 여기서 0 으로 끝난다
    assert app.main() == (0 if opens_window else ("cli", args))


def test_unknown_command_is_usage_error(capsys):
    from repo_sync import cli
    assert cli.main(["nope"]) == cli.EXIT_USAGE and "nope" in capsys.readouterr().err
