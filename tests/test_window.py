"""주 창과 대화 상자: 이름 표시, 왼쪽 목록 다시 읽기, 작업 중 닫기와 종료."""
import sys
import threading
import unicodedata

import pytest
from conftest import commit, g, register, write
from test_panel import slow
from test_ui import app, settle, top, wait, window  # noqa: F401

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from repo_sync.core import create as C
from repo_sync.core import git as G
from repo_sync.core import repos as R
from repo_sync.core import schedule, settings
from repo_sync.core import sync as S
from repo_sync.core.sync import Outcome
from repo_sync.ui import common, dialogs, explorer, main_window, repo_panel, theme

NFD = unicodedata.normalize("NFD", "한글 파일.txt")


@pytest.fixture
def quits(monkeypatch):
    out = []
    monkeypatch.setattr(main_window.QApplication, "quit", lambda: out.append(1))
    return out


def names(item):
    return [item.child(i).text(0) for i in range(item.childCount())]


# ------------------------------------------------------------ 다-1: 이름에 든 꺾쇠와 &

def test_angle_brackets_in_names_are_shown_as_written(app, window, world, monkeypatch):  # noqa: F811
    assert common.label("a<b>c").textFormat() == Qt.TextFormat.PlainText
    assert common.plain("가 & 나\n다") == "가 & 나\n다"
    assert common.plain("a<b>c & d\n끝") == "a&lt;b&gt;c &amp; d<br>끝"
    said = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: said.append(a[2]))
    common.warn(None, "제목", "x<i>y")
    assert said == ["x&lt;i&gt;y"]


@pytest.mark.skipif(sys.platform == "win32", reason="윈도우는 이름에 꺾쇠를 쓸 수 없다")
def test_tooltip_and_question_keep_the_repo_name(window, world, monkeypatch):  # noqa: F811
    repo = world.home / "a<b>c"
    g(world.tmp, "clone", "-q", str(world.remote), str(repo))
    register(repo)
    window.refresh()
    wait(lambda: len(window.explorer.statuses) == 2)
    assert "a&lt;b&gt;c" in top(window, 1).toolTip(0)
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(a[2]) or QMessageBox.StandardButton.No)
    window.unregister_repos([repo])
    assert "a&lt;b&gt;c" in asked[0]


def test_ampersand_in_menu_text_is_kept(window, world, monkeypatch):  # noqa: F811
    shown = []

    class Menu(explorer.QMenu):
        def exec(self, _pos):
            for a in self.actions():
                if a.menu():
                    shown.extend(s.text() for s in a.menu().actions())
    monkeypatch.setattr(explorer, "QMenu", Menu)
    window.set_group_member(world.mine, "R&D", True)
    write(world.mine, "a&b.txt", "x\n")
    tree = window.explorer.tree
    window.explorer._context_menu(tree.visualItemRect(top(window)).center())
    window.explorer.navigate(world.mine)
    row = next(top(window, i) for i in range(tree.topLevelItemCount()) if top(window, i).text(0) == "a&b.txt")
    window.explorer._context_menu(tree.visualItemRect(row).center())
    assert "R&&D" in shown and "이 파일 무시 (a&&b.txt)" in shown


# ------------------------------------------------------------ 나-13: 자모가 풀린 한글 이름

def test_git_name_prefers_what_git_reports(tmp_path):
    composed = unicodedata.normalize("NFC", NFD)
    assert G.git_name(tmp_path, tmp_path / NFD, {composed}) == composed
    assert G.git_name(tmp_path, tmp_path / NFD, {NFD}) == NFD
    assert G.git_name(tmp_path, tmp_path / "sub" / "a.txt") == "sub/a.txt"


@pytest.mark.skipif(sys.platform != "darwin", reason="맥의 git 만 이름을 모아 쓴다")
def test_decomposed_name_can_be_discarded_from_the_list(window, world, monkeypatch):  # noqa: F811
    commit(world.mine, NFD, "one\n")
    write(world.mine, NFD, "two\n")
    window.refresh()
    wait(lambda: top(window).text(1).startswith("변경 1"))
    window.explorer.navigate(world.mine)
    row = next(top(window, i) for i in range(window.explorer.tree.topLevelItemCount())
               if unicodedata.normalize("NFD", top(window, i).text(0)) == NFD)
    assert row.data(2, common.ARROWS)
    menu = explorer.QMenu()
    window.explorer._add_file_actions(menu, [row.data(0, explorer._PATH)])
    assert next(a for a in menu.actions() if a.text() == "변경 버리기…").isEnabled()
    monkeypatch.setattr(main_window, "ask_discard", lambda _p, changes: changes)
    window.discard_files([row.data(0, explorer._PATH)])
    settle()
    assert (world.mine / NFD).read_text() == "one\n"


# ------------------------------------------------------------ 나-32: 펼친 가지 다시 읽기

def test_expanded_branches_follow_the_disk(window, world):  # noqa: F811
    commit(world.mine, "sub/old.txt", "o\n")
    window.refresh()
    settle()
    repo = top(window)
    repo.setExpanded(True)
    sub = next(repo.child(i) for i in range(repo.childCount()) if repo.child(i).text(0) == "sub")
    sub.setExpanded(True)
    window.explorer.tree.setCurrentItem(sub)
    write(world.mine, "sub/new.txt", "n\n")
    write(world.mine, "zz.txt", "z\n")
    (world.mine / "a.txt").unlink()
    window.refresh()
    settle()
    assert names(top(window)) == ["sub", "zz.txt"] and names(sub) == ["new.txt", "old.txt"]
    assert sub.isExpanded() and window.explorer.tree.currentItem() is sub  # 펼침과 선택은 그대로다
    repo.setExpanded(False)  # 접힌 사이에 바뀐 것은 펼칠 때 읽는다
    write(world.mine, "late.txt", "l\n")
    repo.setExpanded(True)
    assert names(repo) == ["sub", "late.txt", "zz.txt"]


def test_opened_folder_follows_the_disk(window, world):  # noqa: F811
    window.explorer.navigate(world.mine)
    write(world.mine, "new.txt", "n\n")
    window.refresh()
    settle()
    assert [top(window, i).text(0) for i in range(2)] == ["a.txt", "new.txt"]


# ------------------------------------------------------------ 나-20, 21, 30: 대화 상자

def test_create_dialog_stays_until_the_repo_is_made(window, world, monkeypatch):  # noqa: F811
    gate, _calls = slow(monkeypatch, C, "create_local")
    d = dialogs.CreateDialog(window, world.home, (False, ""))
    d.name.setText("fresh")
    d.show()
    d._create()
    d.reject()
    d.close()
    assert d.isVisible() and not d.close_btn.isEnabled() and common.is_changing()
    gate.set()
    wait(lambda: d.created is not None)
    assert not d.isVisible() and d.created == world.home / "fresh"


def test_conflict_dialog_stays_until_finished(window, world, monkeypatch):  # noqa: F811
    commit(world.other, "a.txt", "theirs\n")
    g(world.other, "push", "-q")
    commit(world.mine, "a.txt", "mine\n")
    assert S.pull_repo(world.mine).outcome is Outcome.CONFLICT
    gate, _calls = slow(monkeypatch, S, "continue_after_conflict")
    d = dialogs.ConflictDialog(window, world.mine, None, push=False)
    d.show()
    d._choose("ours")
    d._finish()
    d.reject()
    assert d.isVisible() and d.result is None
    gate.set()
    wait(lambda: d.result is not None)
    assert d.result.outcome is Outcome.SUCCESS and not d.isVisible()


def test_group_tab_follows_the_repo_tab(window, world, monkeypatch):  # noqa: F811
    config = R.load()
    config.groups.append(R.Group("수업"))
    d = dialogs.ManageDialog(window, config)
    tabs = d.findChild(dialogs.QTabWidget)

    def members():
        tabs.setCurrentIndex(1)
        return [d.members.item(i).text() for i in range(d.members.count())]
    assert members() == ["mine"]
    tabs.setCurrentIndex(0)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_a: str(world.other))
    d._add_repo()
    assert members() == ["mine", "other"]
    tabs.setCurrentIndex(0)
    d.repo_list.item(0).setSelected(True)
    d._remove_repos()
    assert members() == ["other"]


# ------------------------------------------------------------ 나-10, 의-5: 저장소 작업

def test_status_after_an_action_is_read_off_the_screen_thread(window, world, monkeypatch):  # noqa: F811
    real, threads = G.get_status, []
    monkeypatch.setattr(G, "get_status", lambda repo: threads.append(threading.current_thread()) or real(repo))
    write(world.mine, "n.txt", "n\n")
    window.run_action([world.mine], "commit", "넣기")
    settle()
    assert g(world.mine, "log", "-1", "--format=%s") == "넣기"
    assert threads and threading.main_thread() not in threads


def test_repos_sharing_a_remote_are_worked_in_turn(window, world, monkeypatch):  # noqa: F811
    """같은 원격을 받아 둔 저장소를 함께 골라도 동시에 하지 않는다. 하나가 깨져도 나머지는 한다."""
    register(world.other)
    window.refresh()
    wait(lambda: len(window.explorer.statuses) == 2)
    running, most, order = [], [], []

    def action(repo, *_a, **_k):
        running.append(repo)
        most.append(len(running))
        order.append(repo)
        threading.Event().wait(0.1)
        running.remove(repo)
        if repo == world.mine:
            raise ValueError("깨짐")
        return S.SyncResult(repo, Outcome.SUCCESS, "")
    said = []
    monkeypatch.setattr(S, "run_action", action)
    monkeypatch.setattr(main_window, "warn", lambda _p, title, text: said.append((title, text)))
    window.run_repos_action([world.mine, world.other], "pull")
    settle()
    assert order == [world.mine, world.other] and max(most) == 1
    assert said == [("mine: 실패", "깨짐")]


# ------------------------------------------------------------ 다-2: 최신이라는 안내

def test_batch_button_names_only_the_checked_repos(window, world, monkeypatch):  # noqa: F811
    register(world.other)
    window.refresh()
    wait(lambda: len(window.explorer.statuses) == 2)
    write(world.other, "dirty.txt", "d\n")
    top(window, 0).setCheckState(0, Qt.CheckState.Checked)
    said = []
    monkeypatch.setattr(main_window.QMessageBox, "information", lambda *a: said.append(a[2]))
    window.open_sync()
    settle()
    assert said == ["체크한 저장소 1개가 모두 최신이므로 수행할 작업이 없습니다."]


# ------------------------------------------------------------ 나-36, 의-4, 의-10: 종료

@pytest.fixture
def hung_check(window, monkeypatch):  # noqa: F811
    """종료할 때의 원격 확인이 끝나지 않는 창. 확인을 끝내 주는 함수를 돌려준다."""
    waiting = []
    window.automation = schedule.Automation(sync_on_quit=True, tray=False)
    window._check_pending = lambda _repos, done: waiting.append(done)
    return lambda: waiting[0](S.check_all([]))


def test_quit_without_waiting_for_the_check(window, quits, hung_check):  # noqa: F811
    window.quit()
    box = window._wait_box
    assert box.isVisible() and quits == []
    box.leave_btn.click()
    assert quits == [1] and window._quitting
    hung_check()  # 늦게 끝난 확인은 아무 일도 하지 않는다
    assert quits == [1]


def test_quit_can_be_called_off_during_the_check(window, quits, hung_check, monkeypatch):  # noqa: F811
    window.quit()
    window._wait_box.cancel_btn.click()
    monkeypatch.setattr(window, "_ask", lambda *_a: pytest.fail("그만둔 종료를 다시 묻는다"))
    hung_check()
    assert quits == [] and not window._quitting and not window._asking_quit


def test_quit_waits_for_work_that_changes_a_repo(window, world, quits, monkeypatch):  # noqa: F811
    gate, _calls = slow(monkeypatch, S, "run_action")
    window.run_action([world.mine], "pull")
    window.quit()
    assert window._wait_box.isVisible() and quits == []
    window._wait_box.cancel_btn.click()
    assert quits == [] and not window._quitting
    window.quit()
    gate.set()
    wait(lambda: quits)
    assert not window._wait_box.isVisible()


def test_quit_does_not_wait_for_reading(window, world, quits, monkeypatch):  # noqa: F811
    gate, calls = slow(monkeypatch, S, "fetch_error")
    window.refresh(fetch=True)
    wait(lambda: calls)
    window.quit()
    assert quits == [1] and common.is_running()
    gate.set()
    settle()


def test_stopped_sync_offers_to_leave_at_once(app, quits):  # noqa: F811
    d = dialogs.QuitSyncDialog(None, threading.Event())
    d.show()
    assert not d.leave_btn.isVisible()
    d.stop_btn.click()
    d.leave_btn.click()
    assert quits == [1]
    d.accept()


def test_logout_is_not_refused(window, monkeypatch):  # noqa: F811
    window.show()
    monkeypatch.setattr(main_window, "session_ending", lambda: True)
    assert window.close() and window._quitting
    assert common.session_ending() is False  # 화면 없는 시험에서는 늘 거짓


def test_update_waits_for_running_work(app, world, tmp_path, monkeypatch):  # noqa: F811
    from repo_sync.core import update as U
    started, gate = [], threading.Event()
    monkeypatch.setattr(U, "start_install", lambda *a: started.append(a))
    d = dialogs.UpdateDialog(None, U.Release("9.9.9", "", "https://example.com"), "0.0.1")
    common.run_async(lambda: gate.wait(20), target=world.mine)
    d._downloaded(tmp_path / "new.zip")
    assert started == [] and not d.restart and "하던 작업" in d.note.text()
    gate.set()
    wait(lambda: d.restart)
    assert len(started) == 1
    settle()
    QApplication.processEvents()


def test_update_ends_the_program_under_another_dialog(window, quits, monkeypatch):  # noqa: F811
    """나-43: 업데이트 창 위에 다른 창이 떠 있어도 받기를 마치면 바로 끝낸다. 업데이트 창은 하나만 띄운다."""
    from repo_sync.core import update as U
    seen = []

    def act() -> None:
        update = QApplication.activeModalWidget()
        above = QDialog(update)

        def downloaded() -> None:
            update.restart = True
            update.accept()
            seen.extend([list(quits), window._update_checking])
            above.reject()
        seen.append(window._update_checking)  # 참인 동안은 자동 확인이 창을 띄우지 않는다
        QTimer.singleShot(0, downloaded)
        above.exec()

    QTimer.singleShot(200, act)
    monkeypatch.setattr(U, "find_update", lambda *_: U.Release("9.9.9", "", "https://example.com"))
    window.check_update()
    wait(lambda: len(seen) == 3)
    assert seen == [True, [1], False] and window._quitting


def test_program_ends_while_a_remote_does_not_answer():
    """읽기가 끝나지 않아도 종료하면 프로세스가 곧 끝난다."""
    import subprocess
    code = """
import sys, time, types
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from repo_sync import app, single
from repo_sync.core import autostart, ssh
from repo_sync.ui import common, main_window

class Window:
    tray = None
    automation = types.SimpleNamespace(sync_on_start=False, update_check=False)
    def show_update_error(self): pass
    def show(self):
        common.run_async(lambda: time.sleep(60), reads_only=True)
        QTimer.singleShot(200, QApplication.quit)

main_window.MainWindow = Window
single.acquire = lambda *a: types.SimpleNamespace(on_message=lambda f: None)
autostart.refresh = ssh.load_saved = lambda: None
sys.argv = ["app"]
sys.exit(app.main())
"""
    assert subprocess.run([sys.executable, "-c", code], timeout=40).returncode == 0


# ------------------------------------------------------------ 나-2: 창이 열린 동안 바깥에서 바뀐 설정

def test_changes_made_outside_survive_the_manage_dialog(window, world, monkeypatch):  # noqa: F811
    def edit_and_save(dialog):
        register(world.other)  # 창이 열린 사이 명령줄이나 AI 도구가 등록했다
        dialog.config.groups.append(R.Group("새 그룹", [str(world.mine)]))
        return True
    monkeypatch.setattr(main_window.ManageDialog, "exec", edit_and_save)
    window.open_manage()
    settle()
    assert [r.name for r in R.load().repos] == ["mine", "other"] == [r.name for r in window.config.repos]
    assert [g.name for g in R.load().groups] == ["새 그룹"]


def test_failed_save_leaves_the_list_as_it_was(window, world, monkeypatch):  # noqa: F811
    said = []
    monkeypatch.setattr(main_window, "warn", lambda *a: said.append(a[2]))
    monkeypatch.setattr(settings, "save", lambda _d: (_ for _ in ()).throw(settings.SettingsError("못 씀")))
    window._forget(world.mine)
    window.set_group_member(world.mine, "일", True)
    assert said == ["못 씀"] * 2
    assert window.config.repos == [world.mine] and not window.config.groups and world.mine in window.explorer.statuses


# ------------------------------------------------------------ 나-10, 나-22, 나-29

def test_unsaved_edit_in_the_conflict_dialog_is_kept_per_file(window, world, monkeypatch):  # noqa: F811
    for repo, text in ((world.other, "theirs\n"), (world.mine, "mine\n")):
        write(repo, "b.txt", text)
        commit(repo, "a.txt", text)
    g(world.other, "push", "-q")
    assert S.pull_repo(world.mine).outcome is Outcome.CONFLICT
    d = dialogs.ConflictDialog(window, world.mine, None, push=False)
    d.show()
    d.files.setCurrentRow(0)
    d.merged.selectAll()
    d.merged.insertPlainText("직접 고친 글\n")
    d.files.setCurrentRow(1)
    assert "<<<<<<<" in d.merged.raw_text()
    d._choose("ours")  # 다른 파일을 정해 목록을 다시 읽어도
    d.files.setCurrentRow(0)
    assert d.merged.raw_text() == "직접 고친 글\n"
    asked, answer = [], [QMessageBox.StandardButton.No]
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(a[2]) or answer[0])
    d.reject()
    assert d.isVisible() and "a.txt" in asked[0] and "b.txt" not in asked[0]
    d._save_manual()
    assert (world.mine / "a.txt").read_text(encoding="utf-8") == "직접 고친 글\n"
    # 정한 뒤에 다시 고치다 만 것도 그대로 마무리하지 않는다
    d.files.setCurrentRow(1)
    d.merged.selectAll()
    d.merged.insertPlainText("더 고침\n")
    d._finish()
    assert len(asked) == 2 and "b.txt" in asked[1] and not d._busy
    d._choose("theirs")  # 고르면 고치던 글은 남지 않는다
    d._finish()
    wait(lambda: d.result is not None)
    assert len(asked) == 2 and (world.mine / "b.txt").read_text() == "theirs\n"


def test_stash_dialog_stays_and_does_it_once(window, world, monkeypatch):  # noqa: F811
    for text in ("하나\n", "둘\n"):
        write(world.mine, "a.txt", text)
        G.stash_save(world.mine, text.strip())
    gate, calls = slow(monkeypatch, G, "stash_pop")
    d = repo_panel.StashDialog(window, world.mine)
    d.show()
    d.pop()
    d.pop()
    d.drop()
    d.reject()
    assert d.isVisible() and not d.pop_btn.isEnabled() and common.is_changing()
    gate.set()
    wait(lambda: d.pop_btn.isEnabled())
    assert len(calls) == 1 and d.list.count() == 1 and (world.mine / "a.txt").read_text(encoding="utf-8") == "둘\n"
    d.reject()
    assert not d.isVisible()


@pytest.mark.skipif(sys.platform == "win32", reason="윈도우는 폴더 권한으로 쓰기를 막지 못한다")
def test_program_opens_when_the_settings_folder_cannot_be_written(app, tmp_path, monkeypatch):  # noqa: F811
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    monkeypatch.setenv("REPO_SYNC_CONFIG_DIR", str(locked / "repo-sync"))
    theme.apply(app)
    theme.warning_icon()
    with pytest.raises(settings.SettingsError, match="쓰지 못함"):
        schedule.save(schedule.Automation())
