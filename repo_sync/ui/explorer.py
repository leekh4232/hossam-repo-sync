"""왼쪽 패널: 저장소 목록과 파일 탐색."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFileDialog, QFileIconProvider, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QSizePolicy,
                               QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from ..core import opener, remove
from ..core import repos as R
from ..core.git import RepoStatus, git_name, is_tracked, repo_of, skip_reason, status_text
from ..core.gitignore import file_pattern
from ..core.sync import ACTIONS
from .common import (ARROWS, BADGES, BLUE, GRAY, GREEN, ORANGE, RED, ArrowDelegate, BadgeDelegate, label, plain,
                     run_async)
from .repo_panel import ignore_menu
from .theme import warning_icon

_PATH = Qt.ItemDataRole.UserRole
_MISSING = Qt.ItemDataRole.UserRole + 1  # 없는 폴더 줄의 등록 경로. 오른쪽 클릭 「등록 해제」에만 쓴다
_IS_DIR = Qt.ItemDataRole.UserRole + 2
_LOADED = Qt.ItemDataRole.UserRole + 3  # 펼친 적이 있어 실제 내용이 들어 있는 줄


def status_badges(st: RepoStatus) -> list[tuple[str, object]]:
    """저장소 상태를 색 배지로 나눈다."""
    if st.error:
        return [("읽기 실패", RED)]
    out = []
    if st.conflicted:
        out.append((f"충돌 {len(st.conflicted)}", RED))
    elif st.in_progress:
        out.append((skip_reason(st), RED))
    elif st.change_count:
        out.append((f"변경 {st.change_count}", ORANGE))
    if st.ahead:
        out.append((f"↑ {st.ahead}", BLUE))
    if st.behind:
        out.append((f"↓ {st.behind}", BLUE))
    if st.branch is None:
        out.append(("분리된 HEAD", GRAY))
    elif st.upstream is None:
        out.append(("추적 없음", GRAY))
    out = out or [("최신", GREEN)]
    if st.ssh_key:  # 칸이 좁아도 잘리지 않게 짧게, 맨 앞에. 어떤 키인지는 말풍선에 적는다
        out.insert(0, ("키", GRAY))
    return out


# 저장소 목록을 상태로 걸러 보는 기준
_FILTERS = [
    ("모든 저장소", lambda st: True),
    ("손볼 저장소", lambda st: bool(st.error or st.dirty or st.ahead or st.behind or st.in_progress)),
    ("변경 있음", lambda st: st.dirty),
    ("올릴 커밋 있음", lambda st: st.ahead > 0),
    ("뒤처짐", lambda st: st.behind > 0),
    ("충돌·진행 중", lambda st: bool(st.conflicted or st.in_progress)),
]


def _touches(files: frozenset[str], names: set[str]) -> bool:
    """files 에 names(같은 것을 적는 이름들)의 파일이 있거나, 그 폴더 안의 파일이 있는가."""
    return not names.isdisjoint(files) or any(f.startswith(tuple(n + "/" for n in names)) for f in files)


class Explorer(QWidget):
    repoChanged = Signal(object)  # Path | None
    fileSelected = Signal(object)  # Path
    fileOpened = Signal(object)  # Path, 두 번 눌러 연 파일
    actionRequested = Signal(object, str)  # list[Path] 저장소들, 작업 종류(sync / pull / commit / push / commit_push)
    sshKeyRequested = Signal(object, bool)  # list[Path] 저장소들, True 지정 / False 해제
    deleteRequested = Signal(object)  # list[Path] 저장소들. 한 번만 묻는다
    resetRequested = Signal(object)  # list[Path] 저장소들. 커밋 이력을 초기화한다. 한 번만 묻는다
    discardRequested = Signal(object)  # list[Path] 파일들. 한 번만 묻는다
    ignoreRequested = Signal(object, object, object)  # 저장소, .gitignore 에 더할 줄 목록, 고른 파일들(저장소 기준 경로)
    groupToggled = Signal(object, str, bool)  # 저장소, 그룹 이름(없으면 새로 만듦), 넣기 / 빼기
    unregisterRequested = Signal(object)  # list[Path] 저장소들. 관리 대상에서만 빼고 파일은 그대로 둔다
    foldersAdded = Signal(object)  # list[Path], 끌어다 놓거나 「저장소 추가」로 고른 폴더. 저장소로 등록한다

    def __init__(self):
        super().__init__()
        self.config = R.Config()
        self.root: Path | None = None  # None 이면 저장소 목록
        self.statuses: dict[Path, RepoStatus] = {}
        self.missing: list[Path] = []  # 폴더가 없는 등록 저장소. 경고 줄로만 보인다
        self.checked: set[Path] = set()
        self._history: list[Path | None] = []
        self._repo: Path | None = None
        self._icons = QFileIconProvider()
        self._filling = False

        self.setObjectName("card")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.back_btn = QToolButton(text="←  뒤로")
        self.up_btn = QToolButton(text="↑  위로")
        self.home_btn = QToolButton(text="☰  저장소 목록")
        for b in (self.back_btn, self.up_btn, self.home_btn):
            b.setObjectName("nav")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.clicked.connect(self.go_back)
        self.up_btn.clicked.connect(self.go_up)
        self.home_btn.clicked.connect(lambda: self.navigate(None))
        nav = QHBoxLayout()
        for b in (self.back_btn, self.up_btn, self.home_btn):
            nav.addWidget(b)
        nav.addStretch()

        self.path_label = label()
        self.path_label.setObjectName("muted")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        # 긴 경로가 왼쪽 패널을 밀어 넓히지 않게 한다
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.check_all = QCheckBox("전체 선택 (일괄 동기화 대상)")
        self.check_all.clicked.connect(self._toggle_all)
        self.search = QLineEdit(placeholderText="저장소 이름으로 찾기")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _text: self._apply_filter())
        self.filter = QComboBox()  # 상태로 걸러 보기, 그 뒤에 그룹으로 걸러 보기
        self.filter.addItems([name for name, _match in _FILTERS])
        self.filter.setToolTip("목록에 보일 저장소를 상태나 그룹으로 고름")
        self.filter.currentIndexChanged.connect(lambda _i: self._apply_filter())
        add_btn = QToolButton(text="+ 저장소 추가")
        add_btn.setObjectName("addRepo")
        add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        add_btn.setToolTip("폴더 선택창에서 Git 저장소를 골라 등록함")
        add_btn.clicked.connect(self._choose_repo)
        self.find_row = QWidget()
        find = QHBoxLayout(self.find_row)
        find.setContentsMargins(0, 0, 0, 0)
        find.addWidget(self.search, 1)
        find.addWidget(QLabel("보기"))
        find.addWidget(self.filter)
        find.addWidget(add_btn)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["이름", "상태", "↑↓"])
        self.tree.setObjectName("flat")
        head = self.tree.header()
        head.setStretchLastSection(False)
        self.tree.setMinimumWidth(350)  # 배지가 많은 줄에서도 이름이 읽힐 만큼 남긴다
        self._name_width = 250  # 사용자가 끌어서 정한 이름 칸 너비. 좁아서 줄여 보일 때도 기억한다
        self._fitting = False
        head.sectionResized.connect(self._name_resized)
        self.tree.viewport().installEventFilter(self)
        head.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        head.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        head.resizeSection(2, 52)
        head.model().setHeaderData(2, Qt.Orientation.Horizontal, "올릴 것(↑) · 받을 것(↓)", Qt.ItemDataRole.ToolTipRole)
        self.tree.setItemDelegateForColumn(1, BadgeDelegate(self.tree))
        self.tree.setItemDelegateForColumn(2, ArrowDelegate(self.tree))
        self.tree.setUniformRowHeights(True)
        self.tree.itemExpanded.connect(self._expand)
        self.tree.itemDoubleClicked.connect(self._double_clicked)
        self.tree.currentItemChanged.connect(self._current_changed)
        self.tree.itemChanged.connect(self._item_changed)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        # 목록 자체는 끌어 놓기를 받지 않으므로 그 위에 놓은 것도 이 창이 받는다
        self.setAcceptDrops(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.addLayout(nav)
        lay.addWidget(self.path_label)
        lay.addWidget(self.find_row)
        lay.addWidget(self.check_all)
        lay.addWidget(self.tree)

    # ------------------------------------------------------------ 칸 너비

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Resize:
            self._fit_name()
        return super().eventFilter(obj, event)

    def _name_resized(self, col: int, _old: int, width: int) -> None:
        if col == 0 and not self._fitting:
            self._name_width = width
            self._fit_name()

    def _fit_name(self) -> None:
        """이름 칸을 정한 너비로 두되, 상태 배지와 ↑↓ 가 잘리지 않는 데까지만 넓힌다."""
        room = self.tree.viewport().width() - self.tree.sizeHintForColumn(1) - self.tree.columnWidth(2)
        self._fitting = True
        self.tree.header().resizeSection(0, max(min(self._name_width, room), 0))
        self._fitting = False

    # ------------------------------------------------------------ 바깥에서 부르는 것

    def set_config(self, config: R.Config, keep: bool = False) -> None:
        """관리 대상을 바꾼다. keep 이면 그룹만 바뀐 것으로 보고 목록·체크·이동 기록을 그대로 둔다."""
        self.config = config
        current = self.filter.currentText()
        self.filter.blockSignals(True)
        self.filter.clear()
        self.filter.addItems([name for name, _match in _FILTERS] + [f"그룹: {g.name}" for g in config.groups])
        self.filter.setCurrentIndex(max(self.filter.findText(current), 0))
        self.filter.blockSignals(False)
        if keep:
            self._apply_filter()
            return
        self.statuses = {}
        self.missing = []
        self.checked.clear()
        self._history.clear()
        self.root = None
        self._populate()

    def set_repos(self, statuses: list[RepoStatus], missing: list[Path] | None = None) -> None:
        """새로 훑은 결과를 반영한다. 저장소 구성이 같으면 펼친 상태를 유지하고 상태 글자만 바꾼다.

        missing 은 폴더가 없는 등록 저장소다. None 이면 지금 것을 그대로 둔다.
        """
        same = list(self.statuses) == [s.path for s in statuses] and missing in (None, self.missing)
        if missing is not None:
            self.missing = missing
        self.statuses = {s.path: s for s in statuses}
        self.checked &= set(self.statuses)
        if same:
            self._refresh_status_cells()
        else:
            self._populate()

    def update_status(self, st: RepoStatus) -> None:
        if st.path in self.statuses:
            self.statuses[st.path] = st
            self._refresh_status_cells()

    def checked_repos(self) -> list[Path]:
        """체크한 저장소. 찾기·걸러 보기로 가려진 저장소는 체크되어 있어도 넣지 않는다."""
        return [p for p in self.statuses if p in self.checked and self._visible(p)]

    def _visible(self, repo: Path) -> bool:
        word = self.search.text().strip().lower()
        if word not in repo.name.lower():
            return False
        i = self.filter.currentIndex()
        if i >= len(_FILTERS):  # 그룹으로 걸러 보기
            return R.real(repo) in self.config.groups[i - len(_FILTERS)].members()
        return _FILTERS[max(i, 0)][1](self.statuses[repo])

    def _apply_filter(self) -> None:
        if self.root is not None:
            self._fit_name()
            return
        # 없는 폴더 줄은 이름으로 찾을 때와 「모든 저장소」·「손볼 저장소」에서만 보인다
        word = self.search.text().strip().lower()
        show_missing = self.filter.currentIndex() <= 1
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            path = item.data(0, _PATH)
            item.setHidden(not (self._visible(path) if path is not None
                                else show_missing and word in item.text(0).lower()))
        self._fit_name()
        self._sync_check_all()

    def drop_repo(self, repo: Path) -> None:
        """지운 저장소를 목록(없는 폴더 줄 포함)과 「뒤로」 기록에서 뺀다."""
        self._history = [p for p in self._history if p is None or (p != repo and repo not in p.parents)]
        self.set_repos([st for p, st in self.statuses.items() if p != repo], [p for p in self.missing if p != repo])

    def current_repo(self) -> Path | None:
        return self._repo

    # ------------------------------------------------------------ 이동

    def navigate(self, root: Path | None, record: bool = True) -> None:
        if root == self.root:
            return
        if record:
            self._history.append(self.root)
        self.root = root
        self._populate()

    def go_back(self) -> None:
        if self._history:
            self.navigate(self._history.pop(), record=False)

    def go_up(self) -> None:
        if self.root is None:
            return
        parent = self.root.parent
        # 보고 있는 저장소 안이면 한 칸 위로, 그 밖으로는 나가지 않고 저장소 목록으로 간다
        repo = repo_of(self.root, list(self.statuses))
        inside = repo is not None and (parent == repo or repo in parent.parents)
        self.navigate(parent if inside else None)

    # ------------------------------------------------------------ 그리기

    def _populate(self) -> None:
        self._filling = True
        self.tree.clear()
        at_home = self.root is None
        if at_home:
            for path, st in self.statuses.items():
                item = self._make_item(path, True)
                item.setToolTip(0, plain(str(path)))
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(0, Qt.CheckState.Checked if path in self.checked
                                   else Qt.CheckState.Unchecked)
                self.tree.addTopLevelItem(item)
            for path in self.missing:
                self.tree.addTopLevelItem(self._missing_item(path))
        else:
            self._sync_entries(self.tree.invisibleRootItem(), self.root)
        self._filling = False
        # 저장소 목록에서만 Ctrl(macOS 는 ⌘)·Shift 클릭으로 여러 저장소를 고른다
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection if at_home
                                   else QAbstractItemView.SelectionMode.SingleSelection)
        self.check_all.setVisible(at_home)
        self.find_row.setVisible(at_home)
        self._apply_filter()
        self._sync_check_all()
        self.back_btn.setEnabled(bool(self._history))
        self.up_btn.setEnabled(not at_home)
        self.home_btn.setEnabled(not at_home)
        self.path_label.setText(self.config.summary() if at_home else str(self.root))
        self.path_label.setToolTip(plain(self.path_label.text()))
        if at_home:  # 목록으로 돌아와도 보고 있던 저장소는 그대로 둔다
            self._set_repo(self._repo if self._repo in self.statuses else None)
        else:
            self._set_repo(repo_of(self.root, list(self.statuses)))

    def _make_item(self, path: Path, is_dir: bool, label: str | None = None) -> QTreeWidgetItem:
        item = QTreeWidgetItem([label or path.name, ""])
        item.setData(0, _PATH, path)
        item.setData(0, _IS_DIR, is_dir)
        kind = QFileIconProvider.IconType.Folder if is_dir else QFileIconProvider.IconType.File
        item.setIcon(0, self._icons.icon(kind))
        if is_dir:
            item.addChild(QTreeWidgetItem(["…"]))  # 펼칠 때 실제 내용으로 바꾼다
        self._paint_status(item)
        return item

    def _missing_item(self, path: Path) -> QTreeWidgetItem:
        """폴더가 없는 등록 경로의 경고 줄. _PATH 를 담지 않아 열기·체크에서 빠지고, 오른쪽 클릭 메뉴는 등록 해제만 둔다."""
        item = QTreeWidgetItem([path.name or str(path), ""])
        item.setIcon(0, warning_icon())
        item.setData(0, _MISSING, path)
        item.setData(1, BADGES, [("폴더 없음", ORANGE)])
        tip = (f"폴더를 찾을 수 없음: {path}\n등록되어 있지만 폴더가 없어 동기화·상태 확인에서 건너뜁니다.\n"
               "폴더가 다시 생기면 새로 고칠 때 경고가 사라집니다. 등록은 오른쪽 클릭 「등록 해제…」나 「관리 대상」에서 풀 수 있습니다.")
        for col in range(self.tree.columnCount()):
            item.setToolTip(col, plain(tip))
        return item

    def _entries(self, folder: Path) -> list[tuple[Path, bool]]:
        """폴더 안의 (경로, 폴더인지). 폴더 먼저, 이름 순서."""
        try:
            entries = [e for e in os.scandir(folder) if self._shown(folder, e.name)]
        except OSError:
            return []
        entries.sort(key=lambda e: (not e.is_dir(), e.name.lower(), e.name))
        return [(Path(e.path), e.is_dir()) for e in entries]

    def _sync_entries(self, parent: QTreeWidgetItem, folder: Path) -> None:
        """parent 아래 줄들을 folder 의 지금 내용에 맞춘다. 그대로 있는 줄은 건드리지 않아 펼침과 선택이 남는다."""
        entries = self._entries(folder)
        wanted = set(entries)
        for i in reversed(range(parent.childCount())):
            child = parent.child(i)
            if (child.data(0, _PATH), child.data(0, _IS_DIR)) not in wanted:
                parent.takeChild(i)
        for i, (path, is_dir) in enumerate(entries):
            child = parent.child(i)
            if child is None or child.data(0, _PATH) != path:
                parent.insertChild(i, self._make_item(path, is_dir))
        parent.setData(0, _LOADED, True)

    def _shown(self, folder: Path, name: str) -> bool:
        """.git 은 숨긴다. .DS_Store 도 숨기되, git 이 추적하거나 새 파일로 잡은 것은 보인다."""
        if name == ".git":
            return False
        if name != ".DS_Store":
            return True
        repo = repo_of(folder, list(self.statuses))
        if repo is None:
            return False
        untracked = self.statuses[repo].untracked
        rel = git_name(repo, folder / name, untracked)
        return rel in untracked or is_tracked(repo, rel)

    def _paint_arrows(self, item: QTreeWidgetItem) -> None:
        """이 항목(저장소·폴더·파일)을 올려야 하면 ↑, 받아야 하면 ↓. 폴더는 안의 파일 하나라도 해당되면 표시한다."""
        path = item.data(0, _PATH)
        repo = repo_of(path, list(self.statuses))
        arrows = []
        st = self.statuses.get(repo) if repo else None
        if st and not st.error:
            if path == repo:
                up, down = bool(st.ahead or st.push_files), bool(st.behind)
            else:
                names = {path.relative_to(repo).as_posix(), git_name(repo, path)}
                up = _touches(st.push_files, names)
                down = _touches(st.behind_files, names)
            if up:
                arrows.append(("↑", ORANGE))
            if down:
                arrows.append(("↓", BLUE))
        item.setData(2, ARROWS, arrows)
        tips = [t for t, on in (("↑ GitHub 에 올려야 함 (커밋하지 않은 변경 또는 올리지 않은 커밋)", ("↑", ORANGE) in arrows),
                                ("↓ GitHub 에서 받아야 함", ("↓", BLUE) in arrows)) if on]
        item.setToolTip(2, "\n".join(tips))

    def _paint_status(self, item: QTreeWidgetItem) -> None:
        self._paint_arrows(item)
        st = self.statuses.get(item.data(0, _PATH))
        if st:
            item.setText(1, status_text(st))
            item.setData(1, BADGES, status_badges(st))
            tip = st.error or (f"브랜치 {st.branch}" if st.branch else "분리된 HEAD")
            item.setToolTip(1, plain(f"{tip}\n이 저장소의 SSH 키  {st.ssh_key}" if st.ssh_key else tip))

    def _refresh_status_cells(self) -> None:
        self._filling = True
        if self.root is not None:
            self._sync_entries(self.tree.invisibleRootItem(), self.root)
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item.data(0, _PATH) is not None:
                self._paint_status(item)
            if item.data(0, _LOADED) and (item.isExpanded() or not item.childCount()):  # 접힌 것은 펼칠 때 다시 읽는다
                self._sync_entries(item, item.data(0, _PATH))
            stack.extend(item.child(i) for i in range(item.childCount()))
        self._filling = False
        self._apply_filter()  # 상태가 바뀌면 걸러 보기 결과도 달라진다

    # ------------------------------------------------------------ 이벤트

    def _expand(self, item: QTreeWidgetItem) -> None:
        self._filling = True
        self._sync_entries(item, item.data(0, _PATH))
        self._filling = False
        self._fit_name()

    def _double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        path = item.data(0, _PATH)
        if path is None:
            return
        if path.is_dir():
            self.navigate(path)
        else:
            self.fileOpened.emit(path)

    def _current_changed(self, item: QTreeWidgetItem | None, _prev) -> None:
        path = item.data(0, _PATH) if item else None
        if path is None or self._filling:  # 목록을 비우는 동안 Qt 가 남은 항목을 차례로 고르는 것은 무시한다
            return
        self._set_repo(repo_of(path, list(self.statuses)))
        if path.is_file():
            self.fileSelected.emit(path)

    def _context_menu(self, pos) -> None:
        """오른쪽 클릭 메뉴. 여러 개를 골라도 한 개 메뉴와 같은 항목을 같은 순서로 두고, 고른 것 모두에 적용한다.

        항목이 없는 빈 곳이면 저장소 추가 메뉴를, 저장소 안의 파일이면 변경 버리기와 .gitignore 에 더하기도 보여 준다.
        누른 줄이 저장소 줄이면 고른 저장소 줄만, 파일·폴더 줄이면 고른 파일·폴더 줄만 대상으로 본다.
        """
        item = self.tree.itemAt(pos)
        menu = QMenu(self)
        if item is None:  # 항목이 없는 빈 곳: 「+ 저장소 추가」 단추와 같은 일을 한다
            menu.addAction("저장소 추가…").triggered.connect(self._choose_repo)
            menu.exec(self.tree.viewport().mapToGlobal(pos))
            return
        if not item.isSelected():  # 고르지 않은 항목을 누르면 그 항목 하나로 고른다
            self.tree.setCurrentItem(item)
        is_repo = self._repo_row(item) is not None
        paths = self._chosen(is_repo)
        if not paths or (not is_repo and item.data(0, _PATH) is None):  # 펼치기 전 자리 표시 줄
            return
        if is_repo and len(paths) == 1 and item.data(0, _MISSING) is None and not paths[0].exists():
            # 폴더가 이미 지워진 저장소는 git 을 부를 수 없으니 목록에서 빼는 메뉴만 둔다
            menu.addAction("폴더 삭제…").triggered.connect(lambda _checked=False: self.deleteRequested.emit(paths))
        elif is_repo and not all(p.exists() for p in paths):
            # 없는 폴더 줄이 섞이면 경고 줄 하나를 누를 때와 같이 등록 해제만 둔다. 폴더와 파일은 지우지 않는다
            menu.addAction("등록 해제…").triggered.connect(lambda _checked=False: self.unregisterRequested.emit(paths))
        else:
            self._fill_menu(menu, paths, is_repo)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _chosen(self, repos: bool) -> list[Path]:
        """고른 줄 가운데 보이는 저장소 줄(repos) 또는 파일·폴더 줄의 경로. 접힌 저장소 안에 남은 선택은 뺀다."""
        out = []
        for i in self.tree.selectedItems():
            parent, shown = i.parent(), not i.isHidden()
            while shown and parent is not None:
                shown, parent = parent.isExpanded() and not parent.isHidden(), parent.parent()
            repo = self._repo_row(i)
            path = repo if repos else i.data(0, _PATH)
            if shown and path is not None and (repo is not None) == repos:
                out.append(path)
        return out

    def _fill_menu(self, menu: QMenu, paths: list[Path], is_repo: bool) -> None:
        # 묶음 순서: git 작업 → 밖에서 열기 → 파일 작업 → 그룹·SSH 키 → 등록 해제·이력 초기화·삭제 → 속성
        if is_repo:
            for key, (text, _needs_message) in ACTIONS.items():
                menu.addAction(text).triggered.connect(
                    lambda _checked=False, k=key: self.actionRequested.emit(paths, k))
            menu.addSeparator()
        self._each(menu, opener.REVEAL_LABEL, opener.reveal, paths)
        self._each(menu, "터미널에서 열기", opener.open_terminal, paths)
        if is_repo:
            menu.addAction("VS Code로 열기").triggered.connect(lambda _checked=False: self._open_vscode(paths))
            menu.addAction("Claude Code로 열기").triggered.connect(lambda _checked=False: self._open_claude(paths))
            urls = [QUrl(u) for p in paths if (u := opener.github_url(p))]
            web = self._each(menu, "GitHub 페이지 열기", QDesktopServices.openUrl, urls)
            web.setEnabled(bool(urls))  # GitHub 저장소가 하나라도 있으면 그것만 연다
            self._add_repo_actions(menu, paths)
        else:
            self._add_file_actions(menu, paths)
        menu.addSeparator()
        self._each(menu, "속성", self._show_properties, paths)

    @staticmethod
    def _each(menu: QMenu, text: str, fn, targets: list):
        """누르면 targets 마다 fn 을 차례로 부르는 메뉴 항목."""
        act = menu.addAction(text)
        act.triggered.connect(lambda _checked=False: [fn(t) for t in targets])
        return act

    def _repo_row(self, item: QTreeWidgetItem) -> Path | None:
        """저장소 줄이면 그 저장소, 없는 폴더 줄이면 등록 경로, 그 밖이면 None."""
        path = item.data(0, _PATH)
        return path if path in self.statuses else item.data(0, _MISSING)

    def _show_properties(self, path: Path) -> None:
        if not path.exists():
            QMessageBox.information(self, "속성", plain(f"{path}\n\n이 경로가 더 이상 없어 속성 창을 열 수 없습니다."))
            return

        def failed(msg: str) -> None:
            QMessageBox.warning(self, "속성", plain(f"속성 창을 열지 못했습니다.\n\n{msg}"))
        if sys.platform == "win32":
            try:
                opener.show_properties(path)
            except RuntimeError as e:
                failed(str(e))
        else:  # macOS 는 Finder 가 답할 때까지 기다리므로 화면이 멈추지 않게 밖에서 부른다
            run_async(lambda: opener.show_properties(path), on_error=failed)

    def _open_vscode(self, repos: list[Path]) -> None:
        for repo in repos:
            if not opener.open_vscode(repo):  # 설치 여부는 저장소마다 같으니 한 번만 알린다
                QMessageBox.warning(self, "VS Code로 열기", "VS Code를 찾지 못했습니다. VS Code를 설치한 뒤 다시 해 보세요.")
                return

    def _open_claude(self, repos: list[Path]) -> None:
        # 데스크탑 앱이 없으면 터미널에서 claude CLI 를 띄우므로, 그것마저 없으면 미리 알린다
        if not opener.claude_desktop_installed() and not opener.claude_cli_installed():
            QMessageBox.warning(self, "Claude Code로 열기",
                                "Claude 데스크탑 앱도, claude 명령(Claude Code CLI)도 찾지 못했습니다.\n"
                                "둘 중 하나를 설치한 뒤 다시 해 보세요.")
            return
        for repo in repos:
            opener.open_claude(repo)

    def _add_file_actions(self, menu: QMenu, paths: list[Path]) -> None:
        """저장소 안의 파일만 고른 때(하나든 여럿이든) 변경 버리기와 .gitignore 에 더하기를 둔다."""
        by_repo: dict[Path, list[str]] = {}  # 저장소마다 고른 파일(저장소 기준 경로)
        repos = list(self.statuses)
        for path in paths:
            repo = repo_of(path, repos)
            if repo is None or not path.is_file():
                return
            known = {c.path for c in self.statuses[repo].unstaged}
            by_repo.setdefault(repo, []).append(git_name(repo, path, known))
        menu.addSeparator()
        discard = menu.addAction("변경 버리기…")
        discard.setEnabled(any(c.path in rels and c.code != "U"  # 버릴 변경이 있을 때만
                               for repo, rels in by_repo.items() for c in self.statuses[repo].unstaged))
        discard.triggered.connect(lambda _checked=False: self.discardRequested.emit(paths))
        if len(by_repo) == 1:  # 변경 사항 탭과 같은 메뉴: 하나면 무시하는 방법을 고르고, 여럿이면 그 파일들만
            (repo, rels), = by_repo.items()
            ignore_menu(menu, rels, lambda patterns, files: self.ignoreRequested.emit(repo, patterns, files))
        else:  # 저장소가 여럿이면 고른 파일들만 무시하는 줄을 저장소마다 더한다
            menu.addAction(f".gitignore에 추가 ({len(paths)}개 파일)").triggered.connect(
                lambda _checked=False: [self.ignoreRequested.emit(repo, [file_pattern("", r) for r in rels], rels)
                                        for repo, rels in by_repo.items()])

    def forget_missing(self, path: Path) -> None:
        """지워진 파일의 줄을 트리에서 뺀다."""
        if path.exists():
            return
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item.data(0, _PATH) == path:
                parent = item.parent()
                if parent is None:
                    self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(item))
                else:
                    parent.removeChild(item)
                return
            stack.extend(item.child(i) for i in range(item.childCount()))

    def _add_group_menu(self, menu: QMenu, repos: list[Path]) -> None:
        """「그룹」 하위 메뉴. 고른 저장소가 모두 든 그룹에 체크하고, 누르면 모두 넣거나 뺀다."""
        groups = menu.addMenu("그룹")
        for g in self.config.groups:
            act = groups.addAction(g.name.replace("&", "&&"))  # & 하나는 단축 글자 표시로 사라진다
            act.setCheckable(True)
            act.setChecked(all(g.name in self.config.groups_of(r) for r in repos))
            act.toggled.connect(lambda on, n=g.name: self._toggle_group(repos, n, on))
        if self.config.groups:
            groups.addSeparator()
        groups.addAction("새 그룹 만들어 넣기…").triggered.connect(lambda _checked=False: self._new_group(repos))

    def _toggle_group(self, repos: list[Path], name: str, on: bool) -> None:
        for repo in repos:
            self.groupToggled.emit(repo, name, on)

    def _add_repo_actions(self, menu: QMenu, repos: list[Path]) -> None:
        menu.addSeparator()
        self._add_group_menu(menu, repos)
        menu.addAction("이 저장소의 SSH 키 지정…").triggered.connect(
            lambda _checked=False: self.sshKeyRequested.emit(repos, True))
        keyed = [r for r in repos if self.statuses[r].ssh_key]  # 키를 지정한 저장소만 푼다
        unset = menu.addAction("이 저장소의 키 지정 해제")
        unset.setEnabled(bool(keyed))
        unset.triggered.connect(lambda _checked=False: self.sshKeyRequested.emit(keyed, False))
        menu.addSeparator()
        menu.addAction("등록 해제…").triggered.connect(
            lambda _checked=False: self.unregisterRequested.emit(repos))
        if all(remove.can_delete(r) for r in repos):  # worktree·서브모듈이 섞이면 한 개일 때처럼 두지 않는다
            menu.addAction("이력 초기화…").triggered.connect(lambda _checked=False: self.resetRequested.emit(repos))
            menu.addAction("폴더 삭제…").triggered.connect(lambda _checked=False: self.deleteRequested.emit(repos))

    def dragEnterEvent(self, event) -> None:
        if any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            event.acceptProposedAction()
            self.foldersAdded.emit(paths)

    def _choose_repo(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "등록할 Git 저장소 폴더", str(Path.home()))
        if chosen:  # 취소하면 빈 글자가 온다
            self.foldersAdded.emit([Path(chosen)])

    def _new_group(self, repos: list[Path]) -> None:
        name, ok = QInputDialog.getText(self, "새 그룹", "그룹 이름")
        name = name.strip()
        if not ok or not name:
            return
        if self.config.group(name) is not None:
            QMessageBox.warning(self, "새 그룹", plain(f"「{name}」 그룹이 이미 있습니다. 「그룹」 메뉴에서 고르세요."))
            return
        self._toggle_group(repos, name, True)

    def _set_repo(self, repo: Path | None) -> None:
        if repo != self._repo:
            self._repo = repo
            self.repoChanged.emit(repo)

    def _item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._filling or col != 0 or self.root is not None:
            return
        path = item.data(0, _PATH)
        if item.checkState(0) == Qt.CheckState.Checked:
            self.checked.add(path)
        else:
            self.checked.discard(path)
        self._sync_check_all()

    def _toggle_all(self, on: bool) -> None:
        """보이는 저장소만 한꺼번에 체크하거나 푼다."""
        self._filling = True
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item.isHidden() or item.data(0, _PATH) is None:  # 없는 폴더 줄은 체크하지 않는다
                continue
            (self.checked.add if on else self.checked.discard)(item.data(0, _PATH))
            item.setCheckState(0, Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self._filling = False

    def _sync_check_all(self) -> None:
        shown = [p for p in self.statuses if self._visible(p)]
        self.check_all.setChecked(bool(shown) and all(p in self.checked for p in shown))
