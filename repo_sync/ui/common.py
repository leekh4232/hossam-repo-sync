"""화면 공통 도구: 백그라운드 실행, diff 보기."""
from __future__ import annotations

import ctypes
import html
from pathlib import Path

from PySide6.QtCore import QObject, QRectF, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import (QColor, QFont, QFontDatabase, QFontMetrics, QGuiApplication, QIcon, QPainter,
                           QSyntaxHighlighter, QTextCharFormat)
from PySide6.QtWidgets import (QLabel, QMessageBox, QPlainTextEdit, QPushButton, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem)
from pygments.lexers import get_lexer_for_filename
from pygments.styles import get_style_by_name
from pygments.util import ClassNotFound

# 밝은·어두운 바탕 어디에서나 읽히는 중간 밝기의 색
GREEN = QColor("#34b36a")
RED = QColor("#ef5b55")
BLUE = QColor("#5b8def")
ORANGE = QColor("#e39a2d")
GRAY = QColor("#8b93a1")

BADGES = Qt.ItemDataRole.UserRole + 1  # [(글자, 색)] — BadgeDelegate 가 알약 모양으로 그린다


class BadgeDelegate(QStyledItemDelegate):
    """칸의 글자 대신 색 배지를 그린다."""

    @staticmethod
    def _font(base: QFont) -> QFont:
        font = QFont(base)
        font.setPointSizeF(max(font.pointSizeF() - 1, 8))
        font.setWeight(QFont.Weight.DemiBold)
        return font

    def sizeHint(self, option, index):
        """배지를 모두 그릴 수 있는 너비. 칸 너비를 내용에 맞출 때 쓴다."""
        size = super().sizeHint(option, index)
        metrics = QFontMetrics(self._font(option.font))
        size.setWidth(6 + sum(metrics.horizontalAdvance(text) + 24 for text, _color in index.data(BADGES) or []))
        return size

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        font = self._font(opt.font)
        metrics = QFontMetrics(font)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setFont(font)
        painter.setClipRect(opt.rect)
        x = opt.rect.x() + 6
        height = metrics.height() + 5
        for text, color in index.data(BADGES) or []:
            width = metrics.horizontalAdvance(text) + 18
            rect = QRectF(x, opt.rect.center().y() - height / 2 + 0.5, width, height)
            fill = QColor(color)
            fill.setAlpha(46)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(rect, height / 2, height / 2)
            painter.setPen(color)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
            x += width + 6
        painter.restore()


ARROWS = Qt.ItemDataRole.UserRole + 2  # [(글자, 색)] — ArrowDelegate 가 칸 오른쪽 끝에 맞춰 그린다


class ArrowDelegate(QStyledItemDelegate):
    """올려야 하는(↑) · 받아야 하는(↓) 표시를 칸 오른쪽 끝에 붙여 그린다."""

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        arrows = index.data(ARROWS) or []
        if not arrows:
            return
        font = QFont(opt.font)
        font.setWeight(QFont.Weight.Bold)
        metrics = QFontMetrics(font)
        painter.save()
        painter.setFont(font)
        painter.setClipRect(opt.rect)
        x = opt.rect.right() - 8  # 오른쪽 끝에서부터 왼쪽으로 쌓는다
        for text, color in reversed(arrows):
            width = metrics.horizontalAdvance(text)
            x -= width
            painter.setPen(color)
            painter.drawText(QRectF(x, opt.rect.y(), width, opt.rect.height()), Qt.AlignmentFlag.AlignCenter, text)
            x -= 4
        painter.restore()


def plain(text: str) -> str:
    """꺾쇠를 서식으로 풀어 버리는 자리(말풍선, 물음 창)에 저장소·파일 이름을 적힌 그대로 보여 주는 글."""
    return html.escape(text).replace("\n", "<br>") if "<" in text else text


def keep_amp(text: str) -> str:
    """메뉴와 단추에 보일 글. & 하나는 단축 글자 표시로 사라진다."""
    return text.replace("&", "&&")


def label(text: str = "", name: str = "") -> QLabel:
    """꾸밈 이름(section, muted, chip, title …)을 붙인 글자. 이름에 든 꺾쇠를 서식으로 풀지 않는다."""
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        w.setObjectName(name)
    return w


def button(text: str, slot=None, kind: str = "") -> QPushButton:
    """kind: primary(주 동작) / danger(되돌리기 같은 위험 동작)"""
    b = QPushButton(text)
    b.setAutoDefault(False)
    if kind:
        b.setProperty(kind, True)
    if slot:
        b.clicked.connect(slot)
    return b

def app_icon() -> QIcon:
    """프로그램 아이콘. 창·작업 표시줄·트레이가 모두 같은 그림을 쓴다 (tools/make_icon.py 로 만든 것)."""
    return QIcon(str(Path(__file__).resolve().parent.parent / "assets" / "icon.png"))


def show_in_dock(on: bool) -> None:
    """맥의 Dock 에 이 앱을 두거나 뺀다. 다른 운영체제에서는 아무것도 하지 않는다.

    Qt 에는 이 기능이 없어 AppKit 의 [NSApp setActivationPolicy:] 를 직접 부른다.
    """
    if QGuiApplication.platformName() != "cocoa":
        return
    objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
    pointer = ctypes.c_void_p
    objc.objc_getClass.restype = objc.sel_registerName.restype = pointer
    # objc_msgSend 는 부르는 메서드의 인자 형식 그대로 불러야 하므로 메서드마다 형식을 따로 만든다
    get_app = ctypes.CFUNCTYPE(pointer, pointer, pointer)(("objc_msgSend", objc))
    set_policy = ctypes.CFUNCTYPE(ctypes.c_bool, pointer, pointer, ctypes.c_long)(("objc_msgSend", objc))
    app = get_app(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
    set_policy(app, objc.sel_registerName(b"setActivationPolicy:"), 0 if on else 1)  # 0: 일반 앱, 1: Dock 에 없는 앱


def session_ending() -> bool:
    """맥이 로그아웃·재시동·시스템 종료 때문에 끝내 달라고 한 것인지. 사용자가 고른 「종료」와 창 닫기는 거짓.

    둘 다 같은 종료 요청(Apple Event)으로 오고, 로그아웃 쪽에만 까닭(why?)이 붙어 있다.
    """
    if QGuiApplication.platformName() != "cocoa":
        return False
    objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
    pointer = ctypes.c_void_p
    objc.objc_getClass.restype = objc.sel_registerName.restype = pointer

    def send(to, name: bytes, *codes: int, result=pointer):
        kinds = [ctypes.c_uint32] * len(codes)
        return ctypes.CFUNCTYPE(result, pointer, pointer, *kinds)(("objc_msgSend", objc))(
            to, objc.sel_registerName(name), *codes)

    def code(name: bytes) -> int:
        return int.from_bytes(name, "big")
    manager = send(objc.objc_getClass(b"NSAppleEventManager"), b"sharedAppleEventManager")
    event = send(manager, b"currentAppleEvent")  # 없으면 0 이고, 0 에 보낸 메시지의 답도 0 이다
    if send(event, b"eventID", result=ctypes.c_uint32) != code(b"quit"):
        return False
    why = send(send(event, b"attributeDescriptorForKeyword:", code(b"why?")), b"typeCodeValue", result=ctypes.c_uint32)
    return why in {code(c) for c in (b"rlgo", b"logo", b"rrst", b"rest", b"rsdn", b"shut", b"quia")}


_live: set = set()  # 실행 중인 작업이 수거되지 않게 잡아 둔다


def is_busy(repo: Path) -> bool:
    """이 경로나 이 경로가 들어 있는 저장소에 작업이 돌고 있는지."""
    return any(t == repo or t in repo.parents for b in _live for t in b.targets)


def is_changing() -> bool:
    """저장소를 바꾸는 작업이 돌고 있는지. 읽기와 원격 확인은 도중에 끝내도 되므로 치지 않는다."""
    return any(b.targets and not b.reads_only for b in _live)


def is_running() -> bool:
    """끝나지 않은 백그라운드 작업이 있는지."""
    return bool(_live)


class _Bridge(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(object)

    def __init__(self, on_done, on_error, on_progress, target, reads_only):
        super().__init__()
        # 여러 저장소를 함께 바꾸는 작업은 목록으로 받는다
        self.targets = () if target is None else (target,) if isinstance(target, Path) else tuple(target)
        self.reads_only = reads_only
        self._on_done, self._on_error, self._on_progress = on_done, on_error, on_progress
        self.done.connect(self._done)
        self.failed.connect(self._failed)
        self.progress.connect(self._progress)

    @staticmethod
    def _call(fn, value):
        if fn is None:
            return
        try:
            fn(value)
        except RuntimeError:
            pass  # 결과를 받을 창이 이미 닫힘

    @Slot(object)
    def _done(self, value):
        _live.discard(self)
        self._call(self._on_done, value)

    @Slot(str)
    def _failed(self, message):
        _live.discard(self)
        self._call(self._on_error, message)

    @Slot(object)
    def _progress(self, value):
        self._call(self._on_progress, value)


class _Job(QRunnable):
    def __init__(self, fn, bridge, with_progress):
        super().__init__()
        self.fn, self.bridge, self.with_progress = fn, bridge, with_progress

    def run(self):
        try:
            value = self.fn(self.bridge.progress.emit) if self.with_progress else self.fn()
        except Exception as e:  # 작업 스레드의 오류는 화면 쪽으로 넘긴다
            self._emit(self.bridge.failed, str(e) or type(e).__name__)
            return
        self._emit(self.bridge.done, value)

    @staticmethod
    def _emit(signal, value):
        try:
            signal.emit(value)
        except RuntimeError:
            pass  # 작업이 끝나기 전에 프로그램이 종료됨


def run_async(fn, on_done=None, on_error=None, on_progress=None, target: Path | list[Path] | None = None,
              reads_only: bool = False):
    """fn 을 백그라운드 스레드에서 돌리고 결과를 화면 스레드의 콜백으로 넘긴다.

    on_progress 를 주면 fn 은 진행 상황을 알릴 함수를 인자로 받는다.
    target 은 fn 이 바꾸는 저장소(여럿이면 그 목록). 그동안 그 저장소를 지우지 못하게 한다(is_busy).
    reads_only 는 원격 확인처럼 저장소의 내용을 바꾸지 않는 작업. 끝나기를 기다리지 않고 프로그램을 끝내도 된다(is_changing).
    """
    bridge = _Bridge(on_done, on_error, on_progress, target, reads_only)
    _live.add(bridge)
    QThreadPool.globalInstance().start(_Job(fn, bridge, on_progress is not None))


def warn(parent, title: str, text: str) -> None:
    QMessageBox.warning(parent, title, plain(text))


def mono_font():
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)


class _DiffHighlighter(QSyntaxHighlighter):
    def highlightBlock(self, text: str) -> None:
        color = None
        # 파일마다 첫 @@ 앞이 머리글이다. 그 뒤의 --- 와 +++ 는 -- 나 ++ 로 시작하는 줄을 빼거나 더한 것이다
        in_hunk = text.startswith("@@") or (self.previousBlockState() == 1 and not text.startswith("diff "))
        self.setCurrentBlockState(1 if in_hunk else 0)
        if not in_hunk and text.startswith(("+++", "---", "diff ", "index ")):
            color = GRAY
        elif text.startswith("@@"):
            color = BLUE
        elif text.startswith("+"):
            color = GREEN
        elif text.startswith("-"):
            color = RED
        if color:
            fmt = QTextCharFormat()
            fmt.setForeground(color)
            if color in (GREEN, RED):  # 더한 줄·뺀 줄은 바탕도 옅게 칠한다
                tint = QColor(color)
                tint.setAlpha(34)
                fmt.setBackground(tint)
            self.setFormat(0, len(text), fmt)


_HIGHLIGHT_LIMIT = 500_000  # 이보다 긴 글은 분석이 오래 걸려 색을 입히지 않는다


class _CodeHighlighter(QSyntaxHighlighter):
    """파일 종류에 맞는 소스 색 입히기(Pygments). 읽기 전용 글이라 처음에 한 번만 분석한다."""

    def __init__(self, document, text: str, filename: str):
        super().__init__(document)
        self._spans: dict[int, list[tuple[int, int, QTextCharFormat]]] = {}
        try:
            lexer = get_lexer_for_filename(filename, text, stripnl=False, ensurenl=False)
        except ClassNotFound:
            return  # 모르는 종류의 파일은 색 없이 보여 준다
        dark = QGuiApplication.styleHints().colorScheme() != Qt.ColorScheme.Light
        style = get_style_by_name("github-dark" if dark else "default")
        formats: dict = {}
        line = col = 0
        for ttype, value in lexer.get_tokens(text):
            if ttype not in formats:
                formats[ttype] = self._format(style.style_for_token(ttype))
            fmt = formats[ttype]
            for i, part in enumerate(value.split("\n")):
                if i:
                    line, col = line + 1, 0
                # Qt 는 글자 위치를 UTF-16 단위로 센다
                n = len(part) if part.isascii() else len(part.encode("utf-16-le")) // 2
                if n and fmt is not None:
                    self._spans.setdefault(line, []).append((col, n, fmt))
                col += n

    @staticmethod
    def _format(spec: dict) -> QTextCharFormat | None:
        if not (spec["color"] or spec["bold"] or spec["italic"]):
            return None
        fmt = QTextCharFormat()
        if spec["color"]:
            fmt.setForeground(QColor(f"#{spec['color']}"))
        if spec["bold"]:
            fmt.setFontWeight(QFont.Weight.Bold)
        fmt.setFontItalic(bool(spec["italic"]))
        return fmt

    def highlightBlock(self, _text: str) -> None:
        for start, length, fmt in self._spans.get(self.currentBlock().blockNumber(), ()):
            self.setFormat(start, length, fmt)


class TextView(QPlainTextEdit):
    """고정폭 글꼴의 글 보기."""

    def __init__(self, read_only: bool = True, diff: bool = False):
        super().__init__()
        self.setReadOnly(read_only)
        self.setFont(mono_font())
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        if diff:
            self._hl = _DiffHighlighter(self.document())

    def raw_text(self) -> str:
        """편집한 글. toPlainText 는 줄바꿈 없는 공백(U+00A0) 등을 보통 공백으로 바꾸므로, 파일에 되돌려 적을 글은 이것으로 읽는다."""
        return self.document().toRawText().replace("\u2029", "\n")

    def set_code(self, text: str, filename: str) -> None:
        """소스 파일 내용을 파일 이름에 맞는 색으로 보여 준다."""
        text = text.replace("\r\n", "\n").replace("\r", "\n")  # 분석한 줄 번호와 화면의 줄이 어긋나지 않게
        self.setPlainText(text)
        if len(text) <= _HIGHLIGHT_LIMIT:
            self._hl = _CodeHighlighter(self.document(), text, filename)
            self._hl.rehighlight()
