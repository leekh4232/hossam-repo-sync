"""주 창."""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QInputDialog, QLineEdit, QMainWindow,
                               QMenu, QMessageBox, QProgressBar, QProgressDialog, QSizePolicy, QSplitter, QSystemTrayIcon,
                               QVBoxLayout, QWidget)

from .. import __version__
from ..core import git as G
from ..core import github as GH
from ..core import journal
from ..core import schedule
from ..core import settings
from ..core import ssh as SSH
from ..core import sync as S
from ..core import update as U
from ..core.sync import Outcome
from .common import app_icon, button, label, run_async, warn
from .dialogs import (CloneDialog, ConflictDialog, CreateDialog, JournalDialog, SettingsDialog, SshDialog,
                      SyncDialog, UpdateDialog)
from .explorer import Explorer
from .repo_panel import RepoPanel


class MainWindow(QMainWindow):
    def __init__(self, home: Path):
        super().__init__()
        self.home = home
        self.gh_state: tuple[bool, str] | None = None
        self.version = __version__
        self._update_checking = False
        self._scan_id = 0
        self.setWindowTitle(f"hossam-repo-sync {__version__}")
        self.resize(1360, 840)

        self.home_label = label(name="chip")
        self.home_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(label("hossam-repo-sync", "brand"))
        head.addSpacing(6)
        head.addWidget(self.home_label, 1)
        for text, tip, slot, kind in (
            ("작업 기록", "일괄 작업·저장소별 작업·정기작업의 결과 다시 보기", self.open_journal, ""),
            ("환경설정", "자동 시작·트레이, 자동 새로 고침, 정기작업, 충돌 자동 처리, 업데이트 설정",
             self.open_settings, ""),
            ("SSH 키", "SSH 키(인증서)를 만들거나 사용할 키를 지정", self.open_ssh, ""),
            ("홈 폴더 변경", "관리할 홈 폴더를 바꿈", self.choose_home, ""),
            ("새로 고침", "홈 폴더를 다시 훑고, 모든 저장소를 fetch 해 원격과의 앞섬·뒤처짐도 새로 계산",
             lambda: self.refresh(fetch=True), ""),
            ("↓  클론", "원격 저장소를 홈 폴더로 받기", self.open_clone, ""),
            ("＋  새 저장소", "홈 폴더에 새 저장소 만들기", self.open_create, ""),
            ("⟳  일괄 작업", "모든(또는 체크한) 저장소를 동기화·pull·커밋·push", self.open_sync, "primary"),
        ):
            b = button(text, lambda _checked=False, s=slot: s(), kind)
            b.setToolTip(tip)
            head.addWidget(b)

        self.explorer = Explorer()
        self.panel = RepoPanel()
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setHandleWidth(12)
        split.setChildrenCollapsible(False)
        split.addWidget(self.explorer)
        split.addWidget(self.panel)
        split.setSizes([440, 920])
        central = QWidget()
        lay = QVBoxLayout(central)
        lay.setContentsMargins(16, 14, 16, 4)
        lay.setSpacing(12)
        lay.addLayout(head)
        lay.addWidget(split, 1)
        self.setCentralWidget(central)

        self.explorer.repoChanged.connect(self.panel.set_repo)
        self.explorer.fileSelected.connect(lambda p: self.panel.show_file(p, switch=False))
        self.explorer.fileOpened.connect(lambda p: self.panel.show_file(p, switch=True))
        self.panel.statusChanged.connect(self._repo_status_changed)
        self.panel.conflictRequested.connect(self.open_conflict)
        self.explorer.actionRequested.connect(self.run_repo_action)
        self.explorer.sshKeyRequested.connect(self.choose_repo_ssh_key)

        # 동기화하는 동안에만 보이는 진행 막대
        self.progress = QProgressBar()
        self.progress.setFixedWidth(200)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self._repo_actions = 0
        self.statusBar().addPermanentWidget(self.progress)
        check = button(f"v{__version__} · 업데이트 확인", lambda: self.check_update(manual=True))
        check.setFlat(True)
        check.setToolTip("새 버전이 나왔는지 지금 확인")
        self.statusBar().addPermanentWidget(check)

        self._apply_home()
        run_async(GH.availability, self._gh_checked)

        # 자동화: 30초마다 할 일이 있는지 보고, 창이 다시 앞으로 오면 상태를 다시 읽는다
        self.automation = schedule.load()
        self._last_remote = self._sync_checked = self._last_focus_refresh = datetime.now()
        self._auto_syncing = False
        self._timer = QTimer(self)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self.automation_tick)
        self._timer.start()
        QApplication.instance().applicationStateChanged.connect(self._app_state_changed)

        # 트레이: 창을 닫아도 프로그램은 트레이에 남아 정기작업을 계속한다
        self.tray: QSystemTrayIcon | None = None
        self._quitting = False
        self._started = datetime.now()
        QApplication.instance().setQuitOnLastWindowClosed(False)  # 끝내는 것은 quit() 이 맡는다
        self._apply_tray()

    # ------------------------------------------------------------ 홈 폴더와 훑기

    def _apply_home(self) -> None:
        self.home_label.setText(f"홈 폴더  {self.home}")
        self.home_label.setToolTip(str(self.home))
        self.explorer.set_home(self.home)
        self.refresh()

    def choose_home(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "홈 폴더 선택", str(self.home))
        if chosen and Path(chosen) != self.home:
            self.home = Path(chosen)
            settings.set_home(self.home)
            self._apply_home()

    def refresh(self, fetch: bool = False) -> None:
        home = self.home
        self._scan_id += 1
        scan_id = self._scan_id
        self.statusBar().showMessage("저장소를 훑고 원격을 확인하는 중…" if fetch else "저장소를 훑는 중…")

        def work():
            repos = G.find_repos(home)
            with ThreadPoolExecutor(max_workers=8) as pool:
                if fetch:
                    list(pool.map(S.fetch_repo, repos))
                return list(pool.map(G.get_status, repos))

        run_async(work, lambda statuses: self._scanned(scan_id, statuses),
                  lambda msg: self.statusBar().showMessage(f"훑기 실패: {msg}"))

    def _scanned(self, scan_id: int, statuses: list[G.RepoStatus]) -> None:
        if scan_id != self._scan_id:
            return  # 더 새로운 훑기가 진행 중
        self.explorer.set_repos(statuses)
        self._show_summary()
        if self.panel.repo and self.panel.repo not in self.explorer.statuses:
            self.panel.set_repo(None)
        elif self.panel.repo and self.explorer.statuses[self.panel.repo] != self.panel.status:
            self.panel.reload()  # 보고 있는 저장소의 상태가 달라졌을 때만 오른쪽도 다시 읽는다

    # ------------------------------------------------------------ 트레이와 종료

    def _apply_tray(self) -> None:
        """설정에 맞춰 트레이 아이콘을 두거나 없앤다."""
        want = self.automation.tray and QSystemTrayIcon.isSystemTrayAvailable()
        if want and self.tray is None:
            menu = QMenu(self)
            menu.addAction("창 열기", self.show_window)
            menu.addAction("지금 정기작업 실행", self.run_scheduled_sync)
            menu.addAction("업데이트 확인", lambda: self.check_update(manual=True))
            menu.addSeparator()
            menu.addAction("종료", self.quit)
            self.tray = QSystemTrayIcon(app_icon(), self)
            self.tray.setToolTip("hossam-repo-sync")
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(self._tray_activated)
            self.tray.show()
        elif not want and self.tray is not None:
            self.tray.hide()
            self.tray.deleteLater()
            self.tray = None
            self.show_window()  # 트레이가 없으면 숨은 창을 다시 열 길이 없다

    def _tray_activated(self, reason) -> None:
        # 맥은 아이콘을 누르면 메뉴가 열리므로 창은 메뉴에서 연다
        if sys.platform != "darwin" and reason in (QSystemTrayIcon.ActivationReason.Trigger,
                                                   QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def show_window(self) -> None:
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event) -> None:
        if self._quitting:
            event.accept()
            return
        event.ignore()
        if self.tray is not None:
            self.hide()  # 트레이에 남는다
        else:
            self.quit()

    def quit(self) -> None:
        """프로그램을 끝낸다. 종료할 때 정기작업을 하게 해 두었으면 그것을 마친 뒤에 끝낸다."""
        if self._quitting:
            return
        self._quitting = True
        if not self.automation.sync_on_quit or self._auto_syncing:
            QApplication.quit()
            return
        self._quit_box = QProgressDialog("종료하기 전에 정기작업을 하는 중…", "", 0, 0,
                                         self if self.isVisible() else None)
        self._quit_box.setWindowTitle("hossam-repo-sync")
        self._quit_box.setCancelButton(None)
        self._quit_box.setMinimumDuration(0)
        self._quit_box.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._quit_box.show()
        home = self.home
        run_async(lambda: S.sync_all(home), self._quit_sync_done, self._quit_sync_done)

    def _quit_sync_done(self, _result) -> None:
        self._quit_box.close()
        QApplication.quit()

    # ------------------------------------------------------------ 자동화

    def _idle(self) -> bool:
        """자동 작업을 끼워 넣어도 되는지. 대화 상자가 떠 있거나 정기작업 중이면 미룬다."""
        return not self._auto_syncing and QApplication.activeModalWidget() is None

    def _app_state_changed(self, state) -> None:
        now = datetime.now()
        # 맥: 창을 닫아 숨겨 둔 채 Dock 아이콘을 누르면 창을 다시 연다.
        # 시작 직후의 활성화는 건너뛴다(트레이로만 시작했을 때 창이 뜨지 않게)
        if (state == Qt.ApplicationState.ApplicationActive and sys.platform == "darwin"
                and self.tray is not None and not self.isVisible() and not self._quitting
                and (now - self._started).total_seconds() >= 3):
            self.show_window()
        if (state == Qt.ApplicationState.ApplicationActive and self.automation.refresh_on_focus
                and self._idle() and (now - self._last_focus_refresh).total_seconds() >= 5):
            self._last_focus_refresh = now
            self.refresh()

    def automation_tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        if not self._idle():
            return  # 다음 틱에 다시 본다. 확인 시각을 옮기지 않으므로 예약을 놓치지 않는다
        due = schedule.sync_due(self.automation, self._sync_checked, now)
        self._sync_checked = now if self.automation.sync_mode != "interval" or due else self._sync_checked
        if due:
            self._last_remote = now  # 동기화가 fetch 까지 한다
            self.run_scheduled_sync()
        elif schedule.remote_due(self.automation, self._last_remote, now):
            self._last_remote = now
            self.refresh(fetch=True)

    def run_scheduled_sync(self) -> None:
        if self._auto_syncing or self._quitting:
            return
        self._auto_syncing = True
        self.statusBar().showMessage("정기작업을 하는 중…")
        self._show_progress()
        home = self.home
        run_async(lambda progress: S.sync_all(home, progress), self._scheduled_sync_done,
                  lambda msg: self._scheduled_sync_done([], msg), self._scheduled_sync_progress)

    def _show_progress(self, done: int = 0, total: int = 0) -> None:
        """상태 표시줄에 진행 막대를 보인다. total 이 0 이면 얼마나 남았는지 모르는 작업이다."""
        self.progress.setRange(0, total)
        self.progress.setValue(done)
        self.progress.show()

    def _end_progress(self) -> None:
        if self._auto_syncing or self._repo_actions:
            self.progress.setRange(0, 0)  # 다른 작업이 아직 돌고 있다
        else:
            self.progress.hide()

    def _scheduled_sync_progress(self, event) -> None:
        done, total, repo = event
        self._show_progress(done, max(total, 1))
        if repo is not None:
            self.statusBar().showMessage(f"정기작업을 하는 중… {done + 1}/{total} · {repo.name}")

    def _scheduled_sync_done(self, results: list[S.SyncResult], error: str = "") -> None:
        self._auto_syncing = False
        self._end_progress()
        self.refresh()
        counts = {o: sum(r.outcome is o for r in results) for o in Outcome}
        summary = " · ".join(f"{o.value} {counts[o]}" for o in Outcome)
        self.statusBar().showMessage(f"정기작업 끝 — {summary}")
        if not (error or counts[Outcome.CONFLICT] or counts[Outcome.FAILED]):
            return
        text = error or f"정기작업에서 손볼 저장소가 있습니다.\n{summary}"
        if self.tray is not None and not self.isVisible():
            self.tray.showMessage("hossam-repo-sync 정기작업", text, QSystemTrayIcon.MessageIcon.Warning)
            return
        QApplication.alert(self)
        box = QMessageBox(QMessageBox.Icon.Warning, "정기작업", text, parent=self)
        show = box.addButton("작업 기록 보기", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("닫기", QMessageBox.ButtonRole.RejectRole)
        show.clicked.connect(self.open_journal)
        box.setModal(False)  # 하던 일을 막지 않는다
        box.show()

    def open_journal(self) -> None:
        JournalDialog(self, self.home).exec()

    def open_settings(self) -> None:
        if SettingsDialog(self).exec():
            self.automation = schedule.load()
            self._sync_checked = self._last_remote = datetime.now()
            self._apply_tray()

    # ------------------------------------------------------------ 업데이트

    def check_update(self, manual: bool = True) -> None:
        """새 버전이 나왔는지 백그라운드에서 확인한다.

        시작할 때의 자동 확인(manual=False)은 새 버전이 있을 때만 창을 띄우고, 그 밖에는 조용히 넘어간다.
        """
        if self._update_checking:
            return
        self._update_checking = True
        version = self.version
        run_async(lambda: U.find_update(version, manual),
                  lambda release: self._update_checked(release, manual),
                  lambda message: self._update_checked(None, manual, message))

    def _update_checked(self, release, manual: bool, error: str = "") -> None:
        self._update_checking = False
        parent = QApplication.activeModalWidget() or (self if self.isVisible() else None)
        if release is None:
            if manual and error:
                QMessageBox.warning(parent, "업데이트 확인", f"새 버전을 확인하지 못했습니다.\n{error}")
            elif manual:
                QMessageBox.information(parent, "업데이트 확인", f"지금 쓰는 {self.version} 이 가장 새 버전입니다.")
            return
        d = UpdateDialog(parent, release, self.version)
        d.exec()
        if d.restart:
            # 보조 스크립트가 이 프로그램이 끝나기를 기다리므로, 종료할 때의 정기작업은 건너뛰고 바로 끝낸다
            self._quitting = True
            QApplication.quit()

    def show_update_error(self) -> None:
        """지난 업데이트가 실패해 원래 버전으로 다시 열린 경우 그 이유를 알린다."""
        error = U.take_error()
        if error:
            QMessageBox.warning(self if self.isVisible() else None, "업데이트 실패",
                                f"업데이트하지 못해 원래 버전({self.version})으로 다시 열었습니다.\n\n{error}")

    def _show_summary(self) -> None:
        sts = list(self.explorer.statuses.values())
        self.statusBar().showMessage(
            f"저장소 {len(sts)}개 · 변경 있음 {sum(s.dirty for s in sts)}"
            f" · 앞섬 {sum(s.ahead > 0 for s in sts)} · 뒤처짐 {sum(s.behind > 0 for s in sts)}"
            f" · 충돌 {sum(bool(s.conflicted) or s.in_progress is not None for s in sts)}")

    def _repo_status_changed(self, st: G.RepoStatus) -> None:
        self.explorer.update_status(st)
        self._show_summary()

    def _gh_checked(self, state: tuple[bool, str]) -> None:
        self.gh_state = state
        self.panel.set_gh_state(state)

    # ------------------------------------------------------------ 대화 상자

    def open_sync(self) -> None:
        SyncDialog(self, self.home, self.explorer.checked_repos()).exec()
        self.refresh()
        self.panel.reload()

    def open_ssh(self) -> None:
        SshDialog(self, self.gh_state).exec()

    def choose_repo_ssh_key(self, repo: Path, choose: bool) -> None:
        """저장소 하나에만 쓸 SSH 키를 고르게 하거나(choose), 지정을 푼다."""
        path = None
        if choose:
            start = SSH.ssh_dir() if SSH.ssh_dir().is_dir() else Path.home()
            path, _ = QFileDialog.getOpenFileName(self, f"{repo.name} — SSH 개인 키 파일 선택", str(start))
            if not path:
                return
        self.set_repo_ssh_key(repo, path)

    def set_repo_ssh_key(self, repo: Path, path: Path | str | None) -> None:
        try:
            SSH.set_repo_key(repo, path)
        except SSH.SshError as e:
            warn(self, f"{repo.name}: SSH 키", str(e))
            return
        self.explorer.update_status(G.get_status(repo))
        self.statusBar().showMessage(f"{repo.name}: 이 저장소는 이제 {Path(path).name} 키를 씁니다." if path
                                     else f"{repo.name}: 저장소의 키 지정을 풀었습니다.")

    def open_clone(self) -> None:
        dialog = CloneDialog(self, self.home, self.gh_state)
        if dialog.exec():
            self.statusBar().showMessage(f"받았습니다: {dialog.cloned}")
            self.refresh()

    def open_create(self) -> None:
        dialog = CreateDialog(self, self.home, self.gh_state)
        if dialog.exec():
            self.refresh()

    def run_repo_action(self, repo: Path, action: str, message: str | None = None) -> None:
        """저장소 하나에 작업(동기화·pull·커밋·push·커밋+push)을 한다."""
        name, needs_message = S.ACTIONS[action]
        if needs_message and message is None:
            message, ok = QInputDialog.getText(self, f"{repo.name} — {name}", "커밋 메시지",
                                               QLineEdit.EchoMode.Normal, S.default_commit_message())
            if not ok or not message.strip():
                return
        message = (message or "").strip()
        # 저장소 하나를 직접 고른 push 는 추적 브랜치가 없으면 origin 에 올리며 추적을 건다
        def push():
            result = S.push_repo(repo)
            journal.record(name, result)
            return result

        job = push if action == "push" else (lambda: S.run_action(repo, action, message))
        self.statusBar().showMessage(f"{repo.name}: {name} 하는 중…")
        self._repo_actions += 1
        if not self._auto_syncing:
            self._show_progress()
        run_async(job, lambda r: self._repo_action_done(action, message, r),
                  lambda msg: self._repo_action_done(action, message, S.SyncResult(repo, Outcome.FAILED, msg)))

    def _repo_action_done(self, action: str, message: str, result: S.SyncResult) -> None:
        repo = result.path
        self._repo_actions -= 1
        self._end_progress()
        self.explorer.update_status(G.get_status(repo))
        if self.panel.repo == repo:
            self.panel.reload()
        self.statusBar().showMessage(f"{repo.name}: {result.outcome.value} — {result.detail}")
        if result.outcome is Outcome.CONFLICT:
            full = action == "sync"
            self.open_conflict(repo, message if full else None, full)
            self.explorer.update_status(G.get_status(repo))
        elif result.outcome is not Outcome.SUCCESS:
            warn(self, f"{repo.name}: {result.outcome.value}", result.detail)

    def open_conflict(self, repo: Path, message: str | None, push: bool) -> None:
        ConflictDialog(self, repo, message, push).exec()
        self.panel.reload()
