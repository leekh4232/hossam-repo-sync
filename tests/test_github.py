import json

import pytest
from conftest import g

from repo_sync.core import create as C
from repo_sync.core import github as GH
from repo_sync.core.git import GitError, get_status
from repo_sync.core.proc import Result


class FakeGh:
    """gh 호출을 기록하고 정해 둔 응답을 돌려준다. 실제 GitHub 에는 닿지 않는다."""

    def __init__(self, monkeypatch):
        self.calls = []
        self.pages = None  # None 이면 Pages 꺼짐
        self.fail = None
        monkeypatch.setattr(GH, "_gh", self)

    def __call__(self, args, cwd=None, input=None, timeout=None):
        self.calls.append((args, cwd, json.loads(input) if input else None))
        if self.fail:
            return Result(1, b"", self.fail)
        if args[0] == "api":
            method = args[2]
            if method == "GET":
                if self.pages is None:
                    return Result(1, b'{"message":"Not Found"}', "gh: Not Found (HTTP 404)")
                return Result(0, json.dumps(self.pages).encode(), "")
            if method in ("POST", "PUT"):
                body = json.loads(input)
                self.pages = {"html_url": "https://me.github.io/site/", "status": "building",
                              "build_type": body["build_type"], "source": body.get("source")}
                return Result(0, b"{}", "")
            if method == "DELETE":
                self.pages = None
                return Result(0, b"", "")
        if args[:2] == ["run", "list"]:
            return Result(0, json.dumps([
                {"databaseId": 12, "workflowName": "build", "displayTitle": "기능 추가", "headBranch": "main",
                 "event": "push", "status": "in_progress", "conclusion": "", "createdAt": "2026-12-09T01:00:00Z",
                 "updatedAt": "2026-12-09T01:00:30Z", "url": "https://github.com/me/site/actions/runs/12"},
                {"databaseId": 11, "workflowName": "build", "displayTitle": "v0.1.0", "headBranch": "v0.1.0",
                 "event": "push", "status": "completed", "conclusion": "failure",
                 "createdAt": "2026-12-08T13:00:00Z", "updatedAt": "2026-12-08T13:05:38Z", "url": ""}]).encode(), "")
        if args[:2] == ["run", "view"] and "--log-failed" in args:
            return Result(0, "\n".join(f"줄 {i}" for i in range(GH.LOG_TAIL + 50)).encode(), "")
        if args[:2] == ["run", "view"]:
            return Result(0, json.dumps({"jobs": [
                {"name": "build (macos-latest)", "status": "completed", "conclusion": "success", "steps": []},
                {"name": "build (windows-latest)", "status": "completed", "conclusion": "failure", "steps": [
                    {"name": "의존성 설치", "conclusion": "success"}, {"name": "테스트", "conclusion": "failure"}]},
                {"name": "release", "status": "queued", "conclusion": "", "steps": []}]}).encode(), "")
        if args[:2] == ["release", "list"]:
            return Result(0, json.dumps([
                {"tagName": "v0.2.0", "name": "둘째", "isDraft": False, "isPrerelease": False, "isLatest": True,
                 "publishedAt": "2026-12-09T01:02:03Z"},
                {"tagName": "v0.3.0-rc1", "name": "", "isDraft": True, "isPrerelease": True, "isLatest": False,
                 "publishedAt": None}]).encode(), "")
        if args[:2] == ["repo", "create"]:
            return Result(0, b"https://github.com/me/" + args[2].encode() + b"\n", "")
        return Result(0, b"", "")


@pytest.mark.parametrize("url,slug", [
    ("git@github.com:leekh4232/hossam-repo-sync.git", "leekh4232/hossam-repo-sync"),
    ("https://github.com/leekh4232/hossam-repo-sync.git\n", "leekh4232/hossam-repo-sync"),
    ("https://github.com/leekh4232/hossam-repo-sync", "leekh4232/hossam-repo-sync"),
    ("ssh://git@github.com/owner/my.repo.git", "owner/my.repo"),
    ("https://gitlab.com/a/b.git", None),
    ("/local/path/remote.git", None),
])
def test_parse_remote(url, slug):
    assert GH.parse_remote(url) == slug


def test_repo_slug(world):
    assert GH.repo_slug(world.mine) is None
    g(world.mine, "remote", "set-url", "origin", "git@github.com:me/site.git")
    assert GH.repo_slug(world.mine) == "me/site"


def test_availability_without_gh(monkeypatch):
    monkeypatch.setattr(GH.shutil, "which", lambda *a, **k: None)
    ok, why = GH.availability()
    assert not ok and "설치" in why


def test_availability_not_logged_in(monkeypatch):
    monkeypatch.setattr(GH.shutil, "which", lambda *a, **k: "/usr/bin/gh")
    fake = FakeGh(monkeypatch)
    assert GH.availability() == (True, "")
    fake.fail = "You are not logged into any GitHub hosts."
    ok, why = GH.availability()
    assert not ok and "gh auth login" in why and "다시 켜" in why


def test_pages_off_then_enable_branch(monkeypatch):
    fake = FakeGh(monkeypatch)
    assert GH.pages_get("me/site").enabled is False
    info = GH.pages_apply("me/site", "legacy", "main", "/docs")
    post = [c for c in fake.calls if c[0][2] == "POST"][0]
    assert post[0][-3:] == ["repos/me/site/pages", "--input", "-"]
    assert post[2] == {"build_type": "legacy", "source": {"branch": "main", "path": "/docs"}}
    assert (info.enabled, info.url, info.branch, info.path) == (True, "https://me.github.io/site/", "main", "/docs")


def test_pages_update_uses_put_and_workflow(monkeypatch):
    fake = FakeGh(monkeypatch)
    fake.pages = {"html_url": "u", "build_type": "legacy", "source": {"branch": "main", "path": "/"}}
    info = GH.pages_apply("me/site", "workflow")
    put = [c for c in fake.calls if c[0][2] == "PUT"][0]
    assert put[2] == {"build_type": "workflow"}
    assert info.build_type == "workflow"


def test_pages_disable(monkeypatch):
    fake = FakeGh(monkeypatch)
    fake.pages = {"html_url": "u", "build_type": "workflow", "source": None}
    GH.pages_disable("me/site")
    assert fake.calls[-1][0][2] == "DELETE" and GH.pages_get("me/site").enabled is False
    GH.pages_disable("me/site")  # 이미 꺼져 있어도 오류가 아니다


def test_pages_validation_and_errors(monkeypatch):
    fake = FakeGh(monkeypatch)
    with pytest.raises(GH.GitHubError):
        GH.pages_apply("me/site", "legacy", "main", "/src")
    with pytest.raises(GH.GitHubError):
        GH.pages_apply("me/site", "legacy", "", "/")
    fake.fail = "gh: Your current plan does not support GitHub Pages for this repository. (HTTP 422)"
    with pytest.raises(GH.GitHubError, match="plan"):
        GH.pages_get("me/site")


def test_create_local(tmp_path):
    path, committed = C.create_local(tmp_path, "새 저장소", readme=True, gitignore=True, description="설명")
    assert committed and (path / ".git").is_dir()
    assert (path / "README.md").read_text(encoding="utf-8") == "# 새 저장소\n\n설명\n"
    assert ".env" in (path / ".gitignore").read_text(encoding="utf-8")
    st = get_status(path)
    assert st.branch == "main" and st.has_commits and not st.dirty
    with pytest.raises(GitError):
        C.create_local(tmp_path, "새 저장소", True, True)
    with pytest.raises(GitError):
        C.create_local(tmp_path, "a/b", True, True)


def test_create_empty_repo_has_no_commit(tmp_path):
    path, committed = C.create_local(tmp_path, "empty", readme=False, gitignore=False)
    assert not committed and get_status(path).has_commits is False


def test_create_with_github(tmp_path, monkeypatch):
    fake = FakeGh(monkeypatch)
    path, url = C.create_repo(tmp_path, "site", True, False, on_github=True, description="내 사이트", private=False)
    args, cwd, _ = fake.calls[-1]
    assert args == ["repo", "create", "site", "--public", "--source", ".", "--remote", "origin",
                    "--description", "내 사이트", "--push"]
    assert cwd == str(path) and url == "https://github.com/me/site"


def test_create_with_github_private_without_commit(tmp_path, monkeypatch):
    fake = FakeGh(monkeypatch)
    C.create_repo(tmp_path, "local-name", False, False, on_github=True, github_name="gh-name")
    args = fake.calls[-1][0]
    assert args[2:4] == ["gh-name", "--private"] and "--push" not in args


def test_create_without_github_never_calls_gh(tmp_path, monkeypatch):
    fake = FakeGh(monkeypatch)
    C.create_repo(tmp_path, "plain", True, True)
    assert fake.calls == []


@pytest.mark.parametrize("url,name", [
    ("git@github.com:leekh4232/hossam-repo-sync.git", "hossam-repo-sync"),
    ("https://github.com/leekh4232/hossam-repo-sync", "hossam-repo-sync"),
    ("https://github.com/leekh4232/hossam-repo-sync.git/", "hossam-repo-sync"),
    ("/local/path/remote.git", "remote"),
    ("C:\\repos\\thing.git", "thing"),
    ("host:plain", "plain"),
])
def test_name_from_url(url, name):
    assert C.name_from_url(url) == name


def test_clone_repo(world):
    path = C.clone_repo(world.home, str(world.remote))
    assert path == world.home / "remote" and (path / "a.txt").read_text() == "one\n"
    st = get_status(path)
    assert (st.branch, st.upstream) == ("main", "origin/main")
    named = C.clone_repo(world.home, f"  {world.remote}  ", "[코딩] 받은 것")
    assert named.name == "[코딩] 받은 것" and (named / ".git").is_dir()
    with pytest.raises(GitError, match="이미 있는 폴더"):
        C.clone_repo(world.home, str(world.remote))
    with pytest.raises(GitError, match="주소"):
        C.clone_repo(world.home, "  ")
    with pytest.raises(GitError):
        C.clone_repo(world.home, str(world.tmp / "nowhere.git"), "x")
    assert not (world.home / "x").exists()  # 실패하면 폴더를 남기지 않는다


def test_list_repos(monkeypatch):
    data = [{"nameWithOwner": "me/a", "sshUrl": "git@github.com:me/a.git", "url": "https://github.com/me/a",
             "description": None, "isPrivate": True}]
    protocol = {"value": b"ssh\n"}

    def fake(args, cwd=None, input=None):
        if args[0] == "config":
            return Result(0, protocol["value"], "")
        assert args[:2] == ["repo", "list"]
        return Result(0, json.dumps(data).encode(), "")

    monkeypatch.setattr(GH, "_gh", fake)
    r = GH.list_repos()[0]
    assert (r.name, r.url, r.description, r.private) == ("me/a", "git@github.com:me/a.git", "", True)
    protocol["value"] = b"https\n"
    assert GH.list_repos()[0].url == "https://github.com/me/a.git"


def test_release_list_and_suggest_tag(monkeypatch):
    FakeGh(monkeypatch)
    found = GH.release_list("me/site")
    assert [(r.tag, r.name, r.state, r.published) for r in found] == [
        ("v0.2.0", "둘째", "최신", "2026-12-09"), ("v0.3.0-rc1", "", "초안", "")]
    assert GH.release_url("me/site", "v0.2.0") == "https://github.com/me/site/releases/tag/v0.2.0"
    assert GH.suggest_tag(["nightly", "v0.2.9", "v0.1.0"]) == "v0.2.10"
    assert GH.suggest_tag(["1.4.0"]) == "1.4.1" and GH.suggest_tag([]) == "v0.1.0"


def test_release_create_tags_head_pushes_and_calls_gh(world, monkeypatch, tmp_path):
    gh = FakeGh(monkeypatch)
    asset = tmp_path / "app.zip"
    asset.write_bytes(b"zip")
    url = GH.release_create(world.mine, "me/site", " v1.0.0 ", notes="첫 릴리스", prerelease=True, files=[str(asset)])
    assert url == "https://github.com/me/site/releases/tag/v1.0.0"
    assert g(world.remote, "rev-parse", "v1.0.0") == g(world.mine, "rev-parse", "HEAD")  # 태그가 원격에 올라감
    assert gh.calls[-1][0] == ["release", "create", "v1.0.0", "--repo", "me/site", "--verify-tag", "--title", "v1.0.0",
                               "--notes", "첫 릴리스", "--generate-notes", "--prerelease", str(asset)]
    # 이미 있는 태그는 그대로 쓰고, 옵션을 끄면 인자에서 빠진다
    GH.release_create(world.mine, "me/site", "v1.0.0", title="제목", generate_notes=False, draft=True)
    assert gh.calls[-1][0][5:] == ["--verify-tag", "--title", "제목", "--notes", "", "--draft"]
    with pytest.raises(GH.GitHubError, match="태그 이름"):
        GH.release_create(world.mine, "me/site", "  ")
    with pytest.raises(GH.GitHubError, match="첨부할 파일이 없습니다"):
        GH.release_create(world.mine, "me/site", "v2.0.0", files=[str(tmp_path / "없음.zip")])
    # gh 는 # 뒤를 표시 이름으로 읽는다. 파일 이름의 # 은 막고, 폴더 이름의 # 은 옮겨 적어 올린다
    sharp = tmp_path / "C#" / "앱.zip"
    sharp.parent.mkdir()
    sharp.write_bytes(b"zip")
    GH.release_create(world.mine, "me/site", "v1.0.0", files=[str(sharp)])
    assert "#" not in gh.calls[-1][0][-1] and gh.calls[-1][0][-1].endswith("앱.zip")
    bad = tmp_path / "a#b.zip"
    bad.write_bytes(b"zip")
    with pytest.raises(GH.GitHubError, match="이름에 #"):
        GH.release_create(world.mine, "me/site", "v2.0.0", files=[str(bad)])
    assert "v2.0.0" not in g(world.mine, "tag")  # 미리 걸러서 태그도 만들지 않는다
    gh.fail = "HTTP 422"
    with pytest.raises(GH.GitHubError, match="올렸지만 릴리스를 만들지 못했습니다"):
        GH.release_create(world.mine, "me/site", "v3.0.0")


def test_actions_run_list_detail_and_rerun(monkeypatch):
    from datetime import datetime, timezone
    gh = FakeGh(monkeypatch)
    running, failed = GH.run_list("me/site")
    assert (running.id, running.workflow, running.title, running.branch, running.state, running.done) == (
        12, "build", "기능 추가", "main", "진행 중", False)
    assert running.duration(datetime(2026, 12, 9, 1, 2, 5, tzinfo=timezone.utc)) == "2분 5초"  # 지금까지 흐른 시간
    assert (failed.state, failed.done, failed.duration()) == ("실패", True, "5분 38초")
    assert running.started == f"{datetime(2026, 12, 9, 1, 0, tzinfo=timezone.utc).astimezone():%m-%d %H:%M}"
    text = GH.run_detail("me/site", 11).splitlines()
    assert text[:4] == ["✔ build (macos-latest) — 성공", "✘ build (windows-latest) — 실패",
                        "    ✘ 실패한 단계: 테스트", "· release — 대기 중"]
    assert text[5] == f"── 실패한 단계의 로그 (끝 {GH.LOG_TAIL}줄) ──" and text[-1] == f"줄 {GH.LOG_TAIL + 49}"
    assert len(text) == 6 + GH.LOG_TAIL
    GH.run_rerun("me/site", 11, failed_only=True)
    assert gh.calls[-1][0] == ["run", "rerun", "11", "--repo", "me/site", "--failed"]
    GH.run_rerun("me/site", 11)
    assert gh.calls[-1][0] == ["run", "rerun", "11", "--repo", "me/site"]
    gh.fail = "HTTP 403"
    with pytest.raises(GH.GitHubError):
        GH.run_list("me/site")


def test_failed_create_leaves_nothing_behind(tmp_path, monkeypatch):
    """나-19. 첫 커밋까지 가지 못하면 만든 폴더를 치워 같은 이름으로 다시 만들 수 있다."""
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tuseConfigOnly = true\n")
    with monkeypatch.context() as m:
        m.setenv("GIT_CONFIG_GLOBAL", str(config))
        with pytest.raises(GitError):
            C.create_local(tmp_path, "새것", readme=True, gitignore=True)
        assert not (tmp_path / "새것").exists()
    assert C.create_local(tmp_path, "새것", readme=True, gitignore=True)[1]
