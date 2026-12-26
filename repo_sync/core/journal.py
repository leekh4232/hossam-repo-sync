"""작업 기록: 일괄 작업·저장소별 작업·정기작업의 결과를 이 컴퓨터에 남긴다."""
from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from . import settings

_lock = threading.Lock()  # 일괄 작업은 백그라운드 스레드에서 적는다


@dataclass
class Entry:
    time: str  # 2026-12-08 21:30:05
    repo: str
    action: str
    outcome: str  # 성공 / 건너뜀 / 실패 / 충돌 / 부분 성공
    detail: str
    auto: bool = False  # 정기작업가 한 일


def _file() -> Path:
    return settings.config_dir() / "journal.jsonl"


def record(action: str, result, auto: bool = False, now: datetime | None = None) -> None:
    """SyncResult 하나를 기록한다. 기록에 실패해도 작업은 막지 않는다."""
    entry = Entry(f"{now or datetime.now():%Y-%m-%d %H:%M:%S}", str(result.path), action,
                  result.outcome.value, result.detail, auto)
    try:
        with _lock:
            settings.config_dir().mkdir(parents=True, exist_ok=True)
            with _file().open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
    except OSError:
        pass


def load() -> list[Entry]:
    """기록 전체, 최신이 먼저."""
    try:
        # splitlines 는 글에 든 U+2028 등에서도 줄을 나눠 그 기록을 깨뜨린다
        lines = _file().read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(Entry(**json.loads(line)))
        except (ValueError, TypeError):
            continue  # 깨진 줄은 건너뛴다
    return out


def clear() -> None:
    with _lock:
        _file().unlink(missing_ok=True)
