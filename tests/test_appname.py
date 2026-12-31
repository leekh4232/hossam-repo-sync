"""앱 파일 이름 옮기기: 바꿀지 판단, 맥의 이름 바꾸기와 다시 실행, 윈도우 보조 스크립트, 바꾸지 못한 경로 기억."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from repo_sync.core import appname as A
from repo_sync.core import settings
from repo_sync.core import update as U


def mac_app(folder: Path, name="hossam-repo-sync.app") -> Path:
    exe = folder / name / "Contents" / "MacOS" / "mallang-repo-sync"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    return exe


@pytest.fixture(autouse=True)
def any_computer(monkeypatch):
    """Homebrew 로 설치했는지와, 맥의 숨김 표시가 있는 운영체제인지에 기대지 않게 한다."""
    monkeypatch.setattr(A, "_by_brew", lambda: False)
    if not hasattr(os, "lchflags"):
        monkeypatch.setattr(A.os, "lchflags", lambda *a: None, raising=False)


@pytest.mark.parametrize("name", ["hossam-repo-sync.app", "Hossam Repo Sync.app"])
def test_plan_mac_renames_old_bundle(tmp_path, name):
    exe = mac_app(tmp_path, name)
    assert A.plan(str(exe), True, "darwin") == (tmp_path / name, tmp_path / "mallang-repo-sync.app")


def test_plan_windows_renames_old_and_downloaded_names(tmp_path):
    for name in ("hossam-repo-sync.exe", "Hossam Repo Sync.exe", "Hossam-Repo-Sync-Windows-x64.exe",
                 "mallang-repo-sync-windows-arm64.exe"):
        exe = tmp_path / name
        exe.write_text("")
        assert A.plan(str(exe), True, "win32") == (exe, tmp_path / "mallang-repo-sync.exe")


@pytest.mark.parametrize("case", ["source", "translocation", "exists", "other-name", "new-name", "linux", "brew"])
def test_plan_leaves_app_alone(tmp_path, monkeypatch, case):
    exe, frozen, platform = mac_app(tmp_path), True, "darwin"
    if case == "source":
        frozen = False
    elif case == "translocation":
        exe = mac_app(tmp_path / "AppTranslocation" / "X")
    elif case == "exists":
        (tmp_path / "mallang-repo-sync.app").mkdir()
    elif case == "other-name":
        exe = mac_app(tmp_path / "o", "내 앱.app")
    elif case == "new-name":
        exe = mac_app(tmp_path / "n", "mallang-repo-sync.app")
    elif case == "linux":
        platform = "linux"
    elif case == "brew":
        monkeypatch.setattr(A, "_by_brew", lambda: True)
    assert A.plan(str(exe), frozen, platform) is None


def test_plan_needs_write_permission(tmp_path, monkeypatch):
    exe = mac_app(tmp_path)
    monkeypatch.setattr(A.os, "access", lambda p, mode: False)
    assert A.plan(str(exe), True, "darwin") is None


def test_install_target_follows_new_name(tmp_path):
    """이름을 바꾼 뒤의 업데이트는 새 경로를 바꿔 끼우므로 새 이름이 유지된다."""
    exe = mac_app(tmp_path, A.NEW_MAC)
    assert U.install_target(str(exe), True, "darwin") == tmp_path / A.NEW_MAC


def test_migrate_mac_renames_and_reexecs_with_same_args(tmp_path, monkeypatch):
    exe = mac_app(tmp_path)
    calls = []
    monkeypatch.setattr(A.os, "execve", lambda path, argv, env: calls.append((Path(path), argv, env)))
    A.migrate([str(exe), "--tray"], str(exe), True, "darwin")
    new = tmp_path / A.NEW_MAC / "Contents" / "MacOS" / "mallang-repo-sync"
    assert new.exists() and not (tmp_path / "hossam-repo-sync.app").exists()
    path, argv, env = calls[0]
    assert path == new and argv == [str(new), "--tray"] and env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_migrate_mac_rolls_back_when_exec_fails(tmp_path, monkeypatch):
    exe = mac_app(tmp_path)

    def fail(*a):
        raise OSError("exec")
    monkeypatch.setattr(A.os, "execve", fail)
    assert A.migrate([str(exe)], str(exe), True, "darwin") is False
    assert exe.exists() and not (tmp_path / A.NEW_MAC).exists()


def test_migrate_mac_keeps_running_when_rename_fails(tmp_path, monkeypatch):
    exe = mac_app(tmp_path)

    def fail(*a):
        raise PermissionError("blocked")
    monkeypatch.setattr(A.os, "rename", fail)
    monkeypatch.setattr(A.os, "execve", lambda *a: pytest.fail("다시 실행하면 안 됨"))
    assert A.migrate([str(exe)], str(exe), True, "darwin") is False
    assert exe.exists()


def test_migrate_does_nothing_from_source(monkeypatch):
    monkeypatch.setattr(A.os, "execve", lambda *a: pytest.fail("다시 실행하면 안 됨"))
    assert A.migrate(["app"], "/usr/bin/python3", False, "darwin") is False


def test_windows_script_moves_then_starts_new_or_falls_back():
    s = A.windows_script(Path(r"C:\Users\O'Neil\앱\hossam-repo-sync.exe"),
                         Path(r"C:\Users\O'Neil\앱\mallang-repo-sync.exe"), 4321, ["--tray"])
    assert "Get-Process -Id 4321" in s
    assert r"$old = 'C:\Users\O''Neil\앱\hossam-repo-sync.exe'" in s
    assert r"$new = 'C:\Users\O''Neil\앱\mallang-repo-sync.exe'" in s
    assert "Move-Item -LiteralPath $old -Destination $new" in s
    assert r"Start-Process -FilePath 'C:\Users\O''Neil\앱\mallang-repo-sync.exe' -ArgumentList @('--tray')" in s
    assert r"Start-Process -FilePath 'C:\Users\O''Neil\앱\hossam-repo-sync.exe' -ArgumentList @('--tray', '--keep-name')" in s
    assert "-ArgumentList" not in A.windows_script(Path("a.exe"), Path("b.exe"), 1, []).split("} else {")[0]


def test_migrate_windows_starts_helper_and_exits(tmp_path, monkeypatch):
    exe = tmp_path / "hossam-repo-sync.exe"
    exe.write_text("")
    started = []

    class FakePopen:
        def __init__(self, args, **kw):
            started.append((args, kw))
    monkeypatch.setattr(A.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(A.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(A.subprocess, "CREATE_NEW_PROCESS_GROUP", 0, raising=False)
    assert A.migrate([str(exe), "--tray"], str(exe), True, "win32") is True
    args, kw = started[0]
    script = Path(args[-1])
    assert args[0] == "powershell" and script.read_bytes().startswith(b"\xef\xbb\xbf")
    assert "mallang-repo-sync.exe" in script.read_text(encoding="utf-8-sig")
    assert kw["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_keep_flag_remembers_path_and_stops_retrying(tmp_path, monkeypatch):
    exe = tmp_path / "hossam-repo-sync.exe"
    exe.write_text("")
    monkeypatch.setattr(A.subprocess, "Popen", lambda *a, **k: pytest.fail("다시 시도하면 안 됨"))
    data = settings.load()
    data["home"] = "keep-me"
    settings.save(data)
    assert A.migrate([str(exe), A.KEEP_FLAG], str(exe), True, "win32") is False
    assert A.migrate([str(exe)], str(exe), True, "win32") is False
    assert settings.load()["home"] == "keep-me"


@pytest.mark.skipif(sys.platform == "win32", reason="맥의 앱 폴더와 심볼릭 링크")
def test_mac_old_path_opens_renamed_app(tmp_path, monkeypatch):
    """옛 경로를 적어 둔 지침·MCP 등록이 이름을 바꾼 뒤에도 같은 앱을 부른다."""
    monkeypatch.setattr(A.os, "execve", lambda *a: None)
    exe = mac_app(tmp_path, A.OLD_MAC)
    A.migrate([str(exe)], str(exe), True, "darwin")
    assert (tmp_path / A.OLD_MAC).is_symlink() and exe.samefile(tmp_path / A.NEW_MAC / "Contents" / "MacOS" / exe.name)


def test_windows_old_path_follows_updates(tmp_path):
    new, old = tmp_path / A.NEW_WIN, tmp_path / A.OLD_WIN
    new.write_text("1")
    A._link_old(new)
    assert old.samefile(new)
    new.rename(tmp_path / "was.exe")  # 업데이트가 하는 대로 옛 파일을 옮기고 새 파일을 놓는다
    new.write_text("2")
    A._link_old(new)
    assert old.read_text() == "2"


def test_windows_old_path_hands_over_to_new_name(tmp_path, monkeypatch):
    new, old = tmp_path / A.NEW_WIN, tmp_path / A.OLD_WIN
    new.write_text("")
    A._link_old(new)
    started = []
    monkeypatch.setattr(A.subprocess, "Popen", lambda args, **kw: started.append(args))
    assert A.migrate([str(old), "--tray"], str(old), True, "win32") is True
    assert started == [[str(new), "--tray"]]
