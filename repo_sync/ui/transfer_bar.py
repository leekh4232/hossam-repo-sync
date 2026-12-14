"""원격 전송의 진행률을 보여 주는 막대. 주 창과, 전송하는 동안 주 창을 가리는 대화 상자의 맨 아래에 둔다."""
from __future__ import annotations

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QProgressBar, QSizePolicy, QWidget

from ..core import progress
from .common import label


class _Hub(QObject):
    """작업 스레드에서 온 진행률을 화면 스레드로 옮긴다."""
    changed = Signal(object)


_hub: _Hub | None = None


def _get_hub() -> _Hub:
    global _hub
    if _hub is None:
        _hub = _Hub()
        progress.subscribe(_hub.changed.emit)
    return _hub


class TransferBar(QWidget):
    """한 번에 전송 하나를 보여 준다. 동시에 여럿이면 하나를 끝까지 보여 주고 나머지는 수만 알린다."""

    _DELAY = 200  # 이보다 빨리 끝나는 전송(원격에 새것이 없을 때 등)에는 막대가 깜빡이지 않게 한다

    def __init__(self):
        super().__init__()
        self._active: tuple[progress.State, ...] = ()
        self._current: int | None = None
        self.text = label(name="muted")
        self.text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)  # 긴 이름이 창을 넓히지 않게
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.percent = label()
        self.percent.setFixedWidth(44)
        self.percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        lay.addWidget(self.text, 1)
        lay.addWidget(self.bar, 1)
        lay.addWidget(self.percent)
        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.setInterval(self._DELAY)
        self._delay.timeout.connect(self.show)
        self.hide()
        _get_hub().changed.connect(self._changed)

    def _changed(self, active: tuple[progress.State, ...]) -> None:
        self._active = active
        if not active:
            self._current = None
            self._delay.stop()
            self.hide()
            return
        state = self._pick()
        others = f"  ·  외 {len(active) - 1}개 전송 중" if len(active) > 1 else ""
        amount = f"  {state.amount}" if state.amount else ""
        self.text.setText(f"{state.name}  ·  {state.action}  ·  {state.stage}{amount}{others}")
        if state.percent is None:
            self.bar.setRange(0, 0)  # 움직이는 막대
            self.percent.setText("")
        else:
            self.bar.setRange(0, 100)
            self.bar.setValue(state.percent)
            self.percent.setText(f"{state.percent}%")
        if self.isHidden() and not self._delay.isActive():
            self._delay.start()

    def _pick(self) -> progress.State:
        """보여 줄 전송. 보던 것이 % 를 알면 끝날 때까지 바꾸지 않고, 아니면 % 를 아는 것을 먼저 고른다."""
        known = [s for s in self._active if s.percent is not None]
        state = next((s for s in known if s.id == self._current), None) or (known or self._active)[0]
        self._current = state.id
        return state
