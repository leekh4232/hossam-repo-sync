"""저장소 폴더 삭제. 휴지통과 gh 는 가짜로 바꿔, 실제 휴지통과 GitHub 에는 닿지 않는다."""
import json
import os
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
    (dict(missing=True), "찾지 못"),
    (dict(full_name="me/renamed"), "me/renamed"),  # 이름이 바뀐 저장소는 주소가 다른 곳으로 이어진다
])
def test_nothing_is_deleted_when_github_would_refuse(world, gh, trash, change, said):
    vars(gh).update(change)
    result = R.delete(world.mine, SLUG)
    assert result.outcome is Outcome.FAILED
    assert "아무것도 지우지 않았습니다" in result.detail and said in result.detail
    assert world.mine.exists() and gh.deleted == []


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


@pytest.mark.skipif(sys.platform != "win32" or not os.environ.get("CI"), reason="실제 휴지통을 쓰므로 Windows CI 에서만")
def test_move_to_trash_on_windows(world):
    R.move_to_trash(world.mine)  # .git 안의 읽기 전용 파일까지 함께 옮겨져야 한다
    assert not world.mine.exists()
