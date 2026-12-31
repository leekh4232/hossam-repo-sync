"""설정 파일을 읽지 못했을 때 등록 저장소와 그룹을 잃지 않는지."""
import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import register

from repo_sync import cli, mcp
from repo_sync.core import appname, filelock, schedule, settings, ssh, update
from repo_sync.core import repos as R

ROOT = Path(__file__).resolve().parents[1]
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
    assert _file().read_bytes() == before and {p.name for p in _file().parent.iterdir()} == {"settings.json", "settings.lock"}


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


# ------------------------------------------------------------ 나-1, 나-2: 여러 곳에서 함께 고치기

_ADD = """
import sys
from repo_sync import tools
for p in sys.argv[1:]:
    tools.register([p])
"""


def test_changes_from_several_processes_are_all_kept(tmp_path):
    folders = [[tmp_path / f"r{n}-{i}" for i in range(8)] for n in range(4)]
    for f in sum(folders, []):
        (f / ".git").mkdir(parents=True)
    running = [subprocess.Popen([sys.executable, "-c", _ADD, *map(str, part)], cwd=ROOT) for part in folders]
    assert [p.wait(60) for p in running] == [0] * 4
    assert {p.name for p in R.load().repos} == {f.name for f in sum(folders, [])}


def test_change_waits_only_so_long_for_another(world, monkeypatch):
    register(world.mine)
    before = _file().read_bytes()
    monkeypatch.setattr(settings, "_LOCK_WAIT", 0.1)
    fd = os.open(settings.config_dir() / "settings.lock", os.O_RDWR | os.O_CREAT)
    assert filelock.try_lock(fd) is True
    try:
        with pytest.raises(settings.SettingsError, match="바꾸는 중"):
            update.skip("9.9.9")
    finally:
        filelock.close(fd, True)
    assert _file().read_bytes() == before
    update.skip("9.9.9")
    assert update.skipped() == "9.9.9"


def test_only_what_was_changed_is_applied(tmp_path):
    a, b, c, d = (tmp_path / n for n in "abcd")
    before = R.Config([a, b], [R.Group("일", [str(a)]), R.Group("이", [str(b)]), R.Group("삼")])
    after = copy.deepcopy(before)
    same = list(zip(before.groups, after.groups))
    after.unregister(b)
    after.add_repo(c)
    after.groups[0].name, after.groups[1].name = "이", "일"  # 이름을 맞바꿈
    after.groups[0].sync_mode = "daily"
    del after.groups[2]
    after.groups.append(R.Group("새것", [str(c)]))
    # 그사이 다른 곳에서 저장소 d 를 등록해 첫 그룹에 넣고, 새 그룹을 만들었다
    saved = copy.deepcopy(before)
    saved.add_repo(d)
    saved.groups[0].repos.append(str(d))
    saved.groups.append(R.Group("남이 만든 것"))
    R.apply_changes(saved, before, after, same)
    assert [p.name for p in saved.repos] == ["a", "d", "c"]
    assert [(g.name, g.repos, g.sync_mode) for g in saved.groups] == [
        ("이", [str(a), str(d)], "daily"), ("일", [], "off"), ("남이 만든 것", [], "off"), ("새것", [str(c)], "off")]


@pytest.fixture
def old_dir(tmp_path, monkeypatch):
    """0.26.3 까지의 설정 폴더가 있는 컴퓨터. (새 폴더, 옛 폴더)"""
    monkeypatch.delenv("REPO_SYNC_CONFIG_DIR")
    new, old = tmp_path / "mallang-repo-sync", tmp_path / "repo-sync"
    monkeypatch.setattr(settings, "_dirs", lambda: (new, old))
    old.mkdir()
    (old / "settings.json").write_text('{"repos": ["/a", "/b"], "automation": {"sync_mode": "daily"}}', encoding="utf-8")
    (old / "journal.jsonl").write_text("{}\n", encoding="utf-8")
    return new, old


def test_old_dir_is_used_until_moved_then_shared(old_dir):
    new, old = old_dir
    before = settings.load()
    assert settings.config_dir() == old and len(before["repos"]) == 2  # 명령줄·MCP 는 옮기지 않고 그대로 쓴다
    settings.adopt_old_dir()
    assert settings.config_dir() == new and settings.load() == before
    assert (new / "journal.jsonl").exists() and settings.upgraded()
    with settings.edit() as data:
        data["repos"].append("/c")
    assert "/c" in (old / "settings.json").read_text(encoding="utf-8")  # 옛 판도 같은 파일을 본다
    settings.adopt_old_dir()  # 다시 켜도 그대로
    assert settings.load()["repos"] == ["/a", "/b", "/c"]


def test_old_dir_stays_when_link_fails(old_dir, monkeypatch):
    new, old = old_dir

    def fail(*a):
        raise OSError("link")
    monkeypatch.setattr(settings, "_link_dir", fail)
    before = settings.load()
    settings.adopt_old_dir()
    assert not new.exists() and settings.config_dir() == old and settings.load() == before
