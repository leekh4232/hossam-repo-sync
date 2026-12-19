"""설정 파일 읽고 쓰기."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

DEFAULT_HOME = Path.home() / "workspace"  # 저장소를 받거나 만들 위치를 고를 때 처음 보여 줄 폴더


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


def load() -> dict:
    try:
        return json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def stamp() -> tuple[int, int] | None:
    """설정 파일이 바뀌었는지 볼 값(고친 시각, 크기). 파일이 없으면 None."""
    try:
        st = _file().stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def save(data: dict) -> None:
    """창과 명령줄·AI 도구(MCP)가 함께 쓰는 파일이라, 다른 쪽이 반쯤 쓴 파일을 읽지 않게 다 쓴 뒤 바꿔 넣는다."""
    config_dir().mkdir(parents=True, exist_ok=True)
    tmp = _file().with_name(f"settings.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _file())

