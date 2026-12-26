"""환경설정(트레이, 자동 새로 고침, 정기작업, 충돌 자동 처리, Claude Code 커밋 메시지)과 정기작업을 할 때가 됐는지 판단하는 규칙."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta

from . import settings

SYNC_MODES = {"off": "끔", "interval": "일정 간격마다", "daily": "매일 정한 시각에"}
# pull 에서 난 충돌을 어디까지 스스로 풀지. 뒤로 갈수록 더 많이 푼다
CONFLICT_LEVELS = {
    "off": "끔 — 충돌이 나면 멈추고 직접 고름",
    "safe": "1단계 — 공백·줄 끝만 다른 충돌만",
    "text": "2단계 — 글 파일의 겹친 부분까지",
    "all": "3단계 — 바이너리·삭제 충돌까지 전부",
}
CONFLICT_SIDES = {"ours": "내 것 (이 컴퓨터)", "theirs": "원격 것"}


@dataclass
class Automation:
    refresh_on_focus: bool = True  # 창이 다시 앞으로 올 때 로컬 상태를 다시 읽는다
    remote_minutes: int = 10  # 이 간격마다 원격(fetch)을 확인한다. 0 이면 끔
    sync_mode: str = "off"  # 정기작업은 커밋·push 를 스스로 하므로 직접 켜야만 동작한다
    sync_minutes: int = 60
    sync_time: str = "09:00"
    sync_on_start: bool = False  # 프로그램을 시작할 때 정기작업을 한 번 한다
    sync_on_quit: bool = False  # 프로그램을 끝내기 직전에 정기작업을 한 번 한다
    tray: bool = True  # 트레이 아이콘을 두고, 창을 닫아도 계속 실행한다
    conflict_auto: str = "off"
    conflict_prefer: str = "ours"  # 2·3단계에서 겹친 부분을 어느 쪽 것으로 정할지
    update_check: bool = True  # 프로그램을 시작할 때 새 버전이 나왔는지 확인한다
    claude_message: bool = False  # 메시지를 주지 않은 커밋은 Claude Code(claude -p)가 메시지를 쓴다


def load() -> Automation:
    saved = settings.load().get("automation")
    if not isinstance(saved, dict):
        return Automation()
    known = {f.name: f.type for f in fields(Automation)}
    try:
        a = Automation(**{k: v for k, v in saved.items() if k in known})
        datetime.strptime(a.sync_time, "%H:%M")
        if (a.sync_mode not in SYNC_MODES or int(a.remote_minutes) < 0 or int(a.sync_minutes) < 1
                or a.conflict_auto not in CONFLICT_LEVELS or a.conflict_prefer not in CONFLICT_SIDES):
            raise ValueError
    except (TypeError, ValueError):
        return Automation()  # 손으로 고쳐 망가진 설정은 기본값으로
    return a


def save(a: Automation) -> None:
    data = settings.load()
    data["automation"] = asdict(a)
    settings.save(data)


def remote_due(a: Automation, last: datetime, now: datetime) -> bool:
    return a.remote_minutes > 0 and now - last >= timedelta(minutes=a.remote_minutes)


def sync_due(a: Automation, prev: datetime, now: datetime) -> bool:
    """정기작업을 할 때가 됐는지. prev 는 마지막으로 확인(또는 실행)한 시각.

    매일 정한 시각 방식은 프로그램이 켜져 있는 동안 그 시각을 지날 때만 실행한다.
    늦게 켰다고 지나간 예약을 몰아서 하지 않는다.
    """
    if a.sync_mode == "interval":
        return now - prev >= timedelta(minutes=a.sync_minutes)
    if a.sync_mode == "daily":
        at = datetime.strptime(a.sync_time, "%H:%M").time()
        due = datetime.combine(now.date(), at)
        if due > now:
            due -= timedelta(days=1)  # 오늘 회차 전이면 어제 회차를 본다. 자정을 넘겨 확인해도 놓치지 않는다
        return prev < due <= now
    return False
