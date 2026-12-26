import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import commit, g, remote_change, write

from repo_sync.core import git as G
from repo_sync.core import sync as S


def test_find_repos_skips_inside_and_hidden(tmp_path):
    for p in ["a", "group/b", "group/deep/c", ".hidden/d", "node_modules/e", "a/inner"]:
        (tmp_path / p).mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(tmp_path / p)], check=True)
    (tmp_path / "plain").mkdir()
    found = [p.relative_to(tmp_path).as_posix() for p in G.find_repos(tmp_path)]
    assert found == ["a", "group/b", "group/deep/c"]


def test_repo_of_picks_innermost(tmp_path):
    repos = [tmp_path / "a", tmp_path / "a2"]
    assert G.repo_of(tmp_path / "a" / "x" / "y.txt", repos) == tmp_path / "a"
    assert G.repo_of(tmp_path / "a", repos) == tmp_path / "a"
    assert G.repo_of(tmp_path / "zzz", repos) is None


def test_status_clean_and_changes(world):
    st = G.get_status(world.mine)
    assert (st.branch, st.upstream, st.ahead, st.behind, st.dirty) == ("main", "origin/main", 0, 0, False)
    assert G.status_text(st) == "최신" and G.skip_reason(st) is None

    write(world.mine, "a.txt", "changed\n")
    write(world.mine, "새 파일.txt", "x\n")
    write(world.mine, "s.txt", "s\n")
    g(world.mine, "add", "s.txt")
    st = G.get_status(world.mine)
    assert [(c.path, c.code) for c in st.staged] == [("s.txt", "A")]
    assert sorted((c.path, c.code) for c in st.unstaged) == [("a.txt", "M"), ("새 파일.txt", "?")]
    assert st.untracked == ["새 파일.txt"]
    assert G.status_text(st) == "변경 3"


def test_ignored_tracked_and_untrack(world):
    """이미 추적 중인 파일은 무시 규칙에 걸려도 계속 추적된다. 맨 위·하위 폴더 .gitignore, .git/info/exclude, 부정 패턴(!)을 따른다."""
    for name in (".DS_Store", "sub/.DS_Store", "a1.log", "a[1].log", "important.log", "local.cfg", "docs/b.txt"):
        write(world.mine, name, "x\n")
    g(world.mine, "add", "-A")
    g(world.mine, "commit", "-q", "-m", "나중에 무시할 파일")
    assert G.get_status(world.mine).ignored_tracked == []
    write(world.mine, ".gitignore", ".DS_Store\n*.log\n!important.log\n")
    write(world.mine, "docs/.gitignore", "b.txt\n")
    write(world.mine, ".git/info/exclude", "local.cfg\n")
    st = G.get_status(world.mine)
    assert st.ignored_tracked == [".DS_Store", "a1.log", "a[1].log", "docs/b.txt", "local.cfg", "sub/.DS_Store"]
    # 이름 그대로 뺀다([1] 을 글자 범위로 보지 않아 a1.log 는 그대로). 파일은 남기고 삭제로 스테이지한다
    G.untrack(world.mine, ["a[1].log", "sub/.DS_Store"])
    st = G.get_status(world.mine)
    assert sorted((c.path, c.code) for c in st.staged) == [("a[1].log", "D"), ("sub/.DS_Store", "D")]
    assert st.ignored_tracked == [".DS_Store", "a1.log", "docs/b.txt", "local.cfg"]
    assert (world.mine / "a[1].log").exists() and (world.mine / "sub/.DS_Store").exists()
    assert G.is_tracked(world.mine, "a1.log") and not G.is_tracked(world.mine, "a[1].log")


def test_status_ahead_behind(world):
    commit(world.mine, "b.txt", "b\n")
    remote_change(world, "c.txt", "c\n")
    g(world.mine, "fetch", "-q")
    st = G.get_status(world.mine)
    assert (st.ahead, st.behind) == (1, 1)
    assert G.status_text(st) == "↑1  ↓1"


def test_status_push_and_pull_files(world):
    commit(world.mine, "docs/b.txt", "b\n")
    write(world.mine, "a.txt", "changed\n")
    remote_change(world, "docs/c.txt", "c\n")
    g(world.mine, "fetch", "-q")
    st = G.get_status(world.mine)
    assert st.push_files == {"docs/b.txt", "a.txt"}
    assert st.behind_files == {"docs/c.txt"}


def test_status_rename(world):
    g(world.mine, "mv", "a.txt", "b.txt")
    st = G.get_status(world.mine)
    assert [(c.path, c.code, c.orig) for c in st.staged] == [("b.txt", "R", "a.txt")]


def test_skip_reasons(world):
    g(world.mine, "switch", "-q", "-c", "feature")
    assert G.skip_reason(G.get_status(world.mine)) == "추적 브랜치 없음"
    g(world.mine, "switch", "-q", "--detach")
    assert G.skip_reason(G.get_status(world.mine)) == "분리된 HEAD"


def test_skip_merge_in_progress(world):
    remote_change(world, "a.txt", "theirs\n")
    commit(world.mine, "a.txt", "mine\n")
    g(world.mine, "fetch", "-q")
    subprocess.run(["git", "merge", "origin/main"], cwd=world.mine, capture_output=True)
    st = G.get_status(world.mine)
    assert st.in_progress == "merge" and st.conflicted == ["a.txt"]
    assert G.skip_reason(st) == "병합 진행 중"
    assert G.status_text(st).startswith("충돌 1")


def test_skip_rebase_in_progress(world):
    remote_change(world, "a.txt", "theirs\n")
    commit(world.mine, "a.txt", "mine\n")
    g(world.mine, "fetch", "-q")
    subprocess.run(["git", "rebase", "origin/main"], cwd=world.mine, capture_output=True)
    assert G.skip_reason(G.get_status(world.mine)) == "리베이스 진행 중"


def test_status_empty_repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "e")], check=True)
    st = G.get_status(tmp_path / "e")
    assert st.has_commits is False and st.branch == "main" and st.upstream is None
    assert G.log(tmp_path / "e") == []


def test_log_and_commit_detail(world):
    commit(world.mine, "b.txt", "b\n", "둘째 커밋")
    commits = G.log(world.mine)
    assert [c.subject for c in commits] == ["둘째 커밋", "first"]
    assert "main" in commits[0].refs and commits[0].graph == "*"
    files = G.commit_files(world.mine, commits[0].sha)
    assert [(f.path, f.code) for f in files] == [("b.txt", "A")]
    assert "+b" in G.commit_diff(world.mine, commits[0].sha, "b.txt")
    # 부모가 없는 첫 커밋
    assert [(f.path, f.code) for f in G.commit_files(world.mine, commits[1].sha)] == [("a.txt", "A")]
    assert "+one" in G.commit_diff(world.mine, commits[1].sha)


def test_stage_unstage_commit(world):
    write(world.mine, "a.txt", "changed\n")
    write(world.mine, "new.txt", "n\n")
    assert "+changed" in G.working_diff(world.mine, "a.txt", staged=False)
    assert G.working_diff(world.mine, "new.txt", staged=False, untracked=True) == "+n\n"
    G.stage(world.mine, ["a.txt", "new.txt"])
    assert len(G.get_status(world.mine).staged) == 2
    assert "+changed" in G.working_diff(world.mine, "a.txt", staged=True)
    G.unstage(world.mine, ["new.txt"])
    st = G.get_status(world.mine)
    assert [c.path for c in st.staged] == ["a.txt"] and st.untracked == ["new.txt"]
    G.commit(world.mine, "메시지")
    assert g(world.mine, "log", "-1", "--format=%s") == "메시지"
    assert G.get_status(world.mine).untracked == ["new.txt"]


def test_unstage_before_first_commit(tmp_path):
    repo = tmp_path / "e"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, "x.txt", "x\n")
    G.stage(repo, ["x.txt"])
    G.unstage(repo, ["x.txt"])
    st = G.get_status(repo)
    assert st.staged == [] and st.untracked == ["x.txt"]


def test_branches(world):
    G.create_branch(world.mine, "feature")
    names = {(b.name, b.remote, b.current) for b in G.branches(world.mine)}
    assert names == {("feature", False, True), ("main", False, False), ("origin/main", True, False)}
    main = next(b for b in G.branches(world.mine) if b.name == "main")
    assert main.upstream == "origin/main"
    G.switch_branch(world.mine, main)
    assert G.get_status(world.mine).branch == "main"
    G.create_branch(world.mine, "idle", switch=False)
    assert G.get_status(world.mine).branch == "main"

    # 원격에만 있는 브랜치로 전환하면 추적 브랜치가 만들어진다
    g(world.other, "switch", "-q", "-c", "remote-only")
    g(world.other, "push", "-q", "-u", "origin", "remote-only")
    g(world.mine, "fetch", "-q")
    rb = next(b for b in G.branches(world.mine) if b.name == "origin/remote-only")
    G.switch_branch(world.mine, rb)
    st = G.get_status(world.mine)
    assert (st.branch, st.upstream) == ("remote-only", "origin/remote-only")


def test_file_log_follows_rename(world):
    commit(world.mine, "a.txt", "one\ntwo\n", "둘째 줄")
    g(world.mine, "mv", "a.txt", "renamed.txt")
    g(world.mine, "commit", "-q", "-m", "이름 변경")
    commit(world.mine, "renamed.txt", "one\ntwo\nthree\n", "셋째 줄")
    commit(world.mine, "other.txt", "x\n", "다른 파일")
    versions = G.file_log(world.mine, "renamed.txt")
    assert [(v.subject, v.path) for v in versions] == [
        ("셋째 줄", "renamed.txt"), ("이름 변경", "renamed.txt"), ("둘째 줄", "a.txt"), ("first", "a.txt")]
    assert "+three" in G.commit_diff(world.mine, versions[0].sha, versions[0].path)
    assert G.file_at(world.mine, versions[2].sha, versions[2].path) == "one\ntwo\n"
    assert G.file_log(world.mine, "없는 파일.txt") == []


def test_restore_to_makes_new_commit_and_keeps_history(world):
    first = g(world.mine, "rev-parse", "HEAD")
    commit(world.mine, "a.txt", "changed\n", "수정")
    commit(world.mine, "added.txt", "new\n", "추가")
    assert G.restore_to(world.mine, first) is True
    assert (world.mine / "a.txt").read_text() == "one\n" and not (world.mine / "added.txt").exists()
    subjects = g(world.mine, "log", "--format=%s").splitlines()
    assert subjects[1:] == ["추가", "수정", "first"] and subjects[0].startswith("되돌리기: ")
    assert not G.get_status(world.mine).dirty
    assert G.restore_to(world.mine, first) is False  # 이미 같은 내용
    # 다시 앞으로 돌아올 수도 있다
    assert G.restore_to(world.mine, "HEAD~1") is True
    assert (world.mine / "added.txt").read_text() == "new\n"


def test_reset_to_drops_later_commits(world):
    first = g(world.mine, "rev-parse", "HEAD")
    commit(world.mine, "a.txt", "changed\n", "수정")
    G.reset_to(world.mine, first)
    assert g(world.mine, "log", "--format=%s") == "first" and (world.mine / "a.txt").read_text() == "one\n"


def test_revert_refuses_dirty_or_in_progress(world):
    import pytest
    first = g(world.mine, "rev-parse", "HEAD")
    commit(world.mine, "a.txt", "changed\n", "수정")
    write(world.mine, "wip.txt", "w\n")
    for fn in (G.restore_to, G.reset_to):
        with pytest.raises(G.GitError, match="커밋하지 않은 변경"):
            fn(world.mine, first)
    assert (world.mine / "wip.txt").exists() and g(world.mine, "log", "-1", "--format=%s") == "수정"


def test_restore_single_file_to_old_version(world):
    commit(world.mine, "a.txt", "two\n", "second")
    commit(world.mine, "b.txt", "keep\n", "other file")
    g(world.mine, "mv", "a.txt", "renamed.txt")
    g(world.mine, "commit", "-q", "-m", "rename")
    first = G.file_log(world.mine, "renamed.txt")[-1]
    assert first.subject == "first" and first.path == "a.txt"
    head = g(world.mine, "rev-parse", "HEAD")
    G.restore_file(world.mine, first.sha, first.path, "renamed.txt")
    # 그 파일만, 지금 이름 그대로, 커밋 없이 바뀐다
    assert (world.mine / "renamed.txt").read_text() == "one\n" and not (world.mine / "a.txt").exists()
    assert (world.mine / "b.txt").read_text() == "keep\n" and g(world.mine, "rev-parse", "HEAD") == head
    assert [c.path for c in G.get_status(world.mine).unstaged] == ["renamed.txt"]
    with pytest.raises(G.GitError, match="없어"):
        G.restore_file(world.mine, first.sha, "renamed.txt")


def test_discard_restores_tracked_and_deletes_new(world):
    write(world.mine, "a.txt", "changed\n")
    write(world.mine, "keep.txt", "staged\n")
    g(world.mine, "add", "keep.txt")
    write(world.mine, "new.txt", "n\n")
    st = G.get_status(world.mine)
    G.discard(world.mine, [c for c in st.unstaged if c.path in ("a.txt", "new.txt")])
    assert (world.mine / "a.txt").read_text() == "one\n" and not (world.mine / "new.txt").exists()
    st = G.get_status(world.mine)  # 스테이지한 것은 그대로
    assert [c.path for c in st.staged] == ["keep.txt"] and not st.unstaged
    with pytest.raises(G.GitError, match="충돌"):
        G.discard(world.mine, [G.FileChange("x", "U")])


def _bracket_files(world):
    """이름의 [ ] 를 글롭으로 풀면 서로 맞아떨어지는 파일들. 모두 커밋한 뒤 고쳐 둔다."""
    names = ["[id].tsx", "i.tsx", "d.tsx"]
    for text in ("old\n", "new\n"):
        for name in names:
            write(world.mine, name, text)
        if text == "old\n":
            g(world.mine, "add", "-A")
            g(world.mine, "commit", "-q", "-m", "brackets")
    return names


def test_discard_takes_bracket_names_literally(world):
    names = _bracket_files(world)
    G.discard(world.mine, [c for c in G.get_status(world.mine).unstaged if c.path == "[id].tsx"])
    assert [(world.mine / n).read_text() for n in names] == ["old\n", "new\n", "new\n"]


def test_stage_and_unstage_take_bracket_names_literally(world):
    names = _bracket_files(world)
    G.stage(world.mine, ["[id].tsx"])
    assert [c.path for c in G.get_status(world.mine).staged] == ["[id].tsx"]
    G.stage(world.mine, names)
    G.unstage(world.mine, ["[id].tsx"])
    assert sorted(c.path for c in G.get_status(world.mine).staged) == ["d.tsx", "i.tsx"]


def test_unstage_before_first_commit_takes_bracket_names_literally(tmp_path):
    g(tmp_path, "init", "-q")
    for name in ("[id].tsx", "i.tsx"):
        write(tmp_path, name, "x\n")
    g(tmp_path, "add", "-A")
    G.unstage(tmp_path, ["[id].tsx"])
    assert [c.path for c in G.get_status(tmp_path).staged] == ["i.tsx"]


def test_diffs_and_history_take_bracket_names_literally(world):
    _bracket_files(world)
    assert "i.tsx" not in G.working_diff(world.mine, "[id].tsx", staged=False).replace("[id].tsx", "")
    head = g(world.mine, "rev-parse", "HEAD")
    assert "i.tsx" not in G.commit_diff(world.mine, head, "[id].tsx").replace("[id].tsx", "")
    commit(world.mine, "i.tsx", "newer\n", "all three")  # [id].tsx 의 새 내용도 함께 커밋된다
    commit(world.mine, "i.tsx", "newest\n", "i only")
    log = G.file_log(world.mine, "[id].tsx")
    assert [v.subject for v in log] == ["all three", "brackets"]
    write(world.mine, "[id].tsx", "now\n")
    write(world.mine, "i.tsx", "now\n")
    assert G.diff_with_working(world.mine, log[-1], "[id].tsx").count("diff --git") == 1


def test_stash_save_list_pop_drop(world):
    with pytest.raises(G.GitError, match="보관할 변경"):
        G.stash_save(world.mine)
    write(world.mine, "a.txt", "wip\n")
    write(world.mine, "new.txt", "n\n")
    G.stash_save(world.mine, "작업 중")
    assert not G.get_status(world.mine).dirty and not (world.mine / "new.txt").exists()
    write(world.mine, "b.txt", "b\n")
    G.stash_save(world.mine)
    found = G.stash_list(world.mine)
    assert len(found) == 2 and "작업 중" in found[1].message
    assert "+wip" in G.stash_diff(world.mine, found[1].sha)
    G.stash_drop(world.mine, found[0].sha)
    G.stash_pop(world.mine, found[1].sha)
    assert (world.mine / "a.txt").read_text() == "wip\n" and (world.mine / "new.txt").exists()
    assert G.stash_list(world.mine) == []


def test_stash_changed_elsewhere_does_not_hit_another_stash(world):
    """목록을 읽은 뒤 다른 곳에서 보관이 늘거나 줄어 순번이 밀려도, 고른 보관만 지우고 꺼낸다."""
    for text in ("first\n", "second\n"):
        write(world.mine, "a.txt", text)
        G.stash_save(world.mine, text.strip())
    second, first = G.stash_list(world.mine)
    write(world.mine, "a.txt", "outside\n")
    g(world.mine, "stash", "push", "-q", "-m", "outside")
    G.stash_drop(world.mine, second.sha)
    assert [s.message.split(": ")[1] for s in G.stash_list(world.mine)] == ["outside", "first"]
    for fn in (G.stash_drop, G.stash_pop):  # 이미 없어진 보관이면 다른 것을 건드리지 않고 멈춘다
        with pytest.raises(G.GitError, match="고른 보관이 이미 없습니다"):
            fn(world.mine, second.sha)
    G.stash_pop(world.mine, first.sha)
    assert (world.mine / "a.txt").read_text() == "first\n"
    assert [s.message.split(": ")[1] for s in G.stash_list(world.mine)] == ["outside"]


def test_reset_to_stops_when_head_moved_elsewhere(world):
    """화면에 보인 뒤 다른 곳에서 커밋하거나 브랜치를 바꿨으면, 보이지 않은 커밋을 버리지 않고 멈춘다."""
    first = g(world.mine, "rev-parse", "HEAD")
    commit(world.mine, "a.txt", "two\n", "second")
    seen = G.head_position(world.mine)
    g(world.mine, "switch", "-q", "-c", "other")  # 같은 커밋이라도 브랜치가 다르면 다른 브랜치가 옮겨진다
    with pytest.raises(G.GitError, match="다른 곳에서"):
        G.reset_to(world.mine, first, seen)
    g(world.mine, "switch", "-q", "main")
    commit(world.mine, "a.txt", "three\n", "outside")
    with pytest.raises(G.GitError, match="다른 곳에서"):
        G.reset_to(world.mine, first, seen)
    assert g(world.mine, "log", "-1", "--format=%s") == "outside"
    G.reset_to(world.mine, first, G.head_position(world.mine))
    assert g(world.mine, "rev-parse", "HEAD") == first


def test_delete_branch_stops_when_it_moved_elsewhere(world):
    """화면에 보인 뒤 새 커밋이 붙은 브랜치는 로컬이든 원격이든 지우지 않는다."""
    g(world.mine, "switch", "-q", "-c", "feature")
    g(world.mine, "push", "-q", "-u", "origin", "feature")
    g(world.mine, "switch", "-q", "main")
    seen = {b.name: b for b in G.branches(world.mine)}
    g(world.other, "fetch", "-q")
    g(world.other, "switch", "-q", "feature")
    commit(world.other, "o.txt", "o\n", "outside")
    g(world.other, "push", "-q")
    with pytest.raises(G.GitError, match="다른 곳에서 바뀌어"):
        G.delete_branch(world.mine, seen["origin/feature"])
    assert g(world.remote, "log", "-1", "--format=%s", "feature") == "outside"
    g(world.mine, "fetch", "-q", "origin", "feature:feature")
    with pytest.raises(G.GitError, match="다른 곳에서 바뀌어"):
        G.delete_branch(world.mine, seen["feature"], force=True)
    assert g(world.mine, "log", "-1", "--format=%s", "feature") == "outside"


def test_stash_pop_conflict_keeps_stash_and_blocks_auto_commit(world):
    from repo_sync.core import sync as S
    write(world.mine, "a.txt", "mine\n")
    G.stash_save(world.mine)
    commit(world.mine, "a.txt", "other\n", "다른 수정")
    with pytest.raises(G.GitError, match="충돌"):
        G.stash_pop(world.mine, G.stash_list(world.mine)[0].sha)
    st = G.get_status(world.mine)
    assert st.conflicted == ["a.txt"] and len(G.stash_list(world.mine)) == 1
    # 충돌 표시가 든 파일이 자동 커밋으로 올라가지 않는다
    assert G.skip_reason(st) == "충돌 파일 있음"
    for action in ("sync", "commit", "commit_push"):
        assert S.run_action(world.mine, action, "m").outcome is S.Outcome.SKIPPED


def test_amend_changes_last_commit_only_before_push(world):
    with pytest.raises(G.GitError, match="이미 push"):
        G.amend(world.mine, "고침")
    write(world.mine, "b.txt", "b\n")
    g(world.mine, "add", "-A")
    g(world.mine, "commit", "-q", "-m", "제목", "-m", "본문 줄")
    count = g(world.mine, "rev-list", "--count", "HEAD")
    write(world.mine, "c.txt", "c\n")
    g(world.mine, "add", "-A")
    G.amend(world.mine, "제목")  # 첫 줄이 그대로면 본문을 유지하고 파일만 더한다
    assert G.last_message(world.mine) == "제목\n\n본문 줄"
    assert g(world.mine, "show", "--name-only", "--format=", "HEAD").split() == ["b.txt", "c.txt"]
    G.amend(world.mine, "새 제목")
    assert G.last_message(world.mine) == "새 제목\n\n본문 줄" and g(world.mine, "rev-list", "--count", "HEAD") == count


def test_diff_between_versions_and_with_working_file(world):
    commit(world.mine, "a.txt", "two\n", "second")
    g(world.mine, "mv", "a.txt", "b.txt")
    g(world.mine, "commit", "-q", "-m", "rename")
    commit(world.mine, "b.txt", "three\n", "third")
    v = G.file_log(world.mine, "b.txt")
    assert [x.subject for x in v] == ["third", "rename", "second", "first"]
    d = G.diff_versions(world.mine, v[-1], v[0])  # 이름이 바뀐 앞뒤도 비교된다
    assert "-one" in d and "+three" in d
    write(world.mine, "b.txt", "working\n")
    d = G.diff_with_working(world.mine, v[-1], "b.txt")
    assert "-one" in d and "+working" in d
    with pytest.raises(G.GitError, match="없습니다"):
        G.diff_with_working(world.mine, v[-1], "gone.txt")


def test_delete_local_and_remote_branch(world):
    g(world.mine, "switch", "-q", "-c", "feature")
    commit(world.mine, "f.txt", "f\n", "feature work")
    g(world.mine, "push", "-q", "-u", "origin", "feature")
    by_name = lambda: {b.name: b for b in G.branches(world.mine)}
    with pytest.raises(G.GitError, match="지금 쓰고 있는"):
        G.delete_branch(world.mine, by_name()["feature"])
    g(world.mine, "switch", "-q", "main")
    G.delete_branch(world.mine, by_name()["origin/feature"])
    assert "feature" not in g(world.remote, "branch", "--list")
    with pytest.raises(G.NotMergedError):
        G.delete_branch(world.mine, by_name()["feature"])
    G.delete_branch(world.mine, by_name()["feature"], force=True)
    assert set(by_name()) == {"main", "origin/main"}


def test_reasons_are_recognized_when_git_speaks_another_language(world, monkeypatch):
    """번역이 든 git 에서도 병합하지 않은 브랜치와 원격에 없는 태그를 알아본다."""
    real = G.run

    def translated(args, *a, env=None, **kw):
        r = real(args, *a, env=env, **kw)
        if not r.ok and (env or {}).get("LANGUAGE") != "en":
            r.err = "오류: 번역된 글"
        return r
    monkeypatch.setattr(G, "run", translated)
    g(world.mine, "switch", "-q", "-c", "feature")
    commit(world.mine, "f.txt", "f\n", "feature work")
    g(world.mine, "switch", "-q", "main")
    with pytest.raises(G.NotMergedError):
        G.delete_branch(world.mine, next(b for b in G.branches(world.mine) if b.name == "feature"))
    g(world.mine, "tag", "v1")
    G.delete_tag(world.mine, "v1", remote=True)
    assert G.tags(world.mine) == []


def test_reset_push_that_landed_is_not_reported_as_failed(world, monkeypatch):
    """이력 초기화의 push 가 실패로 끝나도 원격이 받았으면 성공이고, 확인할 수 없으면 그렇다고 알린다. push 는 하지 않는다."""
    from repo_sync.core import reset
    from repo_sync.core.proc import Result
    monkeypatch.setattr(reset, "git_transfer", lambda *_a, **_k: Result(124, b"", "시간 초과"))
    plan = reset.inspect(world.mine)
    tip = g(world.mine, "rev-parse", "HEAD")
    reset._push(world.mine, plan, tip)  # 원격에 이미 같은 커밋이 있다
    commit(world.mine, "n.txt", "n\n")
    with pytest.raises(G.GitError, match="^push 실패: 시간 초과$"):
        reset._push(world.mine, plan, tip)
    g(world.mine, "remote", "set-url", "origin", str(world.tmp / "없음.git"))
    with pytest.raises(G.GitError, match="확인하지 못했습니다"):
        reset._push(world.mine, plan, tip)


def test_merge_branch_success_and_conflict(world):
    from repo_sync.core import sync as S
    g(world.mine, "switch", "-q", "-c", "feature")
    commit(world.mine, "f.txt", "f\n", "feature work")
    commit(world.mine, "a.txt", "feature side\n", "feature edits a")
    g(world.mine, "switch", "-q", "main")
    assert S.merge_branch(world.mine, "main").detail == "이미 병합되어 있음"
    commit(world.mine, "a.txt", "main side\n", "main edits a")
    r = S.merge_branch(world.mine, "feature")
    assert r.outcome is S.Outcome.CONFLICT and r.conflicts == ["a.txt"]
    assert S.merge_branch(world.mine, "feature").outcome is S.Outcome.SKIPPED  # 병합 진행 중
    S.abort_sync(world.mine)  # pull 충돌과 같은 방식으로 되돌릴 수 있다
    assert not G.get_status(world.mine).dirty and (world.mine / "a.txt").read_text() == "main side\n"
    g(world.mine, "reset", "-q", "--hard", "HEAD~1")
    r = S.merge_branch(world.mine, "feature")
    assert r.outcome is S.Outcome.SUCCESS and (world.mine / "f.txt").exists()


def test_create_and_push_tag(world):
    sha = g(world.mine, "rev-parse", "HEAD")
    G.create_tag(world.mine, " v1.0 ", sha)
    G.create_tag(world.mine, "v1.1", sha, "설명 있는 태그")
    assert g(world.mine, "tag", "--list").split() == ["v1.0", "v1.1"]
    assert g(world.mine, "cat-file", "-t", "v1.1") == "tag"
    with pytest.raises(G.GitError, match="이미 있는"):
        G.create_tag(world.mine, "v1.0", sha)
    with pytest.raises(G.GitError, match="이름"):
        G.create_tag(world.mine, " ", sha)
    G.push_tag(world.mine, "v1.0")
    assert g(world.remote, "tag", "--list") == "v1.0"
    assert sorted(G.tags(world.mine)) == ["v1.0", "v1.1"] and sorted(G.tags(world.mine, sha)) == ["v1.0", "v1.1"]
    commit(world.mine, "t.txt", "t\n", "next")
    assert G.tags(world.mine, "HEAD") == []
    G.delete_tag(world.mine, "v1.1", remote=True)  # 원격에 없던 태그도 문제없이 지운다
    assert G.tags(world.mine) == ["v1.0"] and g(world.remote, "tag", "--list") == "v1.0"
    G.delete_tag(world.mine, "v1.0")  # 이 컴퓨터에서만
    assert G.tags(world.mine) == [] and g(world.remote, "tag", "--list") == "v1.0"
    G.create_tag(world.mine, "v1.0", sha)
    G.delete_tag(world.mine, "v1.0", remote=True)
    assert G.tags(world.mine) == [] and g(world.remote, "tag", "--list") == ""
    with pytest.raises(G.GitError):
        G.delete_tag(world.mine, "없는-태그")


def test_open_outside_commands(tmp_path):
    from repo_sync.core import opener
    f = tmp_path / "a.txt"
    f.write_text("x")
    assert opener.reveal_command(f, "darwin") == ["open", "-R", str(f)]
    assert opener.reveal_command(f, "win32") == f'explorer /select,"{f}"'  # 의-3. 쉼표·공백이 든 경로도 하나로 읽힌다
    assert opener.reveal_command(f, "linux") == ["xdg-open", str(tmp_path)]
    assert opener.terminal_command(tmp_path, "darwin") == ["open", "-a", "Terminal", str(tmp_path)]


def test_windows_terminal_never_parses_the_folder_name(tmp_path, monkeypatch):
    """의-1·의-2. 폴더 이름은 명령에 넣지 않고 작업 폴더로만 넘긴다. cmd 와 wt 가 이름의 & % ; 를 풀지 못하게 한다."""
    from repo_sync.core import opener
    folder = tmp_path / "a&b;%PATH%"
    folder.mkdir()
    for wt in ("wt.exe", None):
        monkeypatch.setattr(opener.shutil, "which", lambda name, path=None: wt)
        for command in (opener.terminal_command(folder, "win32"), opener.claude_terminal_command(folder, "win32")):
            assert not any("a&b" in part for part in command)
    started = []
    monkeypatch.setattr(opener, "_spawn", lambda args, **kw: started.append(kw["cwd"]))
    monkeypatch.setattr(opener, "claude_desktop_installed", lambda: False)
    opener.open_terminal(folder)
    opener.open_claude(folder)
    assert started == [folder, folder]


def test_open_in_vscode_and_claude_commands(tmp_path, monkeypatch):
    from repo_sync.core import opener
    url = opener.claude_desktop_url(Path("C:/work/내 저장소"))
    assert url.startswith("claude://code/new?folder=") and " " not in url and "/" not in url.split("=", 1)[1]
    assert opener.claude_terminal_command(tmp_path, "win32")[-3:] == ["cmd", "/k", "claude"]
    assert opener.claude_terminal_command(tmp_path, "linux")[-2:] == ["-e", "claude"]
    mac = opener.claude_terminal_command(Path("/Users/me/it's"), "darwin")
    assert mac[0] == "osascript" and "it'\\\\''s" in mac[2] and mac[2].endswith('&& claude"')
    monkeypatch.setattr(opener.shutil, "which", lambda name, path=None: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert opener.vscode_command(tmp_path, "linux") is None  # 설치되어 있지 않다
    exe = tmp_path / "Programs" / "Microsoft VS Code" / "Code.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    assert opener.vscode_command(tmp_path, "win32") == [str(exe), str(tmp_path)]
    assert opener.claude_desktop_installed("linux") is False


def test_github_url_from_origin(world):
    from repo_sync.core import opener
    assert opener.github_url(world.mine) is None  # 원격이 GitHub 가 아니다
    g(world.mine, "remote", "set-url", "origin", "git@github.com:me/my-repo.git")
    assert opener.github_url(world.mine) == "https://github.com/me/my-repo"


def test_opener_finds_commands_beyond_the_short_app_path(tmp_path, monkeypatch):
    """나-37. Finder 로 켠 앱의 짧은 PATH 밖(Homebrew 등)에 있는 claude 와 code 도 찾는다."""
    from repo_sync.core import opener, proc
    for name in ("claude", "code", "claude.exe", "code.exe"):
        (tmp_path / name).write_text("#!/bin/sh\n")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(proc.sys, "platform", "darwin")
    monkeypatch.setattr(proc, "_MAC_EXTRA_PATHS", [str(tmp_path)])
    assert opener.claude_cli_installed()
    assert opener.vscode_command(tmp_path, "linux")[0].startswith(str(tmp_path))


def test_missing_folder_is_named_as_the_reason(tmp_path):
    """나-18. 폴더가 없어진 저장소를 git 이 없다거나 분리된 HEAD 라고 하지 않는다."""
    from repo_sync.core import sync as S
    gone = tmp_path / "gone"
    assert "폴더가 없습니다" in G.get_status(gone).error
    for action in S.ACTIONS:
        assert "폴더가 없습니다" in S.run_action(gone, action, "m").detail, action
    assert "폴더가 없습니다" in S.push_repo(gone).detail
    from repo_sync.core import proc
    assert "명령을 찾을 수 없습니다" in proc.run(["no-such-command"], cwd=str(tmp_path)).err


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="권한 비트를 쓰는 시험")
def test_one_unreadable_repo_does_not_stop_the_others(world):
    """나-8. 접근할 수 없는 저장소는 그 저장소만 실패로 알리고 나머지는 계속한다."""
    from repo_sync.core import repos as R, sync as S
    locked = world.home / "locked"
    g(world.home, "clone", "-q", str(world.remote), str(locked))
    locked.chmod(0)
    try:
        repos = R.Config([locked, world.mine]).managed()
        assert repos == [locked, world.mine]
        assert [c.state for c in S.check_all(repos)] == ["unknown", "clean"]
        assert [r.outcome for r in S.sync_all(repos)] == [S.Outcome.FAILED, S.Outcome.SUCCESS]
        assert [bool(G.get_status(r).error) for r in repos] == [True, False]
    finally:
        locked.chmod(0o755)


def test_lock_is_skipped_where_the_disk_has_none(world, monkeypatch):
    """의-12. 파일 잠금이 없는 디스크(일부 네트워크 드라이브)에서도 작업은 한다."""
    import errno
    from repo_sync.core import lock

    def refuse(*_a):
        raise OSError(errno.ENOTSUP, "Operation not supported")
    if sys.platform == "win32":
        import msvcrt
        monkeypatch.setattr(msvcrt, "locking", refuse)
    else:
        import fcntl
        monkeypatch.setattr(fcntl, "flock", refuse)
    with lock.repo_lock(world.mine):
        pass


# ------------------------------------------------------------ 나-4, 나-11, 나-12, 나-16: 드문 이름과 많은 파일

ODD = "제목\u2028둘째\x85셋째\x0b끝"  # 유니코드 줄 구분 글자가 든 제목


def test_line_separators_inside_a_subject_do_not_split_it(world):
    commit(world.mine, "a.txt", "two\n", ODD)
    assert [c.subject for c in G.log(world.mine)] == [ODD, "first"]
    assert next(b.subject for b in G.branches(world.mine) if b.name == "main") == ODD
    assert [(v.subject, v.path) for v in G.file_log(world.mine, "a.txt")] == [(ODD, "a.txt"), ("first", "a.txt")]
    write(world.mine, "a.txt", "three\n")
    G.stash_save(world.mine, "보관\u2028메모")
    assert [s.message for s in G.stash_list(world.mine)] == ["On main: 보관\u2028메모"]
    write(world.mine, "n.txt", "가\u2028나\n다\n")
    assert G.working_diff(world.mine, "n.txt", False, untracked=True) == "+가\u2028나\n+다\n"


@pytest.mark.skipif(sys.platform == "win32", reason="윈도우는 이름에 쓸 수 없는 글자")
def test_history_follows_names_git_would_quote(world):
    name = 'a"b\t\u2028c.txt'
    commit(world.mine, name, "one\n", "처음")
    commit(world.mine, name, "two\n", "다음")
    old, = [v for v in G.file_log(world.mine, name) if v.subject == "처음"]
    assert old.path == name and G.file_at(world.mine, old.sha, old.path) == "one\n"


def test_thousands_of_files_in_one_go(world):
    """경로를 모두 늘어놓으면 명령줄 길이(맥 1MB, 윈도우 32KB)를 넘는다."""
    folder = "/".join(["긴 폴더 이름" * 5] * (2 if sys.platform == "win32" else 5))
    names = [f"{folder}/{i}.txt" for i in range(400 if sys.platform == "win32" else 2600)]
    for n in names:
        write(world.mine, n, "1\n")
    G.stage(world.mine, names)
    assert len(G.get_status(world.mine).staged) == len(names)
    G.unstage(world.mine, names)
    assert not G.get_status(world.mine).staged
    G.stage(world.mine, names)
    G.commit(world.mine, "많이")
    for n in names:
        write(world.mine, n, "2\n")
    G.discard(world.mine, G.get_status(world.mine).unstaged)
    assert not G.get_status(world.mine).dirty


def test_tag_with_the_same_name_does_not_stand_in_for_a_branch(world):
    mine = world.mine
    g(mine, "switch", "-q", "-c", "feature")
    commit(mine, "f.txt", "f\n", "feature work")
    g(mine, "switch", "-q", "main")
    remote_change(world, "r.txt", "r\n")
    g(world.other, "push", "-q", "origin", "main:side")
    g(mine, "fetch", "-q")
    for name in ("feature", "main", "side", "origin/side"):
        g(mine, "tag", name, "main")
    by_name = {b.name: b for b in G.branches(mine)}
    assert set(by_name) == {"feature", "main", "origin/main", "origin/side"} and by_name["main"].upstream == "origin/main"
    r = S.merge_branch(mine, "feature")
    assert r.outcome is S.Outcome.SUCCESS and (mine / "f.txt").exists()
    r = S.merge_branch(mine, "origin/side", remote=True)
    assert r.outcome is S.Outcome.SUCCESS and (mine / "r.txt").exists()
    G.switch_branch(mine, by_name["origin/side"])
    assert g(mine, "symbolic-ref", "HEAD") == "refs/heads/side" and G.get_status(mine).upstream
    G.switch_branch(mine, by_name["feature"])
    r = S.push_repo(mine)  # 처음 올리는 브랜치
    assert r.outcome is S.Outcome.SUCCESS, r.detail
    assert g(world.remote, "for-each-ref", "--format=%(refname)").split() == [
        "refs/heads/feature", "refs/heads/main", "refs/heads/side"]
    G.switch_branch(mine, by_name["main"])
    G.delete_branch(mine, next(b for b in G.branches(mine) if b.name == "origin/side"))
    assert g(world.remote, "branch", "--format=%(refname:short)").split() == ["feature", "main"]
    assert len(G.tags(mine)) == 4


# ------------------------------------------------------------ 나-40, 나-41: 고른 뒤에 바깥에서 바뀐 것

def test_tag_moved_elsewhere_is_not_deleted(world):
    mine = world.mine
    first = g(mine, "rev-parse", "HEAD")
    commit(mine, "b.txt", "b\n")
    g(mine, "push", "-q")
    G.create_tag(mine, "v1", first)
    G.push_tag(mine, "v1")
    seen = G.tag_sha(mine, "v1")
    # 이 컴퓨터에서 옮겨 붙음
    g(mine, "tag", "-f", "v1", "HEAD")
    with pytest.raises(G.GitError, match="그사이"):
        G.delete_tag(mine, "v1", False, seen)
    g(mine, "tag", "-f", "v1", first)
    # 다른 컴퓨터가 원격의 태그를 옮겨 붙임
    g(world.remote, "tag", "-f", "v1", "main")
    with pytest.raises(G.GitError, match="원격의 태그 v1"):
        G.delete_tag(mine, "v1", True, seen)
    assert G.tags(mine) == ["v1"] and g(world.remote, "tag") == "v1"
    # 확인할 수 없으면 아무것도 지우지 않는다
    g(world.remote, "tag", "-f", "v1", first)
    g(mine, "remote", "set-url", "origin", str(world.tmp / "없음.git"))
    with pytest.raises(G.GitError, match="그대로 두었"):
        G.delete_tag(mine, "v1", True, seen)
    assert G.tags(mine) == ["v1"]
    g(mine, "remote", "set-url", "origin", str(world.remote))
    G.delete_tag(mine, "v1", True, seen)
    assert G.tags(mine) == [] and g(world.remote, "tag") == ""


def test_remote_tag_moved_during_the_delete_survives(world, monkeypatch):
    mine = world.mine
    first = g(mine, "rev-parse", "HEAD")
    commit(mine, "b.txt", "b\n")
    g(mine, "push", "-q")
    G.create_tag(mine, "v1", first)
    G.push_tag(mine, "v1")
    real = G.git_transfer

    def late(*a, **kw):
        g(world.remote, "tag", "-f", "v1", "main")
        return real(*a, **kw)
    monkeypatch.setattr(G, "git_transfer", late)
    with pytest.raises(G.GitError, match="원격의 태그 v1"):
        G.delete_tag(mine, "v1", True)
    assert G.tags(mine) == ["v1"] and g(world.remote, "tag") == "v1"


def test_amend_refuses_a_commit_made_meanwhile(world):
    commit(world.mine, "b.txt", "b\n", "내 것")
    seen = G.head_position(world.mine)
    commit(world.mine, "c.txt", "c\n", "다른 곳에서 한 커밋")
    with pytest.raises(G.GitError, match="그사이"):
        G.amend(world.mine, "내 것 고침", seen)
    assert G.last_message(world.mine) == "다른 곳에서 한 커밋"
    G.amend(world.mine, "고침", G.head_position(world.mine))
    assert G.last_message(world.mine) == "고침"
