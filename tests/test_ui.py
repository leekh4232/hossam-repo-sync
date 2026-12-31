"""화면 동작 확인. 창을 띄우지 않는 offscreen 모드로 실제 위젯을 움직여 본다."""
import time

import pytest
from conftest import commit, g, register, registered, remote_change, write

pytest.importorskip("PySide6")
from PySide6.QtCore import QThreadPool, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from repo_sync.core import git as G  # noqa: E402
from repo_sync.core import github as GH  # noqa: E402
from repo_sync.core import sync as S  # noqa: E402
from repo_sync.core.sync import Outcome  # noqa: E402
from repo_sync.ui import dialogs  # noqa: E402
from repo_sync.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


def wait(cond, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        QApplication.processEvents()
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("시간 안에 조건이 채워지지 않음")


def settle():
    """백그라운드 작업과 그 결과 처리가 모두 끝나기를 기다린다."""
    from repo_sync.ui import common
    wait(lambda: not common._live)


@pytest.fixture
def window(app, world, monkeypatch):
    monkeypatch.setattr(GH, "availability", lambda: (False, "테스트: gh 없음"))
    monkeypatch.setattr(dialogs, "warn", lambda *a: None)
    register(world.mine)
    w = MainWindow()
    # 정기작업 전의 최신 확인을 화면 스레드에서 바로 끝내, 물음 창이 곧바로 뜨게 한다
    w._check_pending = lambda repos, done: done(S.check_all(repos()))
    wait(lambda: len(w.explorer.statuses) == 1 and w.gh_state is not None)
    settle()  # 시작할 때의 원격 확인이 남아 있으면 삭제 같은 작업을 거절한다
    yield w
    w._timer.stop()  # 닫은 창이 남아, 만든 지 10분 뒤에 다른 시험의 저장소를 fetch 하지 않게 한다
    QThreadPool.globalInstance().waitForDone()
    w.close()


def test_app_icon_files(app):
    """창·트레이용 png, 윈도우 실행 파일용 ico, 맥 앱용 icns 가 모두 들어 있다."""
    import struct
    from pathlib import Path
    from repo_sync.ui.common import app_icon
    assets = Path(dialogs.__file__).resolve().parent.parent / "assets"
    assert not app_icon().isNull() and app_icon().pixmap(64, 64).width() > 0
    reserved, kind, count = struct.unpack("<HHH", (assets / "icon.ico").read_bytes()[:6])
    assert (reserved, kind) == (0, 1) and count >= 5  # 여러 크기가 든 아이콘
    assert (assets / "icon.icns").read_bytes()[:4] == b"icns"


def test_help_menu_opens_manual(window, monkeypatch):
    """메뉴 막대의 「도움말 → 사용법」이 매뉴얼 주소를 기본 브라우저로 연다."""
    from repo_sync.ui import main_window
    opened = []
    monkeypatch.setattr(main_window.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    (top,) = window.menuBar().actions()
    (manual,) = top.menu().actions()
    assert (top.text(), manual.text()) == ("도움말", "사용법")
    manual.trigger()
    assert opened == ["https://hossam.kr/apps/mallang-repo-sync/manual.html"]


def bars():
    """화면에 보이는 진행률 막대 전부."""
    from PySide6.QtWidgets import QProgressBar
    return [b for b in QApplication.allWidgets() if isinstance(b, QProgressBar) and b.isVisible()]


def top(w, i=0):
    return w.explorer.tree.topLevelItem(i)


def test_scan_shows_repo_and_status(window, world):
    assert top(window).text(0) == "mine" and top(window).text(1) == "최신"
    write(world.mine, "new.txt", "n\n")
    window.refresh()
    wait(lambda: top(window).text(1) == "변경 1")
    assert "변경 있음 1" in window.statusBar().currentMessage()


def test_arrows_mark_what_to_push_and_pull(window, world):
    from repo_sync.ui.common import ARROWS, BADGES, BLUE
    commit(world.mine, "docs/b.txt", "b\n")
    remote_change(world, "other/c.txt", "c\n")
    g(world.mine, "fetch", "-q")
    window.refresh()
    wait(lambda: top(window).text(1) == "↑1  ↓1")

    def marks(item):
        return "".join(t for t, _c in item.data(2, ARROWS))
    assert marks(top(window)) == "↑↓"
    # 상태 칸은 배지가 모두 보일 만큼 넓다
    window.show()
    QApplication.processEvents()
    tree = window.explorer.tree
    assert [b[0] for b in top(window).data(1, BADGES)] == ["↑ 1", "↓ 1"]
    assert tree.columnWidth(1) >= tree.sizeHintForColumn(1) > 60
    # 이름 칸은 끌어서 바꿀 수 있고, 창을 좁히거나 크게 끌어도 배지와 ↑↓ 칸을 밀어내지 않는다
    head = tree.header()
    assert head.sectionResizeMode(0) == head.ResizeMode.Interactive

    def all_visible():
        QApplication.processEvents()
        return (tree.columnWidth(1) >= tree.sizeHintForColumn(1) and tree.columnWidth(2) == 52
                and head.length() <= tree.viewport().width())
    head.resizeSection(0, 180)
    assert tree.columnWidth(0) == 180 and all_visible()
    head.resizeSection(0, 5000)
    assert tree.columnWidth(0) > 180 and all_visible()
    # 배지가 넓어져 자리가 모자라면 이름 칸이 줄고, 배지가 돌아오면 끌어 둔 너비로 돌아온다
    head.resizeSection(0, 180)
    split = window.explorer.parentWidget()
    split.setSizes([1, 5000])  # 가장 좁게
    assert all_visible()
    badges = top(window).data(1, BADGES)
    top(window).setData(1, BADGES, [(text, BLUE) for text in ("변경 1234", "↑ 12", "↓ 12")])
    window.explorer._fit_name()
    assert tree.columnWidth(0) < 180 and all_visible()
    top(window).setData(1, BADGES, badges)
    split.setSizes([700, 700])
    window.explorer._fit_name()
    assert tree.columnWidth(0) == 180 and all_visible()
    window.hide()
    window.explorer.navigate(world.mine)
    rows = {top(window, i).text(0): marks(top(window, i)) for i in range(top(window).treeWidget().topLevelItemCount())}
    assert rows == {"docs": "↑", "a.txt": ""}  # 받을 파일 other/c.txt 는 아직 내려받기 전이라 목록에 없다


def test_refresh_button_also_checks_remote(window, world):
    from PySide6.QtWidgets import QPushButton
    texts = [b.text() for b in window.findChildren(QPushButton)]
    assert "원격 확인" not in texts
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "new.txt", "n\n")
    next(b for b in window.centralWidget().findChildren(QPushButton) if b.text() == "새로 고침"
         and b.parent() is window.centralWidget()).click()
    wait(lambda: top(window).text(1) == "변경 1  ↓1")


def test_panel_refresh_button_also_checks_remote(window, world):
    window.explorer.tree.setCurrentItem(top(window))
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "new.txt", "n\n")
    window.panel.reload_btn.click()
    assert window.panel.sub.text() == "변경 1"  # 로컬 상태는 바로 보인다
    wait(lambda: window.panel.sub.text() == "변경 1  ↓1" and top(window).text(1) == "변경 1  ↓1")
    assert window.panel.busy.text() == ""


def test_navigate_like_file_explorer(window, world):
    commit(world.mine, "docs/guide.md", "# guide\n", "안내서 추가")
    commit(world.mine, "docs/guide.md", "# guide\n\n둘째 줄\n", "안내서 보강")
    window.refresh()
    wait(lambda: top(window).text(1) == "↑2")
    ex = window.explorer
    ex.tree.setCurrentItem(top(window))
    assert window.panel.repo == world.mine
    # 펼치면 저장소 안의 파일·폴더가 보인다 (.git 은 숨김)
    top(window).setExpanded(True)
    names = [top(window).child(i).text(0) for i in range(top(window).childCount())]
    assert names == ["docs", "a.txt"]
    # 두 번 눌러 안으로 들어가고, 뒤로·위로 이동한다
    ex.navigate(world.mine / "docs")
    assert ex.path_label.text() == str(world.mine / "docs") and top(window).text(0) == "guide.md"
    assert ex.current_repo() == world.mine
    ex.tree.setCurrentItem(top(window))
    # 파일을 고르면 그 파일이 바뀐 이력이 보인다
    ft = window.panel.file
    assert [ft.versions.topLevelItem(i).text(0) for i in range(2)] == ["안내서 보강", "안내서 추가"]
    assert "+둘째 줄" in ft.view.toPlainText()
    ft.versions.setCurrentItem(ft.versions.topLevelItem(1))
    assert "+# guide" in ft.view.toPlainText() and "둘째 줄" not in ft.view.toPlainText()
    ft.whole.setChecked(True)
    assert ft.view.toPlainText() == "# guide\n"
    ex.go_up()
    assert ex.root == world.mine
    ex.go_up()
    assert ex.root is None and top(window).text(0) == "mine"
    ex.go_back()
    assert ex.root == world.mine
    assert window.panel.repo == world.mine


def test_changes_tab_stage_and_commit(window, world):
    write(world.mine, "a.txt", "edited\n")
    window.explorer.tree.setCurrentItem(top(window))
    tab = window.panel.changes
    assert tab.unstaged.count() == 1 and tab.staged.count() == 0
    tab.unstaged.setCurrentRow(0)
    assert "+edited" in tab.diff.toPlainText()
    tab._stage(True)
    settle()
    assert tab.unstaged.count() == 0 and tab.staged.count() == 1
    tab._unstage(True)
    settle()
    assert tab.staged.count() == 0
    tab._stage(True)
    settle()
    tab.message.setText("화면에서 커밋")
    tab._commit()
    settle()
    assert g(world.mine, "log", "-1", "--format=%s") == "화면에서 커밋"
    assert top(window).text(1) == "↑1"
    assert "↑1" in window.panel.sub.text()


def test_history_and_branch_tabs(window, world):
    commit(world.mine, "b.txt", "b\n", "둘째")
    window.explorer.tree.setCurrentItem(top(window))
    panel = window.panel
    panel.tabs.setCurrentWidget(panel.history)
    h = panel.history
    assert h.commits.topLevelItemCount() == 2 and "둘째" in h.commits.topLevelItem(0).text(1)
    assert h.files.count() == 1 and "+b" in h.diff.toPlainText()
    panel.tabs.setCurrentWidget(panel.branches)
    G.create_branch(world.mine, "feature")
    panel.reload()
    local = panel.branches.tree.topLevelItem(0)
    assert [local.child(i).text(0) for i in range(local.childCount())] == ["● feature", "main"]
    panel.branches.tree.setCurrentItem(local.child(1))
    panel.branches._switch()
    settle()
    assert G.get_status(world.mine).branch == "main"


def test_pages_tab_disabled_without_gh(window, world):
    window.explorer.tree.setCurrentItem(top(window))
    window.panel.tabs.setCurrentWidget(window.panel.pages)
    pages = window.panel.pages
    assert pages.notice.text() == "테스트: gh 없음" and not pages.form.isVisibleTo(pages)


def test_pages_tab_reads_and_applies(window, world, monkeypatch):
    state = {"info": GH.PagesInfo(enabled=False), "applied": None}
    monkeypatch.setattr(GH, "pages_get", lambda slug: state["info"])

    def apply(slug, build_type, branch, path):
        state["applied"] = (slug, build_type, branch, path)
        state["info"] = GH.PagesInfo(True, "https://me.github.io/site/", build_type, branch, path, "built")
        return state["info"]

    monkeypatch.setattr(GH, "pages_apply", apply)
    g(world.mine, "remote", "set-url", "origin", "git@github.com:me/site.git")
    window.panel.pages.gh_state = (True, "")
    window.explorer.tree.setCurrentItem(top(window))
    window.panel.tabs.setCurrentWidget(window.panel.pages)
    pages = window.panel.pages
    wait(lambda: pages.state_label.text() == "꺼짐")
    assert pages.repo_label.text() == "me/site" and pages.branch.currentText() == "main"
    pages.enabled.setChecked(True)
    pages.folder.setCurrentText("/docs")
    pages._apply()
    wait(lambda: pages.state_label.text().startswith("켜짐"))
    assert state["applied"] == ("me/site", "legacy", "main", "/docs")
    assert "https://me.github.io/site/" in pages.url_label.text()


def test_release_tab_lists_and_creates(window, world, monkeypatch):
    made = []
    monkeypatch.setattr(GH, "release_list", lambda slug: [GH.Release(a["tag"], a["title"], a["draft"], False,
                                                                      not a["draft"], "2026-12-09") for a in made])
    monkeypatch.setattr(GH, "release_create", lambda repo, slug, **a: made.append(a) or "url")
    tab = window.panel.releases
    window.explorer.tree.setCurrentItem(top(window))
    window.panel.tabs.setCurrentWidget(tab)
    assert tab.notice.text() == "테스트: gh 없음" and not tab.form.isVisibleTo(tab)
    g(world.mine, "remote", "set-url", "origin", "git@github.com:me/site.git")
    g(world.mine, "tag", "v1.2.3")
    window.panel.set_gh_state((True, ""))
    wait(lambda: tab.state_label.text() == "아직 릴리스가 없습니다")
    assert tab.tag.text() == "v1.2.4" and tab.generate.isChecked()  # 다음 버전을 미리 채워 둔다
    tab.title.setText("새 버전")
    tab.draft.setChecked(True)
    tab.add_files(["/tmp/a.zip", "/tmp/a.zip"])
    tab.create()
    wait(lambda: tab.state_label.text() == "1개")
    assert made == [dict(tag="v1.2.4", title="새 버전", notes="", generate_notes=True, prerelease=False,
                         draft=True, files=["/tmp/a.zip"])]
    item = tab.tree.topLevelItem(0)
    assert [item.text(i) for i in range(4)] == ["v1.2.4", "새 버전", "초안", "2026-12-09"]
    assert tab.title.text() == "" and tab.files.count() == 0  # 만든 뒤에는 입력을 비운다


def test_actions_tab_follows_runs_and_reruns(window, world, monkeypatch):
    def run(i, status, conclusion=""):
        return GH.Run(i, "build", f"실행 {i}", "main", "push", status, conclusion,
                      "2026-12-09T01:00:00Z", "2026-12-09T01:04:00Z", f"https://example.com/{i}")

    state = {"runs": [run(2, "in_progress"), run(1, "completed", "failure")], "details": [], "reruns": []}
    monkeypatch.setattr(GH, "run_list", lambda slug: list(state["runs"]))
    monkeypatch.setattr(GH, "run_detail", lambda slug, i: state["details"].append(i) or f"실행 {i} 의 작업")
    monkeypatch.setattr(GH, "run_rerun", lambda slug, i, failed_only=False: state["reruns"].append((i, failed_only)))
    g(world.mine, "remote", "set-url", "origin", "git@github.com:me/site.git")
    window.panel.set_gh_state((True, ""))
    window.show()
    tab = window.panel.actions
    window.explorer.tree.setCurrentItem(top(window))
    window.panel.tabs.setCurrentWidget(tab)
    wait(lambda: tab.detail.toPlainText() == "실행 2 의 작업")
    assert [tab.tree.topLevelItem(i).text(0) for i in range(2)] == ["진행 중", "실패"]
    assert "진행 중 1개" in tab.state_label.text() and tab.timer.isActive()  # 도는 실행이 있으면 따라간다
    assert not tab.rerun_btn.isEnabled()  # 아직 도는 실행은 다시 돌릴 수 없다
    # 실행이 끝나면 다음 확인에서 상태가 바뀌고, 더는 묻지 않는다
    state["runs"][0] = run(2, "completed", "success")
    tab._poll()
    wait(lambda: tab.tree.topLevelItem(0).text(0) == "성공")
    assert not tab.timer.isActive() and tab.tree.currentItem().data(0, Qt.ItemDataRole.UserRole).id == 2
    assert tab.rerun_btn.isEnabled() and not tab.rerun_failed_btn.isEnabled()
    # 끝난 실행은 그대로면 자세한 내용을 다시 읽지 않는다
    wait(lambda: state["details"].count(2) == 2)
    tab._fetch()
    wait(lambda: tab.state_label.text() == "2개")
    QThreadPool.globalInstance().waitForDone()
    QApplication.processEvents()
    assert state["details"].count(2) == 2
    tab.tree.setCurrentItem(tab.tree.topLevelItem(1))
    wait(lambda: tab.detail.toPlainText() == "실행 1 의 작업")
    assert tab.rerun_failed_btn.isEnabled()
    tab.rerun(failed_only=True)
    wait(lambda: state["reruns"] == [(1, True)])
    # 목록을 읽다 실패하면 창을 띄우지 않고 상태 줄에 알린다. 따라가던 실행이 없으면 더 묻지 않는다
    def broken(slug):
        raise GH.GitHubError("HTTP 403: 한도 초과\n자세한 내용")
    monkeypatch.setattr(GH, "run_list", broken)
    tab._fetch()
    wait(lambda: tab.state_label.text() == "읽기 실패: HTTP 403: 한도 초과")
    assert tab.tree.topLevelItemCount() == 2  # 읽어 둔 목록은 그대로 둔다
    assert not tab.timer.isActive()


def run_sync(window, world, action="sync"):
    dialog = dialogs.SyncDialog(window, window.config, [])
    dialog.action.setCurrentIndex(dialog.action.findData(action))
    dialog.message.setText("sync from ui")
    dialog._start()
    wait(lambda: not dialog._running)
    return dialog


def test_sync_dialog_lists_results(window, world):
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "local.txt", "l\n")
    # 창을 띄운 뒤에 등록한 저장소도 실행할 때 다시 읽어 찾는다
    late = world.home / "late"
    g(world.tmp, "init", "-q", str(late))
    window.config.add_repo(late)
    dialog = run_sync(window, world)
    rows = {dialog.tree.topLevelItem(i).text(0): (dialog.tree.topLevelItem(i).text(1),
                                                  dialog.tree.topLevelItem(i).text(2))
            for i in range(dialog.tree.topLevelItemCount())}
    assert rows == {"mine": ("성공", "pull → 커밋 → push"), "late": ("건너뜀", "추적 브랜치 없음")}
    assert dialog.summary.text() == "끝 — 저장소 2개: 성공 1 · 건너뜀 1 · 실패 0 · 충돌 0 · 부분 성공 0"
    assert g(world.remote, "log", "-1", "--format=%s", "main") == "sync from ui"


def test_conflict_dialog_resolve_and_abort(window, world):
    remote_change(world, "a.txt", "theirs\n")
    commit(world.mine, "a.txt", "mine\n")
    pre = S.head_sha(world.mine)
    sync = run_sync(window, world)
    assert sync.tree.topLevelItem(0).text(1) == "충돌"

    d = dialogs.ConflictDialog(window, world.mine, "sync from ui", push=True)
    assert d.files.count() == 1 and d.files.item(0).text().startswith("● 미해결")
    assert d.ours.toPlainText() == "mine\n" and d.theirs.toPlainText() == "theirs\n"
    assert "<<<<<<<" in d.merged.toPlainText() and not d.finish_btn.isEnabled()
    d._choose("theirs")
    assert d.files.item(0).text().startswith("✔ 원격 것") and d.finish_btn.isEnabled()
    d.merged.setPlainText("both\n")
    d._save_manual()
    assert d.files.item(0).text().startswith("✔ 직접 편집")
    # 취소하면 pull 전으로 돌아간다
    S.abort_sync(world.mine)
    assert S.head_sha(world.mine) == pre and G.get_status(world.mine).in_progress is None

    run_sync(window, world)
    d = dialogs.ConflictDialog(window, world.mine, "sync from ui", push=True)
    d._choose("ours")
    d._finish()
    wait(lambda: d.result is not None)
    assert d.result.outcome is Outcome.SUCCESS and d.result.steps[-1] == "push"
    assert g(world.remote, "show", "main:a.txt") == "mine"


def test_conflict_dialog_keeps_special_letters_and_edits(window, world, monkeypatch):
    """직접 편집은 고치지 않은 줄의 특수 공백과 인코딩을 지키고, 저장하지 못하면 고친 글을 화면에 남긴다."""
    warned = []
    monkeypatch.setattr(dialogs, "warn", lambda _p, _t, text: warned.append(text))
    head = "넓은\u00a0공백\u2028줄\r\n"
    for repo, text in ((world.other, "원격 것\r\n"), (world.mine, "내 것\r\n")):
        write(repo, "n.txt", head + text)
        g(repo, "add", "-A")
        g(repo, "commit", "-q", "-m", "n")
    g(world.other, "push", "-q")
    assert S.pull_repo(world.mine).outcome is Outcome.CONFLICT
    d = dialogs.ConflictDialog(window, world.mine, None, push=False)
    assert d.manual_btn.isEnabled()
    cursor = d.merged.textCursor()
    cursor.movePosition(cursor.MoveOperation.End)
    cursor.insertText("더함\n")
    monkeypatch.setattr(dialogs.QMessageBox, "question", lambda *a: dialogs.QMessageBox.StandardButton.Yes)
    d._save_manual()
    saved = (world.mine / "n.txt").read_bytes()
    assert saved.startswith(head.encode()) and saved.endswith("더함\r\n".encode()) and b"\r\r" not in saved

    # 저장하지 못한 글은 화면에 그대로 남는다
    monkeypatch.setattr(S, "resolve_manual", lambda *a: (_ for _ in ()).throw(G.GitError("적을 수 없음")))
    d.merged.setPlainText("고치던 글")
    d._save_manual()
    assert warned == ["적을 수 없음"] and d.merged.toPlainText() == "고치던 글"


def test_conflict_dialog_tells_why_manual_edit_is_blocked(window, world):
    for repo, data in ((world.other, "한글 원격\n".encode()), (world.mine, "한글 내 것\n".encode("cp949"))):
        (repo / "k.txt").write_bytes(data)
        g(repo, "add", "-A")
        g(repo, "commit", "-q", "-m", "k")
    g(world.other, "push", "-q")
    assert S.pull_repo(world.mine).outcome is Outcome.CONFLICT
    d = dialogs.ConflictDialog(window, world.mine, None, push=False)
    assert "한글 내 것" in d.ours.toPlainText() and "한글 원격" in d.theirs.toPlainText()
    assert not d.manual_btn.isEnabled() and d.merged.isReadOnly() and "직접 편집" in d.manual_note.text()
    d._choose("ours")
    assert (world.mine / "k.txt").read_bytes() == "한글 내 것\n".encode("cp949")


def test_window_keeps_list_while_settings_file_is_broken(window, world, monkeypatch):
    """켜 둔 창은 설정 파일이 깨져도 목록을 지키고 파일을 덮어쓰지 않으며, 파일이 고쳐지면 이어서 쓴다."""
    from repo_sync.core import settings
    from repo_sync.ui import main_window
    warned = []
    monkeypatch.setattr(main_window, "warn", lambda _p, _t, text: warned.append(text))
    file = settings.config_dir() / "settings.json"
    good = file.read_bytes()
    file.write_bytes(b"{broken")
    window.automation_tick()
    assert window.config.repos == [world.mine] and "읽지 못함" in window.home_label.text() and not warned
    window.register_folders([world.other])
    window.set_group_member(world.mine, "앱", True)
    window.unregister_repos([world.mine])
    window.open_settings()  # 창을 열지 않고 까닭만 알린다
    window.open_manage()
    assert len(warned) == 5 and all("settings.json" in w for w in warned)
    assert file.read_bytes() == b"{broken" and window.config.repos == [world.mine] and not window.config.groups
    file.write_bytes(good)
    window.register_folders([world.other])
    assert len(warned) == 5 and "읽지 못함" not in window.home_label.text()
    assert window.config.repos == [world.mine, world.other]
    # 저장하지 못한 변경은 등록했다고 하지 않고, 다음에 파일을 읽어 되돌린다
    monkeypatch.setattr(settings, "save", lambda _d: (_ for _ in ()).throw(settings.SettingsError("쓰지 못함")))
    window.set_group_member(world.mine, "앱", True)
    assert warned[-1] == "쓰지 못함"
    window._reload_config()
    assert not window.config.groups
    wait(lambda: len(window.explorer.statuses) == 2)


def test_start_with_broken_settings_tells_where_it_was_kept(app, world, monkeypatch):
    from repo_sync.core import settings
    from repo_sync.ui import main_window
    monkeypatch.setattr(GH, "availability", lambda: (False, "테스트: gh 없음"))
    shown = []
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda _p, _t, text: shown.append(text))
    settings.config_dir().mkdir(parents=True, exist_ok=True)
    (settings.config_dir() / "settings.json").write_bytes(b"[]")
    w = MainWindow()  # 옮기지 못해 깨진 채 남았어도 창은 열린다
    w.show_settings_error(None)
    kept = settings.set_aside_broken()
    w.show_settings_error(kept)
    assert "깨져" in shown[0] and str(kept) in shown[1]
    wait(lambda: w.gh_state is not None)
    w._timer.stop()
    QThreadPool.globalInstance().waitForDone()
    w.close()


def test_create_dialog_makes_local_repo(window, world):
    d = dialogs.CreateDialog(window, world.home, (False, "gh 없음"))
    assert not d.github.isEnabled() and d.notice.text() == "gh 없음"
    d.name.setText("새 프로젝트")
    d._create()
    wait(lambda: d.created is not None)
    assert (world.home / "새 프로젝트" / "README.md").exists()
    window._register_new([d.created])
    wait(lambda: len(window.explorer.statuses) == 2)


def test_batch_actions_in_dialog(window, world):
    write(world.mine, "a.txt", "edit\n")
    d = run_sync(window, world, "commit")
    assert (d.tree.topLevelItem(0).text(1), d.tree.topLevelItem(0).text(2)) == ("성공", "커밋")
    assert g(world.remote, "log", "-1", "--format=%s", "main") == "first"
    d = run_sync(window, world, "push")
    assert d.tree.topLevelItem(0).text(2) == "push"
    assert g(world.remote, "log", "-1", "--format=%s", "main") == "sync from ui"
    # 커밋 메시지가 필요 없는 작업에서는 입력 칸이 꺼진다
    assert not d.message.isEnabled()
    d.action.setCurrentIndex(d.action.findData("commit_push"))
    assert d.message.isEnabled()


def test_commit_and_push_button(window, world):
    write(world.mine, "a.txt", "edit\n")
    window.explorer.tree.setCurrentItem(top(window))
    tab = window.panel.changes
    tab._stage(True)
    settle()
    tab.message.setText("한 번에")
    tab._commit(push=True)
    settle()
    wait(lambda: window.panel.pull_btn.isEnabled() and G.get_status(world.mine).ahead == 0)
    assert g(world.remote, "log", "-1", "--format=%s", "main") == "한 번에"


def test_right_click_action_on_single_repo(window, world, monkeypatch):
    from repo_sync.ui import main_window
    monkeypatch.setattr(main_window, "warn", lambda *a: None)
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "local.txt", "l\n")
    window.show()
    assert bars() == []
    window.run_action([world.mine], "commit", "우클릭 커밋")
    assert len(bars()) == 1  # 작업하는 동안 진행 막대가 보인다
    wait(lambda: "성공" in window.statusBar().currentMessage())
    assert bars() == []
    assert g(world.mine, "log", "-1", "--format=%s") == "우클릭 커밋" and top(window).text(1) == "↑1"
    window.run_action([world.mine], "sync", "우클릭 동기화")
    wait(lambda: "pull → push" in window.statusBar().currentMessage())
    assert top(window).text(1) == "최신" and (world.mine / "r.txt").exists()
    # 추적 브랜치가 없어도 직접 고른 push 는 올리면서 추적을 건다
    g(world.mine, "switch", "-q", "-c", "feature")
    window.run_action([world.mine], "push")
    wait(lambda: G.get_status(world.mine).upstream == "origin/feature")


def test_revert_repo_from_history_tab(window, world):
    commit(world.mine, "a.txt", "changed\n", "수정")
    window.explorer.tree.setCurrentItem(top(window))
    panel = window.panel
    panel.tabs.setCurrentWidget(panel.history)
    h = panel.history
    h.commits.setCurrentItem(h.commits.topLevelItem(1))  # first
    h._revert(hard=False)
    settle()
    assert (world.mine / "a.txt").read_text() == "one\n"
    assert h.commits.topLevelItemCount() == 3 and "되돌리기" in h.commits.topLevelItem(0).text(1)
    h.commits.setCurrentItem(h.commits.topLevelItem(2))
    h._revert(hard=True)
    settle()
    assert h.commits.topLevelItemCount() == 1


def test_ssh_dialog_generate_and_choose(window, tmp_path):
    import shutil
    from repo_sync.core import ssh as SSH
    if shutil.which("ssh-keygen") is None:
        pytest.skip("ssh-keygen 없음")
    try:
        d = dialogs.SshDialog(window, (False, "gh 없음"))
        assert d.current.text().startswith("시스템 기본값") and not d.default_btn.isEnabled()
        d.new_path.setText(str(tmp_path / "id_new"))
        d.comment.setText("ui-test")
        d._generate()
        assert G.SSH_KEY == tmp_path / "id_new" and d.current.text() == str(tmp_path / "id_new")
        assert d.public.toPlainText().endswith("ui-test") and not d.register_btn.isEnabled()
        d._activate(None)
        assert G.SSH_KEY is None and d.public.toPlainText() == ""
        d._activate(tmp_path / "id_new")
        assert SSH.load_saved() == tmp_path / "id_new"
    finally:
        G.SSH_KEY = None


def test_repo_ssh_key_from_context_menu(window, world, tmp_path):
    from repo_sync.ui.explorer import status_badges
    key = tmp_path / "id_work"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nx\n")
    window.set_repo_ssh_key(world.mine, key)
    st = window.explorer.statuses[world.mine]
    assert st.ssh_key == key.as_posix() and [b[0] for b in status_badges(st)] == ["키", "최신"]
    assert top(window).text(1) == "최신" and "id_work" in top(window).toolTip(1)
    assert "id_work" in window.statusBar().currentMessage()
    window.explorer.sshKeyRequested.emit([world.mine], False)  # 우클릭 메뉴의 「해제」
    st = window.explorer.statuses[world.mine]
    assert st.ssh_key is None and [b[0] for b in status_badges(st)] == ["최신"]


def test_file_history_open_version_and_restore_file(window, world, monkeypatch):
    commit(world.mine, "app.py", "def old():\n    return 1  # 한글 😀 주석\n", "파이썬 추가")
    commit(world.mine, "app.py", "def new():\n    return 2\n", "파이썬 수정")
    window.explorer.tree.setCurrentItem(top(window))
    tab = window.panel.file
    window.panel.show_file(world.mine / "app.py", switch=True)
    assert tab.versions.topLevelItemCount() == 2
    tab.versions.setCurrentItem(tab.versions.topLevelItem(1))  # 파이썬 추가
    tab.versions.itemDoubleClicked.emit(tab.versions.topLevelItem(1), 0)
    viewer = tab.findChild(type(tab.open_version()))
    assert viewer.view.toPlainText().startswith("def old():") and "파이썬 추가" in viewer.windowTitle() + viewer.findChild(type(tab.path_label)).text()
    # 소스에 색이 입혀졌다: 첫 줄의 def 와 함수 이름의 색이 다르다
    formats = viewer.view.document().firstBlock().layout().formats()
    assert len({f.format.foreground().color().name() for f in formats}) >= 2
    spans = viewer.view._hl._spans[1]  # 이모지(UTF-16 두 칸) 뒤의 주석도 줄 끝에서 정확히 끝난다
    assert spans[-1][0] + spans[-1][1] == viewer.view.document().findBlockByNumber(1).length() - 1
    for w in tab.findChildren(type(viewer)):
        w.close()
    from repo_sync.ui.repo_panel import QMessageBox
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.StandardButton.Yes)
    tab._ask_restore()
    settle()
    assert (world.mine / "app.py").read_text(encoding="utf-8").startswith("def old():")
    assert g(world.mine, "log", "-1", "--format=%s") == "파이썬 수정"  # 커밋은 만들지 않는다
    assert window.explorer.statuses[world.mine].change_count == 1


def select_repo(window):
    window.explorer.tree.setCurrentItem(top(window))
    return window.panel


@pytest.mark.parametrize("answers, a_text, new_left", [
    (["Yes", "No"], "changed\n", True),  # 둘째 창에서 그만두면 고친 파일도 그대로 둔다
    (["No"], "changed\n", True),
    (["Yes", "Yes"], "one\n", False),
])
def test_discard_mixed_files_only_when_all_confirmed(window, world, monkeypatch, answers, a_text, new_left):
    from repo_sync.ui import repo_panel
    left = list(answers)
    monkeypatch.setattr(repo_panel.QMessageBox, "question",
                        lambda *_a: getattr(repo_panel.QMessageBox.StandardButton, left.pop(0)))
    tab = select_repo(window).changes
    write(world.mine, "a.txt", "changed\n")
    write(world.mine, "new.txt", "n\n")
    window.panel.reload()
    tab.unstaged.selectAll()
    tab._ask_discard()
    settle()
    assert not left
    assert (world.mine / "a.txt").read_text() == a_text and (world.mine / "new.txt").exists() == new_left


def test_push_message_does_not_follow_to_other_repo(window, world):
    register(world.other)
    window.refresh()
    wait(lambda: len(window.explorer.statuses) == 2)
    panel = window.panel
    panel.set_repo(world.mine)
    commit(world.mine, "b.txt", "b\n")
    panel.push_btn.click()
    wait(lambda: panel.busy.text() == "push 완료")
    panel.reload()
    assert panel.busy.text() == "push 완료"  # 같은 저장소를 보는 동안은 남는다
    panel.set_repo(world.other)
    assert panel.busy.text() == ""
    # push 하는 사이에 다른 저장소로 옮겨 가도 그 저장소에 완료 문구가 붙지 않는다
    panel.set_repo(world.mine)
    commit(world.mine, "c.txt", "c\n")
    panel.push_btn.click()
    panel.set_repo(world.other)
    wait(panel.push_btn.isEnabled)
    assert panel.busy.text() == ""


def test_standard_buttons_are_korean(app):
    from PySide6.QtCore import QTranslator
    from PySide6.QtWidgets import QMessageBox
    from repo_sync.app import use_korean
    use_korean(app)
    try:
        buttons = QMessageBox.StandardButton
        box = QMessageBox()
        texts = [box.addButton(b).text().split("(")[0] for b in (buttons.Yes, buttons.No, buttons.Ok, buttons.Cancel)]
        assert texts == ["예", "아니요", "확인", "취소"]
    finally:
        for t in app.findChildren(QTranslator):
            app.removeTranslator(t)


def test_discard_stash_and_amend_in_changes_tab(window, world, monkeypatch):
    from repo_sync.ui import repo_panel
    warned = []
    monkeypatch.setattr(repo_panel, "warn", lambda _p, _t, text: warned.append(text))
    tab = select_repo(window).changes
    # 변경 버리기
    write(world.mine, "a.txt", "changed\n")
    write(world.mine, "new.txt", "n\n")
    window.panel.reload()
    assert tab.unstaged.count() == 2
    tab.discard([tab.unstaged.item(i).data(repo_panel._DATA) for i in range(2)])
    settle()
    assert tab.unstaged.count() == 0 and not (world.mine / "new.txt").exists()
    # 임시 보관
    write(world.mine, "a.txt", "wip\n")
    tab.stash("나중에")
    settle()
    assert tab.unstaged.count() == 0 and tab.stash_list_btn.text() == "보관 목록 (1)"
    # 목록을 연 뒤 다른 곳에서 보관이 늘어도 고른 보관만 지운다
    write(world.mine, "a.txt", "junk\n")
    tab.stash("버릴 것")
    settle()
    d = repo_panel.StashDialog(tab, world.mine)
    write(world.mine, "a.txt", "outside\n")
    g(world.mine, "stash", "push", "-q", "-m", "밖에서")
    d.drop()
    settle()
    assert ["밖에서" in d.list.item(0).text(), "나중에" in d.list.item(1).text(), d.list.count()] == [True, True, 2]
    d.drop()
    settle()
    d = repo_panel.StashDialog(tab, world.mine)
    assert d.list.count() == 1 and "나중에" in d.list.item(0).text() and "+wip" in d.diff.toPlainText()
    d.pop()
    settle()
    assert d.list.count() == 0 and not d.pop_btn.isEnabled() and (world.mine / "a.txt").read_text() == "wip\n"
    # 직전 커밋 고치기: push 한 커밋은 막는다
    tab.amend.setChecked(True)
    assert not tab.amend.isChecked() and "이미 push" in warned[-1]
    window.panel.reload()
    tab._stage(True)
    settle()
    tab.message.setText("첫 커밋")
    tab._commit()
    settle()
    tab.amend.setChecked(True)
    assert tab.message.text() == "첫 커밋"
    tab.message.setText("고친 메시지")
    tab._commit()
    settle()
    assert g(world.mine, "log", "-1", "--format=%s") == "고친 메시지" and not tab.amend.isChecked()
    assert g(world.mine, "rev-list", "--count", "HEAD") == "2"


def test_file_history_compare_versions(window, world):
    commit(world.mine, "a.txt", "two\n", "second")
    commit(world.mine, "a.txt", "three\n", "third")
    write(world.mine, "a.txt", "working\n")
    panel = select_repo(window)
    tab = panel.file
    panel.show_file(world.mine / "a.txt", switch=True)
    tab.versions.setCurrentItem(tab.versions.topLevelItem(2))  # first
    d = tab.compare_working()
    assert "-one" in d.view.toPlainText() and "+working" in d.view.toPlainText() and "지금 파일" in d.windowTitle()
    assert tab.compare_selected() is None  # 하나만 고른 상태
    tab.versions.topLevelItem(0).setSelected(True)
    d2 = tab.compare_selected()
    assert "-one" in d2.view.toPlainText() and "+three" in d2.view.toPlainText()
    d.close()
    d2.close()


def add_repo(window, world, name):
    r = world.home / name
    g(world.home, "clone", "-q", str(world.remote), name)
    window.config.add_repo(r)
    return r


def test_find_and_filter_repos(window, world):
    second = add_repo(window, world, "second")
    write(second, "x.txt", "x\n")
    window.refresh()
    ex = window.explorer
    wait(lambda: len(ex.statuses) == 2)
    shown = lambda: [top(window, i).text(0) for i in range(2) if not top(window, i).isHidden()]
    assert shown() == ["mine", "second"]
    ex.search.setText("SEC")
    assert shown() == ["second"]
    ex.check_all.click()  # 보이는 것만 체크된다
    assert ex.checked == {second}
    ex.search.clear()
    assert shown() == ["mine", "second"] and not ex.check_all.isChecked()
    ex.filter.setCurrentIndex(ex.filter.findText("변경 있음"))
    assert shown() == ["second"]
    ex.filter.setCurrentIndex(ex.filter.findText("뒤처짐"))
    assert shown() == [] and ex.checked_repos() == []  # 가려진 저장소는 체크되어 있어도 대상이 아니다
    ex.filter.setCurrentIndex(0)
    assert ex.checked_repos() == [second]
    ex.navigate(world.mine)
    assert not ex.find_row.isVisibleTo(ex)


def test_branch_merge_delete_and_tag(window, world, monkeypatch):
    from repo_sync.ui import repo_panel
    monkeypatch.setattr(repo_panel, "warn", lambda *a: None)
    g(world.mine, "switch", "-q", "-c", "feature")
    commit(world.mine, "f.txt", "f\n", "feature work")
    g(world.mine, "switch", "-q", "main")
    panel = select_repo(window)
    panel.tabs.setCurrentWidget(panel.branches)
    tab = panel.branches

    def pick(name):
        local = tab.tree.topLevelItem(0)
        item = next(local.child(i) for i in range(local.childCount()) if local.child(i).text(0).endswith(name))
        tab.tree.setCurrentItem(item)

    pick("feature")
    tab.merge()
    settle()
    assert (world.mine / "f.txt").exists() and panel.sub.text() == "↑1"
    pick("feature")
    tab.delete()
    settle()
    assert tab.tree.topLevelItem(0).childCount() == 1
    panel.tabs.setCurrentWidget(panel.history)
    panel.history.add_tag("v0.9", push=True)
    settle()
    wait(lambda: g(world.remote, "tag", "--list") == "v0.9")
    assert "v0.9" in panel.history.commits.topLevelItem(0).text(1)
    panel.history.delete_tag("v0.9", remote=True)
    wait(lambda: g(world.remote, "tag", "--list") == "" and "v0.9" not in panel.history.commits.topLevelItem(0).text(1))


def test_journal_dialog_and_ignore_menu(window, world, monkeypatch):
    from repo_sync.core import journal
    from repo_sync.ui import main_window
    monkeypatch.setattr(main_window, "warn", lambda *a: None)
    write(world.mine, "debug.log", "x\n")
    tab = select_repo(window).changes
    assert tab.unstaged.count() == 1
    tab.ignore("*.log")
    assert [tab.unstaged.item(i).text() for i in range(tab.unstaged.count())] == ["[새 파일] .gitignore"]
    window.run_action([world.mine], "commit_push", "기록 남기기")
    wait(lambda: "성공" in window.statusBar().currentMessage())
    window.run_action([world.mine], "push")
    wait(lambda: len(journal.load()) == 2)
    d = dialogs.JournalDialog(window)
    assert d.tree.topLevelItemCount() == 2
    row = d.tree.topLevelItem(1)
    assert (row.text(1), row.text(2), row.text(3)) == ("mine", "커밋 + Push", "성공")
    d.only_problems.setChecked(True)
    assert d.tree.topLevelItemCount() == 0


def test_settings_dialog_and_scheduled_sync(window, world, monkeypatch):
    from datetime import timedelta
    from repo_sync.core import autostart, journal, schedule
    calls = []
    monkeypatch.setattr(autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(autostart, "set_enabled", calls.append)
    d = dialogs.SettingsDialog(window)
    assert d.focus.isChecked() and d.remote.isChecked() and d.mode.currentData() == "off"
    assert d.tray.isChecked() and not d.autostart.isChecked()  # 트레이는 기본으로 켜져 있다
    assert not d.on_start.isChecked() and not d.on_quit.isChecked()
    assert d.conflict.currentData() == "off" and not d.prefer.isEnabled()
    assert not d.sync_minutes.isEnabled() and not d.sync_time.isEnabled()
    d.remote.setChecked(False)
    d.mode.setCurrentIndex(d.mode.findData("interval"))
    d.sync_minutes.setValue(30)
    assert d.sync_minutes.isEnabled() and not d.remote_minutes.isEnabled()
    d._save()
    assert schedule.load() == schedule.Automation(True, 0, "interval", 30, "09:00") and calls == []
    d = dialogs.SettingsDialog(window)
    d.autostart.setChecked(True)
    d.on_start.setChecked(True)
    d.on_quit.setChecked(True)
    d.conflict.setCurrentIndex(d.conflict.findData("text"))
    assert d.prefer.isEnabled()
    d.prefer.setCurrentIndex(d.prefer.findData("theirs"))
    d._save()
    assert calls == [True]  # 바뀐 때에만 시스템에 등록한다
    saved = schedule.load()
    assert (saved.sync_on_start, saved.sync_on_quit, saved.conflict_auto, saved.conflict_prefer) == (
        True, True, "text", "theirs")
    schedule.save(schedule.Automation(True, 0, "interval", 30, "09:00"))
    # 간격이 차면 정기작업이 돌고, 그 전에는 아무것도 하지 않는다
    window.show()  # 진행률 막대는 화면에 있는 창에만 보인다
    window.automation = schedule.load()
    start = window._sync_checked
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "local.txt", "l\n")
    window.automation_tick(start + timedelta(minutes=29))
    assert not window._auto_syncing
    window.automation_tick(start + timedelta(minutes=30))
    assert window._auto_syncing and len(bars()) == 1
    wait(lambda: "정기작업 끝" in window.statusBar().currentMessage())
    assert bars() == []
    assert (world.mine / "r.txt").exists() and g(world.remote, "log", "-1", "--format=%s", "main").startswith("auto commit")
    assert journal.load()[0].auto and not window._auto_syncing
    wait(lambda: top(window).text(1) == "최신")
    # 원격 확인 간격: 켜 두면 새로 고침이 원격의 새 커밋을 반영한다
    window.automation = schedule.Automation(remote_minutes=10)
    g(world.other, "pull", "-q")
    remote_change(world, "r2.txt", "r\n")
    window.automation_tick(start + timedelta(minutes=41))  # 동기화(30분 시점)로부터 10분 뒤
    wait(lambda: top(window).text(1) == "↓1")


def test_close_hides_to_tray_and_quit_runs_sync_first(window, world, monkeypatch):
    from repo_sync.core import journal, schedule
    from repo_sync.ui import main_window as MW
    quits = []
    monkeypatch.setattr(MW.QApplication, "quit", lambda: quits.append(1))
    monkeypatch.setattr(MW.QSystemTrayIcon, "isSystemTrayAvailable", lambda: True)
    window._apply_tray()
    assert window.tray is not None  # 기본 설정이 트레이에 두는 것
    window.show()
    window.close()
    assert not window.isVisible() and quits == []  # 창만 숨고 프로그램은 남는다
    window.show_window()
    assert window.isVisible()
    # 트레이를 끄면 창을 닫는 것이 곧 종료이고, 종료할 때 정기작업을 켜 두면 그것부터 한다
    window.automation = schedule.Automation(tray=False, sync_on_quit=True)
    window._apply_tray()
    assert window.tray is None
    write(world.mine, "bye.txt", "b\n")
    answers = [2, 0]
    monkeypatch.setattr(window, "_ask", lambda *a: answers.pop(0))
    window.close()  # 취소하면 끝내지 않고 정기작업도 하지 않는다
    assert not window._quitting and not window._auto_syncing and window.isVisible()
    window.close()
    assert window._quitting and quits == [] and window._quit_box.isVisible()
    window._quit_box.close()
    assert window._quit_box.isVisible()  # 창을 닫거나 Esc 를 눌러도 진행 화면은 남는다
    wait(lambda: quits == [1])
    assert g(world.remote, "log", "-1", "--format=%s", "main").startswith("auto commit")
    assert journal.load()[0].auto


def _answer(text):
    """곧 뜰 물음 창에서 그 글이 적힌 버튼을 누른다. text 가 None 이면 Esc 로 닫는다."""
    _box(lambda box: box.reject() if text is None else next(b for b in box.buttons() if b.text() == text).click())


def test_quit_without_sync_skips_it(window, world, monkeypatch):
    from repo_sync.core import schedule
    from repo_sync.ui import main_window as MW
    quits = []
    monkeypatch.setattr(MW.QApplication, "quit", lambda: quits.append(1))
    window.automation = schedule.Automation(sync_on_quit=True)
    write(world.mine, "stay.txt", "s\n")
    _answer(None)
    window.quit()
    assert quits == [] and not window._quitting  # Esc 는 종료 취소
    _answer("실행하지 않고 종료")
    window.quit()
    assert quits == [1] and not window._auto_syncing
    assert "stay.txt" in g(world.mine, "status", "--porcelain")


def test_start_sync_runs_only_when_confirmed(window, world):
    write(world.mine, "start.txt", "s\n")
    for answer in ("이번에는 건너뛰기", None):
        _answer(answer)
        window.ask_start_sync()
        assert not window._auto_syncing
    _answer("실행")
    window.ask_start_sync()
    assert window._auto_syncing
    wait(lambda: "정기작업 끝" in window.statusBar().currentMessage())
    assert g(world.mine, "status", "--porcelain") == ""


@pytest.mark.parametrize("quitting", [False, True])
def test_stop_sync_after_current_repo(window, world, monkeypatch, quitting):
    """중단하면 하던 저장소까지만 마치고 멈춘다. 종료하던 중이면 이어서 프로그램을 끝낸다."""
    import threading
    from repo_sync.core import schedule
    from repo_sync.ui import main_window as MW
    g(world.tmp, "clone", "-q", str(world.remote), str(world.home / "zz"))
    window.config.add_repo(world.home / "zz")
    quits, done, run_action = [], [], S.run_action
    monkeypatch.setattr(MW.QApplication, "quit", lambda: quits.append(1))
    entered, go = threading.Event(), threading.Event()

    def slow(repo, action, message, auto=False):
        entered.set()
        assert go.wait(20)
        done.append(repo.name)
        return S.SyncResult(repo, Outcome.SUCCESS, "")

    monkeypatch.setattr(S, "run_action", slow)
    assert window.stop_btn.isHidden()
    if quitting:
        window.automation = schedule.Automation(sync_on_quit=True)
        write(world.mine, "q.txt", "q\n")  # 모든 저장소가 최신이면 묻지 않고 끝내므로 할 일을 만든다
        monkeypatch.setattr(window, "_ask", lambda *a: 0)
        window.quit()
        stop = window._quit_box.stop_btn
    else:
        window.run_scheduled_sync()
        stop = window.stop_btn
    assert not window.stop_btn.isHidden()
    wait(entered.is_set)
    stop.click()
    assert not stop.isEnabled() and window._auto_syncing and quits == []
    go.set()
    wait(lambda: not window._auto_syncing)
    assert done == ["mine"] and window.stop_btn.isHidden()
    assert quits == ([1] if quitting else [])
    if not quitting:
        assert "정기작업 중단함" in window.statusBar().currentMessage()
        # undo() 는 시험용 설정 폴더까지 풀어 실제 작업 기록에 쓰게 되므로, 바꾼 함수만 되돌린다
        monkeypatch.setattr(S, "run_action", run_action)
        window.run_scheduled_sync()  # 중단한 뒤에도 다시 실행할 수 있다
        assert not window._sync_stop.is_set()
        wait(lambda: not window._auto_syncing)


def test_scheduled_sync_skipped_when_all_up_to_date(window, world, monkeypatch):
    """모든 저장소가 최신이면 시작·종료·예약 정기작업을 묻지도 하지도 않고, 작업 기록에 남긴다."""
    from datetime import timedelta
    from repo_sync.core import journal, schedule
    from repo_sync.ui import main_window as MW
    quits, asked = [], []
    monkeypatch.setattr(MW.QApplication, "quit", lambda: quits.append(1))
    monkeypatch.setattr(window, "_ask", lambda *a: asked.append(a) or 1)
    window.ask_start_sync()
    assert asked == [] and not window._auto_syncing
    entry = journal.load()[0]
    assert entry.auto and entry.outcome == "건너뜀" and "최신" in entry.detail
    window.automation = schedule.Automation(sync_mode="interval", sync_minutes=30, sync_on_quit=True, tray=False)
    window.automation_tick(window._sync_checked + timedelta(minutes=30))
    assert asked == [] and not window._auto_syncing and len(journal.load()) == 2
    # 원격에만 있는 커밋이 있으면 최신이 아니므로 묻는다
    remote_change(world, "r.txt", "r\n")
    window.quit()
    assert len(asked) == 1 and quits == [1]
    # 원격 확인에 실패한 저장소가 있으면 한 번 더 확인하고, 그래도 실패하면 최신으로 보지 않고 까닭과 함께 묻는다
    g(world.mine, "pull", "-q")
    g(world.mine, "remote", "set-url", "origin", str(world.tmp / "없는 원격.git"))
    monkeypatch.setattr(window, "RETRY_WAIT_MS", 0)
    window._quitting = False
    asked.clear()
    window.ask_start_sync()
    assert asked == [] and window._checking  # 곧바로 묻지 않고 다시 확인한다
    wait(lambda: len(asked) == 1)
    assert "확인 실패: mine" in asked[0][1] and not window._checking


def test_batch_button_says_all_up_to_date(window, world, monkeypatch):
    """일괄 작업 단추: 대상 저장소가 모두 최신이면 창을 열지 않고 알리고, 할 일이 있으면 창을 연다."""
    from repo_sync.ui import main_window as MW
    said, opened = [], []
    monkeypatch.setattr(MW.QMessageBox, "information", lambda *a: said.append(a[2]))
    monkeypatch.setattr(window, "_open_sync_dialog", lambda checked, *_: opened.append(checked))
    window.open_sync()
    wait(lambda: said or opened)
    assert said == ["모든 저장소가 최신이므로 수행할 작업이 없습니다."] and opened == []
    remote_change(world, "r.txt", "r\n")  # 원격에만 있는 커밋
    window.open_sync()
    wait(lambda: opened)
    assert said == ["모든 저장소가 최신이므로 수행할 작업이 없습니다."] and opened == [[]]


def test_quit_waits_for_running_sync(window, world, monkeypatch):
    from repo_sync.ui import main_window as MW
    quits = []
    monkeypatch.setattr(MW.QApplication, "quit", lambda: quits.append(1))
    window.run_scheduled_sync()
    window.quit()  # 돌고 있는 작업이 있으면 묻지 않고 마칠 때까지 기다린다
    assert window._quitting and quits == []
    wait(lambda: quits == [1])


def test_refresh_reloads_panel_only_when_status_changed(window, world):
    panel = select_repo(window)
    before = panel.status
    window.refresh()
    wait(lambda: "저장소 1개" in window.statusBar().currentMessage())
    assert panel.status is before  # 달라진 것이 없으면 오른쪽을 다시 읽지 않는다
    write(world.mine, "new.txt", "n\n")
    window.refresh()
    wait(lambda: panel.sub.text() == "변경 1")


def test_clone_dialog(window, world, monkeypatch):
    repos = [GH.RemoteRepo("me/remote", str(world.remote), "설명", False),
             GH.RemoteRepo("me/other", "git@github.com:me/other.git", "", True)]
    monkeypatch.setattr(GH, "list_repos", lambda: repos)
    d = dialogs.CloneDialog(window, world.home, (True, ""))
    wait(lambda: d.repos.topLevelItemCount() == 2)
    d.filter.setText("remo")
    row = d.repos.topLevelItem(0)
    assert d.repos.topLevelItemCount() == 1 and row.text(1) == "공개" and row.text(3) == "설명"
    d.repos.setCurrentItem(row)
    assert d.url.text() == str(world.remote) and d.name.placeholderText() == "remote"
    d._clone()
    wait(lambda: d.cloned)
    assert (world.home / "remote" / "a.txt").exists()
    # 이미 받은 저장소는 표에 표시되고 체크할 수 없다
    d2 = dialogs.CloneDialog(window, world.home, (True, ""))
    wait(lambda: d2.repos.topLevelItemCount() == 2)
    first, second = d2.repos.topLevelItem(0), d2.repos.topLevelItem(1)
    assert first.text(2) == "이미 있음" and not first.flags() & Qt.ItemFlag.ItemIsUserCheckable
    assert second.text(2) == "" and second.flags() & Qt.ItemFlag.ItemIsUserCheckable
    # gh 가 없어도 주소를 직접 넣어 받을 수 있다
    d3 = dialogs.CloneDialog(window, world.home, (False, "gh 없음."))
    assert not d3.repos.isEnabled() and d3.clone_btn.isEnabled()


def test_clone_dialog_clones_checked_repos(window, world, monkeypatch, tmp_path):
    other = tmp_path / "other.git"
    g(tmp_path, "clone", "-q", "--bare", str(world.remote), str(other))
    repos = [GH.RemoteRepo("me/remote", str(world.remote), "", False),
             GH.RemoteRepo("me/other", str(other), "", True),
             GH.RemoteRepo("me/missing", str(tmp_path / "missing.git"), "", False)]
    monkeypatch.setattr(GH, "list_repos", lambda: repos)
    monkeypatch.setattr(dialogs, "warn", lambda *a: None)
    d = dialogs.CloneDialog(window, world.home, (True, ""))
    wait(lambda: d.repos.topLevelItemCount() == 3)
    d.check_all.setChecked(True)
    assert d.clone_btn.text() == "체크한 3개 클론" and not d.url.isEnabled()
    d.filter.setText("other")  # 찾기로 걸러도 체크는 남는다
    d.filter.setText("")
    assert d.clone_btn.text() == "체크한 3개 클론"
    d._clone()
    wait(lambda: d.clone_btn.isEnabled())
    assert [p.name for p in d.cloned] == ["remote", "other"]
    assert (world.home / "other" / "a.txt").exists()
    states = {d.repos.topLevelItem(i).text(0): d.repos.topLevelItem(i).text(2) for i in range(3)}
    assert states == {"me/remote": "받음", "me/other": "받음", "me/missing": "실패"}
    assert d.clone_btn.text() == "체크한 1개 클론"  # 실패한 것만 체크가 남고 창은 열려 있다


# ------------------------------------------------------------ 업데이트


def _release(version="9.9.9"):
    from repo_sync.core import update as U
    base = f"https://github.com/leekh4232/mallang-repo-sync/releases/download/v{version}/"
    return U.Release(version, "## 바뀐 점\n- 자동 업데이트", "https://github.com/leekh4232/mallang-repo-sync/releases/latest",
                     tuple(U.Asset(n, base + n, 10, "a" * 64) for n in U.ASSET_NAMES.values()))


def test_update_dialog_from_source_only_links_to_release_page(window):
    from repo_sync.core import update as U
    d = dialogs.UpdateDialog(window, _release(), "0.1.0")
    assert not d.installable and d.go.text() == "릴리스 페이지 열기" and "소스로 실행" in d.note.text()
    d.skip_button.click()
    assert U.skipped() == "9.9.9" and not d.restart


def test_update_dialog_downloads_then_starts_install(window, tmp_path, monkeypatch):
    from repo_sync.core import update as U
    started = []
    monkeypatch.setattr(U, "install_target", lambda: tmp_path / "mallang-repo-sync.app")
    monkeypatch.setattr(U, "pick_asset", lambda release: release.assets[0])
    monkeypatch.setattr(U, "work_dir", lambda: tmp_path)

    shown = []
    monkeypatch.setattr(dialogs.Task, "update", lambda _s, *a: shown.append(a))

    def download(asset, folder, progress, cancelled):
        progress((5, 10))
        return folder / asset.name

    monkeypatch.setattr(U, "download", download)
    monkeypatch.setattr(U, "start_install", lambda target, path: started.append((target, path.name)))
    d = dialogs.UpdateDialog(window, _release(), "0.1.0")
    assert d.installable and d.go.text() == "지금 업데이트"
    d.go.click()
    wait(lambda: d.restart)
    assert started == [(tmp_path / "mallang-repo-sync.app", U.ASSET_NAMES["darwin"])] and shown == [(), (50, 100)]


def test_update_dialog_download_failure_keeps_dialog_usable(window, tmp_path, monkeypatch):
    from repo_sync.core import update as U
    shown = []
    monkeypatch.setattr(U, "install_target", lambda: tmp_path / "mallang-repo-sync.app")
    monkeypatch.setattr(U, "pick_asset", lambda release: release.assets[0])
    monkeypatch.setattr(U, "work_dir", lambda: tmp_path)

    def download(asset, folder, progress, cancelled):
        raise U.UpdateError("받은 파일의 크기가 다릅니다")

    monkeypatch.setattr(U, "download", download)
    monkeypatch.setattr(dialogs, "warn", lambda parent, title, text: shown.append(text))
    d = dialogs.UpdateDialog(window, _release(), "0.1.0")
    d.go.click()
    wait(lambda: shown)
    assert "크기" in shown[0] and not d.restart and d.go.isEnabled() and d.later.text() == "나중에"


def test_check_update_is_quiet_on_start_and_tells_on_manual(window, monkeypatch):
    from PySide6.QtWidgets import QDialog, QMessageBox
    from repo_sync.core import update as U
    from repo_sync.ui import main_window
    said, opened = [], []
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: said.append(text))
    monkeypatch.setattr(QMessageBox, "exec", lambda box: (said.append(box.text()), next(
        b for b in box.buttons() if b.text() == "릴리스 페이지 열기").click()))
    monkeypatch.setattr(main_window.QDesktopServices, "openUrl", lambda url: said.append(url.toString()))

    class FakeDialog(QDialog):
        restart = False

        def __init__(self, parent, release, current):
            super().__init__(parent)
            opened.append(release.version)

        def exec(self):
            self.accept()

    monkeypatch.setattr(main_window, "UpdateDialog", FakeDialog)

    def run(result, manual):
        def find(current, manual_):
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(U, "find_update", find)
        window.check_update(manual=manual)
        wait(lambda: not window._update_checking)

    run(None, manual=False)
    run(U.UpdateError("GitHub 에 연결하지 못했습니다."), manual=False)
    assert said == [] and opened == []  # 시작할 때는 새 버전이 없거나 오류가 나도 조용하다
    run(None, manual=True)
    run(U.UpdateError("GitHub 에 연결하지 못했습니다."), manual=True)
    assert "가장 새 버전" in said[0] and "연결하지 못했습니다" in said[1] and said[2] == U.PAGE_URL
    run(_release(), manual=False)
    assert opened == ["9.9.9"]


def test_settings_dialog_scrolls(window, monkeypatch):
    """환경설정 창은 정해진 크기로 뜨고, 항목이 창보다 길면 스크롤해서 본다."""
    from repo_sync.core import autostart
    monkeypatch.setattr(autostart, "is_enabled", lambda: False)
    d = dialogs.SettingsDialog(window)
    assert d.isWindow() and d.height() <= 620
    d.show()
    QApplication.processEvents()
    assert d.scroll.verticalScrollBar().maximum() > 0
    assert d.scroll.horizontalScrollBar().maximum() == 0  # 가로로는 넘치지 않는다
    d.close()


def test_settings_dialog_saves_update_check(window):
    from repo_sync.core import schedule
    assert schedule.load().update_check is True
    d = dialogs.SettingsDialog(window)
    d.update_check.setChecked(False)
    d._save()
    assert schedule.load().update_check is False


# ---------------------------------------------------------------- 진행률 막대는 언제나 하나

@pytest.fixture
def two_repos(window, world):
    g(world.tmp, "clone", "-q", str(world.remote), str(world.home / "zz"))
    window.config.add_repo(world.home / "zz")
    window.show()
    yield window
    window.hide()


@pytest.fixture
def slow_push(monkeypatch):
    """저장소마다 55% 에서 멈춰 있는 push. step() 을 부르면 하나씩 끝난다."""
    import threading
    from repo_sync.core import progress as P
    gate = threading.Semaphore(0)

    def push(repo, *_a, **_k):
        with P.transfer(repo.name, "Push") as t:
            t.feed(b"Writing objects:  50% (1/2), 1.00 MiB | 2.00 MiB/s\r")
            assert gate.acquire(timeout=20)
        return S.SyncResult(repo, Outcome.SUCCESS, "")

    monkeypatch.setattr(S, "run_action", push)
    monkeypatch.setattr(S, "push_repo", push)
    yield gate.release
    for _ in range(5):
        gate.release()


def host():
    """막대가 보이는 창과 그 막대의 (값, 전체). 둘 이상이면 실패한다."""
    found = bars()
    assert len(found) == 1, [type(b.window()).__name__ for b in found]
    return found[0].window(), (found[0].value(), found[0].maximum())


def said():
    from repo_sync.ui.transfer_bar import TransferBar
    return next(b.text.text() for b in QApplication.allWidgets() if isinstance(b, TransferBar) and b.isVisible())


def test_one_bar_in_batch(two_repos, world, slow_push):
    d = dialogs.SyncDialog(two_repos, two_repos.config, [])
    d.setModal(True)
    d.show()
    d._start()
    for done, name in enumerate(("mine", "zz")):
        wait(lambda: bars() and f"{name}  ·  Push  ·  올리는 중 55%" in said())
        time.sleep(0.3)  # 전송 막대가 늦게 하나 더 뜨지 않는지
        QApplication.processEvents()
        assert host() == (d, (done, 2)) and f"일괄 작업 {done + 1}/2" in said()
        slow_push()
    wait(lambda: not d._running)
    assert bars() == []
    d.close()


def test_one_bar_in_scheduled_sync_follows_dialogs(two_repos, world, slow_push):
    from PySide6.QtCore import QEvent
    w = two_repos
    w.run_scheduled_sync()
    assert host()[0] is w
    wait(lambda: "mine  ·  Push  ·  올리는 중 55%" in said())
    time.sleep(0.3)
    QApplication.processEvents()
    assert host() == (w, (0, 2)) and "정기작업 1/2" in said()
    first = dialogs.SettingsDialog(w)
    second = dialogs.CloneDialog(first, world.home, (False, ""))
    for d in (first, second):  # 대화 상자 위에 또 대화 상자
        d.setModal(True)
        d.show()
        assert host() == (d, (0, 2)) and "올리는 중 55%" in said()
    QApplication.sendEvent(second, QEvent(QEvent.Type.WindowDeactivate))  # 다른 앱으로 옮겨 감
    assert host()[0] is second
    second.reject()
    assert host()[0] is first
    slow_push()
    wait(lambda: "정기작업 2/2" in said())
    assert host() == (first, (1, 2))
    first.reject()
    assert host() == (w, (1, 2))
    slow_push()
    wait(lambda: not w._auto_syncing)
    assert bars() == []


def test_one_bar_in_single_push(two_repos, world, slow_push):
    two_repos.run_action([world.mine], "push")
    assert host()[0] is two_repos
    wait(lambda: host()[1] == (55, 100))
    time.sleep(0.3)
    QApplication.processEvents()
    assert host() == (two_repos, (55, 100)) and "mine  ·  Push  ·  올리는 중" in said()
    slow_push()
    wait(lambda: not bars())


def test_one_bar_while_quitting(two_repos, monkeypatch, slow_push):
    from repo_sync.ui import main_window as MW
    quits = []
    monkeypatch.setattr(MW.QApplication, "quit", lambda: quits.append(1))
    two_repos.run_scheduled_sync()
    wait(lambda: "mine  ·  Push" in said())
    two_repos.quit()
    assert host() == (two_repos._quit_box, (0, 2)) and "올리는 중 55%" in said()
    slow_push()
    slow_push()
    wait(lambda: quits == [1])
    assert bars() == []


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="맥에서만 생기는 문제")
def test_minimized_window_asks_for_front_again(window, monkeypatch):
    calls = []
    window.showMinimized()
    monkeypatch.setattr(window, "activateWindow", lambda: calls.append(window.isMinimized()))
    window.show_window()
    wait(lambda: len(calls) == 2)
    assert calls == [False, False]


# ---------------------------------------------------------------- 폴더 삭제

@pytest.fixture
def deletable(window, world, monkeypatch, tmp_path):
    """mine 의 origin 을 GitHub 주소로 두고, 휴지통과 GitHub 삭제를 가짜로 바꾼다. 부른 순서를 calls 에 남긴다."""
    from pathlib import Path
    from repo_sync.core import remove as R
    from repo_sync.ui import main_window as MW
    calls = []
    (tmp_path / "trash").mkdir()

    def trash(path):
        calls.append(("trash", Path(path)))
        Path(path).rename(tmp_path / "trash" / Path(path).name)
    monkeypatch.setattr(R, "move_to_trash", trash)
    monkeypatch.setattr(GH, "check_deletable", lambda slug: calls.append(("check", slug)))
    monkeypatch.setattr(GH, "delete_repo", lambda slug: calls.append(("github", slug)))
    monkeypatch.setattr(MW, "warn", lambda _parent, title, text: calls.append(("warn", text)))
    g(world.mine, "remote", "set-url", "origin", "https://github.com/me/real-name.git")
    return calls


def _box(act):
    """곧 뜰 물음 창을 act 에 넘긴다. 폴더 삭제는 확인하는 창이 먼저 뜨므로 물음 창이 될 때까지 기다린다."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox
    end = time.time() + 20

    def look():
        box = QApplication.activeModalWidget()
        if isinstance(box, QMessageBox):
            act(box)
        elif time.time() < end:
            QTimer.singleShot(50, look)
    QTimer.singleShot(50, look)


def _key(key):
    from PySide6.QtTest import QTest
    return lambda box: QTest.keyClick(box, key)


def _menu(window, monkeypatch, item):
    """그 항목을 오른쪽 클릭했을 때 나오는 메뉴의 글."""
    from repo_sync.ui import explorer
    shown = []

    class Menu(explorer.QMenu):  # PySide 의 exec 는 바꿔 끼워지지 않아 클래스를 바꾼다
        def exec(self, _pos):
            shown.extend(a.text() for a in self.actions())
    monkeypatch.setattr(explorer, "QMenu", Menu)
    tree = window.explorer.tree
    window.explorer._context_menu(tree.visualItemRect(item).center())
    return shown


def test_delete_menu_only_on_repo_folder(window, world, monkeypatch):
    g(world.mine, "worktree", "add", "-q", str(world.home / "wt"), "-b", "side")
    window.config.add_repo(world.home / "wt")
    commit(world.mine, "docs/b.txt", "b\n")
    window.show()
    window.refresh()
    wait(lambda: len(window.explorer.statuses) == 2)
    assert "폴더 삭제…" in _menu(window, monkeypatch, top(window, 0))
    assert "폴더 삭제…" not in _menu(window, monkeypatch, top(window, 1))  # worktree
    window.explorer.navigate(world.mine)
    for i in range(2):  # 저장소 안의 폴더와 파일
        menu = _menu(window, monkeypatch, top(window, i))
        assert menu and "폴더 삭제…" not in menu


def test_delete_enter_means_folder_only(window, world, deletable):
    seen = []

    def act(box):
        seen.append(box.text() + box.informativeText())
        seen.append([b.text() for b in box.buttons()])
        _key(Qt.Key.Key_Return)(box)
    write(world.mine, "new.txt", "n\n")
    window.explorer.tree.setCurrentItem(top(window))
    _box(act)
    window.delete_repos([world.mine])
    wait(lambda: not window.explorer.statuses)
    assert deletable == [("trash", world.mine)]
    assert window.panel.repo is None
    for part in (str(world.mine), "me/real-name", "휴지통", "되돌리기 어렵", "커밋하지 않은 변경 1개"):
        assert part in seen[0]
    assert sorted(seen[1]) == sorted(["아니요, 폴더만 삭제", "예, GitHub 저장소도 삭제", "취소"])
    from repo_sync.core import journal
    assert journal.load()[0].action == "폴더 삭제"


@pytest.mark.parametrize("act", [_key(Qt.Key.Key_Escape), lambda box: box.close(),
                                 lambda box: next(b for b in box.buttons() if b.text() == "취소").click()])
def test_delete_cancel_keeps_everything(window, world, deletable, act):
    _box(act)
    window.delete_repos([world.mine])
    settle()
    assert deletable == [] and world.mine.exists()


def test_delete_yes_also_deletes_github(window, world, deletable):
    _answer("예, GitHub 저장소도 삭제")
    window.delete_repos([world.mine])
    wait(lambda: not window.explorer.statuses)
    assert deletable == [("check", "me/real-name"), ("trash", world.mine), ("github", "me/real-name")]


def test_delete_without_github_remote_has_no_github_choice(window, world, deletable):
    g(world.mine, "remote", "set-url", "origin", str(world.remote))
    texts = []
    _box(lambda box: (texts.extend(b.text() for b in box.buttons()), _key(Qt.Key.Key_Return)(box)))
    window.delete_repos([world.mine])
    wait(lambda: not window.explorer.statuses)
    assert sorted(texts) == sorted(["폴더 삭제", "취소"]) and deletable == [("trash", world.mine)]


def test_delete_half_done_is_told_and_list_updated(window, world, deletable, monkeypatch):
    def fail(_slug):
        raise GH.GitHubError("거절됨")
    monkeypatch.setattr(GH, "delete_repo", fail)
    _answer("예, GitHub 저장소도 삭제")
    window.delete_repos([world.mine])
    wait(lambda: any(c[0] == "warn" for c in deletable) and not window.explorer.statuses)
    assert "거절됨" in deletable[-1][1] and "휴지통" in deletable[-1][1]


def test_delete_refused_while_repo_is_working(window, world, deletable, monkeypatch):
    import threading
    go = threading.Event()

    def slow(*_a, **_k):
        go.wait(10)
        return S.SyncResult(world.mine, Outcome.SUCCESS, "끝")
    monkeypatch.setattr(S, "run_action", slow)
    monkeypatch.setattr(S, "sync_all", lambda *_a: (go.wait(10), [])[1])
    for start, finished in ((lambda: window.run_action([world.mine], "pull"), "성공"),
                            (window.run_scheduled_sync, "정기작업 끝")):
        go.clear()
        deletable.clear()
        start()
        window.delete_repos([world.mine])  # 물음 창도 띄우지 않는다
        assert [c[0] for c in deletable] == ["warn"] and world.mine.exists()
        go.set()
        wait(lambda: finished in window.statusBar().currentMessage())
    # 물음 창을 띄워 둔 사이에 트레이에서 정기작업을 시작해도 지우지 않는다
    go.clear()
    deletable.clear()
    _box(lambda box: (window.run_scheduled_sync(), _key(Qt.Key.Key_Return)(box)))
    window.delete_repos([world.mine])
    wait(lambda: deletable)
    assert [c[0] for c in deletable] == ["warn"] and world.mine.exists()
    go.set()
    wait(lambda: not window._auto_syncing)


@pytest.mark.parametrize("name", ["mine", "mine/inner"])
def test_delete_refused_while_command_line_is_working(window, world, deletable, name):
    """명령줄과 AI 연결이 쓰는 잠금이 걸려 있으면 묻지 않고 알리며, 물음 창을 띄운 사이에 걸려도 지우지 않는다."""
    from repo_sync.core.lock import repo_lock
    inner, busy = world.mine / "inner", world.home / name
    g(world.home, "clone", "-q", str(world.remote), str(inner))
    window.config.add_repo(inner)
    with repo_lock(busy):
        window.delete_repos([world.mine])
        wait(lambda: deletable)
        settle()
    lock = repo_lock(busy)
    _box(lambda box: (lock.__enter__(), _key(Qt.Key.Key_Return)(box)))
    window.delete_repos([world.mine])
    wait(lambda: len(deletable) == 2)
    lock.__exit__(None, None, None)
    for kind, text in deletable:
        assert kind == "warn" and "작업하는 중" in text and str(busy) in text and "지우지 않았습니다" in text
    assert world.mine.exists() and len(window.explorer.statuses) >= 1 and window.centralWidget().isEnabled()


def test_delete_check_can_be_cancelled_and_runs_once(window, world, deletable, monkeypatch):
    """확인이 오래 걸려도 창이 멈추지 않는다. 취소하면 늦게 끝난 확인은 아무 일도 하지 않고, 다시 지울 수 있다."""
    from repo_sync.core import remove as R
    from test_panel import slow  # test_panel 이 이 파일을 불러오므로 여기서 부른다
    go, calls = slow(monkeypatch, R, "inspect")
    window.delete_repos([world.mine])
    box = window._delete_check
    wait(lambda: calls)
    window.delete_repos([world.mine])
    assert box.isVisible() and window._delete_check is box and not window._idle()
    box.cancel_btn.click()
    assert not box.isVisible() and window._delete_check is None
    go.set()
    settle()
    assert len(calls) == 1 and deletable == [] and world.mine.exists()
    _answer("아니요, 폴더만 삭제")
    window.delete_repos([world.mine])
    wait(lambda: not window.explorer.statuses)
    assert deletable == [("trash", world.mine)]


def test_delete_stops_when_the_check_fails(window, world, deletable, monkeypatch):
    from repo_sync.core import remove as R

    def fail(*_a):
        raise OSError("읽지 못함")
    monkeypatch.setattr(R, "inspect", fail)
    window.delete_repos([world.mine])
    wait(lambda: deletable)
    assert [c[0] for c in deletable] == ["warn"] and "읽지 못함" in deletable[0][1]
    assert world.mine.exists() and window._delete_check is None and window._idle()


def test_delete_takes_registered_repo_inside(window, world, deletable, monkeypatch):
    """안에 든 등록 저장소도 물음 창에 보이고, 작업 중이면 거절하며, 지우면 함께 목록에서 빠진다."""
    import threading
    inner = world.mine / "inner"
    g(world.home, "clone", "-q", str(world.remote), str(inner))
    register(inner)
    window.refresh()
    wait(lambda: len(window.explorer.statuses) == 2)
    settle()
    go = threading.Event()
    monkeypatch.setattr(S, "run_action", lambda *_a, **_k: (go.wait(10), S.SyncResult(inner, Outcome.SUCCESS, "끝"))[1])
    window.run_action([inner], "pull")
    window.delete_repos([world.mine])
    assert [c[0] for c in deletable] == ["warn"] and world.mine.exists()
    go.set()
    settle()
    deletable.clear()
    seen = []
    _box(lambda box: (seen.append(box.informativeText()), _key(Qt.Key.Key_Return)(box)))
    window.delete_repos([world.mine])
    wait(lambda: not window.explorer.statuses)
    assert f"함께 지워지는 등록 저장소 {inner}" in seen[0]
    assert deletable == [("trash", world.mine)] and not registered()


def test_nothing_starts_while_deleting(window, world, deletable, monkeypatch):
    import threading
    from repo_sync.core import remove as R
    from repo_sync.ui import main_window as MW
    quits, go, trash = [], threading.Event(), R.move_to_trash
    monkeypatch.setattr(MW.QApplication, "quit", lambda: quits.append(1))
    monkeypatch.setattr(R, "move_to_trash", lambda p: (go.wait(10), trash(p)))
    _answer("아니요, 폴더만 삭제")
    window.delete_repos([world.mine])
    wait(lambda: window._deleting)
    assert not window.centralWidget().isEnabled() and not window._idle()
    window.run_scheduled_sync()
    window.quit()
    assert not window._auto_syncing and quits == [] and not window._quitting
    go.set()
    wait(lambda: not window.explorer.statuses)
    assert window.centralWidget().isEnabled() and window._idle()


def test_deleting_selected_repo_does_not_jump_to_neighbor(window, world, deletable):
    for name in ("aaa", "zzz"):
        add_repo(window, world, name)
    window.refresh()
    wait(lambda: len(window.explorer.statuses) == 3)
    window.explorer.tree.setCurrentItem(top(window, 0))  # 등록한 순서라 mine 이 맨 위, 옆에 aaa·zzz
    chosen = []
    window.explorer.repoChanged.connect(chosen.append)
    _answer("아니요, 폴더만 삭제")
    window.delete_repos([world.mine])
    wait(lambda: len(window.explorer.statuses) == 2)
    assert chosen == [None]  # 목록을 다시 그리는 도중에 옆 저장소를 고르지 않는다


# ---------------------------------------------------------------- 변경 버리기·.gitignore 메뉴, .gitignore 탭

def _list_menu(tab, view, monkeypatch, row):
    """변경 사항 목록의 그 행을 오른쪽 클릭했을 때의 메뉴. {글: 동작}"""
    from repo_sync.ui import repo_panel
    shown = {}

    class Menu(repo_panel.QMenu):
        def exec(self, _pos):
            for a in self.actions():
                shown[a.text()] = a
                if a.menu():
                    shown.update({s.text(): s for s in a.menu().actions()})
    monkeypatch.setattr(repo_panel, "QMenu", Menu)
    tab._file_menu(view, view.visualItemRect(view.item(row)).center())
    return shown


def test_changes_menu_and_ignore_button(window, world, monkeypatch):
    from repo_sync.ui import repo_panel
    window.show()
    tab = select_repo(window).changes
    commit(world.mine, "b.txt", "b\n")
    write(world.mine, "a.txt", "changed\n")
    write(world.mine, "b.txt", "staged\n")
    g(world.mine, "add", "b.txt")
    write(world.mine, "logs/x.log", "x\n")
    window.panel.reload()
    assert [tab.unstaged.item(i).text() for i in range(2)] == ["[수정] a.txt", "[새 파일] logs/x.log"]
    menu = _list_menu(tab, tab.unstaged, monkeypatch, 1)
    assert menu["변경 버리기…"].isEnabled() and "이 파일 무시 (logs/x.log)" in menu
    assert not _list_menu(tab, tab.staged, monkeypatch, 0)["변경 버리기…"].isEnabled()  # 버릴 변경이 없음
    # 메뉴의 변경 버리기는 버튼과 같은 확인을 거친다
    asked = []
    monkeypatch.setattr(repo_panel, "ask_discard", lambda _p, changes: asked.append(changes) or changes)
    _list_menu(tab, tab.unstaged, monkeypatch, 0)["변경 버리기…"].trigger()
    settle()
    assert [c.path for c in asked[0]] == ["a.txt"] and (world.mine / "a.txt").read_text() == "one\n"
    # 버튼: 「변경된 파일」에서 고른 파일을 저장소 기준 경로로 더한다
    tab.unstaged.item(0).setSelected(True)
    tab._ignore_selected()
    assert (world.mine / ".gitignore").read_text() == "/logs/x.log\n"
    write(world.mine, "c.txt", "c\n")
    window.panel.reload()
    tab.unstaged.selectAll()  # 여럿을 고르면 고른 파일들을 그대로 더한다
    _list_menu(tab, tab.unstaged, monkeypatch, 0)[".gitignore에 추가 (2개 파일)"].trigger()
    settle()
    assert (world.mine / ".gitignore").read_text() == "/logs/x.log\n/.gitignore\n/c.txt\n"


def test_explorer_file_menu_discards_and_ignores(window, world, monkeypatch):
    from repo_sync.ui import main_window as MW
    write(world.mine, "a.txt", "changed\n")
    write(world.mine, "new.txt", "n\n")
    window.refresh()
    wait(lambda: top(window).text(1) == "변경 2")
    window.explorer.navigate(world.mine)
    items = {top(window, i).text(0): top(window, i) for i in range(window.explorer.tree.topLevelItemCount())}
    shown = _menu(window, monkeypatch, items["a.txt"])
    assert "변경 버리기…" in shown and ".gitignore에 추가" in shown
    actions = {}
    from repo_sync.ui import explorer

    class Menu(explorer.QMenu):
        def exec(self, _pos):
            for a in self.actions():
                actions[a.text()] = a
                if a.menu():
                    actions.update({s.text(): s for s in a.menu().actions()})
    monkeypatch.setattr(explorer, "QMenu", Menu)
    tree = window.explorer.tree
    window.explorer._context_menu(tree.visualItemRect(items["new.txt"]).center())
    actions["이 파일 무시 (new.txt)"].trigger()
    assert (world.mine / ".gitignore").read_text() == "/new.txt\n"
    monkeypatch.setattr(MW, "ask_discard", lambda _p, changes: changes)
    window.explorer._context_menu(tree.visualItemRect(items["a.txt"]).center())
    actions["변경 버리기…"].trigger()
    settle()
    assert (world.mine / "a.txt").read_text() == "one\n"
    window.explorer._context_menu(tree.visualItemRect(items["a.txt"]).center())
    assert not actions["변경 버리기…"].isEnabled()  # 이제 버릴 변경이 없다


def test_changes_tab_tells_and_untracks_ignored_tracked(window, world, monkeypatch):
    """변경 사항 탭은 추적 중인데 무시 규칙에 걸린 파일을 알리고, 「추적 그만하기…」로 체크한 파일만 추적에서 뺀다."""
    from PySide6.QtWidgets import QDialog
    from repo_sync.ui import repo_panel
    tab = select_repo(window).changes
    assert tab.ignored_box.isHidden()
    commit(world.mine, ".DS_Store", "x\n")
    commit(world.mine, "sub/.DS_Store", "y\n")
    commit(world.mine, ".gitignore", ".DS_Store\n")
    window.panel.reload()
    assert not tab.ignored_box.isHidden()
    assert tab.ignored_note.text().startswith("추적 중인데 무시 규칙에 걸린 파일 2개: .DS_Store, sub/.DS_Store\n")
    shown = []

    class Pick(repo_panel.UntrackDialog):
        def exec(self):
            shown.append(self.files())  # 처음에는 모두 체크되어 있다
            self.list.item(1).setCheckState(Qt.CheckState.Unchecked)
            return QDialog.DialogCode.Accepted
    monkeypatch.setattr(repo_panel, "UntrackDialog", Pick)
    tab.untrack_ignored()
    assert shown == [[".DS_Store", "sub/.DS_Store"]]
    assert [tab.staged.item(i).text() for i in range(tab.staged.count())] == ["[삭제] .DS_Store"]
    assert tab.ignored == ["sub/.DS_Store"] and (world.mine / ".DS_Store").exists()


def test_ignore_tracked_file_asks_to_untrack(window, world, monkeypatch):
    """「.gitignore에 추가」를 추적 중인 파일에 쓰면 추적 해제도 할지 묻고, 같은 줄이 이미 있으면 알린다."""
    from PySide6.QtWidgets import QDialog, QMessageBox
    from repo_sync.ui import repo_panel
    said, asked = [], []
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: said.append(text))

    class Accept(repo_panel.UntrackDialog):
        def exec(self):
            asked.append(self.files())
            return QDialog.DialogCode.Accepted
    monkeypatch.setattr(repo_panel, "UntrackDialog", Accept)
    commit(world.mine, "notes.log", "n\n")
    commit(world.mine, "x.log", "x\n")
    commit(world.mine, ".gitignore", "/x.log\n")
    write(world.mine, "notes.log", "changed\n")
    write(world.mine, "x.log", "changed\n")
    window.show()
    tab = select_repo(window).changes
    assert [tab.unstaged.item(i).text() for i in range(tab.unstaged.count())] == ["[수정] notes.log", "[수정] x.log"]
    # 변경 사항 탭의 메뉴: 같은 줄이 이미 있어도 고른 파일이 추적 중이면 묻는다
    _list_menu(tab, tab.unstaged, monkeypatch, 1)["이 파일 무시 (x.log)"].trigger()
    assert "이미 .gitignore 에 있습니다" in said[0] and asked == [["x.log"]]
    assert [tab.staged.item(i).text() for i in range(tab.staged.count())] == ["[삭제] x.log"]
    # 탐색기 메뉴(창이 받음): 새로 더한 줄에 걸린 추적 파일을 묻는다
    window.ignore_file(world.mine, ["*.log"], ["notes.log"])
    assert asked[1] == ["notes.log"] and len(said) == 1
    assert (world.mine / ".gitignore").read_text() == "/x.log\n*.log\n"
    assert sorted(c.path for c in G.get_status(world.mine).staged) == ["notes.log", "x.log"]
    assert (world.mine / "notes.log").exists() and (world.mine / "x.log").exists()


def test_explorer_shows_tracked_or_new_ds_store(window, world):
    """탐색기는 .DS_Store 를 숨기되, git 이 추적하거나 새 파일로 잡은 것은 보인다."""
    commit(world.mine, "tracked/.DS_Store", "t\n")
    commit(world.mine, ".gitignore", "/ignored/.DS_Store\n")
    write(world.mine, "ignored/.DS_Store", "i\n")
    write(world.mine, "new/.DS_Store", "n\n")
    window.refresh()
    wait(lambda: window.explorer.statuses[world.mine].untracked == ["new/.DS_Store"])
    ex = window.explorer
    names = {}
    for folder in ("tracked", "ignored", "new"):
        ex.navigate(world.mine / folder)
        names[folder] = [top(window, i).text(0) for i in range(ex.tree.topLevelItemCount())]
    assert names == {"tracked": [".DS_Store"], "ignored": [], "new": [".DS_Store"]}


def test_gitignore_tab_grid(window, world, monkeypatch):
    from repo_sync.ui import repo_panel
    monkeypatch.setattr(repo_panel, "warn", lambda *a: None)
    (world.mine / ".gitignore").write_bytes(b"# head\r\nnode_modules\r\n*.log\r\n")
    panel = select_repo(window)
    panel.tabs.setCurrentWidget(panel.gitignore)
    tab = panel.gitignore
    assert tab.table.rowCount() == 4  # 세 줄 + 새 항목을 적는 빈 행
    assert [tab.table.item(i, 1).text() for i in range(3)] == ["# head", "node_modules", "*.log"]
    assert tab.table.item(3, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable == Qt.ItemFlag.NoItemFlags
    file = world.mine / ".gitignore"
    # 고치기·더하기 (두 번 눌러 편집한 것과 같다)
    tab.edit_row(1, "dist/")
    wait(lambda: file.read_bytes() == b"# head\r\ndist/\r\n*.log\r\n")
    tab.edit_row(3, ".env")
    wait(lambda: file.read_bytes() == b"# head\r\ndist/\r\n*.log\r\n.env\r\n")
    assert tab.table.rowCount() == 5
    # 체크한 줄 주석 처리, 삭제
    for row in (0, 1):
        tab.table.item(row, 0).setCheckState(Qt.CheckState.Checked)
    tab.comment_checked()
    assert file.read_bytes() == b"# head\r\n# dist/\r\n*.log\r\n.env\r\n"
    tab.table.item(2, 0).setCheckState(Qt.CheckState.Checked)
    tab.remove_checked()
    assert file.read_bytes() == b"# head\r\n# dist/\r\n.env\r\n"
    # 다른 곳에서 바뀌었으면 덮어쓰지 않고 다시 읽는다
    file.write_bytes(b"other\n")
    tab.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
    tab.remove_checked()
    assert file.read_bytes() == b"other\n" and tab.table.item(0, 1).text() == "other"


def test_gitignore_tab_creates_file(window, world):
    panel = select_repo(window)
    panel.tabs.setCurrentWidget(panel.gitignore)
    assert panel.gitignore.table.rowCount() == 1 and "없습니다" in panel.gitignore.info.text()
    panel.gitignore.edit_row(0, "*.tmp")
    wait(lambda: (world.mine / ".gitignore").exists())
    assert (world.mine / ".gitignore").read_text() == "*.tmp\n"


def test_delete_folder_already_gone_only_drops_from_list(window, world, deletable, monkeypatch):
    QThreadPool.globalInstance().waitForDone()  # 윈도우에서는 폴더를 쓰는 백그라운드 작업이 남아 있으면 옮기지 못한다
    world.mine.rename(world.tmp / "moved")  # 윈도우에서는 읽기 전용인 .git/objects 때문에 rmtree 가 막힌다
    assert _menu(window, monkeypatch, top(window)) == ["폴더 삭제…"]  # git 을 부르는 메뉴는 두지 않는다
    window.delete_repos([world.mine])  # 묻지도, 오류를 알리지도 않는다
    assert not window.explorer.statuses and deletable == []


def test_delete_github_missing_is_quiet(window, world, deletable, monkeypatch):
    def missing(_slug):
        raise GH.RepoNotFound("없음")
    monkeypatch.setattr(GH, "check_deletable", missing)
    _answer("예, GitHub 저장소도 삭제")
    window.delete_repos([world.mine])
    wait(lambda: not window.explorer.statuses)
    assert deletable == [("trash", world.mine)]  # 경고 없이 폴더만 옮긴다
    assert "건너뜀" in window.statusBar().currentMessage()


def test_app_name_is_shown(window):
    assert window.windowTitle().startswith("말랑말랑 Repo Sync ")


def test_window_picks_up_repos_registered_outside(window, world):
    """명령줄·AI 도구(MCP)가 등록한 저장소를 받아들여, 창이 다음에 저장할 때 덮어쓰지 않는다."""
    from repo_sync import tools
    from repo_sync.core import repos as R
    tools.call("register", {"paths": [str(world.other)]})
    window.automation_tick()
    wait(lambda: len(window.explorer.statuses) == 2)
    window.set_group_member(world.mine, "새 그룹", True)  # 창이 관리 대상을 저장한다
    assert world.other.resolve() in R.load().repos
