"""저장소 폴더 삭제. 휴지통과 gh 는 가짜로 바꿔, 실제 휴지통과 GitHub 에는 닿지 않는다."""
import contextlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import add_lib, commit, g, register, registered, write

from repo_sync import cli, tools
from repo_sync.core import journal
from repo_sync.core import github as GH
from repo_sync.core import remove as R
from repo_sync.core import repos
from repo_sync.core.lock import Busy, repo_lock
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
    info = R.inspect(world.mine, [])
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
    info = R.inspect(world.mine, [])
    assert info.slug == SLUG  # 폴더 이름이 아니라 원격 주소에서 정한다
    assert info.local_only() == ["커밋하지 않은 변경 1개", "push 하지 않은 커밋 3개 (feature, main)",
                                 "임시 보관(stash) 1개", "연결된 worktree 1개 (저장소를 지우면 쓸 수 없게 됨)"]


def test_inspect_counts_detached_commits_and_empty_repo(world):
    g(world.mine, "switch", "-q", "--detach")
    commit(world.mine, "d.txt", "d\n")
    assert R.inspect(world.mine, []).local_only() == ["push 하지 않은 커밋 1개"]
    empty = world.home / "empty"
    empty.mkdir()
    g(empty, "init", "-q")
    assert R.inspect(empty, []).local_only() == []


def test_inspect_says_so_when_unreadable(world):
    (world.mine / ".git" / "HEAD").write_text("깨짐", encoding="utf-8")
    assert "읽지 못" in R.inspect(world.mine, []).local_only()[0]


def test_inspect_lists_ignored_files_and_folders(world):
    """통째로 무시하는 폴더는 하나로 세고, 다시 만들 수 있는 폴더는 뒤에, 운영체제가 만드는 파일은 빼고 보인다."""
    commit(world.mine, ".gitignore", ".env\nnode_modules/\nzdata/\n.DS_Store\n")
    g(world.mine, "push", "-q")
    write(world.mine, ".DS_Store", "x")
    assert R.inspect(world.mine, []).local_only() == []
    write(world.mine, ".env", "KEY=1\n")
    for name in ("node_modules/a/1.js", "node_modules/b/2.js", "zdata/local.db"):
        write(world.mine, name, "x\n")
    assert R.inspect(world.mine, []).local_only() == ["Git 이 무시하는 파일·폴더 3개 (.env, zdata/, node_modules/)"]


def test_inspect_lists_what_only_a_submodule_has(world):
    add_lib(world)
    lib = world.mine / "lib"
    assert R.inspect(world.mine, []).local_only() == []
    write(lib, "l.txt", "보관\n")
    g(lib, "stash", "push", "-q")
    assert R.inspect(world.mine, []).local_only() == ["서브모듈 lib: 임시 보관(stash) 1개"]
    commit(lib, "only-here.txt", "1\n")
    lines = R.inspect(world.mine, []).local_only()
    assert lines[-1] == "서브모듈 lib: push 하지 않은 커밋 1개 (main), 임시 보관(stash) 1개"
    # 작업 폴더에서 치워도 .git 안의 저장소에 남아 있는 것
    g(world.mine, "submodule", "deinit", "-q", "-f", "lib")
    assert R.inspect(world.mine, []).local_only() == [
        "작업 폴더에 없는 서브모듈 lib: push 하지 않은 커밋 1개 (main), 임시 보관(stash) 1개"]


def test_inspect_lists_repositories_inside(world):
    """안에 든 저장소는 등록했으면 경로와 함께, 아니면 이름으로 보이고, 상위 저장소의 변경으로 또 세지 않는다."""
    inner, loose = world.mine / "inner", world.mine / "loose"
    for r in (inner, loose):
        g(world.tmp, "clone", "-q", str(world.remote), str(r))
    commit(inner, "i.txt", "i\n")
    g(world.mine, "worktree", "add", "-q", "--detach", str(world.mine / "wt"))
    write(world.mine / "wt", "w.txt", "w\n")
    assert R.inspect(world.mine, [inner]).local_only() == [
        "연결된 worktree 1개 (저장소를 지우면 쓸 수 없게 됨)",
        f"함께 지워지는 등록 저장소 {inner}: push 하지 않은 커밋 1개 (main)",
        "안에 든 worktree wt: 커밋하지 않은 변경 1개",
        "안에 든 저장소 loose: 이 컴퓨터에만 있는 것 없음"]


def test_inspect_lists_what_is_easy_to_miss(world):
    """브랜치 없는 worktree 와 태그에만 있는 커밋, 변경을 숨긴 파일, 직접 넣은 훅."""
    wt = world.tmp / "wt"
    g(world.mine, "worktree", "add", "-q", "--detach", str(wt))
    commit(wt, "w.txt", "w\n")
    g(world.mine, "switch", "-q", "--detach")
    commit(world.mine, "t.txt", "t\n")
    g(world.mine, "tag", "keep")
    g(world.mine, "switch", "-q", "main")
    g(world.mine, "update-index", "--skip-worktree", "a.txt")
    write(world.mine, "a.txt", "숨긴 변경\n")
    write(world.mine, ".git/hooks/pre-commit", "#!/bin/sh\n")
    write(world.mine, ".git/hooks/pre-push", "#!/bin/sh\ngit lfs pre-push\n")
    assert R.inspect(world.mine, []).local_only() == [
        "변경을 숨긴 파일 1개 (a.txt. 바뀌었는지는 확인하지 않음)", "push 하지 않은 커밋 1개",
        "태그에만 있는 커밋 1개 (push 했는지는 알 수 없음)", "연결된 worktree 1개 (저장소를 지우면 쓸 수 없게 됨)",
        "이 저장소에만 있는 Git 훅 1개 (pre-commit)"]


# ---------------------------------------------------------------- 삭제

def test_delete_folder_only_never_touches_github(world, gh, trash):
    result = R.delete(world.mine, None, [])
    assert result.outcome is Outcome.SUCCESS and "휴지통" in result.detail
    assert not world.mine.exists() and (trash / "mine" / "a.txt").exists()
    assert gh.calls == []


def test_delete_both_trashes_folder_first(world, gh, trash, monkeypatch):
    real = GH.delete_repo
    monkeypatch.setattr(GH, "delete_repo", lambda slug: (pytest.fail("폴더보다 먼저 지움") if world.mine.exists()
                                                         else real(slug)))
    result = R.delete(world.mine, SLUG, [])
    assert result.outcome is Outcome.SUCCESS and SLUG in result.detail
    assert gh.deleted == [["repo", "delete", f"github.com/{SLUG}", "--yes"]]


@pytest.mark.parametrize("change, said", [
    (dict(scopes="gist, repo"), "gh auth refresh -h github.com -s delete_repo"),
    (dict(admin=False), "관리자"),
    (dict(full_name="me/renamed"), "me/renamed"),  # 이름이 바뀐 저장소는 주소가 다른 곳으로 이어진다
])
def test_nothing_is_deleted_when_github_would_refuse(world, gh, trash, change, said):
    vars(gh).update(change)
    result = R.delete(world.mine, SLUG, [])
    assert result.outcome is Outcome.FAILED
    assert "아무것도 지우지 않았습니다" in result.detail and said in result.detail
    assert world.mine.exists() and gh.deleted == []


def test_github_repo_not_found_is_skipped_quietly(world, gh, trash):
    """GitHub 에 저장소가 없으면 오류 없이 폴더만 휴지통으로 옮긴다."""
    gh.missing = True
    result = R.delete(world.mine, SLUG, [])
    assert result.outcome is Outcome.SUCCESS and "GitHub 에 없어 건너뜀" in result.detail
    assert not world.mine.exists() and gh.deleted == []


def test_github_repo_gone_during_delete_is_success(world, gh, trash):
    gh.delete_error = Result(1, b"", "HTTP 404: Not Found (https://api.github.com/repos/me/real-name)")
    result = R.delete(world.mine, SLUG, [])
    assert result.outcome is Outcome.SUCCESS and "건너뜀" in result.detail and not world.mine.exists()


def test_folder_already_gone_still_deletes_github(world, gh, monkeypatch):
    monkeypatch.setattr(R, "move_to_trash", lambda _p: pytest.fail("없는 폴더를 옮기려 함"))
    gone = world.tmp / "gone"
    result = R.delete(gone, SLUG, [])
    assert result.outcome is Outcome.SUCCESS and "이미 없음" in result.detail
    assert gh.deleted == [["repo", "delete", f"github.com/{SLUG}", "--yes"]]
    gh.missing = True
    assert R.delete(gone, SLUG, []).outcome is Outcome.SUCCESS and R.delete(gone, None, []).outcome is Outcome.SUCCESS


def test_fine_grained_token_has_no_scope_header(world, gh, trash):
    gh.scopes = None
    assert R.delete(world.mine, SLUG, []).outcome is Outcome.SUCCESS


def test_trash_failure_keeps_folder_and_github(world, gh, monkeypatch):
    def fail(_path):
        raise OSError("휴지통 없음")
    monkeypatch.setattr(R, "move_to_trash", fail)
    result = R.delete(world.mine, SLUG, [])
    assert result.outcome is Outcome.FAILED and "휴지통 없음" in result.detail
    assert (world.mine / "a.txt").exists() and gh.deleted == []


@pytest.mark.parametrize("error, said", [
    (Result(1, b"", "HTTP 403: Must have admin rights"), "그대로 남아"),
    (Result(124, b"", "gh 명령이 300초 안에 끝나지 않았습니다"), "확인하지 못"),  # 지워졌는지 알 수 없다
])
def test_half_done_tells_what_is_left(world, gh, trash, error, said):
    gh.delete_error = error
    result = R.delete(world.mine, SLUG, [])
    assert result.outcome is Outcome.FAILED and not world.mine.exists()
    assert "휴지통" in result.detail and SLUG in result.detail and said in result.detail


def test_nothing_is_deleted_while_repo_or_related_is_working(world, gh, trash):
    for busy in (world.mine, world.other):
        with repo_lock(busy):
            result = R.delete(world.mine, SLUG, [world.other])
        assert result.outcome is Outcome.SKIPPED and "아무것도 지우지 않았습니다" in result.detail
        assert "작업하는 중" in result.detail and str(busy) in result.detail
    assert world.mine.exists() and gh.calls == [] and not list(trash.iterdir())


def test_no_new_work_starts_while_the_folder_is_moving(world, trash, monkeypatch):
    """휴지통으로 옮기는 동안 다른 프로세스의 명령줄은 그 저장소와 안에 든 등록 저장소를 건너뛴다."""
    inner, broken = world.mine / "inner", world.mine / "broken"
    g(world.tmp, "clone", "-q", str(world.remote), str(inner))
    broken.mkdir()  # 저장소가 아니게 된 등록 폴더에서는 상위 저장소의 .git 이 나온다. 스스로 막히지 않아야 한다
    register(world.mine, inner)
    write(world.mine, "a.txt", "edit\n")
    seen, move = [], R.move_to_trash

    def moving(path):
        r = subprocess.run([sys.executable, "-m", "repo_sync", "commit", "mine", "inner", "--json"],
                           capture_output=True, timeout=60)
        seen.extend((x["outcome"], x["detail"]) for x in json.loads(r.stdout)["results"])
        move(path)
    monkeypatch.setattr(R, "move_to_trash", moving)
    assert R.delete(world.mine, None, [inner, broken, world.other]).outcome is Outcome.SUCCESS
    assert [o for o, _d in seen] == ["skipped"] * 2 and all("작업하는 중" in d for _o, d in seen)
    assert not world.mine.exists()
    with repo_lock(world.other):  # 끝나면 잠금을 모두 푼다
        with pytest.raises(Busy), repo_lock(world.other):
            pass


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


# ---------------------------------------------------------------- AI 도구와 명령줄의 폴더 삭제

def group_all():
    """등록한 저장소를 모두 「묶음」 그룹에 넣는다."""
    config = repos.load()
    config.groups.append(repos.Group("묶음", [str(r) for r in config.repos]))
    repos.save(config)


def test_delete_folder_tool_only_tells_without_confirm(world, gh, trash):
    register(world.mine, world.other)
    commit(world.mine, "m.txt", "m\n")
    write(world.mine, "new.txt", "n\n")
    for args in ({}, {"confirm": False}):
        data = tools.call("delete_folder", {"repos": ["mine"], **args})
        assert data["executed"] is False and "원격(GitHub) 저장소는 지우지 않습니다" in data["warning"]
        path = str(world.mine.resolve())
        assert data["targets"] == [{"name": "mine", "path": path, "blocked": None, "detail": [
            f"폴더: {path}", "커밋하지 않은 변경 1개", "push 하지 않은 커밋 1개 (main)"]}]
    assert (world.mine / "new.txt").exists() and len(registered()) == 2 and not list(trash.iterdir())
    clean = tools.call("delete_folder", {"repos": ["other"]})["targets"][0]["detail"]
    assert clean[1].endswith("없음")


def test_delete_folder_tool_trashes_one_and_unregisters(world, gh, trash):
    register(world.mine, world.other)
    group_all()
    data = tools.call("delete_folder", {"repos": ["mine"], "confirm": True})
    assert data["executed"] and data["results"][0]["outcome"] == "success" and "휴지통" in data["results"][0]["detail"]
    assert not world.mine.exists() and [p.name for p in trash.iterdir()] == ["mine"]
    assert (trash / "mine" / "a.txt").exists() and (world.other / "a.txt").exists()
    assert registered() == [world.other.resolve()] and repos.load().group("묶음").repos == [str(world.other.resolve())]
    assert gh.calls == [] and g(world.remote, "log", "-1", "--format=%s", "main") == "first"
    assert journal.load()[0].action == "폴더 삭제"


def test_delete_folder_tool_refuses_unclear_targets(world, trash):
    twin = world.tmp / "elsewhere" / "mine"
    g(world.tmp, "clone", "-q", str(world.remote), str(twin))
    register(world.mine, twin)
    group_all()
    for args, said in (({"repos": [str(world.other)]}, "관리 대상에 없는"), ({"repos": ["묶음"]}, "관리 대상에 없는"),
                       ({"repos": [str(world.home)]}, "관리 대상에 없는"), ({"repos": ["mine"]}, "여럿"),
                       ({"repos": [str(world.mine), str(twin)]}, "하나만"), ({"repos": []}, "빠진 항목"),
                       ({"all": True}, "받지 않는 항목"), ({"repos": [str(world.mine)], "groups": ["묶음"]}, "받지 않는 항목")):
        with pytest.raises(tools.ToolError, match=said):
            tools.call("delete_folder", {**args, "confirm": True})
    assert world.mine.exists() and twin.exists() and world.other.exists() and len(registered()) == 2
    tools.call("delete_folder", {"repos": [str(twin)], "confirm": True})  # 이름이 겹치면 경로로 고른다
    assert not twin.exists() and registered() == [world.mine.resolve()]


def test_delete_folder_tool_keeps_all_when_trash_fails(world, monkeypatch):
    def fail(_path):
        raise OSError("휴지통 없음")
    monkeypatch.setattr(R, "move_to_trash", fail)
    register(world.mine)
    result = tools.call("delete_folder", {"repos": ["mine"], "confirm": True})["results"][0]
    assert result["outcome"] == "failed" and "휴지통 없음" in result["detail"]
    assert (world.mine / "a.txt").exists() and registered() == [world.mine.resolve()]


def test_delete_folder_tool_skips_what_the_window_would_not_delete(world, trash):
    """작업 중인 저장소(그 안에 든 저장소 포함), 워크트리, 폴더가 없는 저장소는 폴더와 등록을 그대로 둔다."""
    inner, worktree, gone = world.mine / "inner", world.tmp / "wt", world.tmp / "gone"
    g(world.tmp, "clone", "-q", str(world.remote), str(inner))
    g(world.mine, "worktree", "add", "-q", "-b", "side", str(worktree))
    register(world.mine, inner, worktree, gone)

    def skipped(name):
        result = tools.call("delete_folder", {"repos": [name], "confirm": True})["results"][0]
        assert result["outcome"] == "skipped"
        return result["detail"]
    with repo_lock(world.mine):
        assert "작업하는 중" in skipped("mine") and "작업하는 중" in skipped("inner")
    assert "워크트리" in skipped("wt")
    with pytest.raises(tools.ToolError, match="폴더가 없음"):
        tools.call("delete_folder", {"repos": [str(gone)], "confirm": True})
    assert "워크트리" in tools.call("delete_folder", {"repos": ["wt"]})["targets"][0]["blocked"]
    assert inner.exists() and worktree.exists() and len(registered()) == 4 and not list(trash.iterdir())


def test_delete_folder_tool_takes_registered_repos_inside(world, trash):
    """안에 든 등록 저장소를 미리 알리고, 그쪽이 작업 중이면 지우지 않으며, 지우면 그 등록도 푼다."""
    inner = world.mine / "inner"
    g(world.tmp, "clone", "-q", str(world.remote), str(inner))
    commit(inner, "i.txt", "i\n")
    register(world.mine, inner, world.other)
    detail = tools.call("delete_folder", {"repos": ["mine"]})["targets"][0]["detail"]
    assert detail[1:] == [f"함께 지워지는 등록 저장소 {inner.resolve()}: push 하지 않은 커밋 1개 (main)"]
    with repo_lock(inner):
        busy = tools.call("delete_folder", {"repos": ["mine"], "confirm": True})["results"][0]
    assert busy["outcome"] == "skipped" and world.mine.exists() and len(registered()) == 3
    done = tools.call("delete_folder", {"repos": ["mine"], "confirm": True})["results"][0]
    assert done["outcome"] == "success" and str(inner) in done["detail"]
    assert registered() == [world.other.resolve()] and (trash / "mine" / "inner" / "i.txt").exists()


def test_delete_folder_command(world, trash, capsys):
    register(world.mine, world.other)
    assert cli.main(["delete-folder", "mine"]) == cli.EXIT_USAGE
    out = capsys.readouterr().out
    assert str(world.mine.resolve()) in out and "--yes" in out and world.mine.exists()
    assert cli.main(["delete-folder", "mine", "other", "--yes"]) == cli.EXIT_USAGE
    assert world.mine.exists() and world.other.exists()
    assert cli.main(["delete-folder", "mine", "--yes"]) == cli.EXIT_OK
    assert not world.mine.exists() and registered() == [world.other.resolve()]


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
