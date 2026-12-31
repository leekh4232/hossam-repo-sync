"""주 창."""
from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QInputDialog, QLineEdit, QMainWindow,
                               QMenu, QMessageBox, QSizePolicy, QSplitter, QSystemTrayIcon, QVBoxLayout,
                               QWidget)

from .. import __version__
from ..core import git as G
from ..core import github as GH
from ..core import journal
from ..core import remove
from ..core import repos as R
from ..core import reset
from ..core import schedule
from ..core import settings
from ..core import ssh as SSH
from ..core import sync as S
from ..core import update as U
from ..core.batch import PARALLEL, run_many
from ..core.lock import delete_lock
from ..core.sync import Outcome
from .common import (app_icon, button, is_busy, is_changing, label, plain, run_async, session_ending, show_in_dock,
                     warn)
from .dialogs import (CloneDialog, ConflictDialog, CreateDialog, JournalDialog, ManageDialog, McpDialog,
                      QuitSyncDialog, SettingsDialog, SshDialog, SyncDialog, UpdateDialog, WaitDialog)
from .explorer import Explorer
from .feedback import FeedbackDialog
from .repo_panel import RepoPanel, add_ignores, ask_discard
from .transfer_bar import Task, TransferBar

MANUAL_URL = "https://hossam.kr/apps/mallang-repo-sync/manual.html"


class MainWindow(QMainWindow):
    RETRY_WAIT_MS = 30_000  # 정기작업 전 원격 확인에 실패했을 때 다시 확인하기까지 기다리는 시간

    def __init__(self):
        super().__init__()
        self._config_stamp = settings.stamp()  # 창이 마지막으로 읽거나 쓴 설정 파일
        self._config_error = ""  # 설정 파일을 읽지 못한 까닭. 다시 읽힐 때까지 관리 대상과 설정을 바꾸지 않는다
        try:
            self.config = R.load()  # 관리 대상: 등록한 저장소와 그룹
        except settings.SettingsError as e:
            self.config, self._config_error = R.Config(), str(e)
        self.gh_state: tuple[bool, str] | None = None
        self.version = __version__
        self._update_checking = False
        self._scan_id = 0
        self.setWindowTitle(f"말랑말랑 Repo Sync {__version__}")
        self.resize(1360, 840)
        self.menuBar().addMenu("도움말").addAction("사용법", lambda: QDesktopServices.openUrl(QUrl(MANUAL_URL)))

        self.home_label = label(name="chip")
        self.home_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(label("말랑말랑 Repo Sync", "brand"))
        head.addSpacing(6)
        head.addWidget(self.home_label, 1)
        for text, tip, slot, kind in (
            ("작업 기록", "일괄 작업·저장소별 작업·정기작업의 결과 다시 보기", self.open_journal, ""),
            ("환경설정", "자동 시작·트레이, 자동 새로 고침, 정기작업, 충돌 자동 처리, 업데이트 설정",
             self.open_settings, ""),
            ("SSH 키", "SSH 키(인증서)를 만들거나 사용할 키를 지정", self.open_ssh, ""),
            ("MCP 등록", "이 컴퓨터의 AI 도구(Claude Code·Codex)가 이 앱을 MCP 서버(mallang-repo-sync)로 쓰게 등록하거나 등록을 풂",
             self.open_mcp, ""),
            ("관리 대상", "등록한 저장소와 그룹을 정함. 등록을 풀어도 파일은 지우지 않음",
             self.open_manage, ""),
            ("새로 고침", "등록한 저장소의 상태를 다시 읽고, 모든 저장소를 fetch 해 원격과의 앞섬·뒤처짐도 새로 계산",
             lambda: self.refresh(fetch=True), ""),
            ("↓  클론", "원격 저장소를 고른 폴더로 받아 등록하기", self.open_clone, ""),
            ("＋  새 저장소", "고른 폴더에 새 저장소를 만들어 등록하기", self.open_create, ""),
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
        split.setSizes([480, 880])
        central = QWidget()
        lay = QVBoxLayout(central)
        lay.setContentsMargins(16, 14, 16, 4)
        lay.setSpacing(12)
        lay.addLayout(head)
        lay.addWidget(split, 1)
        lay.addWidget(TransferBar(self))
        self.setCentralWidget(central)

        self.explorer.repoChanged.connect(self.panel.set_repo)
        self.explorer.fileSelected.connect(lambda p: self.panel.show_file(p, switch=False))
        self.explorer.fileOpened.connect(lambda p: self.panel.show_file(p, switch=True))
        self.panel.statusChanged.connect(self._repo_status_changed)
        self.panel.conflictRequested.connect(self.open_conflict)
        self.panel.remoteChecked.connect(self._remote_checked)
        self._fetch_errors: dict[Path, str] = {}  # 마지막 원격 확인에 실패한 저장소와 까닭
        self.explorer.actionRequested.connect(self.run_repos_action)
        self.explorer.sshKeyRequested.connect(self.choose_repos_ssh_key)
        self.explorer.deleteRequested.connect(self.delete_repos)
        self.explorer.resetRequested.connect(self.reset_histories)
        self.explorer.discardRequested.connect(self.discard_files)
        self.explorer.ignoreRequested.connect(self.ignore_file)
        self.explorer.groupToggled.connect(self.set_group_member)
        self.explorer.unregisterRequested.connect(self.unregister_repos)
        self.explorer.foldersAdded.connect(self.register_folders)
        self._deleting = False  # 폴더 삭제나 이력 초기화를 하는 중
        self._delete_check: WaitDialog | None = None  # 폴더를 지우기 전에 사라질 것을 확인하는 중

        self._sync_task = Task("정기작업")
        self._sync_stop = threading.Event()
        self.stop_btn = button("정기작업 중단", self.stop_scheduled_sync)
        self.stop_btn.setToolTip("새 저장소는 시작하지 않고 하던 저장소들까지만 마치고 정기작업을 멈춤")
        self.stop_btn.hide()
        self.statusBar().addPermanentWidget(self.stop_btn)
        self._feedback: FeedbackDialog | None = None
        tell = button("불편한 점 보내기", self.open_feedback)
        tell.setFlat(True)
        tell.setToolTip("불편한 점이나 바라는 점을 적어 이 앱의 GitHub 이슈로 등록")
        self.statusBar().addPermanentWidget(tell)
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
        self._checking = False  # 정기작업 전에 모든 저장소가 최신인지 확인하는 중
        self._check_reason = ""  # 정기작업을 묻는 까닭(할 일이 있거나 확인에 실패한 저장소)
        self._check_todo: tuple[set[Path], float] | None = None  # 정기작업 전 확인에서 최신이 아니던 저장소, 그 결과를 믿을 기한
        self._batch_checking = False  # 일괄 작업 창을 열기 전에 저장소가 모두 최신인지 확인하는 중
        self._group_checked: dict[str, datetime] = {}  # 그룹 이름 → 그룹 자동 동기화를 마지막으로 확인한 시각
        self._group_base = datetime.now()  # 그룹을 아직 확인한 적이 없을 때의 기준 시각
        self._timer = QTimer(self)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self.automation_tick)
        self._timer.start()
        QApplication.instance().applicationStateChanged.connect(self._app_state_changed)

        # 트레이: 창을 닫아도 프로그램은 트레이에 남아 정기작업을 계속한다
        self.tray: QSystemTrayIcon | None = None
        self._quitting = False
        self._asking_quit = False
        self._quit_box: QuitSyncDialog | None = None
        self._wait_box: WaitDialog | None = None  # 종료하기 전에 확인이나 하던 작업이 끝나기를 기다리는 중
        self._hidden_at = datetime.now()  # 트레이로 숨은 시각(창 없이 시작했으면 시작한 시각)
        QApplication.instance().setQuitOnLastWindowClosed(False)  # 끝내는 것은 quit() 이 맡는다
        self._apply_tray()

    # ------------------------------------------------------------ 관리 대상과 훑기

    def _apply_home(self) -> None:
        self._show_config()
        self.explorer.set_config(self.config)
        self.refresh()

    def _show_config(self) -> None:
        unread = "  (설정 파일을 읽지 못함)" if self._config_error else ""
        self.home_label.setText(f"관리 대상  {self.config.summary()}{unread}")
        self.home_label.setToolTip(plain(self._config_error or self.config.describe()))

    def _targets(self) -> list[Path]:
        """여러 저장소를 함께 바꾸는 작업이 도는 동안 지우지 못하게 할 곳(등록한 저장소)."""
        return list(self.config.repos)

    def _change_config(self, change) -> bool:
        """지금 파일에 있는 관리 대상에 change(config) 를 적용해 저장한다. 저장하지 못하면 알리고 False(목록은 그대로)."""
        try:
            with R.edit() as config:
                change(config)
        except settings.SettingsError as e:
            warn(self, "관리 대상", str(e))
            return False
        self.config = config
        self._config_stamp = settings.stamp()
        self._show_config()
        self.explorer.set_config(config, keep=True)
        return True

    def _ready_to_change(self) -> bool:
        """관리 대상이나 설정을 바꾸기 전에 부른다. 밖에서 바뀐 것을 받아들이고, 파일을 읽지 못하면 알리고 False."""
        self._reload_config()
        if self._config_error:
            warn(self, "설정", self._config_error)
        return not self._config_error

    def show_settings_error(self, kept: Path | None) -> None:
        """시작할 때 설정 파일이 깨져 있었거나(kept: 다른 이름으로 남긴 파일) 읽지 못했으면 알린다."""
        if kept:
            text = (f"설정 파일의 내용이 깨져 있어 새 설정으로 시작했습니다. 등록한 저장소와 그룹을 다시 등록해야 합니다.\n\n"
                    f"깨진 파일은 지우지 않고 남겨 두었습니다.\n{kept}\n\n"
                    "프로그램을 끝낸 뒤 이 파일을 고쳐 이름을 settings.json 으로 되돌리면 예전 목록을 다시 쓸 수 있습니다.")
        else:
            text = self._config_error
        if text:
            QMessageBox.warning(self if self.isVisible() else None, "설정", text)

    def open_manage(self) -> None:
        if not self._ready_to_change():
            return
        dialog = ManageDialog(self, self.config)
        if dialog.exec() and self._change_config(dialog.apply_to):
            # 그룹 자동 동기화의 기준 시각을 새로 잡는다(환경설정을 저장할 때와 같이)
            self._group_checked, self._group_base = {}, datetime.now()
            self._apply_home()

    def set_group_member(self, repo: Path, name: str, on: bool) -> None:
        """왼쪽 목록의 오른쪽 클릭 메뉴에서 저장소를 그룹에 넣거나 뺀다. 새 그룹이면 만든다."""
        if not self._ready_to_change():
            return

        def change(config: R.Config) -> None:
            if config.group(name) is None:
                config.groups.append(R.Group(name))
            config.set_member(name, repo, on)
        self._change_config(change)

    @staticmethod
    def _repos_label(repos: list[Path]) -> str:
        """물음 창·상태 줄에 쓸 이름. 하나면 저장소 이름, 여럿이면 개수."""
        return repos[0].name if len(repos) == 1 else f"저장소 {len(repos)}개"

    def unregister_repos(self, repos: list[Path]) -> None:
        """저장소들을 관리 대상에서 뺀다. 한 번만 묻고, 폴더와 파일은 그대로 둔다."""
        if not self._ready_to_change():
            return
        if len(repos) == 1:
            what = f"「{repos[0].name}」의 등록을 해제해 목록에서 뺍니다.\n폴더: {repos[0]}"
        else:
            what = f"저장소 {len(repos)}개의 등록을 해제해 목록에서 뺍니다.\n" + "\n".join(f"· {r}" for r in repos)
        answer = QMessageBox.question(
            self, "등록 해제",
            plain(f"{what}\n\n폴더와 파일은 지우지 않습니다. 그룹에서도 빠집니다. "
                  "「관리 대상」 창이나 「저장소 추가」, 목록으로 끌어다 놓기로 다시 넣을 수 있습니다."))
        if answer != QMessageBox.StandardButton.Yes:
            return
        for repo in repos:
            self._forget(repo)
        self.statusBar().showMessage(f"{self._repos_label(repos)}: 등록을 해제했습니다 (파일은 그대로)")

    def _forget(self, repo: Path) -> None:
        """저장소의 등록을 풀고(그룹 소속도) 목록에서 뺀다. 폴더는 건드리지 않는다."""
        if not self._ready_to_change():
            return
        if self._change_config(lambda config: config.unregister(repo)):
            self.explorer.drop_repo(repo)

    def register_folders(self, paths: list[Path]) -> None:
        """왼쪽 목록으로 끌어다 놓거나 「저장소 추가」로 고른 폴더를 저장소로 등록한다."""
        if not self._ready_to_change():
            return
        added, refused = [], []

        def change(config: R.Config) -> None:
            for path in paths:
                label = path.name or str(path)
                reason = config.register(path)
                if reason:
                    refused.append(f"{label}: {reason}")
                else:
                    added.append(label)
        if self._change_config(change) and added:
            self.refresh()
            self.statusBar().showMessage(f"저장소 {len(added)}개를 등록했습니다: {', '.join(added)}")
        if refused:
            QMessageBox.information(self, "등록하지 못한 항목", plain("\n".join(refused)))

    def _reload_config(self) -> bool:
        """명령줄·AI 도구(MCP)가 설정 파일에 바꿔 둔 등록 저장소와 그룹을 받아들인다. 바뀌었으면 True.

        받지 않으면 창이 다음에 저장할 때 그 변경을 덮어쓴다. 그래서 관리 대상을 바꾸기 전과 훑기 전에 부른다.
        창이 마지막으로 읽거나 쓴 뒤로 파일이 그대로이면 읽지 않는다. 읽지 못하면 지금 목록을 그대로 두고,
        다시 읽힐 때까지 부를 때마다 읽어 본다.
        """
        stamp = settings.stamp()
        if stamp == self._config_stamp and not self._config_error:
            return False
        try:
            saved = R.load()
        except settings.SettingsError as e:
            self._config_error = str(e)
            self._show_config()
            return False
        self._config_stamp = stamp
        if self._config_error:
            self._config_error = ""
            self._show_config()
            self.automation = schedule.load()
            SSH.load_saved()
            self._apply_tray()
        if (saved.repos, saved.groups) == (self.config.repos, self.config.groups):
            return False
        self.config = saved
        self._show_config()
        self.explorer.set_config(saved)
        return True

    def refresh(self, fetch: bool = False) -> None:
        self._reload_config()
        config = self.config
        self._scan_id += 1
        scan_id = self._scan_id
        self.statusBar().showMessage("저장소를 훑고 원격을 확인하는 중…" if fetch else "저장소를 훑는 중…")

        def work():
            repos = config.managed()
            with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
                errors = dict(zip(repos, pool.map(S.fetch_error, repos))) if fetch else None
                return list(pool.map(G.get_status, repos)), config.missing(), errors

        run_async(work, lambda result: self._scanned(scan_id, *result),
                  lambda msg: self.statusBar().showMessage(f"훑기 실패: {msg}"),
                  target=self._targets() if fetch else None, reads_only=True)

    def _scanned(self, scan_id: int, statuses: list[G.RepoStatus], missing: list[Path],
                 errors: dict[Path, str] | None) -> None:
        if errors is not None:
            self._fetch_errors = {r: e for r, e in errors.items() if e}
        if scan_id != self._scan_id:
            return  # 더 새로운 훑기가 진행 중
        self.explorer.set_repos(statuses, missing)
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
            # 메뉴의 triggered 가 넘기는 checked 값이 only 자리에 들어가지 않게 감싼다(늘 모든 저장소)
            self._tray_sync = menu.addAction("지금 정기작업 실행", lambda: self.run_scheduled_sync())
            self._tray_stop = menu.addAction("정기작업 중단", self.stop_scheduled_sync)
            self._tray_sync.setVisible(not self._auto_syncing)
            self._tray_stop.setVisible(self._auto_syncing)
            menu.addAction("업데이트 확인", lambda: self.check_update(manual=True))
            menu.addSeparator()
            menu.addAction("종료", self.quit)
            self.tray = QSystemTrayIcon(app_icon(), self)
            self.tray.setToolTip("말랑말랑 Repo Sync")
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
        reactivate = sys.platform == "darwin" and (self.isMinimized() or not self.isVisible())
        show_in_dock(True)
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        if reactivate:
            # 맥은 Dock 에서 펼치는 중이거나 Dock 에 막 다시 나타난 앱의 활성화 요청을 무시할 수 있어, 조금 뒤 한 번 더 요청한다
            QTimer.singleShot(200, self, lambda: (self.raise_(), self.activateWindow()))

    def hide_to_tray(self) -> None:
        """창을 숨기고 트레이에만 남는다. 작업 표시줄에서는 창을 숨기면 빠지고, 맥의 Dock 에서는 따로 빼야 한다."""
        self._hidden_at = datetime.now()
        self.hide()
        show_in_dock(False)

    def closeEvent(self, event) -> None:
        if self._quitting or session_ending():  # 로그아웃·시스템 종료를 막지 않는다
            self._quitting = True
            event.accept()
            return
        event.ignore()
        if self.tray is not None:
            self.hide_to_tray()
        else:
            self.quit()

    def quit(self) -> None:
        """프로그램을 끝낸다. 종료할 때 정기작업을 하게 해 두었으면 할지 묻고, 하겠다면 마친 뒤에 끝낸다.

        이미 정기작업이 돌고 있으면 묻지 않고 그것이 끝나기를(또는 중단되기를) 기다렸다가 끝낸다.
        """
        if self._quitting or self._asking_quit:
            return
        if self._deleting:  # 절반만 한 채 끝나지 않게 한다
            self.statusBar().showMessage("폴더 삭제·이력 초기화를 마친 뒤에 다시 종료하세요.")
            return
        if self.automation.sync_on_quit and not self._auto_syncing:
            # 모든 저장소가 최신이면 묻지 않고 그대로 끝낸다
            self._asking_quit = True

            def leave() -> None:
                self._asking_quit = False
                self._finish_quit()

            def cancel() -> None:
                self._asking_quit = False
            box = self._wait("종료하기 전에 저장소가 모두 최신인지 확인하는 중…", "확인하지 않고 종료", leave, cancel)
            self._check_then(lambda needed: self._quit_checked(box, needed))
            return
        self._finish_quit()

    def _wait(self, text: str, leave_text: str, leave, cancel) -> WaitDialog:
        """종료하기 전에 기다리는 창을 띄운다. 기다리지 않겠다고 하면 leave, 종료를 그만두면 cancel 을 부른다."""
        self._wait_box = WaitDialog(self._dialog_parent(), text, leave_text)
        self._wait_box.accepted.connect(leave)
        self._wait_box.rejected.connect(cancel)
        self._wait_box.show()
        return self._wait_box

    def _dialog_parent(self) -> QWidget | None:
        """새 창을 붙일 곳. 다른 대화 상자가 떠 있으면 그 위에 뜨게 한다."""
        return QApplication.activeModalWidget() or (self if self.isVisible() else None)

    def _quit_checked(self, box: WaitDialog, needed: bool) -> None:
        if not box.isVisible():
            return  # 확인하는 사이에 그대로 종료했거나 종료를 그만두었다
        box.hide()
        if needed and not self._auto_syncing:
            answer = self._ask("종료하기 전에 정기작업을 할까요?", self._check_reason,
                               "실행하고 종료", "실행하지 않고 종료", "취소")
            if answer not in (0, 1):
                self._asking_quit = False
                return
            if answer == 0 and not self._auto_syncing:
                self._start_sync(self._check_targets())
        self._asking_quit = False
        self._finish_quit()

    def _finish_quit(self) -> None:
        self._quitting = True
        if not self._auto_syncing:
            self._leave()
            return
        self._quit_box = QuitSyncDialog(self if self.isVisible() else None, self._sync_stop)
        self._quit_box.show()

    def _leave(self) -> None:
        """프로그램을 끝낸다. 저장소를 바꾸는 작업(직접 시킨 동기화, 클론 등)이 돌고 있으면 끝나기를 기다린다."""
        if not is_changing():
            QApplication.quit()
            return

        def cancel() -> None:
            self._quitting = False
        box = self._wait("하던 작업을 마치는 중입니다. 끝나면 저절로 종료합니다…", "기다리지 않고 종료",
                         lambda: QApplication.quit(), cancel)
        timer = QTimer(box)
        timer.timeout.connect(lambda: is_changing() or box.accept())
        box.finished.connect(timer.stop)
        timer.start(200)

    def _ask(self, question: str, reason: str, *choices: str) -> int:
        """정기작업을 할지 묻고 고른 버튼의 순번을 돌려준다. Esc 나 창 닫기는 마지막 버튼을 고른 것으로 친다.

        reason 은 왜 묻는지(할 일이 있거나 확인에 실패한 저장소). 비어 있으면 보여 주지 않는다.
        """
        box = QMessageBox(QMessageBox.Icon.NoIcon, "정기작업", question,
                          parent=self if self.isVisible() else None)
        info = "모든 저장소를 pull → 커밋 → push 합니다. 하는 도중에 중단할 수 있습니다."
        box.setInformativeText(plain(f"{reason}\n\n{info}") if reason else info)
        roles = [QMessageBox.ButtonRole.AcceptRole] + [QMessageBox.ButtonRole.DestructiveRole] * (len(choices) - 2)
        buttons = [box.addButton(text, role)
                   for text, role in zip(choices, roles + [QMessageBox.ButtonRole.RejectRole])]
        box.setDefaultButton(buttons[0])
        box.setEscapeButton(buttons[-1])
        if not self.isVisible():  # 트레이에만 있을 때 다른 창 뒤에 숨지 않게 한다
            QTimer.singleShot(0, lambda: (box.raise_(), box.activateWindow()))
        box.exec()
        clicked = box.clickedButton()
        return buttons.index(clicked) if clicked in buttons else len(buttons) - 1

    # ------------------------------------------------------------ 자동화

    def _idle(self) -> bool:
        """자동 작업을 끼워 넣어도 되는지. 대화 상자가 떠 있거나 정기작업 중이면 미룬다."""
        return (not self._auto_syncing and not self._checking and not self._batch_checking and not self._deleting
                and QApplication.activeModalWidget() is None)

    def _app_state_changed(self, state) -> None:
        now = datetime.now()
        # 맥: 창을 닫아 숨겨 둔 채 앱을 다시 열면(Dock 에 고정한 아이콘, Finder 등) 창을 다시 연다.
        # 트레이로 숨은(또는 창 없이 시작한) 직후의 활성화는 건너뛴다(Dock 에서 빠지는 사이에 창이 도로 뜨지 않게)
        if (state == Qt.ApplicationState.ApplicationActive and sys.platform == "darwin"
                and self.tray is not None and not self.isVisible() and not self._quitting
                and QApplication.activeModalWidget() is None  # 트레이에서 뜬 물음 창을 누른 것은 빼고
                and (now - self._hidden_at).total_seconds() >= 3):
            self.show_window()
        if (state == Qt.ApplicationState.ApplicationActive and self.automation.refresh_on_focus
                and self._idle() and (now - self._last_focus_refresh).total_seconds() >= 5):
            self._last_focus_refresh = now
            self.refresh()

    def automation_tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        if not self._idle():
            return  # 다음 틱에 다시 본다. 확인 시각을 옮기지 않으므로 예약을 놓치지 않는다
        if self._reload_config():
            self.refresh()
        due = schedule.sync_due(self.automation, self._sync_checked, now)
        self._sync_checked = now if self.automation.sync_mode != "interval" or due else self._sync_checked
        groups = self._due_groups(now)
        if due or groups:
            self._last_remote = now  # 최신인지 확인할 때와 동기화할 때 fetch 까지 한다
            # 전체 정기작업과 그룹이 함께 때가 되면 전체로 한 번만, 그룹끼리는 합집합으로 한 번만 한다
            scope = None if due else groups
            self._check_then(lambda needed: needed and self.run_scheduled_sync(self._check_targets(), scope),
                             retry=True, groups=scope)
        elif schedule.remote_due(self.automation, self._last_remote, now):
            self._last_remote = now
            self.refresh(fetch=True)

    def _due_groups(self, now: datetime) -> list[str]:
        """자동 동기화할 때가 된 그룹. 확인 시각을 옮기는 규칙은 전체 정기작업(sync_due)과 같다."""
        due = []
        for g in self.config.groups:
            if g.sync_mode == "off":
                continue
            prev = self._group_checked.get(g.name, self._group_base)
            hit = schedule.sync_due(g, prev, now)
            self._group_checked[g.name] = now if g.sync_mode != "interval" or hit else prev
            if hit:
                due.append(g.name)
        return due

    def ask_start_sync(self) -> None:
        """프로그램을 시작할 때의 정기작업. 모든 저장소가 최신이면 묻지 않고 건너뛰고, 아니면 할지 먼저 묻는다."""
        def checked(needed: bool) -> None:
            # 다시 확인하느라 늦게 끝났을 때 종료를 묻는 창과 겹치지 않게 한다
            if needed and not self._quitting and not self._asking_quit and self._ask(
                    "프로그램을 시작하면서 정기작업을 할까요?", self._check_reason, "실행", "이번에는 건너뛰기") == 0:
                self.run_scheduled_sync(self._check_targets())

        self._check_then(checked, retry=True)

    def _check_then(self, then, retry: bool = False, groups: list[str] | None = None) -> None:
        """정기작업 전에 모든 저장소(groups 를 주면 그 그룹들의 저장소)가 최신(올릴 것도 받을 것도 없음)인지 원격까지 확인한다.

        최신이면 건너뛴 것을 작업 기록에 남기고 then(False), 할 일이 있거나 한 저장소라도 확인에
        실패하면 then(True) 를 부른다. 그 까닭은 self._check_reason 에 둔다.
        사용자가 직접 실행하는 정기작업(트레이의 지금 실행)은 거치지 않는다.

        retry 가 참이면, 할 일은 없는데 확인에 실패한 저장소가 있을 때 RETRY_WAIT_MS 뒤에 한 번 더 확인한다.
        로그인 직후 네트워크가 아직 없거나 다른 원격 확인과 겹쳐 잠깐 실패한 것일 수 있기 때문이다.
        다시 확인해도 실패하면 최신으로 보지 않고 then(True) 를 부른다(문제를 숨기지 않는다).
        종료할 때는 기다리게 하지 않으려고 다시 확인하지 않는다.

        할 일이 있으면 최신이 아니던 저장소를 self._check_todo 에 두어, 뒤따르는 정기작업이 최신인 저장소는
        원격 확인도 하지 않고 빼게 한다(_check_targets).
        """
        config = self.config
        where = "모든 저장소" if groups is None else "그룹 " + ", ".join(groups)
        self._checking = True
        self._check_reason = ""
        self._check_todo = None
        fresh_until = self._fresh_until()
        self.statusBar().showMessage("정기작업 전에 저장소가 모두 최신인지 확인하는 중…")

        def done(checks: list[S.Check] | None, retried: bool = False) -> None:
            if checks is not None and S.nothing_to_sync(checks):
                self._checking = False
                S.record_schedule_skipped(where, checks)
                self.statusBar().showMessage(f"모든 저장소가 최신이라 정기작업을 건너뜀 ({datetime.now():%H:%M})")
                then(False)
                return
            failed_only = checks is None or not any(c.state == "pending" for c in checks)
            if retry and failed_only and not retried:
                self.statusBar().showMessage(
                    f"원격 확인에 실패한 저장소가 있어 {self.RETRY_WAIT_MS // 1000}초 뒤에 한 번 더 확인합니다…")
                QTimer.singleShot(self.RETRY_WAIT_MS, self,
                                  lambda: self._check_pending(lambda: config.targets(groups), lambda again: done(again, True)))
                return
            self._checking = False
            self._check_reason = S.pending_summary(checks) if checks is not None else "저장소를 확인하지 못했습니다."
            if checks is not None:
                self._check_todo = ({c.path for c in checks if c.state != "clean"}, fresh_until)
            self.statusBar().clearMessage()
            then(True)

        self._check_pending(lambda: config.targets(groups), done)

    def _check_pending(self, repos, done) -> None:
        """repos() 의 저장소를 백그라운드에서 확인하고 done(확인 결과) 를 부른다. 확인 자체가 실패하면 done(None)."""
        run_async(lambda: S.check_all(repos()), done, lambda _msg: done(None), target=self._targets(),
                  reads_only=True)

    def _fresh_until(self) -> float:
        """지금 시작하는 원격 확인의 결과를 다시 쓸 수 있는 기한(time.monotonic 기준). 원격 확인 간격(끔이면 기본값)만큼."""
        minutes = self.automation.remote_minutes or schedule.Automation().remote_minutes
        return time.monotonic() + minutes * 60

    def _check_targets(self) -> set[Path] | None:
        """정기작업 전 확인에서 최신이 아니던 저장소. 확인 결과가 없거나 기한이 지났으면 None(모든 저장소)."""
        todo, self._check_todo = self._check_todo, None
        return todo[0] if todo and time.monotonic() < todo[1] else None

    def run_scheduled_sync(self, only: set[Path] | None = None, groups: list[str] | None = None) -> None:
        if not (self._auto_syncing or self._quitting or self._asking_quit or self._deleting):
            self._start_sync(only, groups)

    def stop_scheduled_sync(self) -> None:
        self._sync_stop.set()
        self.stop_btn.setEnabled(False)
        self.statusBar().showMessage("새 저장소는 시작하지 않고 하던 저장소들까지만 마치고 정기작업을 멈춥니다…")

    def _set_syncing(self, on: bool) -> None:
        self._auto_syncing = on
        self.stop_btn.setEnabled(on)
        self.stop_btn.setVisible(on)
        if self.tray is not None:
            self._tray_sync.setVisible(not on)
            self._tray_stop.setVisible(on)

    def _start_sync(self, only: set[Path] | None = None, groups: list[str] | None = None) -> None:
        """정기작업을 한다. groups 를 주면 그 그룹들의 저장소만(여러 그룹에 든 저장소도 한 번만) 한다."""
        self._sync_stop.clear()
        self._set_syncing(True)
        self.statusBar().showMessage("정기작업을 하는 중…")
        self._sync_task.update()
        config, stop = self.config, self._sync_stop
        run_async(lambda progress: S.sync_all(config.targets(groups), progress, stop, only), self._scheduled_sync_done,
                  lambda msg: self._scheduled_sync_done([], msg), self._scheduled_sync_progress,
                  target=self._targets())

    def _scheduled_sync_progress(self, event) -> None:
        done, total, repo = event
        self._sync_task.update(done, total, repo.name if repo else "")
        if self._quit_box is not None:
            self._quit_box.show_progress(done, total, repo)
        if repo is not None and not self._sync_stop.is_set():
            self.statusBar().showMessage(f"정기작업을 하는 중… {done}/{total} 끝 · {repo.name}")

    def _scheduled_sync_done(self, results: list[S.SyncResult], error: str = "") -> None:
        self._set_syncing(False)
        self._sync_task.end()
        if self._quitting:
            if self._quit_box is not None:
                self._quit_box.accept()
            self._leave()
            return
        self.refresh()
        counts = {o: sum(r.outcome is o for r in results) for o in Outcome}
        summary = " · ".join(f"{o.value} {counts[o]}" for o in Outcome)
        self.statusBar().showMessage(f"정기작업 {'중단함' if self._sync_stop.is_set() else '끝'} — {summary}")
        if not (error or counts[Outcome.CONFLICT] or counts[Outcome.FAILED] or counts[Outcome.PARTIAL]):
            return
        text = error or f"정기작업에서 손볼 저장소가 있습니다.\n{summary}"
        if self.tray is not None and not self.isVisible():
            self.tray.showMessage("말랑말랑 Repo Sync 정기작업", text, QSystemTrayIcon.MessageIcon.Warning)
            return
        QApplication.alert(self)
        box = QMessageBox(QMessageBox.Icon.Warning, "정기작업", text, parent=self)
        show = box.addButton("작업 기록 보기", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("닫기", QMessageBox.ButtonRole.RejectRole)
        show.clicked.connect(self.open_journal)
        box.setModal(False)  # 하던 일을 막지 않는다
        box.show()

    def open_journal(self) -> None:
        JournalDialog(self).exec()

    def open_mcp(self) -> None:
        McpDialog(self).exec()

    def open_feedback(self) -> None:
        if self._feedback is None:
            self._feedback = FeedbackDialog(self)
        self._feedback.exec()

    def open_settings(self) -> None:
        if not self._ready_to_change():
            return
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
        parent = self._dialog_parent()
        if release is None:
            self._update_checking = False
            if manual and error:
                box = QMessageBox(QMessageBox.Icon.Warning, "업데이트 확인",
                                  f"새 버전을 확인하지 못했습니다.\n{error}\n\n릴리스 페이지에서 직접 확인할 수 있습니다.",
                                  QMessageBox.StandardButton.Close, parent)
                page = box.addButton("릴리스 페이지 열기", QMessageBox.ButtonRole.ActionRole)
                box.exec()
                if box.clickedButton() is page:
                    QDesktopServices.openUrl(QUrl(U.PAGE_URL))
            elif manual:
                QMessageBox.information(parent, "업데이트 확인", f"지금 쓰는 {self.version} 이 가장 새 버전입니다.")
            return
        d = UpdateDialog(parent, release, self.version)

        def finished() -> None:
            self._update_checking = False  # 창이 떠 있는 동안 자동 확인이 창을 하나 더 띄우지 않게 이제야 푼다
            if d.restart:
                # 보조 스크립트가 이 프로그램이 끝나기를 기다리므로, 종료할 때의 정기작업은 건너뛰고 바로 끝낸다.
                # exec 뒤에 하면 위에 다른 창이 떠 있을 때 그 창이 닫힐 때까지 끝나지 않는다
                self._quitting = True
                QApplication.quit()
        d.finished.connect(finished)
        d.exec()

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
            f" · 충돌 {sum(bool(s.conflicted) or s.in_progress is not None for s in sts)}" + self._fetch_summary())

    def _fetch_summary(self) -> str:
        """원격 확인에 실패한 저장소. 앞섬·뒤처짐이 지난번 확인한 값이라 「최신」으로 믿지 않게 알린다."""
        failed = [(r, e) for r, e in self._fetch_errors.items() if r in self.explorer.statuses]
        if not failed:
            return ""
        repo, error = failed[0]
        more = f" 외 {len(failed) - 1}개" if len(failed) > 1 else ""
        return f" · 원격 확인 실패 {len(failed)}개: {repo.name}({error.strip().splitlines()[-1]}){more}"

    def _remote_checked(self, repo: Path, error: str) -> None:
        self._fetch_errors.pop(repo, None)
        if error:
            self._fetch_errors[repo] = error
        self._show_summary()

    def _repo_status_changed(self, st: G.RepoStatus) -> None:
        self.explorer.update_status(st)
        self._show_summary()

    def _gh_checked(self, state: tuple[bool, str]) -> None:
        self.gh_state = state
        self.panel.set_gh_state(state)

    # ------------------------------------------------------------ 대화 상자

    def open_sync(self) -> None:
        """일괄 작업 창을 연다. 먼저 대상 저장소를 원격까지 확인해, 모두 최신이면 창 대신 그렇다고 알린다.

        대상은 창과 같다: 체크한 저장소가 있으면 그것, 없으면 모든 저장소.
        정기작업이나 정기작업 전 확인이 돌고 있으면 확인하지 않고 예전처럼 창을 바로 연다.
        확인 결과는 창에 넘겨, 최신인 저장소를 다시 원격 확인하지 않게 한다.
        """
        if self._batch_checking:
            return  # 확인하는 중. 끝나면 알리거나 창을 연다
        checked = self.explorer.checked_repos()
        if self._auto_syncing or self._checking:
            self._open_sync_dialog(checked)
            return
        config = self.config
        self._batch_checking = True
        self.statusBar().showMessage("일괄 작업 전에 저장소가 모두 최신인지 원격까지 확인하는 중…")
        fresh_until = self._fresh_until()  # 확인 결과를 창이 다시 쓸 수 있는 기한. 확인을 시작한 때부터 센다

        def done(checks: list[S.Check] | None) -> None:
            self._batch_checking = False
            self.statusBar().clearMessage()
            if checks is not None and S.all_clean(checks):
                what = f"체크한 저장소 {len(checked)}개가 모두" if checked else "모든 저장소가"
                QMessageBox.information(self, "일괄 작업", f"{what} 최신이므로 수행할 작업이 없습니다.")
                return
            self._open_sync_dialog(checked, checks, fresh_until)

        run_async(lambda: S.check_all(checked or config.managed()), done, lambda _msg: done(None),
                  target=self._targets(), reads_only=True)

    def _open_sync_dialog(self, checked: list[Path], checks: list[S.Check] | None = None,
                          fresh_until: float = 0.0) -> None:
        SyncDialog(self, self.config, checked, checks, fresh_until).exec()
        self.refresh()
        self.panel.reload()

    def open_ssh(self) -> None:
        if not self._ready_to_change():
            return
        SshDialog(self, self.gh_state).exec()

    def choose_repos_ssh_key(self, repos: list[Path], choose: bool) -> None:
        """그 저장소들에만 쓸 SSH 키를 한 번 고르게 해 모두에 지정하거나(choose), 지정을 푼다."""
        path = None
        if choose:
            start = SSH.ssh_dir() if SSH.ssh_dir().is_dir() else Path.home()
            path, _ = QFileDialog.getOpenFileName(
                self, f"{self._repos_label(repos)} — SSH 개인 키 파일 선택", str(start))
            if not path:
                return
        for repo in repos:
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

    def _choose_parent(self, title: str) -> Path | None:
        """저장소를 받거나 만들 폴더를 고르게 한다. 처음에는 마지막으로 등록한 저장소 옆을 보여 준다."""
        near = next((r.parent for r in reversed(self.config.repos) if r.parent.is_dir()), None)
        if near:
            start = near
        elif settings.DEFAULT_HOME.is_dir():
            start = settings.DEFAULT_HOME
        else:
            start = Path.home()
        chosen = QFileDialog.getExistingDirectory(self, f"{title} — 저장소를 둘 폴더 선택", str(start))
        return Path(chosen) if chosen else None

    def _register_new(self, paths: list[Path]) -> None:
        """받거나 만든 저장소를 등록하고 목록을 새로 고친다."""
        if not self._ready_to_change():
            return

        def change(config: R.Config) -> None:
            for path in paths:
                config.add_repo(path)
        self._change_config(change)
        self.refresh()

    def open_clone(self) -> None:
        parent = self._choose_parent("저장소 클론")
        if parent is None:
            return
        dialog = CloneDialog(self, parent, self.gh_state)
        dialog.exec()
        if dialog.cloned:  # 일부만 받고 닫아도 받은 것은 등록해 목록에 보인다
            names = ", ".join(p.name for p in dialog.cloned)
            self._register_new(dialog.cloned)
            self.statusBar().showMessage(f"받았습니다: {dialog.cloned[0]}" if len(dialog.cloned) == 1
                                         else f"{len(dialog.cloned)}개를 받았습니다: {names}")

    def open_create(self) -> None:
        parent = self._choose_parent("새 저장소")
        if parent is None:
            return
        dialog = CreateDialog(self, parent, self.gh_state)
        if dialog.exec():
            self._register_new([dialog.created])

    def run_repos_action(self, repos: list[Path], action: str) -> None:
        """오른쪽 클릭 메뉴에서 고른 저장소들에 같은 작업을 한다. 커밋 메시지는 한 번만 묻는다."""
        name, needs_message = S.ACTIONS[action]
        message = None
        if needs_message:
            prefill = S.new_commit_message()
            message, ok = QInputDialog.getText(
                self, f"{self._repos_label(repos)} — {name}",
                "커밋 메시지" if prefill else "커밋 메시지 (비워 두면 Claude Code 가 씀)",
                QLineEdit.EchoMode.Normal, prefill)
            if not ok or (prefill and not message.strip()):
                return
        self.run_action(repos, action, message)

    def run_action(self, repos: list[Path], action: str, message: str | None = None) -> None:
        """저장소들에 작업(동기화·pull·커밋·push·커밋+push)을 한다. 서로 얽힌 저장소(워크트리, 같은 원격)는 차례로 한다."""
        name = S.ACTIONS[action][0]
        message = (message or "").strip()
        # 저장소 하나를 직접 고른 push 는 추적 브랜치가 없으면 origin 에 올리며 추적을 건다
        def job(repo: Path) -> tuple[S.SyncResult, G.RepoStatus]:
            try:
                if action == "push":
                    result = S.push_repo(repo)
                    journal.record(name, result)
                else:
                    result = S.run_action(repo, action, message)
            except Exception as e:  # noqa: BLE001 - 하나가 깨져도 나머지는 계속한다
                result = S.SyncResult(repo, Outcome.FAILED, str(e) or type(e).__name__)
            return result, G.get_status(repo)

        self.statusBar().showMessage(f"{self._repos_label(repos)}: {name} 하는 중…")
        tasks = {repo: Task(name) for repo in repos}
        for repo, task in tasks.items():
            task.update(detail=repo.name)

        def done(value: tuple[S.SyncResult, G.RepoStatus]) -> None:
            tasks.pop(value[0].path).end()
            self._repo_action_done(action, message, *value)

        def failed(msg: str) -> None:
            for repo in list(tasks):
                done((S.SyncResult(repo, Outcome.FAILED, msg), self.explorer.statuses[repo]))

        run_async(lambda progress: run_many(repos, job, on_result=progress), None, failed, done, target=repos)

    def _repo_action_done(self, action: str, message: str, result: S.SyncResult, status: G.RepoStatus) -> None:
        repo = result.path
        self.explorer.update_status(status)
        if self.panel.repo == repo:
            self.panel.reload()
        self.statusBar().showMessage(f"{repo.name}: {result.outcome.value} — {result.detail}")
        if result.outcome is Outcome.CONFLICT:
            full = action == "sync"
            self.open_conflict(repo, message if full else None, full)
            self._reread(repo)
        elif result.outcome is not Outcome.SUCCESS:
            warn(self, f"{repo.name}: {result.outcome.value}", result.detail)

    def _file_changed(self, repo: Path) -> None:
        """파일을 고친 뒤 왼쪽 목록과 오른쪽 패널을 새 상태로 맞춘다."""
        self._reread(repo)
        if self.panel.repo == repo:
            self.panel.reload()

    def _reread(self, repo: Path) -> None:
        """왼쪽 목록에 저장소의 지금 상태를 보여 준다. 큰 저장소는 오래 걸리므로 작업 스레드에서 읽는다."""
        run_async(lambda: G.get_status(repo), self.explorer.update_status)

    def discard_files(self, paths: list[Path]) -> None:
        """왼쪽 파일 탐색기에서 고른 파일들의 변경을 버린다. 「변경 버리기」 버튼과 같은 확인을 한 번만 거친다."""
        chosen: dict[Path, list[Path]] = {}
        repos = list(self.explorer.statuses)
        for path in paths:
            chosen.setdefault(G.repo_of(path, repos), []).append(path)

        def read() -> dict[Path, list[G.FileChange]]:
            found = {}
            for repo, mine in chosen.items():
                changes = {c.path: c for c in G.get_status(repo).unstaged if c.code != "U"}
                names = [G.git_name(repo, p, changes) for p in mine]
                found[repo] = [changes[n] for n in names if n in changes]
            return found

        run_async(read, lambda by_repo: self._discard(paths, by_repo),
                  lambda msg: warn(self, "변경 버리기", msg))

    def _discard(self, paths: list[Path], by_repo: dict[Path, list[G.FileChange]]) -> None:
        chosen = {id(c) for c in ask_discard(self, [c for changes in by_repo.values() for c in changes])}
        # 저장소가 달라도 경로가 같을 수 있어 객체로 가린다
        by_repo = {repo: mine for repo, changes in by_repo.items() if (mine := [c for c in changes if id(c) in chosen])}
        if not by_repo:
            return

        def work() -> list[str]:
            failed = []
            for repo, changes in by_repo.items():
                try:
                    G.discard(repo, changes)
                except G.GitError as e:
                    failed.append(f"{repo.name}: {e}")
            return failed

        def done(failed: list[str]) -> None:
            for repo in by_repo:
                self._file_changed(repo)
            for path in paths:
                self.explorer.forget_missing(path)
            if failed:
                warn(self, "변경 버리기", "\n".join(failed))
        run_async(work, done, lambda msg: done([msg]), target=list(by_repo))

    def ignore_file(self, repo: Path, patterns: list[str], files: list[str]) -> None:
        add_ignores(self, repo, patterns, files)
        self._file_changed(repo)

    def delete_repos(self, repos: list[Path]) -> None:
        """저장소 폴더들을 휴지통으로 보낸다. 고른 것 전체를 보여 주고 한 번만 묻고, 고르면 GitHub 저장소도 지운다.

        폴더가 이미 없는 저장소는 묻지 않고 목록에서만 뺀다. 폴더가 없어지면 안에 든 저장소까지 등록도 푼다.
        묻기 전의 확인은 파일이 많으면 오래 걸리므로 백그라운드에서 하고, 그동안 취소할 수 있는 창을 띄운다.
        """
        if self._deleting or self._delete_check is not None:
            return
        for repo in [r for r in repos if not r.exists()]:
            self._forget(repo)
            self.statusBar().showMessage(f"{repo.name}: 폴더가 이미 없어 목록에서 뺐습니다")
        repos = [r for r in repos if r.exists()]
        if not repos:
            return
        inside = {r: self.config.inside(r) for r in repos}
        touched = list(dict.fromkeys([*repos, *(i for inner in inside.values() for i in inner)]))
        if self._refuse_busy(remove.ACTION, touched):
            return
        related: dict[Path, list[Path]] = {}
        name = self._repos_label(repos)
        cancelled = threading.Event()
        task = Task(f"{remove.ACTION} 전 확인")
        task.update(detail=name)
        box = self._delete_check = WaitDialog(self, f"「{name}」 폴더를 지우면 사라질 것을 확인하는 중…\n"
                                                    "아직 아무것도 지우지 않았습니다.")

        def cancel() -> None:
            cancelled.set()
            self.statusBar().showMessage(f"{name}: {remove.ACTION}를 취소했습니다")

        def closed(_code: int) -> None:
            task.end()
            self._delete_check = None
        box.rejected.connect(cancel)
        box.finished.connect(closed)

        def check() -> dict[Path, remove.Info]:
            related.update((r, self.config.related(r)) for r in repos)
            with delete_lock(list(dict.fromkeys(x for r in repos for x in (r, *related[r])))):
                pass
            return {r: remove.inspect(r, inside[r]) for r in repos if not cancelled.is_set()}

        def checked(infos: dict[Path, remove.Info]) -> None:
            if cancelled.is_set():
                return
            box.accept()
            # 확인하는 사이에 트레이에서 종료를 눌렀으면 묻지 않는다
            answer = None if self._quitting or self._asking_quit else self._ask_delete(infos)
            if answer is None or self._refuse_busy(remove.ACTION, touched):  # 묻는 사이에 트레이에서 정기작업을 시작했을 수 있다
                return
            self._run_alone(remove.ACTION, repos,
                            lambda r: remove.delete(r, infos[r].slug if answer else None, related[r]), finished)

        def failed(message: str) -> None:
            if cancelled.is_set():
                return
            box.accept()
            warn(self, f"{name}: {remove.ACTION}", f"확인을 마치지 못해 아무것도 지우지 않았습니다.\n{message}")

        def finished(result: S.SyncResult) -> None:
            journal.record(remove.ACTION, result)
            if not result.path.exists():
                for repo in (result.path, *inside[result.path]):
                    self._forget(repo)
        box.show()
        run_async(check, checked, failed)

    def reset_histories(self, repos: list[Path]) -> None:
        """저장소들의 커밋 이력을 초기화한다. 고른 것 전체를 보여 주고 한 번만 묻는다."""
        if self._refuse_busy(reset.ACTION, repos):
            return
        plans = [reset.inspect(r) for r in repos]
        blocked = [p for p in plans if p.blocked]
        if blocked:
            warn(self, reset.ACTION, "이력을 초기화할 수 없는 저장소가 있어 아무것도 바꾸지 않았습니다.\n\n"
                 + "\n".join(f"· {p.repo.name}: {p.blocked}" for p in blocked))
            return
        box = QMessageBox(QMessageBox.Icon.Warning, reset.ACTION,
                          f"「{self._repos_label(repos)}」의 커밋 이력을 지우고 지금 파일로 최초 커밋부터 다시 시작합니다.", parent=self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setInformativeText("\n\n".join(["\n".join(p.lines()) for p in plans] + [reset.WARNING]))
        go = box.addButton("이력 초기화", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is not go or self._refuse_busy(reset.ACTION, repos):
            return
        self._run_alone(reset.ACTION, repos, reset.reset_history, lambda result: self._file_changed(result.path))

    def _refuse_busy(self, name: str, repos: list[Path]) -> bool:
        """다른 작업을 하는 저장소가 있으면 알리고 True."""
        working = [r.name for r in repos if is_busy(r)]
        if working:
            busy = "이 저장소에서 다른 작업(일괄 작업·정기작업, pull·push, 원격 확인 등)을 하는 중입니다.\n끝난 뒤 다시 시도하세요."
            warn(self, f"{self._repos_label(repos)}: {name}",
                 busy if len(repos) == 1 else f"{', '.join(working)}\n\n{busy}")
        return bool(working)

    def _run_alone(self, name: str, repos: list[Path], work, finished) -> None:
        """저장소마다 차례로 work(repo) 를 한다. 그동안은 다른 작업을 시작하지 못하게 하고, 끝나면 결과마다 finished 를 부른다."""
        label = self._repos_label(repos)
        self._deleting = True
        self.centralWidget().setEnabled(False)
        self.statusBar().showMessage(f"{label}: {name} 하는 중…")
        task = Task(name)
        task.update(detail=label)

        def done(results: list[S.SyncResult]) -> None:
            task.end()
            self._deleting = False
            self.centralWidget().setEnabled(True)
            for result in results:
                finished(result)
            failed = [r for r in results if r.outcome is not Outcome.SUCCESS]
            if len(results) == 1:
                summary, problems = f"{results[0].outcome.value} — {results[0].detail}", results[0].detail
            else:
                summary = f"{name} {len(results) - len(failed)}개, 하지 못함 {len(failed)}개"
                problems = "\n\n".join(f"{r.path.name}: {r.detail}" for r in failed)
            self.statusBar().showMessage(f"{label}: {summary}")
            if failed:
                warn(self, f"{label}: {name}", problems)

        def job() -> list[S.SyncResult]:
            results = []
            for repo in repos:
                try:
                    results.append(work(repo))
                except Exception as e:  # noqa: BLE001 - 하나가 깨져도 나머지 결과는 알린다
                    results.append(S.SyncResult(repo, Outcome.FAILED, str(e) or type(e).__name__))
            return results

        run_async(job, done, lambda msg: done([S.SyncResult(r, Outcome.FAILED, msg) for r in repos]), target=repos)

    def _ask_delete(self, infos: dict[Path, remove.Info]) -> bool | None:
        """GitHub 저장소도 지우면 True, 폴더만 지우면 False, 그만두면(Esc·창 닫기 포함) None.

        여럿이면 지울 폴더·GitHub 저장소·지우기 전에 확인할 것을 저장소마다 모두 적는다.
        """
        repos = list(infos)
        slugs = [i.slug for i in infos.values() if i.slug]
        notes = "폴더는 휴지통으로 옮깁니다. 휴지통을 비우기 전에는 되살릴 수 있습니다."
        if len(repos) == 1:
            repo, info = repos[0], infos[repos[0]]
            text, where = f"「{repo.name}」 폴더를 삭제합니다.", f"폴더: {repo}"
            if info.slug:
                where += f"\nGitHub 저장소: {info.slug}"
            only_here = "\n".join(f"· {line}" for line in info.local_only())
        else:
            text = f"저장소 {len(repos)}개의 폴더를 삭제합니다."
            where = "\n".join(f"· {r}" + (f"  (GitHub: {i.slug})" if i.slug else "") for r, i in infos.items())
            only_here = "\n".join(f"· {r.name}: {line}" for r, i in infos.items() for line in i.local_only())
        if slugs:
            text += f"\nGitHub 저장소{'' if len(repos) == 1 else f' {len(slugs)}개'}도 함께 삭제할까요?"
            notes += "\n\nGitHub 저장소 삭제는 되돌리기 어렵습니다. 이슈·릴리스·Pages 도 함께 사라집니다."
        if only_here:
            where += f"\n\n지우기 전에 확인하세요.\n{only_here}"
        box = QMessageBox(QMessageBox.Icon.Warning, "폴더 삭제", text, parent=self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setInformativeText(f"{where}\n\n{notes}")
        folder = box.addButton("아니요, 폴더만 삭제" if slugs else "폴더 삭제", QMessageBox.ButtonRole.AcceptRole)
        both = box.addButton("예, GitHub 저장소도 삭제", QMessageBox.ButtonRole.DestructiveRole) if slugs else None
        cancel = box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(folder)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is folder:
            return False
        return True if both is not None and clicked is both else None

    def open_conflict(self, repo: Path, message: str | None, push: bool) -> None:
        ConflictDialog(self, repo, message, push).exec()
        self.panel.reload()
