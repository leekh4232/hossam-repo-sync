import shutil
import subprocess

import pytest
from conftest import g

from repo_sync.core import git as G
from repo_sync.core import github as GH
from repo_sync.core import settings
from repo_sync.core import ssh as SSH
from repo_sync.core.proc import Result

needs_keygen = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen 없음")


@pytest.fixture(autouse=True)
def reset_key():
    yield
    G.SSH_KEY = None


@needs_keygen
def test_generate_and_never_overwrite(tmp_path):
    key = tmp_path / "keys" / "id_test"
    pub = SSH.generate(key, "설명 comment")
    assert pub.startswith("ssh-ed25519 ") and pub.endswith("설명 comment")
    assert key.read_bytes().startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----")
    assert SSH.public_key(key) == pub and SSH.validate(key) == key
    before = key.read_bytes()
    with pytest.raises(SSH.SshError, match="덮어쓰지"):
        SSH.generate(key, "again")
    assert key.read_bytes() == before
    # .pub 을 잃어버려도 개인 키에서 다시 뽑는다
    (tmp_path / "keys" / "id_test.pub").unlink()
    assert SSH.public_key(key).split()[1] == pub.split()[1]


@needs_keygen
def test_generate_with_passphrase(tmp_path):
    key = tmp_path / "id_pw"
    SSH.generate(key, "c", "secret-pass")
    assert subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)], capture_output=True).returncode != 0
    assert subprocess.run(["ssh-keygen", "-y", "-P", "secret-pass", "-f", str(key)],
                          capture_output=True).returncode == 0


def test_validate_rejects_wrong_files(tmp_path):
    with pytest.raises(SSH.SshError, match="없습니다"):
        SSH.validate(tmp_path / "nope")
    pub = tmp_path / "id.pub"
    pub.write_text("ssh-ed25519 AAAA c\n")
    with pytest.raises(SSH.SshError, match="개인 키"):
        SSH.validate(pub)
    other = tmp_path / "note.txt"
    other.write_text("hello")
    with pytest.raises(SSH.SshError, match="개인 키 파일이 아닙니다"):
        SSH.validate(other)


def test_activate_saves_path_and_git_uses_it(tmp_path, world, monkeypatch):
    key = tmp_path / "내 키" / "id it's"
    key.parent.mkdir()
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nx\n")
    seen = {}

    def fake_run(args, cwd=None, input=None, timeout=None, env=None):
        seen.update(env)
        return Result(0, b"", "")

    monkeypatch.setattr(G, "run", fake_run)
    G.git_run(world.mine, "status")
    assert "GIT_SSH_COMMAND" not in seen

    SSH.activate(key)
    assert settings.load()["ssh_key"] == str(key)
    G.git_run(world.mine, "fetch")
    posix = key.as_posix().replace("'", "'\\''")
    assert seen["GIT_SSH_COMMAND"] == f"ssh -i '{posix}' -o IdentitiesOnly=yes"

    G.SSH_KEY = None
    assert SSH.load_saved() == key  # 다시 켜도 이어진다
    SSH.activate(None)
    assert G.SSH_KEY is None and settings.load()["ssh_key"] == ""
    key.unlink()
    settings.save({"ssh_key": str(key)})
    assert SSH.load_saved() is None  # 파일이 없어졌으면 기본값


def test_chosen_key_reaches_real_ssh_call(tmp_path, world, monkeypatch):
    """지정한 키가 실제 git 의 ssh 호출까지 전달되는지 git 의 추적 출력으로 확인한다."""
    key = tmp_path / "id_x"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nx\n")
    SSH.activate(key)
    monkeypatch.setenv("GIT_TRACE", "1")
    r = G.git_run(world.mine, "ls-remote", "ssh://git@127.0.0.1:1/none.git")
    assert not r.ok  # 닿을 곳이 없어 실패하지만, ssh 는 지정한 키로 불렸다
    assert "id_x" in r.err and "IdentitiesOnly=yes" in r.err


def _fake_key(path):
    path.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nx\n")
    return path


def test_repo_key_is_written_to_repo_config_and_removed(tmp_path, world):
    key = _fake_key(tmp_path / "id it's repo")
    assert G.get_status(world.mine).ssh_key is None
    SSH.set_repo_key(world.mine, key)
    assert g(world.mine, "config", "--local", "core.sshCommand") == G.ssh_command(key)
    st = G.get_status(world.mine)
    assert st.ssh_key == key.as_posix() and G.get_status(world.other).ssh_key is None
    SSH.set_repo_key(world.mine, None)
    assert G.get_status(world.mine).ssh_key is None
    SSH.set_repo_key(world.mine, None)  # 이미 없어도 오류가 아니다
    with pytest.raises(SSH.SshError, match="없습니다"):
        SSH.set_repo_key(world.mine, tmp_path / "nope")


def test_hand_written_ssh_command_is_shown_as_is(world):
    g(world.mine, "config", "--local", "core.sshCommand", "ssh -F /tmp/other_config")
    assert G.get_status(world.mine).ssh_key == "ssh -F /tmp/other_config"


def test_repo_key_wins_over_app_key_in_real_ssh_call(tmp_path, world, monkeypatch):
    """우선순위: 저장소별 키 → 앱 전체 키. git 의 추적 출력으로 실제 ssh 호출을 확인한다."""
    app_key, repo_key = _fake_key(tmp_path / "id_app"), _fake_key(tmp_path / "id_repo")
    SSH.activate(app_key)
    SSH.set_repo_key(world.mine, repo_key)
    monkeypatch.setenv("GIT_TRACE", "1")
    url = "ssh://git@127.0.0.1:1/none.git"
    mine = G.git_run(world.mine, "ls-remote", url)
    assert "id_repo" in mine.err and "id_app" not in mine.err
    other = G.git_run(world.other, "ls-remote", url)  # 따로 지정하지 않은 저장소는 앱의 키
    assert "id_app" in other.err and "id_repo" not in other.err
    SSH.set_repo_key(world.mine, None)
    assert "id_app" in G.git_run(world.mine, "ls-remote", url).err
    SSH.activate(None)  # 앱의 키가 없어도 저장소 키는 git 이 직접 읽는다
    SSH.set_repo_key(world.mine, repo_key)
    assert "id_repo" in G.git_run(world.mine, "ls-remote", url).err


def test_add_ssh_key_to_github(monkeypatch, tmp_path):
    calls = []

    def fake(args, cwd=None, input=None):
        calls.append(args)
        return Result(0, b"", "")

    monkeypatch.setattr(GH, "_gh", fake)
    GH.add_ssh_key(tmp_path / "id.pub", "hossam-repo-sync (맥)")
    assert calls == [["ssh-key", "add", str(tmp_path / "id.pub"), "--title", "hossam-repo-sync (맥)"]]
    monkeypatch.setattr(GH, "_gh", lambda *a, **k: Result(
        1, b"", 'HTTP 404: needs the "admin:public_key" scope'))
    with pytest.raises(GH.GitHubError, match="gh auth refresh"):
        GH.add_ssh_key(tmp_path / "id.pub", "t")
