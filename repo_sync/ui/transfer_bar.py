"""진행률 막대. 창마다 맨 아래에 하나씩 두지만, 프로그램 전체에서 맨 앞 창의 것 하나만 보인다.

막대가 나타내는 것은 하나로 고른다.
- 전체 개수를 아는 작업(Task)이 있으면 막대는 그 전체 진행이고, 지금 하는 전송과 그 % 는 글로 보여 준다.
- 없으면 막대는 지금 하는 전송의 % 다. 그것도 모르면 움직이는 막대로 둔다.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QBoxLayout, QProgressBar, QSizePolicy, QWidget
from shiboken6 import isValid

from ..core import progress
from .common import label, plain


class _Hub(QObject):
    """진행 중인 일을 모아 어느 창의 막대에 보일지 정한다. 작업 스레드에서 온 진행률도 여기서 화면 스레드로 옮긴다."""

    transfers_changed = Signal(object)
    _DELAY = 200  # 이보다 빨리 끝나는 전송(원격에 새것이 없을 때 등)에는 막대가 깜빡이지 않게 한다

    def __init__(self):
        super().__init__()
        self.bars: list[TransferBar] = []  # 화면에 있는 창의 막대. 나중에 앞으로 온 창일수록 뒤에 있다
        self.tasks: dict[Task, tuple[int, int, str]] = {}  # 시작한 순서대로 (끝낸 수, 전체 수, 지금 하는 것)
        self.transfers: tuple[progress.State, ...] = ()
        self.shown = False
        self._current: int | None = None
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.setInterval(self._DELAY)
        self.delay.timeout.connect(self._show)
        self.transfers_changed.connect(self._set_transfers)

    def _set_transfers(self, active: tuple[progress.State, ...]) -> None:
        self.transfers = active
        self.refresh()

    def _show(self) -> None:
        self.shown = True
        self.refresh()

    def window_changed(self, bar: TransferBar, front: bool) -> None:
        """창이 앞으로 왔거나(front) 사라졌다. 다른 앱으로 옮겨 간 것은 사라진 것이 아니므로 막대는 그 창에 남는다."""
        if not isValid(self.delay):
            return  # 프로그램이 끝나면서 창보다 이쪽이 먼저 지워졌다
        if bar in self.bars:
            self.bars.remove(bar)
        if front:
            self.bars.append(bar)
        self.refresh()

    def host(self) -> TransferBar | None:
        """막대를 보일 창. 다른 창을 막고 있는 대화 상자가 있으면 그중 맨 나중 것이 맨 앞이다."""
        modal = [b for b in self.bars if b.window().isModal()]
        return (modal or self.bars or [None])[-1]

    def refresh(self) -> None:
        if self.tasks:
            self.shown = True
        elif not self.transfers:
            self.shown = False
        if self.shown or not self.transfers:
            self.delay.stop()
        elif not self.delay.isActive():
            self.delay.start()
        host = self.host() if self.shown else None
        for bar in self.bars:  # 먼저 감추어 둘이 함께 보이는 순간이 없게 한다
            if bar is not host:
                bar.hide()
        if host is not None:
            host.render_state(*self._state())
            host.show()

    def _state(self) -> tuple[str, int, int, str]:
        """(글, 끝낸 양, 전체, 막대 옆의 %). 전체가 0 이면 얼마나 남았는지 모른다."""
        parts, total, done, percent = [], 0, 0, ""
        state = self._pick() if self.transfers else None
        for task, (task_done, task_total, detail) in self.tasks.items():
            if not task_total and state is not None and detail == state.name:
                continue  # 저장소 하나의 작업이면 전송의 글이 같은 것을 더 자세히 말한다
            if task_total:
                done, total = task_done, task_total  # 여럿이면 나중에 시작한 것
                count = f"{min(task_done + 1, task_total)}/{task_total}"
                parts.append(f"{task.name} {count}" if task.counted else task.name)
            else:
                parts.append(task.name)
            if detail and (state is None or detail != state.name):
                parts.append(detail)
        if state is not None:
            stage = state.stage
            if total and state.percent is not None:
                stage += f" {state.percent}%"  # 막대는 전체 진행이므로 이 전송의 % 는 글로 알린다
            elif not total and state.percent is not None:
                done, total, percent = state.percent, 100, f"{state.percent}%"
            parts += [state.name, state.action, f"{stage}  {state.amount}" if state.amount else stage]
            if len(self.transfers) > 1:
                parts.append(f"외 {len(self.transfers) - 1}개 전송 중")
        return "  ·  ".join(parts), done, total, percent

    def _pick(self) -> progress.State:
        """보여 줄 전송. 보던 것이 % 를 알면 끝날 때까지 바꾸지 않고, 아니면 % 를 아는 것을 먼저 고른다."""
        known = [s for s in self.transfers if s.percent is not None]
        state = next((s for s in known if s.id == self._current), None) or (known or self.transfers)[0]
        self._current = state.id
        return state


_hub: _Hub | None = None


def _get_hub() -> _Hub:
    global _hub
    if _hub is None:
        _hub = _Hub()
        progress.subscribe(_hub.transfers_changed.emit)
    return _hub


class Task:
    """막대에 올릴 작업 하나. update 로 알리고, 끝나면 반드시 end 를 부른다. 화면 스레드에서만 쓴다.

    counted 는 전체가 저장소 수처럼 세어 보여 줄 만한 것인지. 받은 바이트 같은 것은 거짓으로 둔다.
    """

    def __init__(self, name: str, counted: bool = True):
        self.name, self.counted = name, counted

    def update(self, done: int = 0, total: int = 0, detail: str = "") -> None:
        _get_hub().tasks[self] = (done, total, detail)
        _get_hub().refresh()

    def end(self) -> None:
        _get_hub().tasks.pop(self, None)
        _get_hub().refresh()


class TransferBar(QWidget):
    """window 의 맨 아래에 두는 막대. 무엇을 언제 보일지는 _Hub 가 정한다."""

    _NARROW = 1100  # 창이 이보다 좁으면 글이 잘리지 않게 글과 막대를 두 줄로 둔다

    def __init__(self, window: QWidget):
        super().__init__()
        self.text = label(name="muted")
        self.text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)  # 긴 이름이 창을 넓히지 않게
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.percent = label()
        self.percent.setFixedWidth(44)
        self.percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        line = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        line.setSpacing(12)
        line.addWidget(self.bar, 1)
        line.addWidget(self.percent)
        self._lay = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(12)
        self._lay.addWidget(self.text, 1)
        self._lay.addLayout(line, 1)
        self.hide()
        window.installEventFilter(self)

    def eventFilter(self, window, event) -> bool:
        if event.type() in (QEvent.Type.Show, QEvent.Type.WindowActivate):
            _get_hub().window_changed(self, window.isVisible())  # 활성화 알림은 창이 닫힌 뒤에 늦게 오기도 한다
        elif event.type() == QEvent.Type.Hide and not event.spontaneous():  # 최소화는 사라진 것이 아니다
            _get_hub().window_changed(self, False)
        return False

    def render_state(self, text: str, done: int, total: int, percent: str) -> None:
        narrow = self.window().width() < self._NARROW
        self._lay.setDirection(QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight)
        self._lay.setSpacing(6 if narrow else 12)
        self.text.setText(text)
        self.text.setToolTip(plain(text))  # 그래도 잘리면 올려 두어 읽는다
        self.bar.setRange(0, total)  # 0 이면 움직이는 막대
        self.bar.setValue(done)
        self.percent.setText(percent)
        self.percent.setVisible(bool(percent))
