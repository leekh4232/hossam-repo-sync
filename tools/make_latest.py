"""릴리스에 붙일 목록 파일(latest.json)을 만든다. 프로그램은 이 파일 하나로 새 버전을 찾고 받은 파일을 확인한다.

    python tools/make_latest.py <태그> <첨부 파일 폴더> < 릴리스 본문 > latest.json
"""
import hashlib
import json
import sys
from pathlib import Path


def manifest(tag: str, folder: Path, notes: str) -> dict:
    return {"version": tag.removeprefix("v"), "notes": notes.strip(),
            "files": [{"name": p.name, "size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                      for p in sorted(folder.iterdir())]}


if __name__ == "__main__":
    text = json.dumps(manifest(sys.argv[1], Path(sys.argv[2]), sys.stdin.buffer.read().decode("utf-8")),
                      ensure_ascii=False, indent=2)
    sys.stdout.buffer.write(text.encode("utf-8"))
