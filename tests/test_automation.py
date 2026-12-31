import sys
from datetime import datetime

import pytest
from conftest import g, remote_change, write

from repo_sync.core import git as G
from repo_sync.core import autostart, journal, schedule, settings
from repo_sync.core import sync as S


def test_journal_records_actions_newest_first(world):
    assert journal.load() == []
    write(world.mine, "n.txt", "n\n")
    S.run_action(world.mine, "commit", "기록 테스트")
    S.run_action(world.mine, "push", "")
    journal.record("Pull", S.SyncResult(world.mine, S.Outcome.FAILED, "fetch 실패: 연결 끊김"), auto=True)
    entries = journal.load()
    assert [(e.action, e.outcome, e.auto) for e in entries] == [
        ("Pull", "실패", True), ("Push 만", "성공", False), ("커밋만", "성공", False)]
    assert entries[0].repo == str(world.mine) and entries[0].detail == "fetch 실패: 연결 끊김"
    with (settings.config_dir() / "journal.jsonl").open("a", encoding="utf-8") as f:
        f.write("깨진 줄\n")
    assert len(journal.load()) == 3
    journal.clear()
    assert journal.load() == []


def test_automation_settings_roundtrip_and_bad_values():
    assert schedule.load() == schedule.Automation()
    assert schedule.Automation().sync_mode == "off"  # 예약 동기화는 직접 켜야 한다
    a = schedule.Automation(False, 0, "daily", 30, "18:30")
    schedule.save(a)
    assert schedule.load() == a and settings.load()["automation"]["sync_time"] == "18:30"
    b = schedule.Automation(sync_on_start=True, sync_on_quit=True, tray=False, conflict_auto="all",
                            conflict_prefer="theirs")
    schedule.save(b)
    assert schedule.load() == b
    assert schedule.Automation().tray and schedule.Automation().conflict_auto == "off"
    for bad in ({"sync_mode": "weekly"}, {"sync_time": "25:99"}, {"sync_minutes": 0}, "nonsense",
                {"conflict_auto": "max"}, {"conflict_prefer": "both"}):
        settings.save({"automation": bad})
        assert schedule.load() == schedule.Automation()


def test_schedule_rules():
    t = lambda h, m=0: datetime(2026, 12, 8, h, m)
    off = schedule.Automation()
    assert not schedule.sync_due(off, t(8), t(23))
    assert schedule.remote_due(off, t(9), t(9, 10)) and not schedule.remote_due(off, t(9), t(9, 9))
    assert not schedule.remote_due(schedule.Automation(remote_minutes=0), t(1), t(23))
    every = schedule.Automation(sync_mode="interval", sync_minutes=60)
    assert schedule.sync_due(every, t(9), t(10)) and not schedule.sync_due(every, t(9), t(9, 59))
    daily = schedule.Automation(sync_mode="daily", sync_time="09:00")
    assert schedule.sync_due(daily, t(8, 59), t(9))  # 그 시각을 지나는 순간
    assert not schedule.sync_due(daily, t(9), t(9, 1))  # 한 번만
    assert not schedule.sync_due(daily, t(10), t(23))  # 늦게 켰다고 몰아서 하지 않는다


def test_sync_all_syncs_every_repo_and_marks_auto(world):
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "local.txt", "l\n")
    events = []
    results = S.sync_all(G.find_repos(world.home), events.append)
    assert [r.outcome for r in results] == [S.Outcome.SUCCESS] and (world.mine / "r.txt").exists()
    assert events == [(0, 1, world.mine), (1, 1, None)]  # 저장소를 시작할 때마다, 그리고 다 끝났을 때
    assert g(world.remote, "log", "-1", "--format=%s", "main").startswith("auto commit")
    assert [(e.action, e.auto) for e in journal.load()] == [("동기화 (pull → 커밋 → push)", True)]
    assert S.sync_all(G.find_repos(world.home), only=set()) == []  # only 에 없는 저장소는 하지 않는다


def test_gitignore_choices_and_add(world):
    assert G.ignore_choices("build/out.log") == [
        ("이 파일 무시 (build/out.log)", "/build/out.log"),
        ("이 확장자 모두 무시 (*.log)", "*.log"),
        ("이 폴더 무시 (build/)", "/build/")]
    assert G.ignore_choices(".env") == [("이 파일 무시 (.env)", "/.env")]
    write(world.mine, "build/out.log", "x\n")
    write(world.mine, ".gitignore", "node_modules")  # 줄바꿈 없이 끝나는 기존 파일
    assert G.add_ignore(world.mine, "/build/")
    assert not G.add_ignore(world.mine, "/build/")  # 두 번 적지 않는다
    assert (world.mine / ".gitignore").read_text() == "node_modules\n/build/\n"
    assert [c.path for c in G.get_status(world.mine).unstaged] == [".gitignore"]


def test_autostart_register_and_unregister(tmp_path, monkeypatch):
    monkeypatch.setattr(autostart, "NAME", "repo-sync-test")  # 실제 등록 항목을 건드리지 않는다
    monkeypatch.setattr(autostart, "LABEL", "repo-sync-test")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    assert autostart.command()[-1] == autostart.TRAY_FLAG
    assert not autostart.is_enabled()
    autostart.set_enabled(True)
    try:
        assert autostart.is_enabled()
        if sys.platform == "darwin":
            import plistlib
            plist = plistlib.loads((tmp_path / "Library/LaunchAgents/repo-sync-test.plist").read_bytes())
            assert plist["RunAtLoad"] and plist["ProgramArguments"] == autostart.command()
        elif sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart._RUN_KEY) as key:
                assert winreg.QueryValueEx(key, "repo-sync-test")[0].endswith(autostart.TRAY_FLAG)
    finally:
        autostart.set_enabled(False)
    assert not autostart.is_enabled()
    autostart.set_enabled(False)  # 이미 풀려 있어도 오류가 아니다


@pytest.mark.skipif(sys.platform == "win32", reason="윈도우는 레지스트리를 쓴다")
def test_autostart_refresh_updates_old_path(tmp_path, monkeypatch):
    """앱 이름이 바뀐 뒤 처음 열면, 등록해 둔 옛 실행 파일 경로를 지금 것으로 고친다."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/Applications/repo-sync.app/Contents/MacOS/repo-sync")
    autostart.refresh()
    assert not autostart.is_enabled()  # 등록하지 않은 컴퓨터에는 새로 등록하지 않는다
    autostart.set_enabled(True)
    new = "/Applications/mallang-repo-sync.app/Contents/MacOS/mallang-repo-sync"
    monkeypatch.setattr(sys, "executable", new)
    autostart.refresh()
    assert new in autostart._file().read_text(encoding="utf-8")


def test_daily_schedule_is_not_missed_around_midnight():
    """나-35. 예약 시각을 지난 뒤 자정을 넘겨 확인해도(잠자기, 열린 창) 그 회차를 한 번 한다."""
    late = schedule.Automation(sync_mode="daily", sync_time="23:50")
    t = lambda day, h, m=0: datetime(2026, 12, day, h, m)
    assert schedule.sync_due(late, t(8, 23, 40), t(9, 0, 10))
    assert not schedule.sync_due(late, t(9, 0, 10), t(9, 0, 11))
    assert not schedule.sync_due(late, t(8, 23, 55), t(9, 0, 10))  # 그 시각이 지난 뒤에 켰다


def test_journal_survives_broken_bytes_and_line_separators(world):
    """나-17. 깨진 바이트는 그 줄만 건너뛰고, 줄 구분 문자(U+2028)가 든 기록은 잃지 않는다."""
    journal.record("동기화", S.SyncResult(world.mine, S.Outcome.FAILED, "앞\u2028뒤\x85끝"))
    with (settings.config_dir() / "journal.jsonl").open("ab") as f:
        f.write(b'{"time": "\xec\x95\n')
    journal.record("Pull", S.SyncResult(world.mine, S.Outcome.SUCCESS, "최신"))
    assert [e.detail for e in journal.load()] == ["최신", "앞\u2028뒤\x85끝"]
