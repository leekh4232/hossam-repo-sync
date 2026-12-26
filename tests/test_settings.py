"""설정 파일을 읽지 못했을 때 등록 저장소와 그룹을 잃지 않는지."""
import json

import pytest
from conftest import register

from repo_sync import cli, mcp
from repo_sync.core import appname, schedule, settings, ssh, update
from repo_sync.core import repos as R

BROKEN = [b'{"repos": ["/a"', b"[]", b"null", b"", b"\xff\xfe{"]


def _file():
    return settings.config_dir() / "settings.json"


def _unreadable(monkeypatch):
    """권한 없음이나 윈도우의 파일 잠금처럼, 파일은 있는데 읽을 수 없는 상태."""
    monkeypatch.setattr(settings, "_RETRY_WAIT", 0)
    monkeypatch.setattr(settings.Path, "read_text", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("잠김")))


def test_missing_file_is_empty_settings():
    assert settings.load() == {} and settings.set_aside_broken() is None


@pytest.mark.parametrize("content", BROKEN)
def test_broken_file_is_never_overwritten(world, content):
    _file().write_bytes(content)
    for change in (lambda: R.save(R.Config([world.mine])), lambda: schedule.save(schedule.Automation()),
                   lambda: ssh.activate(None), lambda: update.skip("9.9.9")):
        with pytest.raises(settings.SettingsError, match="settings.json"):
            change()
        assert _file().read_bytes() == content
    # 값 하나만 읽는 곳은 기본값으로 이어 간다. 자동 커밋·push 를 하는 정기작업은 기본이 끔이다
    assert schedule.load().sync_mode == "off" and update.skipped() == "" and ssh.load_saved() is None


@pytest.mark.parametrize("content", BROKEN)
def test_broken_file_is_kept_under_another_name(content):
    _file().write_bytes(content)
    kept = settings.set_aside_broken()
    assert kept.read_bytes() == content and kept.parent == _file().parent
    assert not _file().exists() and settings.load() == {}


def test_unreadable_file_is_not_set_aside_or_overwritten(world, monkeypatch):
    register(world.mine)
    before = _file().read_bytes()
    with monkeypatch.context() as m:
        _unreadable(m)
        with pytest.raises(settings.SettingsError, match="잠김"):
            R.load()
        assert settings.set_aside_broken() is None
        with pytest.raises(settings.SettingsError):
            schedule.save(schedule.Automation())
    assert _file().read_bytes() == before and R.load().repos == [world.mine]


def test_short_lock_is_waited_out(world, monkeypatch):
    """다른 프로그램이 잠깐 잡고 있던 것이면 다시 읽어 그대로 쓴다."""
    register(world.mine)
    real, calls = settings.Path.read_text, []

    def flaky(self, *a, **k):
        calls.append(self)
        if len(calls) < 3:
            raise PermissionError("잠김")
        return real(self, *a, **k)

    monkeypatch.setattr(settings, "_RETRY_WAIT", 0)
    monkeypatch.setattr(settings.Path, "read_text", flaky)
    assert R.load().repos == [world.mine]


def test_file_saved_with_bom_is_read(world):
    """윈도우 메모장은 UTF-8 파일 앞에 BOM 을 붙이기도 한다."""
    register(world.mine)
    _file().write_bytes(b"\xef\xbb\xbf" + _file().read_bytes())
    assert R.load().repos == [world.mine]


def test_failed_save_keeps_the_old_file(world, monkeypatch):
    register(world.mine)
    before = _file().read_bytes()
    monkeypatch.setattr(settings, "_RETRY_WAIT", 0)
    monkeypatch.setattr(settings.os, "replace", lambda *_a: (_ for _ in ()).throw(PermissionError("잠김")))
    with pytest.raises(settings.SettingsError):
        schedule.save(schedule.Automation())
    assert _file().read_bytes() == before and [p.name for p in _file().parent.iterdir()] == ["settings.json"]


def test_command_line_and_mcp_tell_why(world, capsys):
    _file().write_bytes(BROKEN[0])
    for args in (["list"], ["status"], ["sync", "--all"], ["register", str(world.mine)], ["unregister", "mine"],
                 ["clone", str(world.remote), str(world.home), "--name", "again"]):
        assert cli.main(args) == cli.EXIT_FAILED
        assert "settings.json" in capsys.readouterr().err
    assert not (world.home / "again").exists()  # 등록하지 못할 것이면 받지도 않는다
    out = mcp._answer("tools/call", {"name": "register", "arguments": {"paths": [str(world.mine)]}})
    assert out["isError"] and "settings.json" in out["content"][0]["text"] and "Error" not in out["content"][0]["text"]
    assert _file().read_bytes() == BROKEN[0]


def test_app_rename_does_not_touch_broken_file():
    _file().write_bytes(BROKEN[0])
    assert appname.migrate(["app", appname.KEEP_FLAG], "/x/app", True, "darwin") is False
    assert _file().read_bytes() == BROKEN[0]


def test_wrong_groups_value_does_not_stop_the_program(world):
    _file().write_text(json.dumps({"repos": [str(world.mine)], "groups": 5}), encoding="utf-8")
    assert R.load().repos == [world.mine] and R.load().groups == []
