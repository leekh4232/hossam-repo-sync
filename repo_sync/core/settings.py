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


def save(data: dict) -> None:
    config_dir().mkdir(parents=True, exist_ok=True)
    _file().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

