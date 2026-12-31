"""화면 꾸밈: 시스템의 밝은·어두운 모드를 따르는 색과 스타일시트."""
from __future__ import annotations

import sys
from contextlib import suppress

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPalette, QPen, QPixmap

from ..core import settings
from .common import ORANGE

_DARK = dict(bg="#14161b", surface="#1c1f26", field="#171a20", raised="#262a33", hover="#2a2f3a",
             border="#2e333e", text="#e7e9ee", muted="#8b93a1", accent="#5b8def",
             accent_hover="#6f9cf5", selection="#27375a", danger="#ef5b55")
_LIGHT = dict(bg="#f3f4f7", surface="#ffffff", field="#fafbfc", raised="#f1f3f6", hover="#e9ecf1",
              border="#dde1e8", text="#1c2230", muted="#6a7381", accent="#3b6fe0",
              accent_hover="#2f61cf", selection="#dce7fc", danger="#d6403b")

_QSS = """
QMainWindow, QDialog, QMessageBox, QInputDialog {{ background: {bg}; }}
QWidget {{ color: {text}; }}
QToolTip {{ background: {raised}; color: {text}; border: 1px solid {border}; padding: 4px 8px; }}
QStatusBar {{ color: {muted}; background: {bg}; }}
QStatusBar::item {{ border: none; }}

#card {{ background: {surface}; border: 1px solid {border}; border-radius: 14px; }}
QLabel#brand {{ {title_font} font-size: 18px; font-weight: 800; }}
QLabel#title {{ {title_font} font-size: 20px; font-weight: 700; }}
QLabel#muted {{ color: {muted}; }}
QLabel#section {{ color: {muted}; font-size: 12px; font-weight: 700; }}
QLabel#chip {{ background: {raised}; border: 1px solid {border}; border-radius: 11px;
               padding: 3px 11px; color: {muted}; }}
QLabel#notice {{ background: {raised}; border: 1px solid {border}; border-radius: 10px; padding: 12px; }}

QPushButton, QToolButton {{ background: {raised}; border: 1px solid {border}; border-radius: 8px;
                            padding: 6px 14px; }}
QPushButton:hover, QToolButton:hover {{ background: {hover}; }}
QPushButton:pressed, QToolButton:pressed {{ background: {border}; }}
QPushButton:disabled, QToolButton:disabled {{ color: {muted}; background: transparent; }}
QPushButton[primary="true"], QPushButton:default {{ background: {accent}; border-color: {accent};
                                                   color: #ffffff; font-weight: 700; }}
QPushButton[primary="true"]:hover, QPushButton:default:hover {{ background: {accent_hover}; }}
QPushButton[primary="true"]:disabled, QPushButton:default:disabled {{
    background: {raised}; border-color: {border}; color: {muted}; }}
QPushButton[danger="true"] {{ color: {danger}; border-color: {danger}; }}
QToolButton#nav {{ background: transparent; border: none; padding: 5px 9px; font-weight: 600; }}
QToolButton#nav:hover {{ background: {hover}; }}
QToolButton#nav:disabled {{ color: {muted}; }}
QToolButton#addRepo {{ padding: 3px 8px; font-size: 12px; border-radius: 6px; }}

QMenuBar {{ background: {bg}; padding: 2px 10px; }}
QMenuBar::item {{ padding: 5px 10px; border-radius: 5px; }}
QMenuBar::item:selected {{ background: {selection}; color: {text}; }}
QMenu {{ background: {surface}; border: 1px solid {border}; border-radius: 8px; padding: 5px; }}
QMenu::item {{ padding: 7px 22px 7px 14px; border-radius: 5px; }}
QMenu::item:selected {{ background: {selection}; color: {text}; }}

QCheckBox, QRadioButton {{ spacing: 8px; }}
QCheckBox::indicator, QGroupBox::indicator, QTreeView::indicator {{
    width: 15px; height: 15px; border: 1px solid {muted}; border-radius: 4px; background: {field}; }}
QCheckBox::indicator:hover, QTreeView::indicator:hover {{ border-color: {accent}; }}
QCheckBox::indicator:checked, QGroupBox::indicator:checked, QTreeView::indicator:checked {{
    background: {accent}; border-color: {accent}; image: url("{check}"); }}
QCheckBox::indicator:disabled, QGroupBox::indicator:disabled {{ border-color: {border}; }}
QRadioButton::indicator {{ width: 14px; height: 14px; border: 1px solid {muted}; border-radius: 8px;
                           background: {field}; }}
QRadioButton::indicator:checked {{ border: 5px solid {accent}; width: 6px; height: 6px; background: #ffffff; }}
QRadioButton::indicator:disabled {{ border-color: {border}; }}

QLineEdit, QComboBox {{ background: {field}; border: 1px solid {border}; border-radius: 8px;
                        padding: 6px 10px; selection-background-color: {accent}; }}
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{ border-color: {accent}; }}
QLineEdit:disabled, QComboBox:disabled {{ color: {muted}; }}
QComboBox {{ padding-right: 32px; }}
QComboBox:hover {{ border-color: {muted}; }}
QComboBox::drop-down {{ width: 26px; border: none; border-left: 1px solid {border}; }}
QComboBox::down-arrow {{ image: url("{arrow}"); width: 10px; height: 10px; }}
QComboBox QAbstractItemView {{ background: {surface}; border: 1px solid {border};
                               selection-background-color: {selection}; selection-color: {text}; }}

QPlainTextEdit, QListWidget, QTreeWidget {{ background: {field}; border: 1px solid {border};
                                            border-radius: 10px; outline: 0; padding: 4px; }}
QTreeWidget#flat {{ background: transparent; border: none; padding: 0; }}
QTreeWidget::item, QListWidget::item {{ padding: 6px 4px; }}
QListWidget::item {{ border-radius: 6px; }}
QTreeWidget::item:hover, QListWidget::item:hover {{ background: {hover}; }}
QTreeWidget::item:selected, QListWidget::item:selected {{ background: {selection}; color: {text}; }}
QTableWidget {{ background: {field}; border: 1px solid {border}; border-radius: 10px; outline: 0;
                gridline-color: {border}; selection-background-color: {selection}; selection-color: {text}; }}
QTableWidget::item {{ padding: 4px 6px; }}
QHeaderView {{ background: transparent; }}
QHeaderView::section {{ background: transparent; border: none; border-bottom: 1px solid {border};
                        padding: 6px 8px; color: {muted}; font-size: 12px; font-weight: 700; }}

QTabWidget::pane {{ border: none; border-top: 1px solid {border}; }}
QTabWidget::tab-bar {{ alignment: left; }}
QTabBar::tab {{ background: transparent; color: {muted}; padding: 9px 16px; font-weight: 600;
                border: none; border-bottom: 2px solid transparent; }}
QTabBar::tab:hover {{ color: {text}; }}
QTabBar::tab:selected {{ color: {text}; border-bottom: 2px solid {accent}; }}

QGroupBox {{ border: 1px solid {border}; border-radius: 10px; margin-top: 12px; padding: 14px 10px 8px 10px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 4px; }}
QProgressBar {{ background: {raised}; border: none; border-radius: 3px; max-height: 6px; }}
QProgressBar::chunk {{ background: {accent}; border-radius: 3px; }}
QSplitter::handle {{ background: transparent; }}

QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle {{ background: {border}; border-radius: 3px; min-height: 28px; min-width: 28px; }}
QScrollBar::handle:hover {{ background: {muted}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""


def _is_dark() -> bool:
    return QGuiApplication.styleHints().colorScheme() != Qt.ColorScheme.Light


def apply(app) -> None:
    """앱 전체에 꾸밈을 입힌다. 시스템 모드가 바뀌면 다시 입힌다."""
    app.setStyle("Fusion")
    _restyle(app)
    QGuiApplication.styleHints().colorSchemeChanged.connect(lambda _scheme: _restyle(app))


def _icon(name: str, color: str, *lines: list[tuple[int, int]]) -> str:
    """스타일시트에 넣을 작은 그림(꺾은선 여러 개). 스타일시트는 그림 파일만 받으므로 한 번 그려 저장해 둔다."""
    path = settings.config_dir() / f"{name}.png"
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        pix = QPixmap(30, 30)
        pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(color), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                            Qt.PenJoinStyle.RoundJoin))
        for points in lines:
            painter.drawPolyline([QPointF(x, y) for x, y in points])
        painter.end()
        pix.save(str(path))  # 설정 폴더에 쓰지 못하면 그림만 빠진다
    return path.as_posix()


def warning_icon() -> QIcon:
    """없는 폴더 표시(세모 안 느낌표). 주황은 밝은·어두운 바탕 어디에서나 읽혀 모드마다 따로 그리지 않는다."""
    return QIcon(_icon("warning", ORANGE.name(), [(15, 4), (27, 25), (3, 25), (15, 4)], [(15, 11), (15, 17)],
                       [(15, 21), (15, 22)]))


def _restyle(app) -> None:
    c = dict(_DARK if _is_dark() else _LIGHT)
    c["check"] = _icon("check", "#ffffff", [(7, 16), (13, 21), (23, 9)])
    # 선택창의 펼침 화살표. 모드마다 색이 달라 색 이름을 붙여 따로 저장한다
    c["arrow"] = _icon(f"arrow-{c['muted'][1:]}", c["muted"], [(7, 11), (15, 19), (23, 11)])
    # 맥의 기본 글꼴은 굵게 해도 한글만 가늘게 나온다. 한글과 영문을 한 글꼴로 써서 굵기를 맞춘다
    c["title_font"] = 'font-family: "Apple SD Gothic Neo";' if sys.platform == "darwin" else ""
    pal = QPalette()
    roles = QPalette.ColorRole
    for role, key in ((roles.Window, "bg"), (roles.Base, "field"), (roles.AlternateBase, "raised"),
                      (roles.Button, "raised"), (roles.Text, "text"), (roles.WindowText, "text"),
                      (roles.ButtonText, "text"), (roles.ToolTipBase, "raised"),
                      (roles.ToolTipText, "text"), (roles.PlaceholderText, "muted"),
                      (roles.Highlight, "accent"), (roles.Link, "accent")):
        pal.setColor(role, QColor(c[key]))
    pal.setColor(roles.HighlightedText, QColor("#ffffff"))
    for role in (roles.Text, roles.WindowText, roles.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, QColor(c["muted"]))
    app.setPalette(pal)
    app.setStyleSheet(_QSS.format(**c))
