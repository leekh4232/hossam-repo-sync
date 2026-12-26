"""SSH 키(인증서) 만들기와 사용할 키 지정. 개인 키의 내용은 읽어 두지 않고 경로만 다룬다."""
from __future__ import annotations

import os
import shlex
from pathlib import Path

from . import git as G
from . import settings
from .proc import run


class SshError(Exception):
    pass


def ssh_dir() -> Path:
    return Path.home() / ".ssh"


def default_new_key_path() -> Path:
    """새 키의 기본 경로. 이미 있는 이름은 피한다."""
    base = ssh_dir() / "id_ed25519"
    path, n = base, 2
    while path.exists() or Path(f"{path}.pub").exists():
        path = base.with_name(f"id_ed25519_{n}")
        n += 1
    return path


def generate(path: Path | str, comment: str = "", passphrase: str = "") -> str:
    """ed25519 키 쌍을 만들고 공개 키를 돌려준다. 이미 있는 파일은 덮어쓰지 않는다."""
    path = Path(path).expanduser()
    if path.exists() or Path(f"{path}.pub").exists():
        raise SshError(f"이미 있는 키 파일입니다. 덮어쓰지 않습니다: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent == ssh_dir() and os.name != "nt":
        path.parent.chmod(0o700)
    r = run(["ssh-keygen", "-q", "-t", "ed25519", "-C", comment, "-f", str(path), "-N", passphrase],
            timeout=60)
    if not r.ok:
        raise SshError(r.message)
    return public_key(path)


def validate(path: Path | str) -> Path:
    """사용할 개인 키 파일인지 확인한다."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise SshError(f"파일이 없습니다: {path}")
    if path.suffix == ".pub":
        raise SshError("공개 키(.pub)가 아니라 개인 키 파일을 골라야 합니다.")
    try:
        head = path.read_bytes()[:40]
    except OSError as e:
        raise SshError(str(e)) from e
    if not head.startswith(b"-----BEGIN"):
        raise SshError("SSH 개인 키 파일이 아닙니다.")
    return path


def public_key(path: Path | str) -> str:
    """개인 키 경로에 대응하는 공개 키."""
    pub = Path(f"{Path(path).expanduser()}.pub")
    if pub.is_file():
        return pub.read_text(encoding="utf-8", errors="replace").strip()
    r = run(["ssh-keygen", "-y", "-P", "", "-f", str(Path(path).expanduser())], timeout=20)
    if not r.ok:
        raise SshError("공개 키 파일(.pub)이 없고, 암호가 걸린 키라 공개 키를 뽑아낼 수 없습니다.")
    return r.text.strip()


def ssh_command(path: Path | str) -> str:
    """git 이 이 키만 쓰게 하는 GIT_SSH_COMMAND 값."""
    return f"ssh -i {shlex.quote(Path(path).as_posix())} -o IdentitiesOnly=yes"


def activate(path: Path | str | None) -> None:
    """앱이 부르는 git 명령에 쓸 키를 정하고 설정에 저장한다. None 이면 시스템 기본값."""
    if path is not None:
        path = validate(path)
    data = settings.load()
    data["ssh_key"] = str(path) if path else ""
    settings.save(data)
    G.SSH_KEY = path


def set_repo_key(repo: Path | str, path: Path | str | None) -> None:
    """저장소 하나에만 쓸 키를 그 저장소의 git 설정(core.sshCommand)에 적는다. None 이면 지운다.

    저장소 설정이라 터미널의 git 에도 똑같이 적용되고, 앱 전체에 지정한 키보다 먼저 쓰인다.
    """
    if path is None:
        r = G.git_run(repo, "config", "--local", "--unset-all", "core.sshCommand")
        if not r.ok and r.code != 5:  # 5: 지울 설정이 없음
            raise SshError(r.message)
        return
    r = G.git_run(repo, "config", "--local", "core.sshCommand", G.ssh_command(validate(path)))
    if not r.ok:
        raise SshError(r.message)


def load_saved() -> Path | None:
    """저장해 둔 키를 다시 적용한다. 파일이 없어졌으면 기본값으로 둔다."""
    value = settings.peek().get("ssh_key")
    G.SSH_KEY = Path(value) if value and Path(value).is_file() else None
    return G.SSH_KEY


def test_github(path: Path | str | None) -> tuple[bool, str]:
    """GitHub 에 SSH 로 인증되는지 확인한다. (성공 여부, ssh 가 한 말)"""
    args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=10"]
    if path:
        args += ["-i", str(path), "-o", "IdentitiesOnly=yes"]
    r = run(args + ["git@github.com"], timeout=30)
    text = (r.err or r.text).strip()
    return "successfully authenticated" in text, text
