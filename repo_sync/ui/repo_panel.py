"""오른쪽 패널: 고른 저장소의 변경·히스토리·브랜치·Pages·릴리스·Actions·파일 보기."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QBrush, QDesktopServices, QFont
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QInputDialog,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit,
                               QPushButton, QRadioButton, QSplitter,
                               QStackedWidget, QTableWidget, QTableWidgetItem, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

from ..core import claude
from ..core import git as G
from ..core import github as GH
from ..core import gitignore
from ..core import journal
from ..core import sync as S
from ..core.sync import Outcome
from .common import GRAY, GREEN, ORANGE, RED, TextView, button, label, mono_font, plain, run_async, warn
from .transfer_bar import TransferBar

_DATA = Qt.ItemDataRole.UserRole
_CODE_LABEL = {"M": "수정", "A": "추가", "D": "삭제", "R": "이름 변경", "C": "복사",
               "T": "종류 변경", "?": "새 파일", "U": "충돌"}


def ask_discard(parent, changes: list[G.FileChange]) -> list[G.FileChange]:
    """버릴 변경을 확인받는다. 한 번이라도 그만두면 아무것도 버리지 않게 빈 목록을 돌려준다."""
    new = [c for c in changes if c.code == "?"]
    old = [c for c in changes if c.code != "?"]
    yes = QMessageBox.StandardButton.Yes
    if old and QMessageBox.question(
            parent, "변경 버리기",
            f"고른 파일 {len(old)}개의 스테이지하지 않은 변경을 버립니다.\n버린 변경은 되살릴 수 없습니다.") != yes:
        return []
    names = "\n".join(c.path for c in new[:10]) + ("\n…" if len(new) > 10 else "")
    keep = "\n「아니요」를 누르면 고친 파일의 변경도 버리지 않습니다." if old else ""
    if new and QMessageBox.question(
            parent, "새 파일 삭제",
            plain(f"새 파일 {len(new)}개는 버리면 파일 자체가 삭제됩니다. 삭제할까요?{keep}\n\n{names}")) != yes:
        return []
    return old + new


def ignore_menu(menu: QMenu, paths: list[str], add) -> None:
    """메뉴에 「.gitignore에 추가」를 단다. 파일 하나면 무시하는 방법을 고르게 하고, 여럿이면 그 파일들만 더한다.

    고르면 add(더할 줄들, 고른 파일들)을 부른다.
    """
    if len(paths) == 1:
        sub = menu.addMenu(".gitignore에 추가")
        for text, pattern in G.ignore_choices(paths[0]):
            sub.addAction(text.replace("&", "&&")).triggered.connect(lambda _checked=False, p=pattern: add([p], paths))
    else:
        menu.addAction(f".gitignore에 추가 ({len(paths)}개 파일)").triggered.connect(
            lambda _checked=False: add([gitignore.file_pattern("", p) for p in paths], paths))


def add_ignores(parent, repo: Path, patterns: list[str], files: list[str] | tuple[str, ...]) -> None:
    """.gitignore 에 줄들을 더한다. 같은 줄이 이미 있으면 알리고, 추적 중인 파일이 걸리면 추적 해제도 할지 묻는다.

    물어보는 파일은 이번에 새로 무시 규칙에 걸린 추적 파일과, 고른 파일(files) 가운데 무시 규칙에 걸린 추적 파일이다.
    """
    before = set(G.ignored_tracked(repo))
    existing = []
    for pattern in patterns:
        try:
            if not G.add_ignore(repo, pattern):
                existing.append(pattern)
        except G.GitError as e:
            warn(parent, ".gitignore에 추가", str(e))
            return
    if existing:
        QMessageBox.information(parent, ".gitignore에 추가", plain("\n".join(existing) + "\n\n이 항목은 이미 .gitignore 에 있습니다."))
    tracked = [f for f in G.ignored_tracked(repo) if f not in before or f in files]
    if tracked:
        ask_untrack(parent, repo, tracked)


def ask_untrack(parent, repo: Path, files: list[str]) -> None:
    """파일들을 추적에서 뺄지 묻고, 체크해 둔 것만 뺀다."""
    dialog = UntrackDialog(parent, files)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return
    try:
        G.untrack(repo, dialog.files())
    except G.GitError as e:
        warn(parent, "추적 그만하기", str(e))


def _file_item(change: G.FileChange) -> QListWidgetItem:
    label = _CODE_LABEL.get(change.code, change.code)
    name = f"{change.orig} → {change.path}" if change.orig else change.path
    item = QListWidgetItem(f"[{label}] {name}")
    item.setData(_DATA, change)
    return item


class _WorkTab(QWidget):
    """저장소를 바꾸는 git 작업을 하는 탭. 훅이 느리거나 저장소가 커도 창이 멈추지 않게 작업 스레드에서 한다.

    작업하는 저장소에는 끝날 때까지 다른 작업을 시작하지 않는다. 그사이 다른 저장소로 옮겨도 처음 고른 저장소에만 적용된다.
    """
    changed = Signal()
    worked = Signal(object)  # 작업을 마친 저장소. 그사이 다른 저장소를 보고 있을 수 있다
    _working: set[Path] = set()  # 작업 중인 저장소. 모든 탭이 함께 쓴다
    _LOCK_MS = 150  # 이보다 빨리 끝나는 작업에는 화면이 깜빡이지 않게 한다

    def __init__(self):
        super().__init__()
        self.repo: Path | None = None
        self._focus: QWidget | None = None

    def _work(self, title: str, job, done=None, repo: Path | None = None) -> None:
        """job(repo) 를 하고 done(repo, 결과) 를 부른다. 실패하면 알린다. repo 를 빼면 지금 저장소."""
        repo = repo or self.repo
        if repo is None or repo in self._working:
            return
        self._working.add(repo)
        QTimer.singleShot(self._LOCK_MS, self, self.sync_lock)

        def finish() -> None:
            self._working.discard(repo)
            self.sync_lock()
            self.worked.emit(repo)

        def succeeded(value) -> None:
            finish()
            if done:
                done(repo, value)

        def failed(message: str) -> None:
            finish()
            warn(self, f"{repo.name}: {title}", message)

        run_async(lambda: job(repo), succeeded, failed, target=repo)

    def sync_lock(self) -> None:
        """보고 있는 저장소가 작업 중이면 탭을 끄고, 끝나면 켜며 쓰던 칸으로 돌아간다."""
        on = self.repo not in self._working
        if on == self.isEnabled():
            return
        if not on:
            focus = QApplication.focusWidget()
            self._focus = focus if focus is not None and self.isAncestorOf(focus) else None
        self.setEnabled(on)
        if on and self._focus is not None and QApplication.focusWidget() is None:
            self._focus.setFocus()


class ChangesTab(_WorkTab):
    pushRequested = Signal(object)  # 저장소
    _PLACEHOLDER = "커밋 메시지"

    def __init__(self):
        super().__init__()
        self._drafts: dict[Path, str] = {}  # 저장소마다 쓰다 만 커밋 메시지
        self.unstaged = QListWidget()
        self.staged = QListWidget()
        for w in (self.unstaged, self.staged):
            w.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        for w in (self.unstaged, self.staged):
            w.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            w.customContextMenuRequested.connect(lambda pos, v=w: self._file_menu(v, pos))
        self.unstaged.itemSelectionChanged.connect(lambda: self._show(self.unstaged, self.staged))
        self.staged.itemSelectionChanged.connect(lambda: self._show(self.staged, self.unstaged))

        def column(title, view, *buttons):
            box = QWidget()
            lay = QVBoxLayout(box)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.addWidget(label(title, "section"))
            lay.addWidget(view)
            row = QHBoxLayout()
            for text, slot in buttons:
                row.addWidget(button(text, slot))
            row.addStretch()
            lay.addLayout(row)
            return box

        lists = QSplitter(Qt.Orientation.Horizontal)
        lists.addWidget(column("변경된 파일", self.unstaged,
                               ("스테이지 →", lambda: self._stage(False)),
                               ("모두 스테이지", lambda: self._stage(True)),
                               ("변경 버리기…", self._ask_discard),
                               (".gitignore에 추가", self._ignore_selected)))
        lists.addWidget(column("스테이지된 파일 (커밋 대상)", self.staged,
                               ("← 언스테이지", lambda: self._unstage(False)),
                               ("모두 언스테이지", lambda: self._unstage(True))))
        self.diff = TextView(diff=True)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(lists)
        split.addWidget(self.diff)
        split.setSizes([220, 320])

        self.message = QLineEdit(placeholderText=self._PLACEHOLDER)
        self.message.returnPressed.connect(self._commit)
        self.amend = QCheckBox("직전 커밋 고치기")
        self.amend.setToolTip("새 커밋을 만들지 않고 방금 만든 커밋의 메시지를 고치거나 스테이지한 파일을 더합니다. "
                              "이미 push 한 커밋은 고칠 수 없습니다.")
        self.amend.toggled.connect(self._amend_toggled)
        self._amending: tuple[str, str] | None = None  # 고치려는 커밋을 보여 준 때의 브랜치와 커밋
        commit_btn = button("커밋", self._commit)
        commit_push_btn = button("커밋 + Push", lambda: self._commit(push=True), "primary")
        row = QHBoxLayout()
        row.addWidget(self.message)
        row.addWidget(self.amend)
        row.addWidget(commit_btn)
        row.addWidget(commit_push_btn)

        self.stash_list_btn = button("보관 목록", self.open_stashes)
        stash = QHBoxLayout()
        stash.addStretch()
        stash.addWidget(label("작업 중인 변경을 잠시 치워 두기", "muted"))
        stash.addWidget(button("임시 보관…", self._ask_stash))
        stash.addWidget(self.stash_list_btn)

        # 추적 중인데 무시 규칙에 걸린 파일이 있을 때만 보이는 알림 줄
        self.ignored: list[str] = []
        self.ignored_note = label(name="notice")
        self.ignored_note.setWordWrap(True)
        self.ignored_box = QWidget()
        box = QHBoxLayout(self.ignored_box)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(self.ignored_note, 1)
        box.addWidget(button("추적 그만하기…", self.untrack_ignored))
        self.ignored_box.hide()

        lay = QVBoxLayout(self)
        lay.addWidget(self.ignored_box)
        lay.addLayout(stash)
        lay.addWidget(split)
        lay.addLayout(row)

    def load(self, repo: Path, st: G.RepoStatus) -> None:
        if repo != self.repo:
            if self.repo is not None:  # 직전 커밋에서 가져온 글은 남기지 않는다
                self._drafts[self.repo] = "" if self.amend.isChecked() else self.message.text()
            self.amend.setChecked(False)
            self.message.setText(self._drafts.get(repo, ""))
            self.message.setPlaceholderText(self._PLACEHOLDER)
        self.repo = repo
        self.stash_list_btn.setText(f"보관 목록 ({len(G.stash_list(repo))})")
        for view, changes in ((self.unstaged, st.unstaged), (self.staged, st.staged)):
            view.blockSignals(True)
            view.clear()
            for c in changes:
                view.addItem(_file_item(c))
            view.blockSignals(False)
        for path in st.conflicted:
            self.unstaged.addItem(_file_item(G.FileChange(path, "U")))
        self.diff.clear()
        self.ignored = st.ignored_tracked
        self.ignored_box.setVisible(bool(self.ignored))
        self.ignored_note.setText(G.ignored_tracked_text(self.ignored, len(self.ignored)) +
                                  "\n이미 추적 중인 파일에는 무시 규칙이 듣지 않아, 바뀔 때마다 변경으로 잡혀 커밋됩니다.")

    def _show(self, view: QListWidget, other: QListWidget) -> None:
        items = view.selectedItems()
        if not items:
            return
        other.blockSignals(True)
        other.clearSelection()
        other.blockSignals(False)
        c: G.FileChange = items[0].data(_DATA)
        try:
            self.diff.setPlainText(G.working_diff(self.repo, c.path, staged=view is self.staged,
                                                  untracked=c.code == "?"))
        except G.GitError as e:
            self.diff.setPlainText(str(e))

    @staticmethod
    def _paths(view: QListWidget, everything: bool) -> list[str]:
        items = [view.item(i) for i in range(view.count())] if everything else view.selectedItems()
        paths = []
        for it in items:
            c: G.FileChange = it.data(_DATA)
            paths += [c.path] + ([c.orig] if c.orig else [])
        return paths

    def _stage(self, everything: bool) -> None:
        paths = self._paths(self.unstaged, everything)
        self._work("스테이지", lambda repo: G.stage(repo, paths))

    def _unstage(self, everything: bool) -> None:
        paths = self._paths(self.staged, everything)
        self._work("언스테이지", lambda repo: G.unstage(repo, paths))

    def _file_menu(self, view: QListWidget, pos) -> None:
        """파일을 오른쪽 클릭하면 변경 버리기와 .gitignore 에 더하기를 보여 준다. 고른 파일 전부가 대상이다."""
        item = view.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            view.setCurrentItem(item)  # 고른 것 밖을 누르면 그 파일 하나만 고른다
        changes: list[G.FileChange] = [it.data(_DATA) for it in view.selectedItems()]
        # 버릴 수 있는 것은 「변경된 파일」에 있는 스테이지하지 않은 변경뿐이다
        unstaged = {c.path: c for c in (self.unstaged.item(i).data(_DATA) for i in range(self.unstaged.count()))}
        discardable = [unstaged[c.path] for c in changes if c.path in unstaged and unstaged[c.path].code != "U"]
        menu = QMenu(self)
        act = menu.addAction("변경 버리기…")
        act.setEnabled(bool(discardable))
        act.triggered.connect(lambda _checked=False: self.discard(ask_discard(self, discardable)))
        ignore_menu(menu, list(dict.fromkeys(c.path for c in changes)), self.ignore)
        menu.exec(view.viewport().mapToGlobal(pos))

    def ignore(self, patterns: str | list[str], files: list[str] | tuple[str, ...] = ()) -> None:
        add_ignores(self, self.repo, [patterns] if isinstance(patterns, str) else patterns, files)
        self.changed.emit()

    def _ignore_selected(self) -> None:
        """「변경된 파일」에서 고른 파일들을 .gitignore 에 더한다."""
        paths = list(dict.fromkeys(it.data(_DATA).path for it in self.unstaged.selectedItems()))
        if not paths:
            warn(self, ".gitignore에 추가", ".gitignore에 더할 파일을 「변경된 파일」에서 먼저 고르세요.")
            return
        self.ignore([gitignore.file_pattern("", p) for p in paths], paths)

    def untrack_ignored(self) -> None:
        """알림 줄의 「추적 그만하기…」: 추적 중인데 무시 규칙에 걸린 파일을 추적에서 뺄지 묻는다."""
        ask_untrack(self, self.repo, self.ignored)
        self.changed.emit()

    def _ask_discard(self) -> None:
        changes = [it.data(_DATA) for it in self.unstaged.selectedItems()]
        if not changes:
            warn(self, "변경 버리기", "버릴 파일을 「변경된 파일」에서 먼저 고르세요.")
            return
        self.discard(ask_discard(self, changes))

    def discard(self, changes: list[G.FileChange]) -> None:
        if changes:
            self._work("변경 버리기", lambda repo: G.discard(repo, changes))

    def _ask_stash(self) -> None:
        text, ok = QInputDialog.getText(self, "임시 보관", "보관 이름 (비워 두어도 됩니다)")
        if ok:
            self.stash(text)

    def stash(self, message: str = "") -> None:
        self._work("임시 보관", lambda repo: G.stash_save(repo, message))

    def open_stashes(self) -> None:
        StashDialog(self, self.repo).exec()
        self.changed.emit()

    def _amend_toggled(self, on: bool) -> None:
        if not on:
            return
        try:
            G.ensure_amendable(self.repo)
            self._amending = G.head_position(self.repo)
            self.message.setText(G.last_message(self.repo).split("\n", 1)[0])
        except G.GitError as e:
            warn(self, "직전 커밋 고치기", str(e))
            self.amend.setChecked(False)

    def _commit(self, push: bool = False) -> None:
        amend = self.amend.isChecked()
        if not amend and self.staged.count() == 0:
            warn(self, "커밋", "스테이지된 파일이 없습니다. 커밋할 파일을 먼저 스테이지하세요.")
            return
        text, amending = self.message.text(), self._amending
        # 메시지 칸이 비었으면 Claude Code 가 쓴 메시지(받지 못하면 기본 메시지)로 커밋한다
        write = not amend and not text.strip() and claude.enabled()
        if write:
            self.message.setPlaceholderText("Claude Code 가 커밋 메시지를 쓰는 중…")

        def job(repo: Path) -> tuple[str, str]:
            message = (claude.commit_message(repo) or S.default_commit_message()) if write else text
            try:
                if amend:
                    G.amend(repo, message, amending)
                else:
                    G.commit(repo, message)
            except G.GitError as e:
                return message, str(e)
            return message, ""

        def done(repo: Path, result: tuple[str, str]) -> None:
            message, error = result
            if self.repo == repo:
                self.message.setPlaceholderText(self._PLACEHOLDER)
                self.message.setText(message if error else "")  # 실패하면 고쳐 다시 커밋할 수 있게 둔다
                if not error:
                    self.amend.setChecked(False)
            elif not error:
                self._drafts.pop(repo, None)
            if error:
                warn(self, f"{repo.name}: 커밋 실패", error)
            elif push:
                self.pushRequested.emit(repo)

        self._work("커밋", job, done)


class GitignoreTab(QWidget):
    """저장소 맨 위의 .gitignore 를 한 줄에 한 행으로 보여 주고 고친다.

    행을 두 번 누르면 고치고, 맨 아래 빈 행을 두 번 누르면 새 줄을 더한다. 고치지 않은 줄은 그대로 둔다.
    """
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.repo: Path | None = None
        self.lines: list[gitignore.Line] = []
        self._filling = False
        self.info = label(name="muted")
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["", "항목"])
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        head.setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.DoubleClicked | QTableWidget.EditTrigger.EditKeyPressed)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setFont(mono_font())
        self.table.itemChanged.connect(self._item_changed)
        browse_menu = QMenu(self)
        browse_menu.addAction("파일 고르기…").triggered.connect(lambda _checked=False: self.browse_file())
        browse_menu.addAction("폴더 고르기…").triggered.connect(lambda _checked=False: self.browse_folder())
        browse = button("찾아보기…")
        browse.setToolTip("저장소 안의 파일이나 폴더를 골라 .gitignore 에 더합니다")
        browse.setMenu(browse_menu)
        row = QHBoxLayout()
        row.addWidget(browse)
        row.addWidget(button("체크한 항목 주석 처리", self.comment_checked))
        row.addWidget(button("체크한 항목 삭제", self._ask_remove, "danger"))
        row.addStretch()
        row.addWidget(label("행을 두 번 눌러 고치고, 맨 아래 빈 행을 두 번 눌러 더합니다", "muted"))
        lay = QVBoxLayout(self)
        lay.addWidget(self.info)
        lay.addWidget(self.table)
        lay.addLayout(row)

    def load(self, repo: Path, _st: G.RepoStatus | None = None) -> None:
        self.repo = repo
        try:
            self.lines = gitignore.read(repo)
        except gitignore.GitignoreError as e:
            self.lines = []
            self.info.setText(str(e))
        else:
            self.info.setText(f"{repo.name}/.gitignore" if gitignore.path_of(repo).exists()
                              else ".gitignore 가 아직 없습니다. 빈 행을 두 번 눌러 첫 항목을 적으면 만듭니다.")
        self._filling = True
        self.table.setRowCount(len(self.lines) + 1)  # 맨 아래 빈 행은 새 항목을 적는 자리
        for i, line in enumerate(self.lines + [None]):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsEnabled | (Qt.ItemFlag.ItemIsUserCheckable if line else Qt.ItemFlag.NoItemFlags))
            if line:
                check.setCheckState(Qt.CheckState.Unchecked)
            text = QTableWidgetItem(line.text if line else "")
            if line is None:
                text.setToolTip("두 번 눌러 새 항목 추가")
            elif line.commented:
                text.setForeground(QBrush(GRAY))
            self.table.setItem(i, 0, check)
            self.table.setItem(i, 1, text)
        self._filling = False

    def checked_rows(self) -> set[int]:
        return {i for i in range(len(self.lines))
                if self.table.item(i, 0).checkState() == Qt.CheckState.Checked}

    def _save(self, lines: list[gitignore.Line]) -> None:
        """다른 곳에서 파일이 바뀌지 않았을 때만 쓴다. 바뀌었으면 다시 읽어 보여 준다."""
        try:
            if gitignore.read(self.repo) != self.lines:
                warn(self, ".gitignore", ".gitignore 가 다른 곳에서 바뀌어 다시 읽었습니다. 다시 해 보세요.")
            else:
                gitignore.write(self.repo, lines)
        except gitignore.GitignoreError as e:
            warn(self, ".gitignore", str(e))
        self.load(self.repo)
        self.changed.emit()

    def _item_changed(self, item: QTableWidgetItem) -> None:
        if self._filling or item.column() != 1:
            return
        row, text = item.row(), item.text()
        if row < len(self.lines):
            if text == self.lines[row].text:
                return
            lines = gitignore.edited(self.lines, row, text)
        elif text.strip():
            lines = gitignore.appended(self.lines, text)
        else:
            return
        # 편집기가 글을 넘기는 도중에 표를 다시 그리지 않도록, 그 일이 끝난 뒤에 저장한다
        QTimer.singleShot(0, lambda: self._save(lines))

    def edit_row(self, row: int, text: str) -> None:
        """행 하나의 글을 바꾼다(맨 아래 빈 행이면 더한다). 두 번 눌러 고친 것과 같다."""
        self.table.item(row, 1).setText(text)

    def _relative(self, chosen: str) -> str | None:
        """고른 경로의 저장소 기준 경로. 저장소 밖이면 까닭을 알리고 None."""
        rel = gitignore.relative(self.repo, chosen)
        if rel is None:
            warn(self, "찾아보기", f"{self.repo.name} 저장소 안의 파일이나 폴더만 더할 수 있습니다.\n\n고른 것: {chosen}")
        return rel

    def add_pattern(self, pattern: str) -> None:
        """맨 끝에 한 줄을 더한다. 같은 줄이 이미 있으면 알리고 두지 않는다."""
        if any(line.text.strip() == pattern for line in self.lines):
            QMessageBox.information(self, ".gitignore", plain(f"{pattern}\n\n이 항목은 이미 .gitignore 에 있습니다."))
            return
        self._save(gitignore.appended(self.lines, pattern))

    def browse_file(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(self, ".gitignore에 더할 파일", str(self.repo))
        rel = self._relative(chosen) if chosen else None
        if rel is None:
            return
        dialog = IgnoreFileDialog(self, rel)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.add_pattern(dialog.pattern())

    def browse_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, ".gitignore에 더할 폴더", str(self.repo))
        rel = self._relative(chosen) if chosen else None
        if rel is not None:
            self.add_pattern(gitignore.folder_pattern(rel))

    def comment_checked(self) -> None:
        rows = self.checked_rows()
        if not rows:
            warn(self, "주석 처리", "주석 처리할 항목을 먼저 체크하세요.")
            return
        self._save(gitignore.commented(self.lines, rows))

    def _ask_remove(self) -> None:
        rows = self.checked_rows()
        if not rows:
            warn(self, "삭제", "삭제할 항목을 먼저 체크하세요.")
            return
        if QMessageBox.question(self, "삭제", f"체크한 항목 {len(rows)}개를 .gitignore 에서 지웁니다."
                                ) == QMessageBox.StandardButton.Yes:
            self.remove_checked()

    def remove_checked(self) -> None:
        self._save(gitignore.removed(self.lines, self.checked_rows()))


class IgnoreFileDialog(QDialog):
    """찾아보기로 고른 파일을 어떻게 무시할지 묻는다. 대상(확장자 모두·이 파일만)과 적용 위치(모든 폴더·이 폴더만)."""

    def __init__(self, parent, rel: str):
        super().__init__(parent)
        self.rel = rel
        self.setWindowTitle(".gitignore에 추가")
        folder, _, name = rel.rpartition("/")
        ext = gitignore.extension(rel)
        self.every_ext = QRadioButton(f"이 확장자를 모두 (*.{ext})" if ext else "이 확장자를 모두 (확장자 없음)")
        self.every_ext.setEnabled(bool(ext))
        self.just_file = QRadioButton(f"딱 이 파일만 ({name})".replace("&", "&&"))
        self.just_file.setChecked(True)
        self.everywhere = QRadioButton("모든 폴더에서 이 이름 패턴")
        self.here_only = QRadioButton(f"이 폴더 안에서만 ({folder or '저장소 맨 위'})".replace("&", "&&"))
        self.here_only.setChecked(True)
        self.preview = label()
        self.preview.setFont(mono_font())
        self.preview.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form = QFormLayout()
        form.addRow("고른 파일", label(rel))
        for title, a, b in (("대상", self.every_ext, self.just_file), ("적용 위치", self.everywhere, self.here_only)):
            group = QButtonGroup(self)
            box = QVBoxLayout()
            for radio in (a, b):
                group.addButton(radio)
                box.addWidget(radio)
                radio.toggled.connect(self._update)
            form.addRow(title, box)
        form.addRow(".gitignore에 더할 줄", self.preview)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("추가")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(buttons)
        self._update()

    def pattern(self) -> str:
        return gitignore.browse_pattern(self.rel, self.every_ext.isChecked(), self.here_only.isChecked())

    def _update(self, *_args) -> None:
        self.preview.setText(self.pattern())


class UntrackDialog(QDialog):
    """추적 중인데 무시 규칙에 걸린 파일을 추적에서 뺄지 묻는다. 뺄 파일은 체크로 고른다."""

    def __init__(self, parent, files: list[str]):
        super().__init__(parent)
        self.setWindowTitle("추적 그만하기")
        self.resize(560, 420)
        info = label("무시 규칙(.gitignore 등)에 걸렸지만 git 이 이미 추적하고 있어, 바뀔 때마다 변경으로 잡혀 커밋되는 파일입니다. "
                     "체크한 파일을 추적에서 빼면(git rm --cached) 이 컴퓨터의 파일은 그대로 남고 「스테이지된 파일」에 삭제로 "
                     "올라갑니다. 커밋하면 그다음부터는 무시됩니다.")
        info.setWordWrap(True)
        warning = label("커밋해 올린 뒤 다른 컴퓨터에서 받으면 그 컴퓨터에서는 이 파일이 지워집니다. "
                        "그 컴퓨터에 남겨 둘 파일이면 받기 전에 따로 복사해 두세요.", "notice")
        warning.setWordWrap(True)
        self.list = QListWidget()
        for f in files:
            item = QListWidgetItem(f)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.list.addItem(item)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("추적 그만하기")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(info)
        lay.addWidget(self.list)
        lay.addWidget(warning)
        lay.addWidget(buttons)

    def files(self) -> list[str]:
        items = [self.list.item(i) for i in range(self.list.count())]
        return [it.text() for it in items if it.checkState() == Qt.CheckState.Checked]


class StashDialog(QDialog):
    """임시 보관(stash) 목록: 내용 보기, 꺼내기, 삭제."""

    def __init__(self, parent, repo: Path):
        super().__init__(parent)
        self.repo = repo
        self._busy = False
        self.setWindowTitle(f"{repo.name} — 임시 보관 목록")
        self.resize(900, 600)
        self.list = QListWidget()
        self.list.currentItemChanged.connect(lambda *_: self._show())
        self.diff = TextView(diff=True)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(self.list)
        split.addWidget(self.diff)
        split.setSizes([300, 600])
        self.pop_btn = button("꺼내기", self.pop, "primary")
        self.pop_btn.setToolTip("보관한 변경을 작업 폴더에 다시 적용하고 목록에서 지웁니다")
        self.drop_btn = button("삭제…", self._ask_drop)
        row = QHBoxLayout()
        row.addWidget(self.pop_btn)
        row.addWidget(self.drop_btn)
        row.addStretch()
        row.addWidget(button("닫기", self.reject))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.addWidget(split)
        lay.addLayout(row)
        lay.addWidget(TransferBar(self))
        self._fill()

    def _fill(self) -> None:
        self.list.clear()
        self.diff.clear()
        for s in G.stash_list(self.repo):
            item = QListWidgetItem(f"{s.date}  {s.message}")
            item.setData(_DATA, s.sha)
            self.list.addItem(item)
        self._enable()
        if self.list.count():
            self.list.setCurrentRow(0)
        else:
            self.diff.setPlainText("보관한 변경이 없습니다.")

    def _sha(self) -> str | None:
        item = self.list.currentItem()
        return item.data(_DATA) if item else None

    def _show(self) -> None:
        if self._sha():
            self.diff.setPlainText(G.stash_diff(self.repo, self._sha()))

    def _enable(self) -> None:
        for b in (self.pop_btn, self.drop_btn):
            b.setEnabled(self.list.count() > 0 and not self._busy)

    def _change(self, title: str, fn) -> None:
        """고른 보관에 fn(저장소, 보관) 을 하고 목록을 다시 읽는다."""
        repo, sha = self.repo, self._sha()
        if sha is None or self._busy:
            return

        def done(error: str = "") -> None:
            self._busy = False
            if error:
                warn(self, title, error)
            self._fill()
        self._busy = True
        self._enable()
        run_async(lambda: fn(repo, sha), lambda _r: done(), done, target=repo)

    def reject(self) -> None:  # 꺼내거나 지우는 중에는 닫지 않는다
        if not self._busy:
            super().reject()

    def pop(self) -> None:
        self._change("꺼내기", G.stash_pop)

    def _ask_drop(self) -> None:
        if QMessageBox.question(self, "보관 삭제", "고른 보관 내용을 삭제합니다. 되살릴 수 없습니다."
                                ) == QMessageBox.StandardButton.Yes:
            self.drop()

    def drop(self) -> None:
        self._change("보관 삭제", G.stash_drop)


class HistoryTab(_WorkTab):
    PAGE = 300

    def __init__(self):
        super().__init__()
        self.commits = QTreeWidget()
        self.commits.setHeaderLabels(["그래프", "메시지", "작성자", "날짜", "해시"])
        self.commits.setRootIsDecorated(False)
        self.commits.setUniformRowHeights(True)
        for col, width in enumerate([60, 300, 90, 150]):
            self.commits.setColumnWidth(col, width)
        self.commits.currentItemChanged.connect(self._commit_selected)
        self.more = button("이전 커밋 더 불러오기", self._load_more)
        self.files = QListWidget()
        self.files.currentItemChanged.connect(self._file_selected)
        self.diff = TextView(diff=True)

        top = QWidget()
        tl = QVBoxLayout(top)
        tl.setContentsMargins(0, 0, 0, 0)
        self.revert_btn = button("고른 버전으로 저장소 되돌리기…", self._ask_revert)
        actions = QHBoxLayout()
        actions.addWidget(self.more)
        actions.addStretch()
        actions.addWidget(button("고른 커밋에 태그 붙이기…", self._ask_tag))
        actions.addWidget(button("태그 삭제…", self._ask_delete_tag))
        actions.addWidget(self.revert_btn)
        tl.addWidget(self.commits)
        tl.addLayout(actions)
        bottom = QSplitter(Qt.Orientation.Horizontal)
        bottom.addWidget(self.files)
        bottom.addWidget(self.diff)
        bottom.setSizes([240, 560])
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(top)
        split.addWidget(bottom)
        split.setSizes([280, 300])
        QVBoxLayout(self).addWidget(split)

    def load(self, repo: Path, _st: G.RepoStatus) -> None:
        self.repo = repo
        self.commits.clear()
        self.files.clear()
        self.diff.clear()
        self._head = G.head_position(repo)
        self._append(G.log(repo, self.PAGE))
        if self.commits.topLevelItemCount():
            self.commits.setCurrentItem(self.commits.topLevelItem(0))

    def _append(self, commits: list[G.Commit]) -> None:
        mono = QFont(self.diff.font())
        for c in commits:
            subject = f"[{c.refs}] {c.subject}" if c.refs else c.subject
            item = QTreeWidgetItem([c.graph, subject, c.author, c.date, c.short])
            item.setFont(0, mono)
            item.setData(0, _DATA, c.sha)
            self.commits.addTopLevelItem(item)
        self.more.setVisible(len(commits) == self.PAGE)

    def _load_more(self) -> None:
        self._append(G.log(self.repo, self.PAGE, skip=self.commits.topLevelItemCount()))

    def _ask_tag(self) -> None:
        item = self.commits.currentItem()
        if item is None:
            return
        repo, sha = self.repo, item.data(0, _DATA)  # 묻는 사이에 화면이 다시 읽혀도 지금 고른 커밋에 붙인다
        name, ok = QInputDialog.getText(self, "태그 붙이기", 
                                        plain(f"{item.text(4)} 「{item.text(1)}」 에 붙일 태그 이름 (예: v1.0)"))
        if not ok or not name.strip():
            return
        buttons = QMessageBox.StandardButton
        answer = QMessageBox.question(self, "태그 붙이기", plain(f"태그 {name.strip()} 를 원격(origin)에도 올릴까요?"),
                                      buttons.Yes | buttons.No | buttons.Cancel, buttons.Yes)
        if answer in (buttons.Yes, buttons.No):  # Esc 와 취소는 태그도 붙이지 않는다
            self.add_tag(name, answer == buttons.Yes, repo, sha)

    def add_tag(self, name: str, push: bool = False, repo: Path | None = None, sha: str | None = None) -> None:
        """커밋(빼면 지금 고른 것)에 태그를 붙이고, push 가 참이면 원격에도 올린다."""
        item = self.commits.currentItem()
        sha = sha or (item.data(0, _DATA) if item else None)
        if sha is None:
            return

        def upload(repo: Path, _value) -> None:
            if push:
                run_async(lambda: G.push_tag(repo, name.strip()), None,
                          lambda msg: warn(self, f"{repo.name}: 태그 올리기", msg), target=repo)
        self._work("태그 붙이기", lambda repo: G.create_tag(repo, name, sha), upload, repo)

    def _ask_delete_tag(self) -> None:
        repo = self.repo
        names = G.tags(repo)
        if not names:
            warn(self, "태그 삭제", "이 저장소에는 태그가 없습니다.")
            return
        item = self.commits.currentItem()
        here = G.tags(self.repo, item.data(0, _DATA)) if item else []  # 고른 커밋의 태그를 먼저 보여 준다
        name, ok = QInputDialog.getItem(self, "태그 삭제", "지울 태그", names,
                                        names.index(here[0]) if here else 0, False)
        if not ok:
            return
        seen = G.tag_sha(repo, name)
        box = QMessageBox(QMessageBox.Icon.Question, "태그 삭제", plain(f"태그 {name} 을(를) 지웁니다."), parent=self)
        box.setInformativeText("원격에서도 지우면 GitHub 와 다른 컴퓨터에서 받을 때도 사라집니다. "
                               "이미 다른 컴퓨터가 받아 둔 태그는 그 컴퓨터에 남습니다.")
        both = box.addButton("원격에서도 삭제", QMessageBox.ButtonRole.DestructiveRole)
        local = box.addButton("이 컴퓨터에서만 삭제", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() in (both, local):
            self.delete_tag(name, box.clickedButton() is both, repo, seen)

    def delete_tag(self, name: str, remote: bool = False, repo: Path | None = None,
                   seen: str | None = None) -> None:
        self._work("태그 삭제", lambda repo: G.delete_tag(repo, name, remote, seen), repo=repo)

    def _ask_revert(self) -> None:
        item = self.commits.currentItem()
        if item is None:
            return
        chosen = self.repo, item.data(0, _DATA), self._head  # 묻는 사이에 화면이 다시 읽혀도 지금 고른 버전으로 되돌린다
        box = QMessageBox(self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle("저장소 되돌리기")
        box.setText(f"저장소를 {item.text(4)} 「{item.text(1)}」 시점으로 되돌립니다.")
        box.setInformativeText(
            "새 커밋으로 되돌리기: 파일 내용을 그 시점으로 되돌리는 커밋을 하나 더 만듭니다. "
            "그 뒤의 커밋은 히스토리에 그대로 남아 다시 돌아올 수 있고, 평소처럼 push 할 수 있습니다.\n\n"
            "그 뒤 커밋 버리기: 브랜치를 그 커밋으로 옮깁니다(reset --hard). 그 뒤의 커밋이 히스토리에서 "
            "사라집니다. 이미 push 한 커밋이었다면 다음 pull·동기화 때 다시 들어옵니다.")
        safe = box.addButton("새 커밋으로 되돌리기 (권장)", QMessageBox.ButtonRole.AcceptRole)
        hard = box.addButton("그 뒤 커밋 버리기", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(safe)
        box.exec()
        if box.clickedButton() is safe:
            self._revert(False, *chosen)
        elif box.clickedButton() is hard:
            self._revert(True, *chosen)

    def _revert(self, hard: bool, repo: Path | None = None, sha: str | None = None,
                head: tuple[str, str] | None = None) -> None:
        """저장소를 커밋(빼면 지금 고른 것)의 버전으로 되돌린다. head 는 그것을 고를 때 보이던 브랜치와 커밋이다."""
        item = self.commits.currentItem()
        sha = sha or (item.data(0, _DATA) if item else None)
        if sha is None:
            return
        if hard:
            seen = head or self._head
            self._work("저장소 되돌리기", lambda repo: G.reset_to(repo, sha, seen), repo=repo)
            return

        def done(repo: Path, made: bool) -> None:
            if not made:
                warn(self, f"{repo.name}: 저장소 되돌리기", "이미 그 버전과 내용이 같아 되돌릴 것이 없습니다.")
        self._work("저장소 되돌리기", lambda repo: G.restore_to(repo, sha), done, repo)

    def _commit_selected(self, item: QTreeWidgetItem | None, _prev) -> None:
        self.files.clear()
        self.diff.clear()
        if item is None:
            return
        try:
            for c in G.commit_files(self.repo, item.data(0, _DATA)):
                self.files.addItem(_file_item(c))
        except G.GitError as e:
            self.diff.setPlainText(str(e))
        if self.files.count():
            self.files.setCurrentRow(0)

    def _file_selected(self, item: QListWidgetItem | None, _prev) -> None:
        commit = self.commits.currentItem()
        if item is None or commit is None:
            return
        try:
            self.diff.setPlainText(G.commit_diff(self.repo, commit.data(0, _DATA), item.data(_DATA).path))
        except G.GitError as e:
            self.diff.setPlainText(str(e))


class BranchTab(_WorkTab):
    conflicted = Signal(object)  # 병합이 충돌로 멈춘 저장소

    def __init__(self):
        super().__init__()
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["브랜치", "추적 브랜치", "최근 커밋"])
        self.tree.setColumnWidth(0, 240)
        self.tree.setColumnWidth(1, 160)
        self.tree.itemDoubleClicked.connect(lambda *_: self._switch())
        switch_btn = button("이 브랜치로 전환", self._switch, "primary")
        new_btn = button("새 브랜치 만들기…", self._create)
        merge_btn = button("지금 브랜치로 병합…", self._ask_merge)
        merge_btn.setToolTip("고른 브랜치의 커밋을 지금 쓰고 있는 브랜치로 가져옵니다")
        delete_btn = button("브랜치 삭제…", self._ask_delete, "danger")
        row = QHBoxLayout()
        row.addWidget(switch_btn)
        row.addWidget(new_btn)
        row.addWidget(merge_btn)
        row.addStretch()
        row.addWidget(delete_btn)
        lay = QVBoxLayout(self)
        lay.addWidget(self.tree)
        lay.addLayout(row)

    def load(self, repo: Path, _st: G.RepoStatus) -> None:
        self.repo = repo
        self.tree.clear()
        groups = {False: QTreeWidgetItem(["로컬"]), True: QTreeWidgetItem(["원격"])}
        try:
            found = G.branches(repo)
        except G.GitError:
            found = []
        for b in found:
            item = QTreeWidgetItem([("● " if b.current else "") + b.name, b.upstream,
                                    f"{b.short} {b.subject}"])
            item.setData(0, _DATA, b)
            if b.current:
                bold = item.font(0)
                bold.setBold(True)
                item.setFont(0, bold)
            groups[b.remote].addChild(item)
        self.tree.addTopLevelItems(list(groups.values()))
        self.tree.expandAll()

    def _switch(self) -> None:
        branch = self._branch()
        if branch is not None and not branch.current:
            self._work("브랜치 전환 실패", lambda repo: G.switch_branch(repo, branch))

    def _branch(self) -> G.Branch | None:
        item = self.tree.currentItem()
        return item.data(0, _DATA) if item else None

    def _ask_merge(self) -> None:
        repo, branch = self.repo, self._branch()  # 묻는 사이에 화면이 다시 읽혀도 지금 고른 브랜치에 한다
        if branch is None or branch.current:
            warn(self, "브랜치 병합", "지금 브랜치로 가져올 다른 브랜치를 고르세요.")
            return
        if QMessageBox.question(self, "브랜치 병합", plain(f"{branch.name} 의 커밋을 지금 브랜치로 병합합니다.")
                                ) == QMessageBox.StandardButton.Yes:
            self.merge(repo, branch)

    def merge(self, repo: Path | None = None, branch: G.Branch | None = None) -> None:
        """브랜치(빼면 지금 고른 것)를 지금 브랜치로 병합한다."""
        branch = branch or self._branch()
        if branch is None or branch.current:
            return

        def done(repo: Path, result: S.SyncResult) -> None:
            if result.outcome is Outcome.CONFLICT:
                self.conflicted.emit(repo)
            elif result.outcome is not Outcome.SUCCESS:
                warn(self, f"{repo.name}: 브랜치 병합 {result.outcome.value}", result.detail)
        self._work("브랜치 병합", lambda repo: S.merge_branch(repo, branch.name, branch.remote), done, repo)

    def _ask_delete(self) -> None:
        repo, branch = self.repo, self._branch()
        if branch is None:
            return
        where = "원격 저장소에서" if branch.remote else "이 컴퓨터에서"
        extra = "\n다른 컴퓨터와 GitHub 에서도 사라집니다." if branch.remote else ""
        if QMessageBox.question(self, "브랜치 삭제", plain(f"{branch.name} 브랜치를 {where} 지웁니다.{extra}")
                                ) == QMessageBox.StandardButton.Yes:
            self.delete(repo=repo, branch=branch)

    def delete(self, force: bool = False, repo: Path | None = None, branch: G.Branch | None = None) -> None:
        """브랜치(빼면 지금 고른 것)를 지운다. 병합하지 않은 커밋이 있으면 한 번 더 묻는다."""
        branch = branch or self._branch()
        if branch is None:
            return

        def job(repo: Path) -> str:
            try:
                G.delete_branch(repo, branch, force)
            except G.NotMergedError as e:
                return str(e)
            return ""

        def done(repo: Path, unmerged: str) -> None:
            if unmerged and QMessageBox.question(
                    self, "브랜치 삭제", plain(f"{unmerged}\n지우면 그 커밋들을 잃습니다. 그래도 지울까요?")
                    ) == QMessageBox.StandardButton.Yes:
                self.delete(True, repo, branch)
        self._work("브랜치 삭제 실패", job, done, repo)

    def _create(self) -> None:
        repo = self.repo
        name, ok = QInputDialog.getText(self, "새 브랜치", "브랜치 이름 (만든 뒤 바로 전환합니다)")
        if ok:
            self._work("브랜치 만들기 실패", lambda repo: G.create_branch(repo, name), repo=repo)


def _show_read_failure(state: QLabel, message: str) -> None:
    """읽기 실패를 상태 줄에 적는다. 저절로 다시 읽다가 난 실패일 수 있으므로 창을 띄워 하던 일을 막지 않는다."""
    state.setText("읽기 실패: " + (message.strip().splitlines() or [""])[0])
    state.setToolTip(plain(message))


class PagesTab(QWidget):
    SOURCES = [("브랜치에서 배포", "legacy"), ("GitHub Actions", "workflow")]

    def __init__(self):
        super().__init__()
        self.repo: Path | None = None
        self.slug: str | None = None
        self.gh_state: tuple[bool, str] | None = None  # None 이면 아직 확인 중
        self._applying: set[str] = set()  # 적용하는 중인 GitHub 저장소
        self._read: tuple | None = None  # 읽어 온 설정. 고르는 중인 것과 견준다
        self.notice = label(name="notice")
        self.notice.setWordWrap(True)
        self.repo_label = label()
        self.state_label = QLabel()
        self.url_label = QLabel()
        self.url_label.setOpenExternalLinks(True)
        self.url_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.enabled = QCheckBox("GitHub Pages 사용")
        self.source = QComboBox()
        for text, value in self.SOURCES:
            self.source.addItem(text, value)
        self.branch = QComboBox()
        self.folder = QComboBox()
        self.folder.addItems(["/", "/docs"])
        self.apply_btn = button("적용", self._apply, "primary")
        self.reload_btn = button("다시 읽기", self._fetch)
        self.enabled.toggled.connect(self._sync_enabled)
        self.source.currentIndexChanged.connect(self._sync_enabled)

        self.form = QWidget()
        form = QFormLayout(self.form)
        form.addRow("GitHub 저장소", self.repo_label)
        form.addRow("상태", self.state_label)
        form.addRow("사이트 주소", self.url_label)
        form.addRow("", self.enabled)
        form.addRow("소스", self.source)
        form.addRow("브랜치", self.branch)
        form.addRow("폴더", self.folder)
        row = QHBoxLayout()
        row.addWidget(self.apply_btn)
        row.addWidget(self.reload_btn)
        row.addStretch()
        form.addRow("", row)
        lay = QVBoxLayout(self)
        lay.addWidget(self.notice)
        lay.addWidget(self.form)
        lay.addStretch()

    def _choice(self) -> tuple:
        return (self.enabled.isChecked(), self.source.currentData(), self.branch.currentText(), self.folder.currentText())

    def load(self, repo: Path, _st: G.RepoStatus) -> None:
        slug = GH.repo_slug(repo)
        if (repo, slug) == (self.repo, self.slug) and self._read not in (None, self._choice()):
            return  # 저절로 다시 읽느라 아직 적용하지 않은 선택을 되돌리지 않는다. 「다시 읽기」는 읽는다
        self.repo, self.slug, self._read = repo, slug, None
        self.repo_label.setText(self.slug or "")
        problem = ""
        if self.gh_state is None:
            problem = "gh CLI 상태를 확인하는 중입니다…"
        elif not self.gh_state[0]:
            problem = self.gh_state[1]
        elif not self.slug:
            problem = "이 저장소의 origin 이 GitHub 저장소가 아니어서 Pages 를 설정할 수 없습니다."
        self.notice.setText(problem)
        self.notice.setVisible(bool(problem))
        self.form.setVisible(not problem)
        if problem:
            return
        self.branch.clear()
        try:
            found = G.branches(repo)
        except G.GitError:
            found = []
        names = [b.name.split("/", 1)[1] for b in found if b.remote and b.name.startswith("origin/")]
        self.branch.addItems(names or [b.name for b in found if not b.remote])
        self._fetch()

    def _busy(self, text: str) -> None:
        self.state_label.setText(text)
        self.form.setEnabled(False)

    def _fetch(self) -> None:
        slug = self.slug
        if slug in self._applying:
            self._busy("적용하는 중…")
            return  # 끝나면 그 결과를 보여 준다
        self._busy("읽는 중…")
        run_async(lambda: GH.pages_get(slug), lambda info: self._show(slug, info),
                  lambda msg: self._read_failed(slug, msg))

    def _show(self, slug: str, info: GH.PagesInfo) -> None:
        if slug != self.slug or slug in self._applying:
            return  # 그사이 다른 저장소를 고름
        self.form.setEnabled(True)
        self.state_label.setToolTip("")
        self.enabled.setChecked(info.enabled)
        if info.enabled:
            self.state_label.setText("켜짐" + (f" ({info.status})" if info.status else ""))
            self.url_label.setText(f'<a href="{info.url}">{info.url}</a>')
            self.source.setCurrentIndex(self.source.findData(info.build_type))
            if info.branch:
                if self.branch.findText(info.branch) < 0:
                    self.branch.addItem(info.branch)
                self.branch.setCurrentText(info.branch)
            self.folder.setCurrentText(info.path or "/")
        else:
            self.state_label.setText("꺼짐")
            self.url_label.setText("")
        self._sync_enabled()
        self._read = self._choice()

    def _read_failed(self, slug: str, message: str) -> None:
        if slug == self.slug and slug not in self._applying:
            self.form.setEnabled(True)
            _show_read_failure(self.state_label, message)

    def _sync_enabled(self) -> None:
        on = self.enabled.isChecked()
        by_branch = self.source.currentData() == "legacy"
        self.source.setEnabled(on)
        self.branch.setEnabled(on and by_branch)
        self.folder.setEnabled(on and by_branch)

    def _apply(self) -> None:
        repo, slug = self.repo, self.slug
        if self.enabled.isChecked():
            args = (slug, self.source.currentData(), self.branch.currentText(), self.folder.currentText())
            job = lambda: GH.pages_apply(*args)
        else:
            job = lambda: (GH.pages_disable(slug), GH.PagesInfo(enabled=False))[1]
        self._applying.add(slug)
        self._busy("적용하는 중…")

        def done(info: GH.PagesInfo) -> None:
            self._applying.discard(slug)
            self._show(slug, info)

        def failed(message: str) -> None:
            self._applying.discard(slug)
            if slug == self.slug:
                self.form.setEnabled(True)
                self.state_label.setText("적용하지 못했습니다")
            warn(self, f"GitHub Pages: {slug}", message)  # 다른 저장소로 옮겼어도 알린다
        run_async(job, done, failed, target=repo)


class ReleaseTab(QWidget):
    """GitHub 릴리스: 지금까지 낸 릴리스를 보고, 태그를 올려 새 릴리스를 만든다."""

    def __init__(self):
        super().__init__()
        self.repo: Path | None = None
        self.slug: str | None = None
        self.status: G.RepoStatus | None = None
        self._filled: Path | None = None  # 입력 칸을 채워 둔 저장소
        self._making: set[str] = set()  # 릴리스를 만드는 중인 GitHub 저장소
        self.gh_state: tuple[bool, str] | None = None  # None 이면 아직 확인 중
        self.notice = label(name="notice")
        self.notice.setWordWrap(True)
        self.state_label = label(name="muted")
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["태그", "제목", "상태", "게시일"])
        self.tree.setRootIsDecorated(False)
        self.tree.setColumnWidth(0, 140)
        self.tree.setColumnWidth(1, 300)
        self.tree.itemDoubleClicked.connect(lambda *_: self.open_selected())
        self.tag = QLineEdit()
        self.tag.setPlaceholderText("예: v1.0.0")
        self.title = QLineEdit()
        self.title.setPlaceholderText("비우면 태그 이름을 씁니다")
        self.notes = QPlainTextEdit()
        self.notes.setPlaceholderText("릴리스 설명 (비워도 됩니다)")
        self.notes.setMaximumHeight(110)
        self.generate = QCheckBox("변경 내용을 자동으로 채우기 (지난 릴리스 뒤의 변경 목록)")
        self.generate.setChecked(True)
        self.prerelease = QCheckBox("사전 릴리스")
        self.draft = QCheckBox("초안으로 만들기 (공개하지 않음)")
        self.files = QListWidget()
        self.files.setMaximumHeight(70)
        self.create_btn = button("릴리스 만들기", self._ask_create, "primary")

        top = QHBoxLayout()
        top.addWidget(label("지금까지 낸 릴리스", "section"))
        top.addWidget(self.state_label, 1)
        top.addWidget(button("브라우저에서 열기", self.open_selected))
        top.addWidget(button("다시 읽기", self._fetch))
        form = QFormLayout()
        form.addRow("태그", self.tag)
        form.addRow("제목", self.title)
        form.addRow("설명", self.notes)
        checks = QHBoxLayout()
        for w in (self.generate, self.prerelease, self.draft):
            checks.addWidget(w)
        checks.addStretch()
        form.addRow("", checks)
        attach = QHBoxLayout()
        attach.addWidget(self.files, 1)
        side = QVBoxLayout()
        side.addWidget(button("파일 추가…", self._add_files))
        side.addWidget(button("빼기", self._remove_files))
        side.addStretch()
        attach.addLayout(side)
        form.addRow("첨부 파일", attach)
        bottom = QHBoxLayout()
        hint = label("태그가 없으면 지금 커밋에 붙여 원격에 올린 뒤 릴리스를 만듭니다.", "muted")
        bottom.addWidget(hint, 1)
        bottom.addWidget(self.create_btn)
        self.form = QWidget()
        fl = QVBoxLayout(self.form)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.addLayout(top)
        fl.addWidget(self.tree, 1)
        fl.addWidget(label("새 릴리스", "section"))
        fl.addLayout(form)
        fl.addLayout(bottom)
        lay = QVBoxLayout(self)
        lay.addWidget(self.notice)
        lay.addWidget(self.form, 1)

    def load(self, repo: Path, st: G.RepoStatus) -> None:
        self.repo, self.status = repo, st
        self.slug = GH.repo_slug(repo)
        problem = ""
        if self.gh_state is None:
            problem = "gh CLI 상태를 확인하는 중입니다…"
        elif not self.gh_state[0]:
            problem = self.gh_state[1]
        elif not self.slug:
            problem = "이 저장소의 origin 이 GitHub 저장소가 아니어서 릴리스를 만들 수 없습니다."
        self.notice.setText(problem)
        self.notice.setVisible(bool(problem))
        self.form.setVisible(not problem)
        if problem:
            return
        if repo != self._filled:  # 다른 저장소로 옮겼을 때만 입력을 비운다
            self._filled = repo
            for w in (self.title, self.notes, self.files, self.tree):
                w.clear()
            try:
                self.tag.setText(GH.suggest_tag(G.tags(repo)))
            except G.GitError:
                self.tag.clear()
        self._fetch()

    def _busy(self, text: str) -> None:
        self.state_label.setText(text)
        self.form.setEnabled(False)

    def _fetch(self) -> None:
        slug = self.slug
        if slug in self._making:
            self._busy("릴리스를 만드는 중…")
            return  # 입력을 켜면 한 번 더 만들 수 있다. 끝나면 다시 읽는다
        self._busy("읽는 중…")
        run_async(lambda: GH.release_list(slug), lambda found: self._show(slug, found),
                  lambda msg: self._read_failed(slug, msg))

    def _show(self, slug: str, found: list[GH.Release]) -> None:
        if slug != self.slug or slug in self._making:
            return  # 그사이 다른 저장소를 고름
        self.form.setEnabled(True)
        self.state_label.setToolTip("")
        self.state_label.setText(f"{len(found)}개" if found else "아직 릴리스가 없습니다")
        self.tree.clear()
        for r in found:
            item = QTreeWidgetItem([r.tag, r.name, r.state, r.published])
            item.setData(0, _DATA, r.tag)
            self.tree.addTopLevelItem(item)

    def _read_failed(self, slug: str, message: str) -> None:
        if slug == self.slug and slug not in self._making:
            self.form.setEnabled(True)
            _show_read_failure(self.state_label, message)

    def open_selected(self) -> None:
        item = self.tree.currentItem()
        url = GH.release_url(self.slug, item.data(0, _DATA)) if item else f"https://github.com/{self.slug}/releases"
        QDesktopServices.openUrl(QUrl(url))

    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "릴리스에 첨부할 파일", str(self.repo))
        self.add_files(paths)

    def add_files(self, paths: list[str]) -> None:
        have = [self.files.item(i).text() for i in range(self.files.count())]
        self.files.addItems(list(dict.fromkeys(p for p in paths if p not in have)))

    def _remove_files(self) -> None:
        for item in self.files.selectedItems():
            self.files.takeItem(self.files.row(item))

    def _ask_create(self) -> None:
        tag = self.tag.text().strip()
        if not tag:
            warn(self, "릴리스 만들기", "태그 이름을 입력하세요.")
            return
        text = f"{self.slug} 에 릴리스 {tag} 를 만듭니다. 태그가 원격에 올라가고 릴리스가 " + (
            "초안으로 저장됩니다." if self.draft.isChecked() else "바로 공개됩니다.")
        if self.status and self.status.dirty:
            text += "\n\n커밋하지 않은 변경은 릴리스에 들어가지 않습니다."
        if self.status and self.status.ahead:
            text += f"\n\n아직 push 하지 않은 커밋 {self.status.ahead}개가 있습니다. 먼저 Push 하는 것이 좋습니다."
        if QMessageBox.question(self, "릴리스 만들기", text) == QMessageBox.StandardButton.Yes:
            self.create()

    def create(self) -> None:
        repo, slug = self.repo, self.slug
        args = dict(tag=self.tag.text(), title=self.title.text(), notes=self.notes.toPlainText(),
                    generate_notes=self.generate.isChecked(), prerelease=self.prerelease.isChecked(),
                    draft=self.draft.isChecked(),
                    files=[self.files.item(i).text() for i in range(self.files.count())])
        self._making.add(slug)
        self._busy("릴리스를 만드는 중…")

        def failed(message: str) -> None:
            self._making.discard(slug)
            if slug == self.slug:
                self.form.setEnabled(True)
                self.state_label.setText("만들지 못했습니다")
            warn(self, f"GitHub 릴리스: {slug}", message)  # 다른 저장소로 옮겼어도 알린다
        run_async(lambda: GH.release_create(repo, slug, **args), lambda _url: self._created(slug), failed, target=repo)

    def _created(self, slug: str) -> None:
        self._making.discard(slug)
        if slug != self.slug:
            return
        for w in (self.title, self.notes, self.files):
            w.clear()
        try:
            self.tag.setText(GH.suggest_tag(G.tags(self.repo)))
        except G.GitError:
            pass
        self._fetch()


class ActionsTab(QWidget):
    """GitHub Actions: 최근 실행을 보고, 진행 중인 실행을 따라가고, 실패한 로그를 보고, 다시 돌린다."""

    POLL_MS = 15_000  # 진행 중인 실행이 있을 때 다시 읽는 간격
    MAX_FAILURES = 5  # 잇달아 이만큼 읽지 못하면 다시 읽기를 멈춘다
    COLORS = {"성공": GREEN, "실패": RED, "시간 초과": RED, "시작 실패": RED, "진행 중": ORANGE, "대기 중": ORANGE}

    def __init__(self):
        super().__init__()
        self.repo: Path | None = None
        self.slug: str | None = None
        self.gh_state: tuple[bool, str] | None = None  # None 이면 아직 확인 중
        self.runs: list[GH.Run] = []
        self._detail_of: int | None = None  # 아래에 보여 주고 있는 실행
        self._failures = 0  # 잇달아 읽지 못한 횟수
        self.notice = label(name="notice")
        self.notice.setWordWrap(True)
        self.state_label = label(name="muted")
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["상태", "워크플로", "제목", "브랜치", "시작", "걸린 시간"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        for col, width in enumerate([90, 150, 330, 110, 110]):
            self.tree.setColumnWidth(col, width)
        self.tree.currentItemChanged.connect(lambda *_: self._selected())
        self.tree.itemDoubleClicked.connect(lambda *_: self.open_selected())
        self.detail = TextView()
        self.rerun_failed_btn = button("실패한 작업만 다시 실행", lambda: self._ask_rerun(True))
        self.rerun_btn = button("전체 다시 실행", lambda: self._ask_rerun(False))
        self.timer = QTimer(self)
        self.timer.setInterval(self.POLL_MS)
        self.timer.timeout.connect(self._poll)

        top = QHBoxLayout()
        top.addWidget(label("최근 실행", "section"))
        top.addWidget(self.state_label, 1)
        for b in (self.rerun_failed_btn, self.rerun_btn, button("브라우저에서 열기", self.open_selected),
                  button("다시 읽기", self._fetch)):
            top.addWidget(b)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.tree)
        split.addWidget(self.detail)
        split.setSizes([320, 260])
        self.form = QWidget()
        fl = QVBoxLayout(self.form)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.addLayout(top)
        fl.addWidget(split, 1)
        lay = QVBoxLayout(self)
        lay.addWidget(self.notice)
        lay.addWidget(self.form, 1)

    def load(self, repo: Path, _st: G.RepoStatus) -> None:
        if repo != self.repo:
            self.runs, self._detail_of, self._failures = [], None, 0
            self.timer.stop()  # 앞 저장소의 실행을 따라가던 것
            self.tree.clear()
            self.detail.clear()
        self.repo = repo
        self.slug = GH.repo_slug(repo)
        problem = ""
        if self.gh_state is None:
            problem = "gh CLI 상태를 확인하는 중입니다…"
        elif not self.gh_state[0]:
            problem = self.gh_state[1]
        elif not self.slug:
            problem = "이 저장소의 origin 이 GitHub 저장소가 아니어서 Actions 를 볼 수 없습니다."
        self.notice.setText(problem)
        self.notice.setVisible(bool(problem))
        self.form.setVisible(not problem)
        if problem:
            self.timer.stop()
            return
        self._fetch()

    def _fetch(self) -> None:
        slug = self.slug
        self.state_label.setText("읽는 중…")
        self.state_label.setToolTip("")
        run_async(lambda: GH.run_list(slug), lambda runs: self._show(slug, runs),
                  lambda msg: self._failed(slug, msg))

    def _poll(self) -> None:
        if self.isVisible() and self.slug:
            self._fetch()  # 다른 탭을 보는 동안에는 묻지 않는다

    def _run(self) -> GH.Run | None:
        item = self.tree.currentItem()
        return item.data(0, _DATA) if item else None

    def _show(self, slug: str, runs: list[GH.Run]) -> None:
        if slug != self.slug:
            return  # 그사이 다른 저장소를 고름
        self._failures = 0
        before = {r.id: r for r in self.runs}
        chosen = self._run()
        self.runs = runs
        self.tree.blockSignals(True)
        self.tree.clear()
        for r in runs:
            item = QTreeWidgetItem([r.state, r.workflow, r.title, r.branch, r.started, r.duration()])
            item.setData(0, _DATA, r)
            item.setForeground(0, QBrush(self.COLORS.get(r.state, GRAY)))
            self.tree.addTopLevelItem(item)
            if chosen and r.id == chosen.id:
                self.tree.setCurrentItem(item)
        if runs and self.tree.currentItem() is None:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
        self.tree.blockSignals(False)
        running = sum(not r.done for r in runs)
        self.state_label.setText(f"{len(runs)}개" + (f" · 진행 중 {running}개 — {self.POLL_MS // 1000}초마다 다시 읽습니다"
                                                    if running else "") if runs else "아직 실행이 없습니다")
        self.timer.start() if running else self.timer.stop()
        now = self._run()
        old = before.get(now.id) if now else None
        if now and (self._detail_of != now.id or not old or (old.status, old.conclusion) != (now.status, now.conclusion)
                    or not now.done):
            self._load_detail()  # 고른 실행이 바뀌었거나 아직 돌고 있을 때만 자세한 내용을 다시 읽는다
        self._sync_buttons()

    def _failed(self, slug: str, message: str) -> None:
        if slug != self.slug:
            return
        self._failures += 1
        if self._failures >= self.MAX_FAILURES:  # 잠깐 끊긴 것이면 계속 따라간다
            self.timer.stop()
        _show_read_failure(self.state_label, message)

    def _sync_buttons(self) -> None:
        r = self._run()
        self.rerun_btn.setEnabled(bool(r and r.done))
        self.rerun_failed_btn.setEnabled(bool(r and r.done and r.conclusion not in ("success", "skipped")))

    def _selected(self) -> None:
        self._sync_buttons()
        self._load_detail()

    def _load_detail(self) -> None:
        r, slug = self._run(), self.slug
        if r is None:
            self.detail.clear()
            return
        if self._detail_of != r.id:
            self.detail.setPlainText("읽는 중…")
        self._detail_of = r.id

        def show(text: str) -> None:
            if slug == self.slug and self._detail_of == r.id:
                bar = self.detail.verticalScrollBar()
                pos = bar.value()
                self.detail.setPlainText(text)
                bar.setValue(pos)

        run_async(lambda: GH.run_detail(slug, r.id), show, lambda msg: show(f"읽기 실패: {msg}"))

    def open_selected(self) -> None:
        r = self._run()
        QDesktopServices.openUrl(QUrl(r.url if r and r.url else f"https://github.com/{self.slug}/actions"))

    def _ask_rerun(self, failed_only: bool) -> None:
        r = self._run()
        if r is None:
            return
        what = "실패한 작업만" if failed_only else "모든 작업을"
        if QMessageBox.question(self, "다시 실행", plain(f"「{r.workflow}」 {r.title}\n{what} 다시 실행할까요?")
                                ) == QMessageBox.StandardButton.Yes:
            self.rerun(failed_only)

    def rerun(self, failed_only: bool = False) -> None:
        r, slug = self._run(), self.slug
        self.state_label.setText("다시 실행을 요청하는 중…")
        run_async(lambda: GH.run_rerun(slug, r.id, failed_only), lambda _none: self._fetch(),
                  lambda msg: (self._fetch(), warn(self, "다시 실행", msg)))


class FileVersionWindow(QDialog):
    """어느 한 시점의 파일 내용을 소스 색을 입혀 보여 주는 창."""

    def __init__(self, parent, repo: Path, v: G.FileVersion):
        super().__init__(parent)
        self.setWindowTitle(f"{v.path} — {v.short} ({v.date})")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(940, 720)
        info = label(f"{v.date} · {v.author} · {v.short} — {v.subject}", "muted")
        info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.view = TextView()
        self.view.set_code(G.file_at(repo, v.sha, v.path), v.path)
        foot = QHBoxLayout()
        foot.addStretch()
        foot.addWidget(button("닫기", self.close))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.addWidget(info)
        lay.addWidget(self.view)
        lay.addLayout(foot)
        lay.addWidget(TransferBar(self))


class DiffWindow(QDialog):
    """두 버전의 차이를 보여 주는 창."""

    def __init__(self, parent, title: str, text: str):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(940, 720)
        self.view = TextView(diff=True)
        self.view.setPlainText(text or "두 버전의 내용이 같습니다.")
        foot = QHBoxLayout()
        foot.addStretch()
        foot.addWidget(button("닫기", self.close))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.addWidget(label(title, "muted"))
        lay.addWidget(self.view)
        lay.addLayout(foot)
        lay.addWidget(TransferBar(self))


class FileTab(_WorkTab):
    """왼쪽에서 고른 파일이 바뀌어 온 이력."""

    def __init__(self):
        super().__init__()
        self.file: Path | None = None
        self.rel: str | None = None  # 저장소 안에서의 지금 경로
        self.path_label = label("왼쪽에서 파일을 고르면 그 파일이 바뀐 이력이 보입니다.", "muted")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.versions = QTreeWidget()
        self.versions.setHeaderLabels(["메시지", "작성자", "날짜", "해시"])
        self.versions.setRootIsDecorated(False)
        self.versions.setUniformRowHeights(True)
        # 두 항목을 함께 고르면(Ctrl·Shift·Cmd) 서로 비교할 수 있다
        self.versions.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        for col, width in enumerate([360, 90, 150]):
            self.versions.setColumnWidth(col, width)
        self.versions.currentItemChanged.connect(lambda *_: self._show())
        self.versions.itemDoubleClicked.connect(lambda *_: self.open_version())
        self.versions.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.versions.customContextMenuRequested.connect(self._context_menu)
        self.whole = QCheckBox("그 시점의 파일 전체 보기")
        self.whole.toggled.connect(lambda _on: self._show())
        self.view = TextView(diff=True)

        bottom = QWidget()
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(self.whole)
        bl.addWidget(self.view)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.versions)
        split.addWidget(bottom)
        split.setSizes([220, 360])
        lay = QVBoxLayout(self)
        lay.addWidget(self.path_label)
        lay.addWidget(split)

    def load(self, repo: Path, _st: G.RepoStatus) -> None:
        self.repo = repo
        self._reload()

    def show_file(self, path: Path) -> None:
        self.file = path
        self._reload()

    def _reload(self) -> None:
        self.versions.clear()
        self.view.clear()
        if self.file is None:
            return
        if self.repo is None or self.repo not in self.file.parents:
            self.path_label.setText(f"{self.file} — 고른 저장소 안의 파일이 아닙니다.")
            return
        rel = self.rel = self.file.relative_to(self.repo).as_posix()
        found = G.file_log(self.repo, rel)
        for v in found:
            item = QTreeWidgetItem([v.subject, v.author, v.date, v.short])
            item.setData(0, _DATA, v)
            self.versions.addTopLevelItem(item)
        if found:
            self.path_label.setText(f"{rel} — 이 파일이 바뀐 커밋 {len(found)}개")
            self.versions.setCurrentItem(self.versions.topLevelItem(0))
        else:
            self.path_label.setText(f"{rel} — 아직 커밋된 적이 없는 파일입니다.")

    def _show(self) -> None:
        item = self.versions.currentItem()
        if item is None or self.repo is None:
            return
        v: G.FileVersion = item.data(0, _DATA)
        try:
            text = (G.file_at(self.repo, v.sha, v.path) if self.whole.isChecked()
                    else G.commit_diff(self.repo, v.sha, v.path))
        except G.GitError as e:
            text = str(e)
        self.view.setPlainText(text)

    def _version(self) -> G.FileVersion | None:
        item = self.versions.currentItem()
        return item.data(0, _DATA) if item and self.repo else None

    def _context_menu(self, pos) -> None:
        if self.versions.itemAt(pos) is None:
            return
        menu = QMenu(self)
        menu.addAction("이 시점의 파일 열람").triggered.connect(lambda _checked=False: self.open_version())
        menu.addAction("지금 파일과 비교").triggered.connect(lambda _checked=False: self.compare_working())
        two = menu.addAction("고른 두 버전 비교")
        two.setEnabled(len(self.versions.selectedItems()) == 2)
        two.triggered.connect(lambda _checked=False: self.compare_selected())
        menu.addSeparator()
        menu.addAction("이 파일만 이 버전으로 되돌리기…").triggered.connect(
            lambda _checked=False: self._ask_restore())
        menu.exec(self.versions.viewport().mapToGlobal(pos))

    def open_version(self) -> FileVersionWindow | None:
        """고른 시점의 파일 내용을 새 창으로 연다."""
        v = self._version()
        if v is None:
            return None
        window = FileVersionWindow(self, self.repo, v)
        window.show()
        return window

    def _open_diff(self, title: str, fn, *args) -> DiffWindow | None:
        try:
            window = DiffWindow(self, title, fn(self.repo, *args))
        except G.GitError as e:
            warn(self, "버전 비교", str(e))
            return None
        window.show()
        return window

    def compare_working(self) -> DiffWindow | None:
        """고른 시점과 지금 작업 폴더의 파일을 비교한다."""
        v = self._version()
        if v is None:
            return None
        return self._open_diff(f"{self.rel} — {v.short} ({v.date}) → 지금 파일", G.diff_with_working, v, self.rel)

    def compare_selected(self) -> DiffWindow | None:
        """함께 고른 두 시점을 비교한다. 오래된 쪽에서 새로운 쪽으로의 변화를 보여 준다."""
        rows = sorted(self.versions.selectedItems(), key=self.versions.indexOfTopLevelItem)
        if len(rows) != 2 or self.repo is None:
            return None
        new, old = (r.data(0, _DATA) for r in rows)  # 목록은 최신이 위
        return self._open_diff(f"{self.rel} — {old.short} ({old.date}) → {new.short} ({new.date})",
                               G.diff_versions, old, new)

    def _ask_restore(self) -> None:
        v = self._version()
        if v is None:
            return
        repo, rel = self.repo, self.rel  # 묻는 사이에 화면이 다시 읽혀도 지금 고른 버전으로 되돌린다
        answer = QMessageBox.question(
            self, "파일 되돌리기",
            plain(f"{self.rel} 파일만 {v.date} 「{v.subject}」 시점의 내용으로 바꿉니다.\n\n"
                  "커밋은 하지 않습니다. 「변경 사항」 탭에서 확인한 뒤 커밋하세요.\n"
                  "이 파일에 커밋하지 않은 변경이 있으면 사라집니다."))
        if answer == QMessageBox.StandardButton.Yes:
            self._work("파일 되돌리기", lambda repo: G.restore_file(repo, v.sha, v.path, rel), repo=repo)


class RepoPanel(QWidget):
    statusChanged = Signal(object)  # RepoStatus
    conflictRequested = Signal(object, object, bool)  # 저장소, 커밋 메시지(None 가능), push 여부
    remoteChecked = Signal(object, str)  # 원격을 확인한 저장소, 실패한 까닭(성공이면 빈 글)

    def __init__(self):
        super().__init__()
        self.repo: Path | None = None
        self.status: G.RepoStatus | None = None

        self.setObjectName("card")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.title = label(name="title")
        self.branch_chip = label(name="chip")
        self.sub = label(name="muted")
        self.busy = label(name="muted")
        self.pull_btn = button("↓  Pull")
        self.push_btn = button("↑  Push")
        self.conflict_btn = button("충돌 해결…", kind="danger")
        self.reload_btn = button("새로 고침")
        self.pull_btn.clicked.connect(lambda: self._network("pull 하는 중…", S.pull_repo, self.repo))
        self.push_btn.clicked.connect(lambda: self._network("push 하는 중…", S.push_repo, self.repo))
        self.conflict_btn.clicked.connect(
            lambda: self.conflictRequested.emit(self.repo, None, False))
        self.reload_btn.clicked.connect(self.refresh)
        self.reload_btn.setToolTip("이 저장소의 상태를 다시 읽고, fetch 해 원격과의 앞섬·뒤처짐도 새로 계산")

        head = QHBoxLayout()
        names = QVBoxLayout()
        names.setSpacing(6)
        names.addWidget(self.title)
        meta = QHBoxLayout()
        meta.addWidget(self.branch_chip)
        meta.addWidget(self.sub)
        meta.addStretch()
        names.addLayout(meta)
        head.addLayout(names, 1)
        for w in (self.busy, self.conflict_btn, self.pull_btn, self.push_btn, self.reload_btn):
            head.addWidget(w)

        self.changes = ChangesTab()
        self.gitignore = GitignoreTab()
        self.history = HistoryTab()
        self.branches = BranchTab()
        self.pages = PagesTab()
        self.releases = ReleaseTab()
        self.actions = ActionsTab()
        self.file = FileTab()
        self.tabs = QTabWidget()
        for tab, text in ((self.changes, "변경 사항"), (self.gitignore, ".gitignore"), (self.history, "히스토리"),
                           (self.branches, "브랜치"), (self.pages, "GitHub Pages"), (self.releases, "릴리스"), (self.actions, "Actions"),
                           (self.file, "파일 히스토리")):
            self.tabs.addTab(tab, text)
        self.tabs.currentChanged.connect(lambda _i: self._load_tab())
        self.changes.changed.connect(self.reload)
        self.changes.pushRequested.connect(lambda repo: self._network("push 하는 중…", S.push_repo, repo))
        self.branches.conflicted.connect(lambda repo: self.conflictRequested.emit(repo, None, False))
        self.gitignore.changed.connect(self.reload)
        for tab in (self.changes, self.history, self.branches, self.file):
            tab.worked.connect(self._worked)

        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(16, 14, 16, 12)
        bl.setSpacing(10)
        bl.addLayout(head)
        bl.addWidget(self.tabs)
        empty = label("왼쪽에서 저장소를 고르면 여기에서 관리할 수 있습니다.", "muted")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.stack = QStackedWidget()
        self.stack.addWidget(empty)
        self.stack.addWidget(body)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.stack)

    def set_gh_state(self, state: tuple[bool, str]) -> None:
        self.pages.gh_state = self.releases.gh_state = self.actions.gh_state = state
        if self.repo and self.tabs.currentWidget() in (self.pages, self.releases, self.actions):
            self._load_tab()

    def set_repo(self, repo: Path | None) -> None:
        if repo != self.repo and self.pull_btn.isEnabled():  # 하는 중인 pull·push 의 글은 끝날 때까지 둔다
            self.busy.setText("")
        self.repo = repo
        self.stack.setCurrentIndex(1 if repo else 0)
        if repo:
            self.reload()

    def show_file(self, path: Path, switch: bool) -> None:
        self.file.repo = self.repo  # 파일 탭이 열려 있지 않아도 어느 저장소의 파일인지 알게 한다
        self.file.show_file(path)
        if switch:
            self.tabs.setCurrentWidget(self.file)

    def reload(self) -> None:
        if not self.repo:
            return
        st = self.status = G.get_status(self.repo)
        self.title.setText(self.repo.name)
        branch = st.branch or "분리된 HEAD"
        tracking = f"  →  {st.upstream}" if st.upstream else ""
        self.branch_chip.setText(f"{branch}{tracking}")
        self.sub.setText(G.status_text(st))
        self.conflict_btn.setVisible(st.in_progress == "merge")
        self._load_tab()
        self.statusChanged.emit(st)

    def refresh(self) -> None:
        """「새로 고침」 버튼: 로컬 상태를 바로 다시 읽고, 원격(fetch)까지 확인해 한 번 더 읽는다."""
        repo = self.repo
        if not repo:
            return
        self.reload()
        self.busy.setText("원격을 확인하는 중…")
        self.busy.setToolTip("")

        def done(error: str) -> None:
            self.busy.setText("")
            self.remoteChecked.emit(repo, error)
            if repo == self.repo:
                self.reload()
                if error:  # 앞섬·뒤처짐이 지난번 확인한 값 그대로라는 것을 알린다
                    self.busy.setText("원격 확인 실패")
                    self.busy.setToolTip(plain(error))

        run_async(lambda: S.fetch_error(repo), done, done, target=repo, reads_only=True)

    def _worked(self, repo: Path) -> None:
        """탭의 작업이 끝났다. 그사이 다른 저장소로 옮겼으면 왼쪽 목록의 상태만 새로 읽는다."""
        if repo == self.repo:
            self.reload()
        else:
            self.statusChanged.emit(G.get_status(repo))

    def _load_tab(self) -> None:
        if self.repo and self.status:
            tab = self.tabs.currentWidget()
            tab.load(self.repo, self.status)
            if isinstance(tab, _WorkTab):
                tab.sync_lock()

    def _network(self, label: str, fn, repo: Path) -> None:
        self.busy.setText(label)
        self.pull_btn.setEnabled(False)
        self.push_btn.setEnabled(False)
        name = "Pull" if fn is S.pull_repo else "Push"
        run_async(lambda: fn(repo), lambda r: self._network_done(repo, r, name),
                  lambda msg: self._network_done(repo, S.SyncResult(repo, Outcome.FAILED, msg), name), target=repo)

    def _network_done(self, repo: Path, result: S.SyncResult, name: str) -> None:
        journal.record(name, result)
        self.busy.setText("")
        self.pull_btn.setEnabled(True)
        self.push_btn.setEnabled(True)
        if repo == self.repo:
            self.reload()
        if result.outcome is Outcome.CONFLICT:
            self.conflictRequested.emit(repo, None, False)
        elif result.outcome is not Outcome.SUCCESS:
            warn(self, f"{repo.name}: {result.outcome.value}", result.detail)
        elif repo == self.repo:
            self.busy.setText(result.detail)
