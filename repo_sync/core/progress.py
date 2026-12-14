"""원격 전송(clone·fetch·pull·push)의 진행률. git 이 stderr 로 내보내는 진행 줄에서만 얻고, 시간으로 어림하지 않는다.

git 은 단계(받기 → 델타 정리 → 파일 풀기 …)마다 0~100% 를 새로 시작한다. 단계마다 전체의 일정 구간을
나눠 주어 하나로 잇는다. 그래서 percent 는 한 전송 안에서 뒤로 가지 않는다.
"""
from __future__ import annotations

import itertools
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass

# 진행 줄의 단계 이름. git 은 화면 언어에 따라 번역해서 내보낸다(원격이 보내는 줄은 원격의 언어를 따른다).
# 목록에 없는 언어에서는 % 없이 움직이는 막대로만 보인다.
_PHASES = {
    "Enumerating objects": "count", "오브젝트 나열하는 중": "count",
    "Counting objects": "count", "오브젝트 개수 세는 중": "count",
    "Compressing objects": "compress", "오브젝트 압축하는 중": "compress",
    "Receiving objects": "receive", "오브젝트를 받는 중": "receive",
    "Unpacking objects": "receive", "오브젝트 묶음 푸는 중": "receive",  # 작은 fetch 는 받으면서 바로 푼다
    "Writing objects": "write", "오브젝트 쓰는 중": "write",
    "Resolving deltas": "resolve", "델타를 알아내는 중": "resolve",
    "Updating files": "checkout", "Filtering content": "checkout", "내용 필터링": "checkout",
}
# (단계, 원격이 보낸 줄인지) → (보여 줄 글, 전체에서 차지하는 구간). 구간이 None 이면 % 를 매기지 않는 준비 단계
_STAGES = {
    ("count", True): ("원격에서 준비하는 중", None),
    ("compress", True): ("원격에서 준비하는 중", None),
    ("receive", False): ("받는 중", (0, 85)),
    ("resolve", False): ("받은 내용을 정리하는 중", (85, 95)),
    ("checkout", False): ("파일을 펼치는 중", (95, 100)),
    ("count", False): ("올릴 내용을 준비하는 중", None),
    ("compress", False): ("올릴 내용을 압축하는 중", (0, 15)),
    ("write", False): ("올리는 중", (15, 95)),
    ("resolve", True): ("원격에서 정리하는 중", (95, 100)),
}
_LINE = re.compile(r"(remote: )?\s*(.+?):\s+(?:(\d+)% \(\d+/\d+\)|\d+)(?:, (.*))?$")
_NOISE = re.compile(r"(remote: )?Total \d+ \(|Delta compression using |Cloning into '|.*에 복제합니다\.\.\.$")


def _parse(line: str) -> tuple[str, bool, int | None, str] | None:
    """진행 줄이면 (단계, 원격이 보낸 줄인지, %, 받은 양과 속도). 아니면 None."""
    m = _LINE.match(line.rstrip())
    if not m or m[2] not in _PHASES:
        return None
    amount = re.sub(r"(, )?(done|완료)\.$", "", m[4] or "")
    return _PHASES[m[2]], bool(m[1]), int(m[3]) if m[3] else None, amount


def clean(err: str) -> str:
    """stderr 에서 진행률과 그에 딸린 안내를 뺀다. 남는 것이 -q 로 실행했을 때의 오류 글이다."""
    lines = re.split(r"[\r\n]", err.replace("\r\n", "\n"))
    return "\n".join(s for s in lines if not _parse(s) and not _NOISE.match(s))


@dataclass(frozen=True)
class State:
    """어느 순간의 전송 하나."""
    id: int
    name: str  # 저장소 이름
    action: str  # 클론, Pull, Push …
    stage: str = "원격에 연결하는 중"
    percent: int | None = None  # None 이면 아직 알 수 없음
    amount: str = ""  # git 이 알려 준 받은(올린) 양과 속도


_lock = threading.RLock()
_active: dict[int, State] = {}  # 시작한 순서대로
_ids = itertools.count(1)
_listeners: list = []


def subscribe(listener) -> None:
    """전송이 시작·진행·종료될 때마다 listener(지금 하는 전송 전부) 를 부른다. 작업 스레드에서 불린다."""
    with _lock:
        _listeners.append(listener)


def _set(tid: int, state: State | None, start: bool = False) -> None:
    with _lock:  # 여러 저장소를 동시에 다뤄도 알림의 순서가 뒤바뀌지 않게 한다
        if state is None:
            _active.pop(tid, None)
        elif start or tid in _active:  # 시간 초과로 끝낸 전송의 남은 출력이 늦게 와도 되살리지 않는다
            _active[tid] = state
        snapshot = tuple(_active.values())
        for listener in _listeners:
            listener(snapshot)


class Transfer:
    def __init__(self, name: str, action: str):
        self.state = State(next(_ids), name, action)
        self._rest = b""

    def feed(self, data: bytes) -> None:
        """git 의 stderr 조각을 받는다. 진행 줄은 \\n 이 아니라 \\r 로 끝나고, 조각은 줄 중간에서 잘릴 수 있다."""
        *lines, self._rest = re.split(rb"[\r\n]", self._rest + data)
        for line in lines:
            self._line(line.decode("utf-8", errors="replace"))

    def _line(self, line: str) -> None:
        found = _parse(line)
        stage = found and _STAGES.get(found[:2])
        if not stage:
            return
        _phase, _remote, percent, amount = found
        text, span = stage
        old = self.state
        total = old.percent
        if span and percent is not None:
            low, high = span
            total = max(low + (high - low) * percent // 100, total or 0)
        new = State(old.id, old.name, old.action, text, total, amount)
        if new != old:
            self.state = new
            _set(new.id, new)


@contextmanager
def transfer(name: str, action: str):
    """이 블록이 도는 동안 전송 중으로 알린다. 실패하거나 예외가 나도 끝나면 반드시 지운다."""
    t = Transfer(name, action)
    _set(t.state.id, t.state, start=True)
    try:
        yield t
    finally:
        _set(t.state.id, None)
