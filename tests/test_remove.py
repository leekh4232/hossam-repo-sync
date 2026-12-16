"""저장소 폴더 삭제. 휴지통과 gh 는 가짜로 바꿔, 실제 휴지통과 GitHub 에는 닿지 않는다."""
import contextlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import commit, g, write

from repo_sync.core import github as GH
from repo_sync.core import remove as R
from repo_sync.core.proc import Result
from repo_sync.core.sync import Outcome

SLUG = "me/real-name"  # 폴더 이름(mine)과 일부러 다르게 둔다


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.scopes = "gist, repo, delete_repo"  # None 이면 헤더가 없는 토큰(fine-grained)
        self.full_name, self.admin = SLUG, True
        self.missing = False
        self.delete_error = None

    def __call__(self, args, cwd=None, input=None, timeout=None):
        self.calls.append(args)
        if args[:2] == ["api", "-i"]:
            if self.missing:
                return Result(1, b"HTTP/2.0 404 Not Found\r\n\r\n{}", "gh: Not Found (HTTP 404)")
            head = "HTTP/2.0 200 OK\r\nX-Accepted-Oauth-Scopes: repo\r\n"
            if self.scopes is not None:
                head += f"X-Oauth-Scopes: {self.scopes}\r\n"
            body = {"full_name": self.full_name, "permissions": {"admin": self.admin}}
            return Result(0, (head + "\r\n" + json.dumps(body)).encode(), "")
        assert args[:2] == ["repo", "delete"], args
        return self.delete_error or Result(0, b"", "")

    @property
    def deleted(self):
        return [a for a in self.calls if a[:2] == ["repo", "delete"]]


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(GH, "_gh", fake)
    monkeypatch.setattr(GH, "availability", lambda: (True, ""))
    return fake


@pytest.fixture
def trash(monkeypatch, tmp_path):
    bin_ = tmp_path / "trash"
    bin_.mkdir()
    monkeypatch.setattr(R, "move_to_trash", lambda p: Path(p).rename(bin_ / Path(p).name))
    return bin_


# ---------------------------------------------------------------- 지울 수 있는 폴더

def test_only_real_repo_folders_can_be_deleted(world):
    g(world.mine, "worktree", "add", "-q", str(world.home / "wt"), "-b", "side")
    (world.home / "group").mkdir()
    (world.mine / "docs").mkdir()
    assert R.can_delete(world.mine)
    for path in (world.home, world.home / "group", world.home / "wt", world.mine / "docs", world.mine / "a.txt"):
        assert not R.can_delete(path), path


# ---------------------------------------------------------------- 이 컴퓨터에만 있는 것

def test_inspect_clean_repo(world):
    info = R.inspect(world.mine)
    assert info.slug is None and info.local_only() == []


def test_inspect_lists_what_only_this_computer_has(world):
    g(world.mine, "remote", "set-url", "origin", f"git@github.com:{SLUG}.git")
    write(world.mine, "a.txt", "보관\n")
    g(world.mine, "stash", "push", "-q")
    g(world.mine, "switch", "-q", "-c", "feature")  # 추적 브랜치가 없고 지금 쓰지도 않는 브랜치의 커밋도 센다
    commit(world.mine, "f1.txt", "1\n")
    commit(world.mine, "f2.txt", "2\n")
    g(world.mine, "switch", "-q", "main")
    commit(world.mine, "m.txt", "m\n")
    write(world.mine, "new.txt", "n\n")
    g(world.mine, "worktree", "add", "-q", str(world.tmp / "wt"), "-b", "side", "origin/main")
    info = R.inspect(world.mine)
    assert info.slug == SLUG  # 폴더 이름이 아니라 원격 주소에서 정한다
    assert info.local_only() == ["커밋하지 않은 변경 1개", "push 하지 않은 커밋 3개 (feature, main)",
                                 "임시 보관(stash) 1개", "연결된 worktree 1개 (저장소를 지우면 쓸 수 없게 됨)"]


def test_inspect_counts_detached_commits_and_empty_repo(world):
    g(world.mine, "switch", "-q", "--detach")
    commit(world.mine, "d.txt", "d\n")
    assert R.inspect(world.mine).local_only() == ["push 하지 않은 커밋 1개"]
    empty = world.home / "empty"
    empty.mkdir()
    g(empty, "init", "-q")
    assert R.inspect(empty).local_only() == []


def test_inspect_says_so_when_unreadable(world):
    (world.mine / ".git" / "HEAD").write_text("깨짐", encoding="utf-8")
    assert "읽지 못" in R.inspect(world.mine).local_only()[0]


# ---------------------------------------------------------------- 삭제

def test_delete_folder_only_never_touches_github(world, gh, trash):
    result = R.delete(world.mine, None)
    assert result.outcome is Outcome.SUCCESS and "휴지통" in result.detail
    assert not world.mine.exists() and (trash / "mine" / "a.txt").exists()
    assert gh.calls == []


def test_delete_both_trashes_folder_first(world, gh, trash, monkeypatch):
    real = GH.delete_repo
    monkeypatch.setattr(GH, "delete_repo", lambda slug: (pytest.fail("폴더보다 먼저 지움") if world.mine.exists()
                                                         else real(slug)))
    result = R.delete(world.mine, SLUG)
    assert result.outcome is Outcome.SUCCESS and SLUG in result.detail
    assert gh.deleted == [["repo", "delete", f"github.com/{SLUG}", "--yes"]]


@pytest.mark.parametrize("change, said", [
    (dict(scopes="gist, repo"), "gh auth refresh -h github.com -s delete_repo"),
    (dict(admin=False), "관리자"),
    (dict(full_name="me/renamed"), "me/renamed"),  # 이름이 바뀐 저장소는 주소가 다른 곳으로 이어진다
])
def test_nothing_is_deleted_when_github_would_refuse(world, gh, trash, change, said):
    vars(gh).update(change)
    result = R.delete(world.mine, SLUG)
    assert result.outcome is Outcome.FAILED
    assert "아무것도 지우지 않았습니다" in result.detail and said in result.detail
    assert world.mine.exists() and gh.deleted == []


def test_github_repo_not_found_is_skipped_quietly(world, gh, trash):
    """GitHub 에 저장소가 없으면 오류 없이 폴더만 휴지통으로 옮긴다."""
    gh.missing = True
    result = R.delete(world.mine, SLUG)
    assert result.outcome is Outcome.SUCCESS and "GitHub 에 없어 건너뜀" in result.detail
    assert not world.mine.exists() and gh.deleted == []


def test_github_repo_gone_during_delete_is_success(world, gh, trash):
    gh.delete_error = Result(1, b"", "HTTP 404: Not Found (https://api.github.com/repos/me/real-name)")
    result = R.delete(world.mine, SLUG)
    assert result.outcome is Outcome.SUCCESS and "건너뜀" in result.detail and not world.mine.exists()


def test_folder_already_gone_still_deletes_github(world, gh, monkeypatch):
    monkeypatch.setattr(R, "move_to_trash", lambda _p: pytest.fail("없는 폴더를 옮기려 함"))
    gone = world.tmp / "gone"
    result = R.delete(gone, SLUG)
    assert result.outcome is Outcome.SUCCESS and "이미 없음" in result.detail
    assert gh.deleted == [["repo", "delete", f"github.com/{SLUG}", "--yes"]]
    gh.missing = True
    assert R.delete(gone, SLUG).outcome is Outcome.SUCCESS and R.delete(gone, None).outcome is Outcome.SUCCESS


def test_fine_grained_token_has_no_scope_header(world, gh, trash):
    gh.scopes = None
    assert R.delete(world.mine, SLUG).outcome is Outcome.SUCCESS


def test_trash_failure_keeps_folder_and_github(world, gh, monkeypatch):
    def fail(_path):
        raise OSError("휴지통 없음")
    monkeypatch.setattr(R, "move_to_trash", fail)
    result = R.delete(world.mine, SLUG)
    assert result.outcome is Outcome.FAILED and "휴지통 없음" in result.detail
    assert (world.mine / "a.txt").exists() and gh.deleted == []


@pytest.mark.parametrize("error, said", [
    (Result(1, b"", "HTTP 403: Must have admin rights"), "그대로 남아"),
    (Result(124, b"", "gh 명령이 300초 안에 끝나지 않았습니다"), "확인하지 못"),  # 지워졌는지 알 수 없다
])
def test_half_done_tells_what_is_left(world, gh, trash, error, said):
    gh.delete_error = error
    result = R.delete(world.mine, SLUG)
    assert result.outcome is Outcome.FAILED and not world.mine.exists()
    assert "휴지통" in result.detail and SLUG in result.detail and said in result.detail


def test_move_to_trash_failure_leaves_folder(tmp_path, monkeypatch):
    """Qt 가 휴지통으로 옮기지 못하면 오류만 내고, 다른 방법으로 지우지 않는다."""
    folder = tmp_path / "keep"
    folder.mkdir()

    class NoTrash:  # QFile 의 메서드만 바꾸면 PySide 가 무시하고 실제 휴지통으로 보내므로 클래스를 통째로 바꾼다
        def __init__(self, _path): pass
        def moveToTrash(self): return False
        def errorString(self): return "지원하지 않음"
    monkeypatch.setattr(R, "QFile", NoTrash)
    with pytest.raises(OSError, match="휴지통"):
        R.move_to_trash(folder)
    assert folder.is_dir()


windows_ci = pytest.mark.skipif(sys.platform != "win32" or not os.environ.get("CI"),
                                reason="실제 휴지통을 쓰므로 Windows CI 에서만")


def attributes(folder):
    return {p.relative_to(folder): p.lstat().st_file_attributes for p in [folder, *folder.rglob("*")]}


def readonly(attrs):
    return [p for p, a in attrs.items() if a & stat.FILE_ATTRIBUTE_READONLY]


@windows_ci
def test_move_to_trash_on_windows(world):
    commit(world.mine, "휴지통 표식.txt", "복구할 내용\n")
    (world.mine / "읽기 전용 폴더").mkdir()
    for folder in (world.mine, world.mine / "읽기 전용 폴더"):
        subprocess.run(["attrib", "+R", str(folder)], check=True)
    head, before = g(world.mine, "rev-parse", "HEAD"), attributes(world.mine)
    assert readonly(before)  # git 이 만든 .git/objects 의 파일. 이것 때문에 셸이 거절했다
    R.move_to_trash(world.mine)
    assert not world.mine.exists()
    found = list(Path(world.mine.anchor, "$Recycle.Bin").glob("*/$R*/휴지통 표식.txt"))
    assert len(found) == 1
    trashed = found[0].parent
    assert set(attributes(trashed)) == set(before)  # 빠진 파일 없이 통째로 들어갔다
    g(world.tmp, "clone", "-q", str(trashed), str(world.tmp / "restored"))
    assert g(world.tmp / "restored", "rev-parse", "HEAD") == head
    info = trashed.with_name("$I" + trashed.name[2:]).read_bytes()  # 탐색기가 「복원」에 쓰는 원래 위치
    assert "home\\mine".encode("utf-16-le") in info


@windows_ci
@pytest.mark.parametrize("why", ["in_use", "turned_off", "too_big"])
def test_windows_refusal_keeps_folder_and_attributes(world, why):
    """휴지통에 넣을 수 없으면 영구 삭제하지 않고, 읽기 전용 속성까지 그대로 둔다."""
    import ctypes
    import winreg
    write(world.mine, "big.bin", "0" * 3_000_000)
    subprocess.run(["attrib", "+R", str(world.mine)], check=True)
    before = attributes(world.mine)
    assert readonly(before)
    volume = ctypes.create_unicode_buffer(64)
    assert ctypes.windll.kernel32.GetVolumeNameForVolumeMountPointW(world.mine.anchor, volume, 64)
    key = (r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume" + "\\"
           + volume.value.removeprefix("\\\\?\\Volume").rstrip("\\"))
    name, value = {"turned_off": ("NukeOnDelete", 1), "too_big": ("MaxCapacity", 1)}.get(why, (None, None))
    # 셸이 휴지통 설정을 기억해 두므로 새 프로세스에서 옮긴다
    code = ("import sys; from pathlib import Path; from repo_sync.core.remove import move_to_trash\n"
            "try: move_to_trash(Path(sys.argv[1]))\n"
            "except OSError: print('refused')")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
        old = winreg.QueryValueEx(k, name)[0] if name else None
        if name:
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, value)
        try:
            with open(world.mine / "a.txt") if why == "in_use" else contextlib.nullcontext():
                r = subprocess.run([sys.executable, "-c", code, str(world.mine)], capture_output=True, text=True,
                                   timeout=60)
        finally:
            if name:
                winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, old)
    assert r.stdout.strip() == "refused", r.stderr
    assert attributes(world.mine) == before
