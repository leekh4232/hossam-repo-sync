"""대화 상자: 일괄 동기화, 충돌 해결, 새 저장소, 관리 대상."""
from __future__ import annotations

import copy
import shutil
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTime, QTimer, QUrl
from PySide6.QtGui import QBrush, QDesktopServices
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame, QGroupBox,
                               QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
                               QPushButton, QRadioButton, QScrollArea, QSpinBox, QSplitter, QTabWidget, QTextBrowser,
                               QTimeEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from ..core import autostart
from ..core import claude
from ..core import create as C
from ..core import git as G
from ..core import github as GH
from ..core import journal
from ..core import mcp_setup as M
from ..core import repos as R
from ..core import schedule
from ..core import ssh as SSH
from ..core import sync as S
from ..core import update as U
from ..core.batch import run_many
from ..core.settings import SettingsError
from ..core.sync import Outcome
from .common import (BADGES, BLUE, GRAY, GREEN, ORANGE, RED, BadgeDelegate, TextView, button,
                     is_changing, label, plain, run_async, warn)
from .transfer_bar import Task, TransferBar

_DATA = Qt.ItemDataRole.UserRole
_OUTCOME_COLOR = {Outcome.SUCCESS: GREEN, Outcome.SKIPPED: GRAY, Outcome.FAILED: RED,
                  Outcome.CONFLICT: ORANGE, Outcome.PARTIAL: ORANGE}
_CHOICE_LABEL = {"ours": "내 것", "theirs": "원격 것", "manual": "직접 편집", "auto": "자동 해결"}


class ConflictDialog(QDialog):
    """충돌 파일마다 내 것 / 원격 것 / 직접 편집 중 하나를 고르게 한다."""

    def __init__(self, parent, repo: Path, message: str | None, push: bool):
        super().__init__(parent)
        self.repo, self.message = repo, message
        # 서브모듈에서 난 충돌이면 파일은 그 서브모듈에서 고르고, 마무리(continue_after_conflict)는 repo 로 한다
        self.work = S.conflict_repo(repo)
        self.result: S.SyncResult | None = None
        self.aborted = False
        self._busy = False  # 마무리하는 중
        self._shown: str | None = None  # 지금 보이는 파일
        self._drafts: dict[str, str] = {}  # 파일마다 직접 고치고 아직 저장하지 않은 글
        where = repo.name if self.work == repo else f"{repo.name} / 서브모듈 {S.sub_name(repo, self.work)}"
        self.setWindowTitle(f"충돌 해결 — {where}")
        self.resize(1200, 720)

        self.files = QListWidget()
        self.files.currentItemChanged.connect(lambda *_: self._show_file())
        self.ours = TextView()
        self.theirs = TextView()
        self.merged = TextView(read_only=False)

        def pane(title, color, view, button_text, slot):
            box = QWidget()
            lay = QVBoxLayout(box)
            lay.setContentsMargins(0, 0, 0, 0)
            head = QLabel(f'<span style="color:{color.name()}">●</span>&nbsp; <b>{title}</b>')
            lay.addWidget(head)
            lay.addWidget(view)
            choose = button(button_text, slot)
            lay.addWidget(choose)
            return box, choose

        ours_box, self.ours_btn = pane("내 것 (이 컴퓨터)", BLUE, self.ours, "내 것 사용",
                                       lambda: self._choose("ours"))
        theirs_box, self.theirs_btn = pane("원격 것", ORANGE, self.theirs, "원격 것 사용",
                                           lambda: self._choose("theirs"))
        merged_box, self.manual_btn = pane("결과 (직접 고칠 수 있음)", GREEN, self.merged,
                                           "직접 편집한 결과로 저장", self._save_manual)
        self.manual_note = label(name="muted")  # 직접 편집을 막은 까닭
        self.manual_note.setWordWrap(True)
        merged_box.layout().addWidget(self.manual_note)
        panes = QSplitter(Qt.Orientation.Horizontal)
        for box in (ours_box, theirs_box, merged_box):
            panes.addWidget(box)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(label("충돌 파일", "section"))
        ll.addWidget(self.files)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(left)
        split.addWidget(panes)
        split.setSizes([260, 940])

        self.summary = label(name="muted")
        self.push_check = QCheckBox("마무리한 뒤 push 까지 하기")
        self.push_check.setChecked(push)
        abort_btn = button("취소(되돌리기)", self._abort, "danger")
        abort_btn.setToolTip("병합을 취소하고 pull 전 상태로 돌아갑니다")
        later_btn = button("나중에 하기", self.reject)
        later_btn.setToolTip("충돌 상태를 그대로 두고 창만 닫습니다")
        self.finish_btn = button("해결 완료", self._finish, "primary")
        bottom = QHBoxLayout()
        bottom.addWidget(self.summary, 1)
        bottom.addWidget(self.push_check)
        for b in (abort_btn, later_btn, self.finish_btn):
            bottom.addWidget(b)
        self.buttons = [abort_btn, later_btn, self.finish_btn, self.ours_btn, self.theirs_btn,
                        self.manual_btn]

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        lay.addWidget(label("파일마다 어느 쪽을 남길지 고른 뒤 「해결 완료」를 누르세요.", "muted"))
        lay.addWidget(split, 1)
        lay.addLayout(bottom)
        lay.addWidget(TransferBar(self))
        self._reload(select=0)

    def _reload(self, select: int | None = None) -> None:
        row = self.files.currentRow() if select is None else select
        entries = S.conflict_files(self.work)
        self.files.blockSignals(True)
        self.files.clear()
        for f in entries:
            mark = f"✔ {_CHOICE_LABEL.get(f.choice, '해결됨')}" if f.resolved else "● 미해결"
            item = QListWidgetItem(f"{mark}   {f.path}")
            item.setData(_DATA, f.path)
            item.setForeground(QBrush(GREEN if f.resolved else RED))
            self.files.addItem(item)
        self.files.blockSignals(False)
        left = sum(not f.resolved for f in entries)
        self.summary.setText(f"충돌 파일 {len(entries)}개 중 {len(entries) - left}개 고름"
                             + (f" · 남은 파일 {left}개" if left else " · 모두 골랐습니다"))
        self.finish_btn.setEnabled(left == 0)
        if entries:
            self.files.setCurrentRow(min(max(row, 0), len(entries) - 1))
        self._show_file()

    def _current(self) -> str | None:
        item = self.files.currentItem()
        return item.data(_DATA) if item else None

    def _keep_draft(self) -> None:
        if self._shown and self.merged.document().isModified():
            self._drafts[self._shown] = self.merged.raw_text()

    def _leave_drafts(self) -> bool:
        """저장하지 않은 직접 편집을 버리고 넘어가도 되는지. 있으면 묻는다."""
        self._keep_draft()
        return not self._drafts or QMessageBox.question(
            self, "저장하지 않은 편집",
            plain("직접 고치고 「직접 편집한 결과로 저장」을 누르지 않은 파일이 있습니다. 넘어가면 고친 내용이 사라집니다. 계속할까요?\n\n"
                  + "\n".join(self._drafts))) == QMessageBox.StandardButton.Yes

    def _show_file(self) -> None:
        self._keep_draft()
        file = self._shown = self._current()
        for view, side in ((self.ours, "ours"), (self.theirs, "theirs")):
            view.setPlainText(S.decode_for_view(S.read_side(self.work, file, side)) if file else "")
        text, blocked = S.manual_text(self.work, file) if file else ("", None)
        self.merged.setPlainText(text)
        if not blocked and self.merged.raw_text() != text:
            blocked = "화면이 그대로 담지 못하는 글자가 있어 직접 편집을 막았습니다. 「내 것 사용」이나 「원격 것 사용」을 고르세요."
        editable = file is not None and not blocked
        if editable and file in self._drafts:
            self.merged.setPlainText(self._drafts[file])
            self.merged.document().setModified(True)
        self.manual_note.setText(blocked or "")
        self.manual_note.setVisible(bool(blocked))
        self.merged.setReadOnly(not editable)
        self.manual_btn.setEnabled(editable)
        self.ours_btn.setEnabled(file is not None)
        self.theirs_btn.setEnabled(file is not None)

    def _apply(self, fn, *args) -> None:
        try:
            fn(self.work, self._current(), *args)
        except G.GitError as e:
            warn(self, "충돌 해결", str(e))
            return
        self.merged.document().setModified(False)  # 고른 것으로 정했으니 고치던 글은 남기지 않는다
        self._drafts.pop(self._shown, None)
        self._reload()

    def _choose(self, side: str) -> None:
        self._apply(S.resolve_with, side)

    def _save_manual(self) -> None:
        text = self.merged.raw_text()
        if "<<<<<<<" in text or ">>>>>>>" in text:
            answer = QMessageBox.question(self, "충돌 표시가 남아 있음",
                                          "결과에 충돌 표시(<<<<<<<, >>>>>>>)가 남아 있습니다. 그대로 저장할까요?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._apply(S.resolve_manual, text)

    def _set_busy(self, busy: bool, text: str = "") -> None:
        self._busy = busy
        for b in self.buttons:
            b.setEnabled(not busy)
        if text:
            self.summary.setText(text)

    def _finish(self) -> None:
        if not self._leave_drafts():
            return
        repo, message, push = self.repo, self.message, self.push_check.isChecked()
        self._set_busy(True, "마무리하는 중…")
        run_async(lambda: S.continue_after_conflict(repo, message if push else None, push),
                  self._finished,
                  lambda msg: self._finished(S.SyncResult(repo, Outcome.FAILED, msg)), target=repo)

    def _finished(self, result: S.SyncResult) -> None:
        self._set_busy(False)
        if result.outcome is Outcome.CONFLICT:
            warn(self, "충돌 해결", result.detail)
            self._reload()
            return
        self.result = result
        if result.outcome is not Outcome.SUCCESS:  # 병합은 마쳤으나 비밀 파일 때문에 push 하지 않은 것도 알린다
            warn(self, "충돌 해결", result.detail)
        self.accept()

    def _abort(self) -> None:
        answer = QMessageBox.question(
            self, "취소(되돌리기)",
            "병합을 취소하고 pull 전 상태로 돌아갑니다. 여기서 고른 내용은 사라집니다. 계속할까요?")
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            S.abort_sync(self.work)
        except G.GitError as e:
            warn(self, "되돌리기 실패", str(e))
            return
        self.aborted = True
        self.reject()

    def reject(self) -> None:  # 마무리하는 중에는 닫지 않는다. 닫으면 결과를 알릴 곳이 없다
        if not self._busy and (self.aborted or self._leave_drafts()):
            super().reject()


class SyncDialog(QDialog):
    """일괄 작업: 실행할 때마다 관리 대상을 다시 읽어 고른 작업(동기화·pull·커밋·push)을 한다.

    대상은 할 일 있는 저장소, 모든 저장소, 그룹, 체크한 저장소 중에서 고른다.

    checks 는 창을 열기 전에 원격까지 확인한 결과다. 있으면 최신(clean)이 아닌 저장소만 고르는 대상을
    기본으로 두어, 최신인 저장소는 원격 확인(fetch)도 다시 하지 않는다. 건너뛸(skip)·확인 실패(unknown)
    저장소는 최신인지 모르거나 결과 줄에 까닭이 나와야 하므로 함께 넣는다.
    fresh_until(time.monotonic 기준)이 지나면 확인 결과를 믿지 않고 예전처럼 대상 전체를 확인하며 한다.
    """

    def __init__(self, parent, config: R.Config, checked: list[Path], checks: list[S.Check] | None = None,
                 fresh_until: float = 0.0):
        super().__init__(parent)
        self.config, self.checked = config, checked
        self.todo = [c.path for c in checks or [] if c.state != "clean"]
        self.fresh_until = fresh_until
        self._stop = threading.Event()
        self._rows: dict[Path, QTreeWidgetItem] = {}
        self._results: dict[Path, S.SyncResult] = {}
        self._running = False
        self.setWindowTitle("일괄 작업")
        self.resize(900, 600)
        self._action = "sync"

        self.action = QComboBox()
        for key, (text, _needs_message) in S.ACTIONS.items():
            self.action.addItem(text, key)
        self.action.currentIndexChanged.connect(self._action_changed)
        self.message = QLineEdit(S.new_commit_message(), placeholderText="비워 두면 Claude Code 가 저장소마다 씀")
        self.all_radio = QRadioButton("모든 저장소")
        self.checked_radio = QRadioButton(f"체크한 저장소 ({len(checked)}개)")
        self.checked_radio.setEnabled(bool(checked))
        self.group_radio = QRadioButton("그룹")
        self.group = QComboBox()
        self.group.addItems([g.name for g in config.groups])
        self.group.currentIndexChanged.connect(lambda _i: self.group_radio.setChecked(True))
        for w in (self.group_radio, self.group):
            w.setEnabled(bool(config.groups))
            w.setToolTip("고른 그룹에 든 저장소만 합니다. 그룹은 「관리 대상」에서 만듭니다.")
        pending = sum(c.state == "pending" for c in checks or [])
        others = len(self.todo) - pending
        self.todo_radio = QRadioButton(f"할 일 있는 저장소 ({pending}개"
                                       + (f", 건너뜀·확인 실패 {others}개 포함)" if others else ")"))
        self.todo_radio.setToolTip("창을 열기 전에 확인한 결과로 최신이 아닌 저장소만 합니다. 최신인 저장소는 원격 확인도 하지 않습니다.")
        self.todo_radio.setVisible(bool(self.todo))
        (self.todo_radio if self.todo else self.checked_radio if checked else self.all_radio).setChecked(True)
        self.start_btn = button("시작", self._start, "primary")
        self.stop_btn = button("중지", self._request_stop)
        self.stop_btn.setEnabled(False)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("작업", self.action)
        form.addRow("커밋 메시지", self.message)
        target = QHBoxLayout()
        target.addWidget(self.todo_radio)
        target.addWidget(self.all_radio)
        target.addWidget(self.group_radio)
        target.addWidget(self.group)
        target.addWidget(self.checked_radio)
        target.addStretch()
        target.addWidget(self.start_btn)
        target.addWidget(self.stop_btn)
        form.addRow("대상", target)

        self.task = Task("일괄 작업")
        self.summary = label(self._HINTS["sync"], "muted")
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["저장소", "결과", "내용"])
        self.tree.setRootIsDecorated(False)
        self.tree.setColumnWidth(0, 240)
        self.tree.setColumnWidth(1, 100)
        self.tree.setItemDelegateForColumn(1, BadgeDelegate(self.tree))
        self.tree.currentItemChanged.connect(lambda *_: self._sync_buttons())
        self.tree.itemDoubleClicked.connect(lambda *_: self._resolve())
        self.resolve_btn = button("고른 저장소의 충돌 해결…", self._resolve, "primary")
        self.resolve_btn.setEnabled(False)
        close_btn = button("닫기", self.close)
        bottom = QHBoxLayout()
        bottom.addWidget(self.resolve_btn)
        bottom.addStretch()
        bottom.addWidget(close_btn)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        lay.addLayout(form)
        lay.addWidget(self.summary)
        lay.addWidget(self.tree, 1)
        lay.addLayout(bottom)
        lay.addWidget(TransferBar(self))

    _HINTS = {
        "sync": "저장소마다 pull → 커밋 → push 순서로 진행합니다(서로 상관없는 저장소는 동시에). 충돌은 환경설정의 자동 처리 수준 밖이면 멈춥니다.",
        "pull": "원격 변경만 받습니다. 커밋하지 않은 변경은 건드리지 않고, 충돌은 환경설정의 자동 처리 수준 밖이면 멈춥니다.",
        "commit": "저장소마다 변경을 모두 커밋합니다. pull 과 push 는 하지 않습니다.",
        "push": "이미 만든 커밋만 올립니다. 커밋하지 않은 변경은 건드리지 않습니다.",
        "commit_push": "저장소마다 변경을 모두 커밋한 뒤 push 합니다. pull 은 하지 않습니다.",
    }

    def _action_changed(self) -> None:
        key = self.action.currentData()
        self.message.setEnabled(S.ACTIONS[key][1])
        self.summary.setText(self._HINTS[key])

    def _start(self) -> None:
        action = self._action = self.action.currentData()
        message = self.message.text().strip()
        if S.ACTIONS[action][1] and not message and not claude.enabled():
            warn(self, "일괄 작업", "커밋 메시지를 입력하세요.")
            return
        config = self.config
        if self.todo_radio.isChecked() and time.monotonic() >= self.fresh_until:
            # 확인한 지 오래되어 최신이던 저장소에도 원격 변경이 생겼을 수 있다. 확인했던 범위 전체로 되돌린다
            self.todo_radio.setEnabled(False)
            self.todo_radio.setToolTip("확인한 지 오래되어 쓸 수 없습니다. 창을 다시 열면 새로 확인합니다.")
            (self.checked_radio if self.checked else self.all_radio).setChecked(True)
        only = (set(self.todo) if self.todo_radio.isChecked()
                else set(self.checked) if self.checked_radio.isChecked() else None)
        groups = [self.group.currentText()] if self.group_radio.isChecked() else None
        stop = self._stop
        stop.clear()
        self._rows.clear()
        self._results.clear()
        self.tree.clear()
        self._total = 0
        self.task.update()  # 훑는 동안은 개수를 모른다
        self._set_running(True)

        def work(progress):
            repos = config.targets(groups)  # 실행마다 새로 읽는다
            if only is not None:
                repos = [r for r in repos if r in only]
            progress(("total", len(repos)))
            run_many(repos, lambda repo: S.run_action(repo, action, message),
                     lambda repo: progress(("start", repo)), lambda r: progress(("result", r)), stop)

        run_async(work, lambda _r: self._done(), lambda msg: self._done(msg), self._progress, target=list(config.repos))

    def _set_running(self, running: bool) -> None:
        self._running = running
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.action.setEnabled(not running)
        self.message.setEnabled(not running and S.ACTIONS[self.action.currentData()][1])
        self._sync_buttons()

    def _request_stop(self) -> None:
        self._stop.set()
        self.stop_btn.setEnabled(False)
        self.summary.setText("새 저장소는 시작하지 않고 하던 저장소들까지만 마치고 멈춥니다…")

    def _progress(self, event) -> None:
        kind, value = event
        if kind == "total":
            self._total = value
        elif kind == "start":
            item = QTreeWidgetItem([value.name, "진행 중…", ""])
            item.setData(0, _DATA, value)
            item.setData(1, BADGES, [("진행 중…", BLUE)])
            self._rows[value] = item
            self.tree.addTopLevelItem(item)
            self.tree.scrollToItem(item)
            self.task.update(len(self._results), self._total, value.name)
        else:
            self._set_result(value)
            self.task.update(len(self._results), self._total)

    def _set_result(self, result: S.SyncResult) -> None:
        self._results[result.path] = result
        item = self._rows[result.path]
        item.setText(1, result.outcome.value)
        item.setText(2, result.detail)
        item.setToolTip(2, plain(result.detail))
        item.setData(1, BADGES, [(result.outcome.value, _OUTCOME_COLOR[result.outcome])])
        self._summarize()

    def _summarize(self, prefix: str = "") -> None:
        counts = {o: sum(r.outcome is o for r in self._results.values()) for o in Outcome}
        self.summary.setText(prefix + " · ".join(f"{o.value} {counts[o]}" for o in Outcome))

    def _done(self, error: str | None = None) -> None:
        self._set_running(False)
        self.task.end()
        if error:
            warn(self, "일괄 작업", error)
        stopped = self._stop.is_set()
        self._summarize(("중지함 — " if stopped else "끝 — ") + f"저장소 {len(self._results)}개: ")

    def _selected_conflict(self) -> Path | None:
        item = self.tree.currentItem()
        repo = item.data(0, _DATA) if item else None
        result = self._results.get(repo)
        return repo if result and result.outcome is Outcome.CONFLICT else None

    def _sync_buttons(self) -> None:
        self.resolve_btn.setEnabled(not self._running and self._selected_conflict() is not None)

    def _resolve(self) -> None:
        repo = self._selected_conflict()
        if repo is None or self._running:
            return
        # pull 만 한 경우에는 병합까지만 마무리하고, 동기화였으면 커밋·push 까지 잇는다
        full = self._action == "sync"
        dialog = ConflictDialog(self, repo, self.message.text().strip() if full else None, push=full)
        dialog.exec()
        if dialog.aborted:
            self._set_result(S.SyncResult(repo, Outcome.SKIPPED, "충돌 해결을 취소하고 pull 전 상태로 되돌림"))
        elif dialog.result:
            self._set_result(dialog.result)
        self._sync_buttons()

    def closeEvent(self, event) -> None:
        if self._running:
            warn(self, "일괄 작업", "작업이 진행 중입니다. 「중지」를 누르고 끝난 뒤 닫으세요.")
            event.ignore()
        else:
            super().closeEvent(event)

    def reject(self) -> None:  # Esc 로도 진행 중에는 닫지 않는다
        if not self._running:
            super().reject()


class CreateDialog(QDialog):
    """홈 폴더에 새 저장소를 만들고, 원하면 GitHub 저장소도 만든다."""

    def __init__(self, parent, home: Path, gh_state: tuple[bool, str] | None):
        super().__init__(parent)
        self.home = home
        self.created: Path | None = None
        self._busy = False
        self.setWindowTitle("새 저장소")
        self.setMinimumWidth(520)

        self.name = QLineEdit(placeholderText="폴더 이름")
        self.description = QLineEdit(placeholderText="README 와 GitHub 저장소 설명에 들어갑니다 (비워도 됨)")
        self.readme = QCheckBox("README.md 만들기")
        self.gitignore = QCheckBox(".gitignore 만들기")
        self.readme.setChecked(True)
        self.gitignore.setChecked(True)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("이름", self.name)
        form.addRow("설명", self.description)
        form.addRow("", self.readme)
        form.addRow("", self.gitignore)

        self.github = QGroupBox("GitHub 저장소도 함께 만들기")
        self.github.setCheckable(True)
        self.github.setChecked(False)
        self.gh_name = QLineEdit(placeholderText="비우면 폴더 이름과 같게 만듭니다")
        self.private = QRadioButton("비공개")
        self.public = QRadioButton("공개")
        self.private.setChecked(True)
        visibility = QHBoxLayout()
        visibility.addWidget(self.private)
        visibility.addWidget(self.public)
        visibility.addStretch()
        gh_form = QFormLayout(self.github)
        gh_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        gh_form.addRow("GitHub 이름", self.gh_name)
        gh_form.addRow("공개 범위", visibility)
        gh_form.addRow("", QLabel("만든 뒤 origin 으로 연결하고 첫 push 까지 합니다."))
        self.notice = label(name="notice")
        self.notice.setWordWrap(True)
        ok, why = gh_state or (False, "gh CLI 상태를 확인하는 중입니다. 잠시 뒤 다시 열어 주세요.")
        self.github.setEnabled(ok)
        self.notice.setText(why)
        self.notice.setVisible(not ok)

        self.status = label(f"만들 위치: {home}", "muted")
        self.create_btn = button("만들기", self._create, "primary")
        self.close_btn = button("닫기", self.reject)
        bottom = QHBoxLayout()
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.close_btn)
        bottom.addWidget(self.create_btn)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        lay.addLayout(form)
        lay.addWidget(self.github)
        lay.addWidget(self.notice)
        lay.addLayout(bottom)
        lay.addWidget(TransferBar(self))

    def _create(self) -> None:
        home, name = self.home, self.name.text()
        readme, gitignore = self.readme.isChecked(), self.gitignore.isChecked()
        description = self.description.text()
        on_github = self.github.isEnabled() and self.github.isChecked()
        gh_name, private = self.gh_name.text().strip() or name.strip(), self.private.isChecked()

        def work():
            path, committed = C.create_local(home, name, readme, gitignore, description)
            if not on_github:
                return path, "", ""
            try:
                return path, GH.create_remote(path, gh_name, description, private, push=committed), ""
            except GH.GitHubError as e:
                return path, "", str(e)

        self._set_busy(True)
        self.status.setText("만드는 중…")
        run_async(work, self._created, self._failed, target=home / name.strip())

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.create_btn.setEnabled(not busy)
        self.close_btn.setEnabled(not busy)

    def reject(self) -> None:  # 만드는 도중에는 닫지 않는다. 닫으면 만든 저장소가 등록되지 않는다
        if not self._busy:
            super().reject()

    def _created(self, value) -> None:
        path, url, gh_error = value
        self.created = path
        if gh_error:
            warn(self, "새 저장소", f"폴더와 git 저장소는 만들었지만 GitHub 저장소를 만들지 못했습니다.\n\n{gh_error}")
        elif url:
            QMessageBox.information(self, "새 저장소", f"저장소를 만들고 GitHub 에 올렸습니다.\n{url}")
        self.accept()

    def _failed(self, message: str) -> None:
        self._set_busy(False)
        self.status.setText(f"만들 위치: {self.home}")
        warn(self, "새 저장소", message)


class SshDialog(QDialog):
    """SSH 키(인증서): 사용할 키 지정, 새 키 만들기, 공개 키 복사·GitHub 등록."""

    def __init__(self, parent, gh_state: tuple[bool, str] | None):
        super().__init__(parent)
        self.setWindowTitle("SSH 키(인증서)")
        self.setMinimumWidth(680)
        self.gh_ok = bool(gh_state and gh_state[0])

        self.current = label(name="chip")
        self.current.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        choose_btn = button("다른 키 파일 지정…", self._choose)
        self.default_btn = button("시스템 기본값으로", lambda: self._activate(None))
        row = QHBoxLayout()
        row.addWidget(choose_btn)
        row.addWidget(self.default_btn)
        row.addStretch()

        self.public = TextView()
        self.public.setLineWrapMode(TextView.LineWrapMode.WidgetWidth)
        self.public.setFixedHeight(86)
        self.copy_btn = button("공개 키 복사", self._copy)
        self.register_btn = button("GitHub 에 등록", self._register)
        self.test_btn = button("GitHub 연결 확인", self._test)
        keys = QHBoxLayout()
        for b in (self.copy_btn, self.register_btn, self.test_btn):
            keys.addWidget(b)
        keys.addStretch()
        self.status = label(name="muted")
        self.status.setWordWrap(True)

        box = QGroupBox("새 키 만들기 (ed25519)")
        self.new_path = QLineEdit(str(SSH.default_new_key_path()))
        self.comment = QLineEdit(f"{S.machine_name()}")
        self.passphrase = QLineEdit(placeholderText="비워 두면 암호 없는 키")
        self.passphrase.setEchoMode(QLineEdit.EchoMode.Password)
        self.use_new = QCheckBox("만든 뒤 이 키를 사용")
        self.use_new.setChecked(True)
        self.create_btn = button("키 만들기", self._generate, "primary")
        form = QFormLayout(box)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("저장할 경로", self.new_path)
        form.addRow("설명", self.comment)
        form.addRow("암호", self.passphrase)
        form.addRow("", label("암호를 건 키는 ssh-agent 에 등록해 두어야 이 프로그램에서 쓸 수 있습니다.", "muted"))
        make = QHBoxLayout()
        make.addWidget(self.use_new)
        make.addStretch()
        make.addWidget(self.create_btn)
        form.addRow("", make)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)
        lay.addWidget(label("git 이 사용할 키", "section"))
        lay.addWidget(self.current)
        lay.addLayout(row)
        per_repo = label("저장소마다 다른 키를 쓰려면 저장소를 오른쪽 클릭해 「이 저장소의 SSH 키 지정…」을 고르세요. "
                         "저장소에 지정한 키가 여기서 고른 키보다 먼저 쓰입니다.", "muted")
        per_repo.setWordWrap(True)
        lay.addWidget(per_repo)
        lay.addWidget(label("공개 키", "section"))
        lay.addWidget(self.public)
        lay.addLayout(keys)
        lay.addWidget(self.status)
        lay.addWidget(box)
        close = QHBoxLayout()
        close.addStretch()
        close.addWidget(button("닫기", self.accept))
        lay.addLayout(close)
        lay.addWidget(TransferBar(self))
        self._refresh()

    def _refresh(self) -> None:
        key = G.SSH_KEY
        self.current.setText(str(key) if key else "시스템 기본값 (ssh 설정과 ssh-agent 를 따름)")
        self.default_btn.setEnabled(key is not None)
        text = ""
        if key:
            try:
                text = SSH.public_key(key)
            except SSH.SshError as e:
                self.status.setText(str(e))
        self.public.setPlainText(text)
        self.copy_btn.setEnabled(bool(text))
        self.register_btn.setEnabled(bool(text) and self.gh_ok)
        self.register_btn.setToolTip("" if self.gh_ok else "gh CLI 를 쓸 수 없어 등록할 수 없습니다. 공개 키를 복사해 GitHub 설정에 직접 붙여 넣으세요.")

    def _activate(self, path) -> bool:
        try:
            SSH.activate(path)
        except (SSH.SshError, SettingsError) as e:
            warn(self, "SSH 키", str(e))
            return False
        self.status.setText("이제부터 이 프로그램의 pull·push 는 이 키를 씁니다." if path
                            else "시스템 기본값을 씁니다.")
        self._refresh()
        return True

    def _choose(self) -> None:
        start = SSH.ssh_dir() if SSH.ssh_dir().is_dir() else Path.home()
        chosen, _ = QFileDialog.getOpenFileName(self, "SSH 개인 키 파일 선택", str(start))
        if chosen:
            self._activate(chosen)

    def _copy(self) -> None:
        QGuiApplication.clipboard().setText(self.public.toPlainText())
        self.status.setText("공개 키를 복사했습니다. GitHub → Settings → SSH and GPG keys 에 붙여 넣을 수 있습니다.")

    def _generate(self) -> None:
        path, comment, passphrase = self.new_path.text().strip(), self.comment.text().strip(), self.passphrase.text()
        use = self.use_new.isChecked()
        if not path:
            warn(self, "SSH 키", "저장할 경로를 입력하세요.")
            return
        try:
            SSH.generate(path, comment, passphrase)
        except SSH.SshError as e:
            warn(self, "SSH 키", str(e))
            return
        self.passphrase.clear()
        self.new_path.setText(str(SSH.default_new_key_path()))
        if use and self._activate(Path(path).expanduser()):
            self.status.setText(f"키를 만들어 사용하도록 지정했습니다: {path}\nGitHub 에 공개 키를 등록해야 쓸 수 있습니다.")
        else:
            self.status.setText(f"키를 만들었습니다: {path}")

    def _busy(self, text: str) -> None:
        self.status.setText(text)
        self.register_btn.setEnabled(False)
        self.test_btn.setEnabled(False)

    def _done(self, text: str) -> None:
        self.test_btn.setEnabled(True)
        self._refresh()
        self.status.setText(text)

    def _register(self) -> None:
        key = G.SSH_KEY
        pub = Path(f"{key}.pub")
        if not pub.is_file():
            warn(self, "SSH 키", "공개 키 파일(.pub)이 없어 등록할 수 없습니다. 공개 키를 복사해 직접 등록하세요.")
            return
        title = f"Hossam Repo Sync ({S.machine_name()})"
        self._busy("GitHub 에 등록하는 중…")
        run_async(lambda: GH.add_ssh_key(pub, title),
                  lambda _r: self._done("GitHub 계정에 공개 키를 등록했습니다."),
                  lambda msg: self._done(f"등록 실패: {msg}"))

    def _test(self) -> None:
        key = G.SSH_KEY
        self._busy("GitHub 에 연결해 보는 중…")
        run_async(lambda: SSH.test_github(key),
                  lambda r: self._done(("연결 성공: " if r[0] else "연결 실패: ") + r[1]),
                  lambda msg: self._done(f"연결 실패: {msg}"))


class CloneDialog(QDialog):
    """원격 저장소를 홈 폴더 안으로 받는다. 표에서 여러 개를 체크해 한 번에 받을 수도 있다."""

    _COLS = ["저장소", "공개", "상태", "설명"]

    def __init__(self, parent, home: Path, gh_state: tuple[bool, str] | None):
        super().__init__(parent)
        self.home = home
        self.cloned: list[Path] = []
        self._repos: list[GH.RemoteRepo] = []
        self._checked: set[str] = set()  # 체크한 저장소 주소. 찾기로 목록을 걸러도 유지한다
        self._state: dict[str, str] = {}  # 주소 → 받는 중 / 받음 / 실패 이유
        self._busy = False
        self._filling = False
        self.task = Task("클론")
        self.setWindowTitle("저장소 클론")
        self.resize(860, 620)

        self.url = QLineEdit(placeholderText="git@github.com:owner/repo.git 또는 https://…")
        self.url.textChanged.connect(self._url_changed)
        self.name = QLineEdit()
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("저장소 주소", self.url)
        form.addRow("폴더 이름", self.name)

        self.filter = QLineEdit(placeholderText="이름으로 찾기")
        self.filter.textChanged.connect(self._fill)
        self.check_all = QCheckBox("보이는 것 모두 체크")
        self.check_all.toggled.connect(self._toggle_all)
        tools = QHBoxLayout()
        tools.addWidget(self.filter, 1)
        tools.addWidget(self.check_all)

        self.repos = QTreeWidget()
        self.repos.setHeaderLabels(self._COLS)
        self.repos.setRootIsDecorated(False)
        self.repos.setAlternatingRowColors(True)
        self.repos.setColumnWidth(0, 260)
        self.repos.setColumnWidth(1, 70)
        self.repos.setColumnWidth(2, 110)
        self.repos.currentItemChanged.connect(self._picked)
        self.repos.itemChanged.connect(self._item_changed)
        self.repos.itemDoubleClicked.connect(lambda *_: self._clone())
        self.notice = label(name="muted")
        self.notice.setWordWrap(True)

        self.status = label(f"받을 위치: {home}", "muted")
        self.clone_btn = button("클론", self._clone, "primary")
        self.clone_btn.setMinimumWidth(150)  # 「체크한 N개 클론」으로 글자가 길어져도 잘리지 않게
        self.close_btn = button("닫기", self.reject)
        bottom = QHBoxLayout()
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.close_btn)
        bottom.addWidget(self.clone_btn)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)
        lay.addLayout(form)
        lay.addWidget(label("내 GitHub 저장소 (한 줄을 고르면 주소가 채워지고, 여러 개를 체크하면 한 번에 받습니다)",
                            "section"))
        lay.addLayout(tools)
        lay.addWidget(self.repos, 1)
        lay.addWidget(self.notice)
        lay.addLayout(bottom)
        lay.addWidget(TransferBar(self))

        ok, why = gh_state or (False, "gh CLI 상태를 확인하는 중입니다. 주소를 직접 입력해 받을 수 있습니다.")
        if ok:
            self.notice.setText("목록을 읽는 중…")
            run_async(GH.list_repos, self._listed, lambda msg: self.notice.setText(f"목록을 읽지 못했습니다: {msg}"))
        else:
            self.notice.setText(why + " 주소를 직접 입력하면 받을 수 있습니다." if gh_state else why)
            for w in (self.filter, self.check_all, self.repos):
                w.setEnabled(False)

    def _listed(self, repos: list[GH.RemoteRepo]) -> None:
        self._repos = repos
        self.notice.setText(f"저장소 {len(repos)}개")
        self._fill()

    def _existing(self) -> set[str]:
        return {p.name.lower() for p in self.home.iterdir()} if self.home.is_dir() else set()

    def _fill(self) -> None:
        word = self.filter.text().strip().lower()
        here = self._existing()
        self._filling = True
        self.repos.clear()
        for r in self._repos:
            if word and word not in r.name.lower():
                continue
            exists = C.name_from_url(r.url).lower() in here
            state = self._state.get(r.url) or ("이미 있음" if exists else "")
            item = QTreeWidgetItem([r.name, "비공개" if r.private else "공개", state, r.description])
            item.setData(0, _DATA, r.url)
            item.setToolTip(3, plain(r.description))
            if r.description:
                item.setToolTip(0, plain(r.description))
            if exists:  # 같은 이름의 폴더가 있으면 받을 수 없으므로 체크하지 못하게 한다
                self._checked.discard(r.url)
                item.setCheckState(0, Qt.CheckState.Unchecked)  # 다른 줄과 줄이 맞게 빈 칸은 보인다
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable & ~Qt.ItemFlag.ItemIsEnabled)
                for col in range(len(self._COLS)):
                    item.setForeground(col, QBrush(GRAY))
            else:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(0, Qt.CheckState.Checked if r.url in self._checked else Qt.CheckState.Unchecked)
                if state.startswith("실패"):
                    item.setForeground(2, QBrush(RED))
            self.repos.addTopLevelItem(item)
        self._filling = False
        self._sync_controls()

    def _rows(self) -> list[QTreeWidgetItem]:
        return [self.repos.topLevelItem(i) for i in range(self.repos.topLevelItemCount())]

    def _checkable(self) -> list[QTreeWidgetItem]:
        return [it for it in self._rows() if it.flags() & Qt.ItemFlag.ItemIsUserCheckable]

    def _item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._filling or col != 0:
            return
        url = item.data(0, _DATA)
        if item.checkState(0) == Qt.CheckState.Checked:
            self._checked.add(url)
        else:
            self._checked.discard(url)
        self._sync_controls()

    def _toggle_all(self, on: bool) -> None:
        if self._filling:
            return
        state = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
        for item in self._checkable():
            item.setCheckState(0, state)  # itemChanged 가 self._checked 를 맞춘다

    def _sync_controls(self) -> None:
        """체크 수에 따라 클론 버튼 글자와 주소 칸 쓰임새를 바꾼다."""
        n = len(self._checked)
        self.clone_btn.setText(f"체크한 {n}개 클론" if n else "클론")
        self.url.setEnabled(not n and not self._busy)
        self.name.setEnabled(not n and not self._busy)
        rows = self._checkable()
        self._filling = True
        self.check_all.setChecked(bool(rows) and all(it.checkState(0) == Qt.CheckState.Checked for it in rows))
        self._filling = False

    def _picked(self, item, _prev) -> None:
        if item is not None and not self._checked:
            self.url.setText(item.data(0, _DATA))

    def _url_changed(self, text: str) -> None:
        self.name.setPlaceholderText(C.name_from_url(text) or "비우면 저장소 이름과 같게")

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        if not busy:
            self.task.end()
        self.clone_btn.setEnabled(not busy)
        self.close_btn.setEnabled(not busy)
        for w in (self.filter, self.check_all, self.repos):
            w.setEnabled(not busy and bool(self._repos))
        self._sync_controls()

    def _clone(self) -> None:
        if self._busy:
            return
        if self._checked:
            self._clone_many([r.url for r in self._repos if r.url in self._checked])
            return
        home, url, name = self.home, self.url.text(), self.name.text()
        self._set_busy(True)
        self.status.setText("받는 중… 저장소가 크면 오래 걸립니다.")
        run_async(lambda: C.clone_repo(home, url, name), self._cloned, self._failed,
                  target=home / (name.strip() or C.name_from_url(url)))

    def _cloned(self, path: Path) -> None:
        self.cloned.append(path)
        self._busy = False
        self.accept()

    def _failed(self, message: str) -> None:
        self._set_busy(False)
        self.status.setText(f"받을 위치: {self.home}")
        warn(self, "저장소 클론", message)

    def _clone_many(self, urls: list[str]) -> None:
        """체크한 저장소를 차례로 받는다. 하나가 실패해도 나머지는 계속 받는다."""
        home = self.home
        self._set_busy(True)

        def work(progress):
            done: list[tuple[str, Path | None, str]] = []
            for i, url in enumerate(urls, 1):
                progress((i, url, "받는 중…"))
                try:
                    done.append((url, C.clone_repo(home, url), ""))
                except Exception as e:  # noqa: BLE001 - 실패 이유를 그대로 보여 준다
                    done.append((url, None, str(e)))
                progress((i, url, "받음" if done[-1][1] else "실패"))
            return done

        def step(info) -> None:
            i, url, state = info
            self._state[url] = state
            self.status.setText(f"받는 중 ({i}/{len(urls)}): {C.name_from_url(url)}")
            self.task.update(i - (state == "받는 중…"), len(urls), C.name_from_url(url))
            self._fill()

        run_async(work, self._many_done, self._failed, step,
                  target=[home / C.name_from_url(u) for u in urls])

    def _many_done(self, done: list[tuple[str, Path | None, str]]) -> None:
        failed = []
        for url, path, why in done:
            if path is not None:
                self.cloned.append(path)
                self._checked.discard(url)
                self._state[url] = "받음"
            else:
                self._state[url] = "실패"
                failed.append(f"{C.name_from_url(url)}: {why}")
        self._set_busy(False)
        self._fill()
        if not failed:
            self.accept()
            return
        self.status.setText(f"{len(done) - len(failed)}개 받음, {len(failed)}개 실패")
        warn(self, "저장소 클론", "받지 못한 저장소가 있습니다.\n\n" + "\n".join(failed))

    def reject(self) -> None:  # 받는 도중에는 닫지 않는다
        if not self._busy:
            super().reject()


class JournalDialog(QDialog):
    """작업 기록: 일괄 작업·저장소별 작업·정기작업의 결과를 다시 본다."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("작업 기록")
        self.resize(1000, 620)
        self.only_problems = QCheckBox("실패·충돌·건너뜀만 보기")
        self.only_problems.toggled.connect(lambda _on: self._fill())
        self.count = label(name="muted")
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["시각", "저장소", "작업", "결과", "내용"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        for col, width in enumerate([150, 200, 210, 90]):
            self.tree.setColumnWidth(col, width)
        self.tree.setItemDelegateForColumn(3, BadgeDelegate(self.tree))
        top = QHBoxLayout()
        top.addWidget(self.only_problems)
        top.addStretch()
        top.addWidget(self.count)
        bottom = QHBoxLayout()
        bottom.addWidget(button("기록 지우기…", self._ask_clear))
        bottom.addStretch()
        bottom.addWidget(button("닫기", self.accept))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.addLayout(top)
        lay.addWidget(self.tree, 1)
        lay.addLayout(bottom)
        lay.addWidget(TransferBar(self))
        self._fill()

    def _fill(self) -> None:
        self.tree.clear()
        colors = {o.value: c for o, c in _OUTCOME_COLOR.items()}
        entries = journal.load()
        if self.only_problems.isChecked():
            entries = [e for e in entries if e.outcome != Outcome.SUCCESS.value]
        for e in entries:
            name = Path(e.repo).name
            action = f"{e.action} (정기)" if e.auto else e.action
            item = QTreeWidgetItem([e.time, name, action, e.outcome, e.detail])
            item.setData(3, BADGES, [(e.outcome, colors.get(e.outcome, GRAY))])
            item.setToolTip(1, plain(e.repo))
            item.setToolTip(4, plain(e.detail))
            self.tree.addTopLevelItem(item)
        self.count.setText(f"{len(entries)}건 · 이 컴퓨터에서 한 작업만 기록됩니다")

    def _ask_clear(self) -> None:
        if QMessageBox.question(self, "기록 지우기", "작업 기록을 모두 지웁니다. 되살릴 수 없습니다."
                                ) == QMessageBox.StandardButton.Yes:
            journal.clear()
            self._fill()


class SettingsDialog(QDialog):
    """환경설정: 자동 시작·트레이, 자동 새로 고침, 정기작업, 충돌 자동 처리, 커밋 메시지, 업데이트."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("환경설정")
        self.resize(680, 620)  # 항목이 창보다 길면 스크롤한다. 작은 화면에서도 창이 화면을 넘지 않는다
        a = schedule.load()
        self._autostart = autostart.is_enabled()
        self.autostart = QCheckBox("컴퓨터를 켜면(로그인하면) 자동으로 시작하기")
        self.autostart.setChecked(self._autostart)
        self.tray = QCheckBox("트레이 아이콘에 항상 띄워 두기 (창을 닫아도 계속 실행)")
        self.tray.setChecked(a.tray)
        self.focus = QCheckBox("창이 다시 앞으로 올 때 저장소 상태를 다시 읽기")
        self.focus.setChecked(a.refresh_on_focus)
        self.remote = QCheckBox("일정 간격마다 원격도 확인하기 (fetch)")
        self.remote.setChecked(a.remote_minutes > 0)
        self.remote_minutes = self._minutes(a.remote_minutes or schedule.Automation().remote_minutes)
        self.mode = self._combo(schedule.SYNC_MODES, a.sync_mode)
        self.sync_minutes = self._minutes(a.sync_minutes)
        self.sync_time = QTimeEdit(QTime.fromString(a.sync_time, "HH:mm"))
        self.sync_time.setDisplayFormat("HH:mm")
        self.on_start = QCheckBox("프로그램을 시작할 때 실행")
        self.on_start.setChecked(a.sync_on_start)
        self.on_quit = QCheckBox("프로그램을 종료할 때 실행")
        self.on_quit.setChecked(a.sync_on_quit)
        self.conflict = self._combo(schedule.CONFLICT_LEVELS, a.conflict_auto)
        self.prefer = self._combo(schedule.CONFLICT_SIDES, a.conflict_prefer)
        self.update_check = QCheckBox("시작할 때 업데이트 확인")
        self.update_check.setChecked(a.update_check)
        found = claude.find()  # 설치되어 있지 않으면 켤 수 없다
        self.claude_message = QCheckBox("Claude Code로 커밋 메시지 쓰기")
        self.claude_message.setChecked(a.claude_message and found is not None)
        self.claude_message.setEnabled(found is not None)
        self.remote.toggled.connect(lambda *_: self._sync_enabled())
        for w in (self.mode, self.conflict):
            w.currentIndexChanged.connect(lambda *_: self._sync_enabled())

        general = QGroupBox("일반")
        gl = QFormLayout(general)
        gl.addRow(self.autostart)
        gl.addRow(self.tray)
        gl.addRow(self._note("자동으로 시작할 때는 창을 띄우지 않고 트레이 아이콘만 둡니다. "
                             "트레이 아이콘의 메뉴에서 창을 열거나 프로그램을 끝냅니다."))
        refresh = QGroupBox("자동 새로 고침")
        rl = QFormLayout(refresh)
        rl.addRow(self.focus)
        rl.addRow(self.remote, self.remote_minutes)
        sync = QGroupBox("정기작업")
        sl = QFormLayout(sync)
        sl.addRow("반복 실행", self.mode)
        sl.addRow("간격", self.sync_minutes)
        sl.addRow("시각", self.sync_time)
        sl.addRow(self.on_start)
        sl.addRow(self.on_quit)
        sl.addRow(self._note("모든 저장소를 pull → 커밋 → push 합니다. 커밋 메시지는 자동으로 붙습니다. "
                             "반복 실행은 프로그램이 켜져 있을 때만 동작하고, 충돌·실패가 있으면 알려 줍니다. "
                             "시작·종료할 때는 실행할지 먼저 묻고, 하는 도중에 중단할 수 있습니다. "
                             "결과는 「작업 기록」에 남습니다. 그룹만 따로 자동 동기화하려면 「관리 대상」의 그룹 탭에서 정합니다."))
        conflict = QGroupBox("충돌 자동 처리")
        cl = QFormLayout(conflict)
        cl.addRow("수준", self.conflict)
        cl.addRow("우선할 쪽", self.prefer)
        cl.addRow(self._note("pull·동기화·정기작업에서 난 충돌에 적용합니다. 서로 겹치지 않는 변경은 수준과 상관없이 "
                             "양쪽 것이 모두 들어갑니다. 2단계부터는 겹친 부분을 「우선할 쪽」 것으로 정하므로 "
                             "반대쪽 변경이 결과에서 빠집니다(커밋 기록에는 남습니다). "
                             "수준 밖의 충돌은 지금처럼 멈추고 직접 고르게 합니다."))
        commit = QGroupBox("커밋 메시지")
        ml = QFormLayout(commit)
        ml.addRow(self.claude_message)
        ml.addRow(self._note(
            "메시지를 따로 주지 않은 커밋(창의 커밋·동기화, 정기작업, MCP·명령줄)에서 이 컴퓨터에 로그인한 "
            "Claude Code(claude -p)가 저장소의 최근 커밋 말투에 맞춰 메시지를 씁니다. API 키는 쓰지 않습니다. "
            + (f"찾은 claude: {found}. " if found else "지금은 Claude Code가 설치되어 있지 않아 켤 수 없습니다. ")
            + "Claude Code 를 찾지 못하거나 실패하거나 "
            f"{claude.TIMEOUT}초 안에 끝나지 않으면 기본 메시지(auto commit 날짜 시각)로 커밋합니다. "
            "비밀 파일로 보이는 파일의 내용은 보내지 않습니다."))
        update = QGroupBox("업데이트")
        ul = QFormLayout(update)
        check = QHBoxLayout()
        check.addWidget(self.update_check, 1)
        check.addWidget(button("지금 확인", lambda: parent.check_update(manual=True)))
        ul.addRow(check)
        ul.addRow(self._note(f"지금 버전은 {parent.version} 입니다. 새 버전이 나오면 창으로 알리고, "
                             "「지금 업데이트」를 누르면 받아서 바꾼 뒤 다시 엽니다."))
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(button("취소", self.reject))
        row.addWidget(button("저장", self._save, "primary"))
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 12, 0)
        bl.setSpacing(12)
        for box in (general, refresh, sync, conflict, commit, update):
            bl.addWidget(box)
        bl.addStretch()
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidget(body)
        # 스크롤 영역이 제 바탕색을 칠하지 않게 해 창의 바탕이 그대로 보이게 한다
        self.scroll.viewport().setAutoFillBackground(False)
        body.setAutoFillBackground(False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        lay.addWidget(self.scroll, 1)
        lay.addLayout(row)
        lay.addWidget(TransferBar(self))
        self._sync_enabled()

    @staticmethod
    def _minutes(value: int) -> QSpinBox:
        box = QSpinBox()
        box.setRange(1, 24 * 60)
        box.setSuffix(" 분")
        box.setValue(value)
        return box

    @staticmethod
    def _combo(choices: dict[str, str], current: str) -> QComboBox:
        box = QComboBox()
        for key, text in choices.items():
            box.addItem(text, key)
        box.setCurrentIndex(box.findData(current))
        return box

    @staticmethod
    def _note(text: str) -> QLabel:
        note = label(text, "muted")
        note.setWordWrap(True)
        return note

    def _sync_enabled(self) -> None:
        self.remote_minutes.setEnabled(self.remote.isChecked())
        self.sync_minutes.setEnabled(self.mode.currentData() == "interval")
        self.sync_time.setEnabled(self.mode.currentData() == "daily")
        self.prefer.setEnabled(self.conflict.currentData() in ("text", "all"))

    def value(self) -> schedule.Automation:
        return schedule.Automation(
            refresh_on_focus=self.focus.isChecked(),
            remote_minutes=self.remote_minutes.value() if self.remote.isChecked() else 0,
            sync_mode=self.mode.currentData(),
            sync_minutes=self.sync_minutes.value(),
            sync_time=self.sync_time.time().toString("HH:mm"),
            sync_on_start=self.on_start.isChecked(),
            sync_on_quit=self.on_quit.isChecked(),
            tray=self.tray.isChecked(),
            conflict_auto=self.conflict.currentData(),
            conflict_prefer=self.prefer.currentData(),
            update_check=self.update_check.isChecked(),
            claude_message=self.claude_message.isChecked())

    def _save(self) -> None:
        if self.autostart.isChecked() != self._autostart:
            try:
                autostart.set_enabled(self.autostart.isChecked())
            except OSError as e:
                warn(self, "자동 시작", f"자동 시작 설정을 바꾸지 못했습니다.\n{e}")
                return
        try:
            schedule.save(self.value())
        except SettingsError as e:
            warn(self, "환경설정", str(e))
            return
        self.accept()


class ManageDialog(QDialog):
    """관리 대상: 등록한 저장소, 그룹과 그룹별 자동 동기화.

    고친 내용은 self.config(사본)에만 두고, 「저장」을 누르면 부른 쪽이 apply_to 로 저장한다.
    등록을 풀거나 그룹을 지워도 폴더와 파일은 건드리지 않는다.
    """

    def __init__(self, parent, config: R.Config):
        super().__init__(parent)
        self._before = copy.deepcopy(config)
        self.config = copy.deepcopy(config)
        self._same_groups = list(zip(self._before.groups, self.config.groups))  # 이름을 바꿔도 짝을 알게
        self._filling = False
        self.setWindowTitle("관리 대상")
        self.resize(780, 600)

        tabs = QTabWidget()
        tabs.addTab(self._repo_tab(), "저장소")
        tabs.addTab(self._group_tab(), "그룹")
        tabs.currentChanged.connect(lambda _i: self._show_group())  # 「저장소」 탭에서 더하거나 뺀 것을 따른다

        row = QHBoxLayout()
        row.addWidget(self._note("심볼릭 링크로 가리킨 경로는 실제 경로로 저장하고, 같은 저장소는 목록에 한 번만 나옵니다."), 1)
        row.addWidget(button("취소", self.reject))
        row.addWidget(button("저장", self.accept, "primary"))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        lay.addWidget(tabs, 1)
        lay.addLayout(row)
        self._fill_repos()
        self._fill_groups()

    _note = staticmethod(SettingsDialog._note)

    def apply_to(self, saved: R.Config) -> None:
        """이 창에서 고친 것만 옮긴다. 창이 열린 동안 명령줄이나 AI 도구가 바꾼 것은 그대로 둔다."""
        R.apply_changes(saved, self._before, self.config, self._same_groups)

    # ------------------------------------------------------------ 등록한 저장소

    def _repo_tab(self) -> QWidget:
        self.repo_list = QListWidget()
        self.repo_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        buttons = QHBoxLayout()
        buttons.addWidget(button("저장소 추가…", self._add_repo))
        buttons.addWidget(button("목록에서 빼기", self._remove_repos))
        buttons.addStretch()
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.addWidget(self._note("관리할 git 저장소를 하나씩 등록합니다. 목록에서 빼도 폴더와 파일은 지우지 않습니다."))
        lay.addWidget(self.repo_list, 1)
        lay.addLayout(buttons)
        return tab

    def _fill_repos(self) -> None:
        self.repo_list.clear()
        for p in self.config.repos:
            item = QListWidgetItem(str(p) if p.exists() else f"{p}  (폴더 없음)")
            item.setData(_DATA, p)
            self.repo_list.addItem(item)

    def _add_repo(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "폴더 선택", str(Path.home()))
        if not chosen:
            return
        reason = self.config.register(Path(chosen))
        if reason:
            warn(self, "저장소 추가", f"{reason}\n{chosen}")
            return
        self._fill_repos()

    def _remove_repos(self) -> None:
        for item in self.repo_list.selectedItems():
            self.config.unregister(item.data(_DATA))
        self._fill_repos()

    # ------------------------------------------------------------ 그룹

    def _group_tab(self) -> QWidget:
        self.group_list = QListWidget()
        self.group_list.currentRowChanged.connect(lambda _row: self._show_group())
        left = QVBoxLayout()
        left.addWidget(self.group_list, 1)
        gbtn = QHBoxLayout()
        gbtn.addWidget(button("새 그룹", self._new_group))
        gbtn.addWidget(button("이름 바꾸기", self._rename_group))
        gbtn.addWidget(button("삭제", self._delete_group))
        left.addLayout(gbtn)

        self.members = QListWidget()
        self.members.itemChanged.connect(self._member_changed)
        self.mode = SettingsDialog._combo(schedule.SYNC_MODES, "off")
        self.minutes = SettingsDialog._minutes(60)
        self.at = QTimeEdit()
        self.at.setDisplayFormat("HH:mm")
        for signal in (self.mode.currentIndexChanged, self.minutes.valueChanged, self.at.timeChanged):
            signal.connect(lambda *_: self._schedule_changed())
        form = QFormLayout()
        form.addRow("자동 동기화", self.mode)
        form.addRow("간격", self.minutes)
        form.addRow("시각", self.at)
        right = QVBoxLayout()
        right.addWidget(label("그룹에 넣을 저장소", "section"))
        right.addWidget(self.members, 1)
        right.addLayout(form)
        right.addWidget(self._note(
            "자동 동기화는 기본으로 꺼져 있습니다. 켜면 프로그램이 켜져 있는 동안 이 그룹의 저장소만 pull → 커밋 → push 합니다. "
            "여러 그룹(또는 전체 정기작업)이 같은 때에 돌면 저장소를 한 번만 동기화합니다. "
            "그룹을 지워도 저장소와 파일은 그대로입니다."))
        self.group_box = QWidget()
        self.group_box.setLayout(right)

        tab = QWidget()
        lay = QHBoxLayout(tab)
        lay.addLayout(left, 2)
        lay.addWidget(self.group_box, 3)
        return tab

    def _current_group(self) -> R.Group | None:
        row = self.group_list.currentRow()
        return self.config.groups[row] if 0 <= row < len(self.config.groups) else None

    def _fill_groups(self, select: int = 0) -> None:
        self.group_list.blockSignals(True)
        self.group_list.clear()
        self.group_list.addItems([g.name for g in self.config.groups])
        self.group_list.setCurrentRow(min(select, len(self.config.groups) - 1))
        self.group_list.blockSignals(False)
        self._show_group()

    def _show_group(self) -> None:
        g = self._current_group()
        self.group_box.setEnabled(g is not None)
        self._filling = True
        self.members.clear()
        if g is not None:
            members = g.members()
            for repo in self.config.managed():
                item = QListWidgetItem(repo.name)
                item.setToolTip(plain(str(repo)))
                item.setData(_DATA, repo)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if R.real(repo) in members else Qt.CheckState.Unchecked)
                self.members.addItem(item)
            self.mode.setCurrentIndex(self.mode.findData(g.sync_mode))
            self.minutes.setValue(g.sync_minutes)
            self.at.setTime(QTime.fromString(g.sync_time, "HH:mm"))
        self._filling = False
        self._schedule_enabled()

    def _schedule_enabled(self) -> None:
        self.minutes.setEnabled(self.mode.currentData() == "interval")
        self.at.setEnabled(self.mode.currentData() == "daily")

    def _member_changed(self, item: QListWidgetItem) -> None:
        g = self._current_group()
        if not self._filling and g is not None:
            self.config.set_member(g.name, item.data(_DATA), item.checkState() == Qt.CheckState.Checked)

    def _schedule_changed(self) -> None:
        self._schedule_enabled()
        g = self._current_group()
        if self._filling or g is None:
            return
        g.sync_mode = self.mode.currentData()
        g.sync_minutes = self.minutes.value()
        g.sync_time = self.at.time().toString("HH:mm")

    def _ask_name(self, title: str, current: str = "") -> str | None:
        name, ok = QInputDialog.getText(self, title, "그룹 이름", text=current)
        name = name.strip()
        if not ok or not name or name == current:
            return None
        if self.config.group(name) is not None:
            warn(self, title, f"「{name}」 그룹이 이미 있습니다.")
            return None
        return name

    def _new_group(self) -> None:
        name = self._ask_name("새 그룹")
        if name:
            self.config.groups.append(R.Group(name))
            self._fill_groups(len(self.config.groups) - 1)

    def _rename_group(self) -> None:
        g = self._current_group()
        name = g and self._ask_name("이름 바꾸기", g.name)
        if name:
            g.name = name
            self._fill_groups(self.group_list.currentRow())

    def _delete_group(self) -> None:
        g = self._current_group()
        if g is None:
            return
        if QMessageBox.question(self, "그룹 삭제", plain(f"「{g.name}」 그룹을 지웁니다. 저장소와 파일은 그대로입니다.")
                                ) == QMessageBox.StandardButton.Yes:
            row = self.group_list.currentRow()
            self.config.groups.remove(g)
            self._fill_groups(max(row - 1, 0))


class McpDialog(QDialog):
    """MCP 등록: 이 컴퓨터의 AI 도구(Claude Code·Codex, Orca 가 따로 둔 설정 포함)에 hrs 를 등록하거나 등록을 푼다."""

    _COLORS = {M.REGISTERED: GREEN, M.DIFFERENT: ORANGE, M.MISSING: GRAY, M.UNREADABLE: RED, M.ABSENT: GRAY}

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("MCP 등록")
        self.resize(860, 460)
        self.command = M.app_command()
        self.targets: list[M.Target] = []
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["대상", "상태", "설정 폴더", "지금 등록된 명령"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        for col, width in enumerate([230, 100, 260]):
            self.tree.setColumnWidth(col, width)
        self.tree.setItemDelegateForColumn(1, BadgeDelegate(self.tree))
        how = label(f"AI 도구가 이 앱의 MCP 서버(이름 {M.NAME})를 쓰게 등록합니다. "
                    "명령은 지금 실행 중인 이 앱의 실행 파일과 인자 mcp 입니다. 등록할 대상을 체크하세요.", "muted")
        how.setWordWrap(True)
        self.app = label(name="chip")
        self.app.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status = label(name="muted")
        self.status.setWordWrap(True)
        self.add_btn = button("체크한 대상에 등록", self._register, "primary")
        self.remove_btn = button("체크한 대상의 등록 풀기", self._unregister)
        row = QHBoxLayout()
        row.addWidget(button("다시 확인", self._fill))
        row.addStretch()
        row.addWidget(self.remove_btn)
        row.addWidget(self.add_btn)
        row.addWidget(button("닫기", self.accept))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)
        lay.addWidget(how)
        lay.addWidget(self.app)
        lay.addWidget(self.tree, 1)
        lay.addWidget(self.status)
        lay.addLayout(row)
        self._fill()

    def _fill(self) -> None:
        self.tree.clear()
        if self.command is None:
            self.app.setText("설치한 앱으로 실행할 때만 등록할 수 있습니다 (소스로 실행 중이거나 macOS 의 임시 위치에서 실행 중)")
        else:
            self.app.setText(f"등록할 명령: {self.command} mcp")
        self.targets = M.find_targets(self.command)
        for t in self.targets:
            item = QTreeWidgetItem([t.title, t.state, str(t.folder), t.detail])
            item.setData(1, BADGES, [(t.state, self._COLORS.get(t.state, GRAY))])
            for col in (0, 2, 3):
                item.setToolTip(col, plain(item.text(col)))
            if t.usable and self.command is not None:
                item.setCheckState(0, Qt.CheckState.Unchecked)
            else:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self.tree.addTopLevelItem(item)
        if not self.targets:
            self.status.setText("등록할 수 있는 AI 도구를 찾지 못했습니다.")

    def _checked(self) -> list[M.Target]:
        return [t for i, t in enumerate(self.targets)
                if self.tree.topLevelItem(i).checkState(0) == Qt.CheckState.Checked]

    def _run(self, what: str, job) -> None:
        targets = self._checked()
        if not targets:
            self.status.setText("먼저 대상을 체크하세요.")
            return

        def work() -> list[tuple[str, str]]:
            failed = []
            for t in targets:
                try:
                    job(t)
                except RuntimeError as e:
                    failed.append((t.title, str(e)))
            return failed

        self.add_btn.setEnabled(False)
        self.remove_btn.setEnabled(False)
        self.status.setText(f"{what} 중…")
        run_async(work, lambda failed: self._done(what, len(targets), failed),
                  lambda message: self._done(what, len(targets), [("", message)]))

    def _register(self) -> None:
        command = self.command
        self._run("등록", lambda t: M.register(t, command))

    def _unregister(self) -> None:
        self._run("등록 풀기", M.unregister)

    def _done(self, what: str, total: int, failed: list[tuple[str, str]]) -> None:
        self.add_btn.setEnabled(True)
        self.remove_btn.setEnabled(True)
        self._fill()
        ok = total - len(failed)
        text = f"{what}: {ok}곳 성공"
        if ok:
            text += ". 이미 열려 있는 AI 대화는 새로 시작해야 반영됩니다"
        self.status.setText(text)
        if failed:
            warn(self, "MCP 등록", f"{what}하지 못한 대상이 있습니다.\n\n"
                 + "\n\n".join(f"{name}: {why}" if name else why for name, why in failed))


class QuitSyncDialog(QDialog):
    """종료하기 전에 하는 정기작업의 진행 상황. 끝나면 주 창이 accept() 로 닫고 프로그램을 끝낸다."""

    def __init__(self, parent, stop):
        super().__init__(parent)
        self._stop = stop
        self.setWindowTitle("Hossam Repo Sync")
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setMinimumWidth(520)  # 진행 막대의 글이 잘리지 않을 너비
        self.text = label("종료하기 전에 정기작업을 하는 중…")
        self.stop_btn = button("중단하고 종료", self._request_stop)
        self.leave_btn = button("기다리지 않고 종료", lambda: QApplication.quit())  # 중단해도 하던 전송이 끝나지 않을 때
        self.leave_btn.hide()
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.leave_btn)
        row.addWidget(self.stop_btn)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        lay.addWidget(self.text)
        lay.addLayout(row)
        lay.addWidget(TransferBar(self))

    def show_progress(self, done: int, total: int, repo: Path | None) -> None:
        if repo is not None and not self._stop.is_set():
            self.text.setText(f"종료하기 전에 정기작업을 하는 중… {done}/{total} 끝 · {repo.name}")

    def _request_stop(self) -> None:
        self._stop.set()
        self.stop_btn.setEnabled(False)
        self.leave_btn.show()
        self.text.setText("새 저장소는 시작하지 않고 하던 저장소들까지만 마치고 종료합니다…")

    def reject(self) -> None:  # Esc 나 창 닫기로는 닫지 않는다. 멈추는 것은 버튼으로만 한다
        pass


class WaitDialog(QDialog):
    """확인이나 하던 작업이 끝나기를 기다린다. 그만두면 reject, leave 단추(기다리지 않고 종료 등)를 누르면 accept 다."""

    def __init__(self, parent, text: str, leave: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Hossam Repo Sync")
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setMinimumWidth(520)
        row = QHBoxLayout()
        row.addStretch()
        if leave:
            self.leave_btn = button(leave, self.accept)
            row.addWidget(self.leave_btn)
        self.cancel_btn = button("취소", self.reject)
        row.addWidget(self.cancel_btn)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        lay.addWidget(label(text))
        lay.addLayout(row)
        lay.addWidget(TransferBar(self))


class UpdateDialog(QDialog):
    """새 버전 알림. 「지금 업데이트」를 누르면 받아서 확인하고, 바꿔 끼울 보조 스크립트를 띄운다.

    끝난 뒤 restart 가 참이면 부른 쪽이 프로그램을 끝내야 한다(보조 스크립트가 그것을 기다린다).
    """

    def __init__(self, parent, release: U.Release, current: str):
        super().__init__(parent)
        self.setWindowTitle("업데이트")
        self.setMinimumSize(560, 460)
        self.release = release
        self.target = U.install_target()
        self.asset = U.pick_asset(release)
        self.restart = False
        self._work: Path | None = None
        self._cancel = threading.Event()

        notes = QTextBrowser()
        notes.setOpenExternalLinks(True)
        notes.setMarkdown(release.notes or "릴리스 노트가 없습니다.")
        self.note = label(self._how(), "muted")
        self.note.setWordWrap(True)
        self.task = Task("업데이트 받기", counted=False)
        self.skip_button = button("이 버전 건너뛰기", self._skip)
        self.later = button("나중에", self.reject)
        if self.installable:
            self.go = button("지금 업데이트", self._start, "primary")
        else:
            self.go = button("릴리스 페이지 열기", self._open_page, "primary")
        row = QHBoxLayout()
        row.addWidget(self.skip_button)
        row.addStretch()
        row.addWidget(self.later)
        row.addWidget(self.go)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)
        lay.addWidget(label(f"Hossam Repo Sync {release.version} 이 나왔습니다", "title"))
        lay.addWidget(label(f"지금 버전 {current}   →   새 버전 {release.version}", "muted"))
        lay.addWidget(label("릴리스 노트", "section"))
        lay.addWidget(notes, 1)
        lay.addWidget(self.note)
        lay.addLayout(row)
        lay.addWidget(TransferBar(self))

    @property
    def installable(self) -> bool:
        return self.target is not None and self.asset is not None

    def _how(self) -> str:
        if self.installable:
            return "「지금 업데이트」를 누르면 새 버전을 받은 뒤, 프로그램을 닫고 바꿔서 다시 엽니다."
        if not U.is_frozen():
            return ("소스로 실행 중이어서 자동으로 바꾸지 않습니다. "
                    "릴리스 페이지에서 받거나 저장소를 pull 해서 올리세요.")
        if self.asset is None:
            return "이 릴리스에는 이 컴퓨터에 맞는 파일이 없습니다. 릴리스 페이지에서 확인하세요."
        return ("프로그램이 있는 위치에 쓸 수 없어 자동으로 바꾸지 못합니다. 릴리스 페이지에서 직접 받으세요. "
                "(macOS 는 앱을 응용 프로그램 폴더로 옮긴 뒤 다시 열면 자동으로 바꿀 수 있습니다.)")

    def _open_page(self) -> None:
        QDesktopServices.openUrl(QUrl(self.release.page))
        self.accept()

    def _skip(self) -> None:
        try:
            U.skip(self.release.version)
        except SettingsError as e:
            warn(self, "업데이트", str(e))
        self.reject()

    def _busy(self, on: bool) -> None:
        self.task.update() if on else self.task.end()
        self.go.setEnabled(not on)
        self.skip_button.setEnabled(not on)
        self.later.setText("취소" if on else "나중에")

    def _start(self) -> None:
        self._cancel.clear()
        self._busy(True)
        self.note.setText("새 버전을 받는 중…")
        self._work = work = U.work_dir()
        asset, cancelled = self.asset, self._cancel.is_set
        run_async(lambda progress: U.download(asset, work, progress, cancelled),
                  self._downloaded, self._failed, self._progress)

    def _progress(self, state) -> None:
        if self._cancel.is_set():
            return  # 취소한 뒤에 늦게 온 알림이 막대를 되살리지 않게 한다
        done, total = state
        self.task.update(int(done * 100 / total) if total else 0, 100 if total else 0)
        self.note.setText(f"새 버전을 받는 중…  {done / 1e6:.1f} MB" + (f" / {total / 1e6:.1f} MB" if total else ""))

    def _downloaded(self, path: Path) -> None:
        if self._cancel.is_set():
            return self._clean()
        if is_changing():  # 보조 스크립트는 프로그램이 끝나기를 잠깐만 기다리므로 하던 작업부터 마친다
            self.note.setText("새 버전을 받았습니다. 하던 작업이 끝나면 바꿔서 다시 엽니다…")
            QTimer.singleShot(500, self, lambda: self._downloaded(path))
            return
        try:
            U.start_install(self.target, path)
        except OSError as e:
            return self._failed(f"업데이트를 시작하지 못했습니다.\n{e}")
        self.restart = True
        self.accept()

    def _failed(self, message: str) -> None:
        self._clean()
        if self._cancel.is_set():
            return  # 스스로 취소한 것은 알리지 않는다
        self._busy(False)
        self.note.setText(self._how())
        warn(self, "업데이트", message)

    def done(self, result: int) -> None:  # 받기를 마쳤든 취소했든 창이 닫히면 막대도 내린다
        self.task.end()
        super().done(result)

    def _clean(self) -> None:
        if self._work is not None:
            shutil.rmtree(self._work, ignore_errors=True)
            self._work = None

    def reject(self) -> None:
        self._cancel.set()  # 받는 중이면 멈춘다
        super().reject()
