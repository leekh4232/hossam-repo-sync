"""설정 파일 읽고 쓰기.

등록한 저장소와 그룹이 모두 이 파일 하나에 있다. 읽지 못한 것을 빈 설정으로 보면 다음 저장 때 모두 지워지므로,
파일이 없을 때만 빈 설정이고 그 밖에는 SettingsError 를 낸다.
창과 명령줄, AI 도구(MCP)가 함께 고치므로, 고쳐 쓰는 곳은 모두 edit() 안에서 한다.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import filelock

DEFAULT_HOME = Path.home() / "workspace"  # 저장소를 받거나 만들 위치를 고를 때 처음 보여 줄 폴더

_TRIES = 5  # 윈도우에서는 백신이나 다른 프로세스가 파일을 잠깐 잡고 있을 수 있다
_RETRY_WAIT = 0.1  # 초
_LOCK_WAIT = 10  # 다른 곳에서 고치는 동안 기다릴 시간(초). 고치는 데는 보통 0.1초도 걸리지 않는다
_editing = threading.local()  # 이 스레드가 이미 잠갔으면 다시 잠그지 않는다


class SettingsError(Exception):
    """설정 파일을 읽거나 쓰지 못함. 파일은 원래대로 남아 있다."""


class BrokenSettings(SettingsError):
    """파일은 읽었으나 내용이 설정이 아님."""


def config_dir() -> Path:
    override = os.environ.get("REPO_SYNC_CONFIG_DIR")
    if override:
        return Path(override)
    # 프로그램 이름이 hossam-repo-sync 로 바뀌었지만, 쓰던 설정과 기록이 이어지게 폴더 이름은 그대로 둔다
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "repo-sync"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "repo-sync"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "repo-sync"


def _file() -> Path:
    return config_dir() / "settings.json"


def _patiently(action):
    for left in reversed(range(_TRIES)):
        try:
            return action()
        except FileNotFoundError:
            raise
        except OSError:
            if not left:
                raise
            time.sleep(_RETRY_WAIT)


def load() -> dict:
    try:
        data = json.loads(_patiently(lambda: _file().read_text(encoding="utf-8-sig")))  # 메모장이 붙인 BOM 도 받는다
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise SettingsError(f"설정 파일을 지금 읽을 수 없음: {_file()} ({e}). "
                            "파일은 그대로 두었으니 잠시 뒤 다시 해 보세요.") from e
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise BrokenSettings(f"설정 파일의 내용이 깨져 읽을 수 없음: {_file()}. 파일은 그대로 두었으니 고치거나, 프로그램 창을 "
                             "끝냈다가 다시 여세요. 다시 열면 깨진 파일을 다른 이름으로 남기고 새로 시작합니다.")
    return data


def peek() -> dict:
    """값을 보기만 할 때. 읽지 못하면 기본값으로 이어 가게 빈 설정을 준다. 이것으로 읽은 것을 저장하면 안 된다."""
    try:
        return load()
    except SettingsError:
        return {}


def set_aside_broken() -> Path | None:
    """내용이 깨진 설정 파일을 다른 이름으로 남기고 그 경로를 돌려준다. 깨지지 않았거나 지금 읽을 수 없으면 두고 None."""
    try:
        load()
    except BrokenSettings:
        kept = _file().with_name(f"settings.broken-{datetime.now():%Y%m%d-%H%M%S}.json")
        try:
            _file().rename(kept)
        except OSError:
            return None
        return kept
    except SettingsError:
        pass
    return None


def stamp() -> tuple[int, int] | None:
    """설정 파일이 바뀌었는지 볼 값(고친 시각, 크기). 파일이 없으면 None."""
    try:
        st = _file().stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def save(data: dict) -> None:
    """창과 명령줄·AI 도구(MCP)가 함께 쓰는 파일이라, 다른 쪽이 반쯤 쓴 파일을 읽지 않게 다 쓴 뒤 바꿔 넣는다."""
    tmp = _file().with_name(f"settings.{os.getpid()}.tmp")
    try:
        config_dir().mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())  # 바꿔 넣은 직후 전원이 꺼져도 빈 파일이 남지 않게
        _patiently(lambda: os.replace(tmp, _file()))
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise SettingsError(f"설정 파일에 쓰지 못함: {_file()} ({e})") from e


@contextmanager
def _locked():
    if getattr(_editing, "on", False):
        yield
        return
    try:
        config_dir().mkdir(parents=True, exist_ok=True)
        fd = os.open(config_dir() / "settings.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise SettingsError(f"설정 파일에 쓰지 못함: {_file()} ({e})") from e
    locked = False
    try:
        end = time.monotonic() + _LOCK_WAIT
        while (locked := filelock.try_lock(fd)) is False:
            if time.monotonic() >= end:
                raise SettingsError("다른 곳(창, 명령줄, AI 도구)에서 설정을 바꾸는 중이라 저장하지 못함. 잠시 뒤 다시 해 보세요.")
            time.sleep(0.02)
        _editing.on = True
        yield
    finally:
        _editing.on = False
        filelock.close(fd, locked)


@contextmanager
def edit():
    """설정을 잠근 채 읽어 넘기고, 블록에서 고쳤으면 저장한다.

    읽고 저장하는 사이에 다른 창이나 명령이 저장한 것을 덮어쓰지 않는다. 블록에서 예외가 나면 저장하지 않는다.
    """
    with _locked():
        data = load()
        before = copy.deepcopy(data)
        yield data
        if data != before:
            save(data)
