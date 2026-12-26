"""저장소 화면: 느린 git 작업, 물음 창이 떠 있는 사이의 새로 고침, 저장소 이동에도 고른 대상에만 적용되는지 본다."""
import threading
import time

import pytest
from conftest import commit, g, register, remote_change, write
from test_ui import app, select_repo, settle, top, wait, window  # noqa: F401

from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from repo_sync.core import claude
from repo_sync.core import git as G
from repo_sync.core import github as GH
from repo_sync.core import sync as S
from repo_sync.ui import repo_panel
from repo_sync.ui.common import GRAY, GREEN, RED

YES, NO, CANCEL = (QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No, QMessageBox.StandardButton.Cancel)


@pytest.fixture
def warned(monkeypatch):
    said = []
    monkeypatch.setattr(repo_panel, "warn", lambda _p, title, text: said.append((title, text)))
    return said


@pytest.fixture
def two(window, world):  # noqa: F811
    """등록한 저장소 둘(mine, other). 화면은 mine 을 보고 있다."""
    register(world.other)
    window.refresh()
    wait(lambda: len(window.explorer.statuses) == 2)
    window.panel.set_repo(world.mine)
    return window.panel


def slow(monkeypatch, module, name):
    """module.name 을 문을 열어 줄 때까지 기다리게 바꾼다. (문, 부른 횟수)"""
    gate, calls, real = threading.Event(), [], getattr(module, name)

    def run(*args, **kw):
        calls.append(args)
        assert gate.wait(20)
        return real(*args, **kw)
    monkeypatch.setattr(module, name, run)
    return gate, calls


# ------------------------------------------------------------ 나-10, 24, 25, 26: 커밋

def test_slow_commit_keeps_the_window_alive_and_runs_once(two, world, monkeypatch, warned):
    """나-10. 커밋이 느려도 화면이 돌고, 그동안 또 누르거나 저장소를 옮겨도 고른 저장소에 한 번만 커밋한다."""
    write(world.mine, "a.txt", "mine\n")
    write(world.other, "a.txt", "other\n")
    g(world.mine, "add", "-A")
    g(world.other, "add", "-A")
    two.reload()
    tab = two.changes
    gate, calls = slow(monkeypatch, G, "commit")
    tab.message.setText("한 번만")
    started = time.time()
    tab._commit()
    assert time.time() - started < 5  # 커밋을 기다리지 않고 돌아온다
    tab._commit()
    two.branches.repo = world.mine
    two.branches._work("브랜치", lambda repo: calls.append("branch"))  # 다른 탭의 작업도 끼어들지 못한다
    two.set_repo(world.other)
    assert tab.isEnabled()  # 다른 저장소는 그대로 쓸 수 있다
    gate.set()
    settle()
    assert len(calls) == 1 and warned == []
    assert g(world.mine, "log", "-1", "--format=%s") == "한 번만"
    assert g(world.other, "diff", "--cached", "--name-only") == "a.txt"
    assert two.repo == world.other
    window_ = two.window()
    assert window_.explorer.statuses[world.mine].ahead == 1  # 떠나온 저장소의 목록 상태도 새로 읽는다


def test_working_tab_is_locked_until_the_job_ends(two, world, monkeypatch, warned):
    write(world.mine, "a.txt", "mine\n")
    two.reload()
    gate, _calls = slow(monkeypatch, G, "stage")
    two.changes._stage(True)
    wait(lambda: not two.changes.isEnabled())
    gate.set()
    wait(two.changes.isEnabled)
    assert two.changes.staged.count() == 1


def test_failed_commit_keeps_the_message(two, world, warned):
    write(world.mine, "a.txt", "mine\n")
    hook = world.mine / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho 막음 >&2\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    two.reload()
    two.changes._stage(True)
    settle()
    two.changes.message.setText("남을 글")
    pushed = []
    two.changes.pushRequested.connect(pushed.append)
    two.changes._commit(push=True)
    settle()
    assert "막음" in warned[-1][1] and two.changes.message.text() == "남을 글" and pushed == []


def test_message_belongs_to_its_repo(two, world, warned):
    """나-24. 쓰던 메시지는 그 저장소에 남고, 다른 저장소로 따라가지 않는다."""
    tab = two.changes
    tab.message.setText("mine 의 글")
    two.set_repo(world.other)
    assert tab.message.text() == ""
    two.set_repo(world.mine)
    assert tab.message.text() == "mine 의 글"
    commit(world.mine, "b.txt", "b\n", "고칠 커밋")
    tab.amend.setChecked(True)
    assert tab.message.text() == "고칠 커밋"
    two.set_repo(world.other)
    assert tab.message.text() == "" and not tab.amend.isChecked()
    two.set_repo(world.mine)
    assert tab.message.text() == ""  # 직전 커밋에서 가져온 글은 남기지 않는다


def test_claude_message_goes_to_the_repo_where_it_was_asked(two, world, monkeypatch, warned):
    """나-25·나-26. 메시지를 쓰는 동안 저장소를 옮기거나 여러 번 눌러도 처음 고른 저장소에 한 번 커밋한다."""
    gate, calls = threading.Event(), []

    def write_message(repo):
        calls.append(repo)
        assert gate.wait(20)
        return "제목\n\n본문"
    monkeypatch.setattr(claude, "enabled", lambda: True)
    monkeypatch.setattr(claude, "commit_message", write_message)
    write(world.mine, "a.txt", "mine\n")
    g(world.mine, "add", "-A")
    two.reload()
    for _ in range(3):
        two.changes._commit()
    two.set_repo(world.other)
    gate.set()
    settle()
    assert calls == [world.mine] and warned == []
    assert g(world.mine, "log", "-1", "--format=%B") == "제목\n\n본문"


# ------------------------------------------------------------ 나-5: 물음 창이 떠 있는 사이의 새로 고침

@pytest.fixture
def ask(two, monkeypatch):
    """물음 창마다 새로 고침이 끝난 것처럼 화면을 다시 읽고 정한 답을 돌려준다."""
    answers = []

    def question(*_a, **_k):
        two.reload()
        return answers.pop(0)

    def text(*_a, **_k):
        two.reload()
        return answers.pop(0), True
    monkeypatch.setattr(repo_panel.QMessageBox, "question", question)
    monkeypatch.setattr(QInputDialog, "getText", text)
    return answers


def test_tag_goes_to_the_commit_chosen_before_asking(two, world, ask, warned):
    first = g(world.mine, "rev-parse", "HEAD")
    commit(world.mine, "b.txt", "b\n", "둘째")
    two.reload()
    two.tabs.setCurrentWidget(two.history)
    h = two.history
    h.commits.setCurrentItem(h.commits.topLevelItem(1))
    ask += ["v1", NO]
    h._ask_tag()
    settle()
    assert g(world.mine, "rev-list", "-1", "v1") == first
    # 판-9. 둘째 물음에서 Esc 를 누르면 태그를 붙이지 않는다
    ask += ["v2", CANCEL]
    h._ask_tag()
    settle()
    assert G.tags(world.mine) == ["v1"] and warned == []


def test_revert_uses_the_commit_chosen_before_asking(two, world, monkeypatch, warned):
    commit(world.mine, "a.txt", "two\n", "둘째")
    two.reload()
    two.tabs.setCurrentWidget(two.history)
    h = two.history
    h.commits.setCurrentItem(h.commits.topLevelItem(1))

    def exec_(box):
        two.reload()
        box._pick = next(b for b in box.buttons() if "권장" in b.text())
    monkeypatch.setattr(repo_panel.QMessageBox, "exec", exec_)
    monkeypatch.setattr(repo_panel.QMessageBox, "clickedButton", lambda box: box._pick)
    h._ask_revert()
    settle()
    assert (world.mine / "a.txt").read_text() == "one\n" and warned == []


def test_file_restore_uses_the_version_chosen_before_asking(two, world, ask, warned):
    commit(world.mine, "a.txt", "two\n", "둘째")
    two.show_file(world.mine / "a.txt", switch=True)
    tab = two.file
    tab.versions.setCurrentItem(tab.versions.topLevelItem(1))
    ask += [YES]
    tab._ask_restore()
    settle()
    assert (world.mine / "a.txt").read_text() == "one\n" and warned == []


def test_branch_actions_use_the_branch_chosen_before_asking(two, world, ask, warned):
    g(world.mine, "switch", "-q", "-c", "feature")
    commit(world.mine, "f.txt", "f\n", "feature work")
    g(world.mine, "switch", "-q", "main")
    two.reload()
    two.tabs.setCurrentWidget(two.branches)
    tab = two.branches

    def pick(name):
        local = tab.tree.topLevelItem(0)
        tab.tree.setCurrentItem(next(local.child(i) for i in range(local.childCount()) if local.child(i).text(0) == name))
    pick("feature")
    ask += [YES, NO]  # 병합되지 않은 커밋이 있으면 한 번 더 묻는다
    tab._ask_delete()
    settle()
    assert ask == [] and "feature" in g(world.mine, "branch")
    pick("feature")
    ask += [YES]
    tab._ask_merge()
    settle()
    assert (world.mine / "f.txt").exists()
    pick("feature")
    ask += [YES]
    tab._ask_delete()
    settle()
    assert "feature" not in g(world.mine, "branch") and warned == []


# ------------------------------------------------------------ 나-27, 28: Pages 와 릴리스

@pytest.fixture
def gh(two, world, monkeypatch):
    for repo, name in ((world.mine, "mine"), (world.other, "other")):
        g(repo, "remote", "set-url", "origin", f"git@github.com:me/{name}.git")
    monkeypatch.setattr(GH, "release_list", lambda slug: [])
    monkeypatch.setattr(GH, "pages_get", lambda slug: GH.PagesInfo(enabled=False))
    two.set_gh_state((True, ""))
    return two


@pytest.mark.parametrize("name, call", [("releases", "release_list"), ("pages", "pages_get")])
def test_read_failure_goes_to_the_state_line(gh, monkeypatch, warned, name, call):
    def broken(_slug):
        raise GH.GitHubError("오프라인\n자세한 내용")
    monkeypatch.setattr(GH, call, broken)
    tab = getattr(gh, name)
    gh.tabs.setCurrentWidget(tab)
    for _ in range(3):
        settle()
        gh.reload()
    settle()
    assert warned == [] and tab.state_label.text() == "읽기 실패: 오프라인"


def test_release_is_made_once_and_failure_is_always_told(gh, world, monkeypatch, warned):
    gate, calls = threading.Event(), []

    def make(_repo, slug, **_a):
        calls.append(slug)
        assert gate.wait(20)
        raise GH.GitHubError("태그가 이미 있음")
    monkeypatch.setattr(GH, "release_create", make)
    tab = gh.releases
    gh.tabs.setCurrentWidget(tab)
    settle()
    tab.create()
    gh.reload()  # 만드는 중에 상태가 바뀌어 다시 읽는다
    for _ in range(20):
        QApplication.processEvents()
        time.sleep(0.01)
    assert not tab.form.isEnabled() and "만드는 중" in tab.state_label.text()
    gh.set_repo(world.other)
    wait(tab.form.isEnabled)
    gate.set()
    settle()
    assert calls == ["me/mine"] and len(warned) == 1
    assert "me/mine" in warned[0][0] and "태그가 이미 있음" in warned[0][1]


def test_pages_apply_failure_is_told_and_choices_survive_reload(gh, world, monkeypatch, warned):
    gate = threading.Event()

    def apply(*_a):
        assert gate.wait(20)
        raise GH.GitHubError("요금제")
    monkeypatch.setattr(GH, "pages_apply", apply)
    tab = gh.pages
    gh.tabs.setCurrentWidget(tab)
    settle()
    tab.enabled.setChecked(True)
    tab.folder.setCurrentText("/docs")
    gh.reload()
    settle()
    assert tab.enabled.isChecked() and tab.folder.currentText() == "/docs"  # 고르던 것을 되돌리지 않는다
    tab._apply()
    gh.reload()
    assert not tab.form.isEnabled()
    gh.set_repo(world.other)
    gate.set()
    settle()
    assert len(warned) == 1 and "me/mine" in warned[0][0]


# ------------------------------------------------------------ 판-4, 나-31, 다-1, 다-3

def test_actions_keep_following_after_a_short_failure(gh, monkeypatch):
    run = GH.Run(1, "build", "실행", "main", "push", "in_progress", "", "2026-12-09T01:00:00Z",
                 "2026-12-09T01:04:00Z", "https://example.com/1")
    monkeypatch.setattr(GH, "run_list", lambda slug: [run])
    monkeypatch.setattr(GH, "run_detail", lambda slug, i: "")
    tab = gh.actions
    gh.tabs.setCurrentWidget(tab)
    settle()
    assert tab.timer.isActive()

    def broken(_slug):
        raise GH.GitHubError("잠깐 끊김")
    monkeypatch.setattr(GH, "run_list", broken)
    for i in range(1, tab.MAX_FAILURES + 1):
        tab._fetch()
        settle()
        assert tab.timer.isActive() == (i < tab.MAX_FAILURES)
    assert "읽기 실패" in tab.state_label.text()
    monkeypatch.setattr(GH, "run_list", lambda slug: [run])
    tab._fetch()
    settle()
    assert tab.timer.isActive() and tab._failures == 0


def test_refresh_tells_when_the_remote_was_not_checked(two, world):
    g(world.mine, "remote", "set-url", "origin", str(world.tmp / "없음.git"))
    two.refresh()
    settle()
    assert "원격 확인 실패" in two.busy.text()
    window_ = two.window()
    window_.refresh(fetch=True)
    settle()
    message = window_.statusBar().currentMessage()
    assert "원격 확인 실패 1개" in message and "mine" in message
    g(world.mine, "remote", "set-url", "origin", str(world.remote))
    two.refresh()
    settle()
    assert two.busy.text() == "" and "원격 확인 실패" not in window_.statusBar().currentMessage()


def test_branch_name_is_shown_as_plain_text(two, world):
    # 윈도우에서는 꺾쇠가 든 이름의 ref 파일을 만들 수 없어 HEAD 만 옮긴다
    g(world.mine, "symbolic-ref", "HEAD", "refs/heads/<h1>x</h1>")
    two.reload()
    assert "<h1>x</h1>" in two.branch_chip.text()
    assert two.branch_chip.textFormat() == repo_panel.Qt.TextFormat.PlainText


def test_removed_line_that_starts_with_dashes_is_red(app):  # noqa: F811
    view = repo_panel.TextView(diff=True)
    view.setPlainText("diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n--- 옛 설명\n+++ 새 줄\n"
                      "diff --git a/r b/r\n--- a/r\n")
    app.processEvents()

    def color(i):
        formats = view.document().findBlockByNumber(i).layout().formats()  # 목록이 살아 있어야 색을 읽을 수 있다
        fmt = formats[0].format
        return fmt.foreground().color()
    assert [color(i) for i in (1, 2, 4, 5, 7)] == [GRAY, GRAY, RED, GREEN, GRAY]
