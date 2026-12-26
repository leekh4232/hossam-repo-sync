import subprocess
from datetime import datetime

import pytest
from conftest import commit, g, remote_change, write

from repo_sync.core import git as G
from repo_sync.core import sync as S
from repo_sync.core.sync import Outcome

MSG = "auto commit test"


def subjects(repo, ref="HEAD"):
    return g(repo, "log", "--format=%s", ref).splitlines()


def test_default_message_format():
    msg = S.default_commit_message(datetime(2026, 12, 8, 9, 5))
    assert msg.startswith("auto commit 2026-12-08 09:05 (") and msg.endswith(")")
    assert S.machine_name() in msg and not S.machine_name().endswith(".local")


def test_nothing_to_do(world):
    r = S.sync_repo(world.mine, MSG)
    assert (r.outcome, r.detail, r.steps) == (Outcome.SUCCESS, "변경 없음", [])


def test_pull_commit_push_order(world):
    """원격 변경과 겹치지 않는 로컬 변경: pull → 커밋 → push 순서."""
    remote_change(world, "r.txt", "r\n", "remote")
    write(world.mine, "local.txt", "l\n")
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.SUCCESS and r.steps == ["pull", "커밋", "push"]
    assert r.detail == "pull → 커밋 → push"
    # 자동 커밋이 pull 로 받은 커밋 위에 올라가 있고, 원격에도 올라갔다
    assert subjects(world.mine)[:2] == [MSG, "remote"]
    g(world.other, "pull", "-q")
    assert (world.other / "local.txt").read_text() == "l\n"
    assert not G.get_status(world.mine).dirty


def test_commit_only_and_push(world):
    write(world.mine, "a.txt", "edit\n")
    r = S.sync_repo(world.mine, MSG)
    assert r.steps == ["커밋", "push"]
    assert subjects(world.remote, "main")[0] == MSG


def test_pull_only(world):
    remote_change(world, "r.txt", "r\n")
    r = S.sync_repo(world.mine, MSG)
    assert r.steps == ["pull"] and (world.mine / "r.txt").exists()


def test_push_only_existing_commit(world):
    commit(world.mine, "b.txt", "b\n", "mine")
    assert S.sync_repo(world.mine, MSG).steps == ["push"]


def test_skips(world):
    g(world.mine, "switch", "-q", "-c", "feature")
    write(world.mine, "x.txt", "x\n")
    r = S.sync_repo(world.mine, MSG)
    assert (r.outcome, r.detail) == (Outcome.SKIPPED, "추적 브랜치 없음")
    assert G.get_status(world.mine).untracked == ["x.txt"]  # 손대지 않음
    g(world.mine, "switch", "-q", "--detach")
    assert S.sync_repo(world.mine, MSG).detail == "분리된 HEAD"


def test_skip_rebase_in_progress(world):
    remote_change(world, "a.txt", "theirs\n")
    commit(world.mine, "a.txt", "mine\n")
    g(world.mine, "fetch", "-q")
    subprocess.run(["git", "rebase", "origin/main"], cwd=world.mine, capture_output=True)
    r = S.sync_repo(world.mine, MSG)
    assert (r.outcome, r.detail) == (Outcome.SKIPPED, "리베이스 진행 중")


def test_skip_secret_file(world):
    write(world.mine, "conf/.env", "KEY=1\n")
    write(world.mine, ".env.example", "KEY=\n")
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.SKIPPED and "conf/.env" in r.detail and ".env.example" not in r.detail
    assert subjects(world.mine) == ["first"]


def test_fetch_failure(world):
    g(world.mine, "remote", "set-url", "origin", str(world.tmp / "nowhere.git"))
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.FAILED and r.detail.startswith("fetch 실패")


def test_push_failure_is_reported(world):
    commit(world.mine, "b.txt", "b\n", "mine")
    hook = world.remote / "hooks" / "pre-receive"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.FAILED and r.detail.startswith("push 실패")


def make_conflict(world):
    remote_change(world, "a.txt", "theirs\n", "remote edit")
    commit(world.mine, "a.txt", "mine\n", "my edit")


def test_conflict_stops_without_auto_resolve(world):
    make_conflict(world)
    pre = S.head_sha(world.mine)
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.CONFLICT and r.conflicts == ["a.txt"]
    assert G.get_status(world.mine).in_progress == "merge"
    assert subjects(world.remote, "main")[0] == "remote edit"  # push 하지 않음
    # 멈춘 저장소는 다음 동기화에서 건너뛴다
    assert S.sync_repo(world.mine, MSG).detail == "병합 진행 중"
    files = S.conflict_files(world.mine)
    assert [(f.path, f.resolved) for f in files] == [("a.txt", False)]
    assert S.read_side(world.mine, "a.txt", "ours") == b"mine\n"
    assert S.read_side(world.mine, "a.txt", "theirs") == b"theirs\n"
    assert b"<<<<<<<" in S.read_side(world.mine, "a.txt", "result")

    S.abort_sync(world.mine)
    assert S.head_sha(world.mine) == pre
    st = G.get_status(world.mine)
    assert st.in_progress is None and not st.dirty
    assert (world.mine / "a.txt").read_text() == "mine\n"
    assert S.load_state(world.mine) is None


def test_conflict_resolve_ours_then_continue(world):
    make_conflict(world)
    S.sync_repo(world.mine, MSG)
    # 아직 안 골랐으면 마무리되지 않는다
    assert S.continue_after_conflict(world.mine, MSG).outcome is Outcome.CONFLICT
    S.resolve_with(world.mine, "a.txt", "ours")
    f = S.conflict_files(world.mine)[0]
    assert (f.resolved, f.choice) == (True, "ours")
    # 고른 뒤에도 양쪽 내용을 다시 볼 수 있고 바꿔 고를 수 있다
    assert S.read_side(world.mine, "a.txt", "theirs") == b"theirs\n"
    S.resolve_with(world.mine, "a.txt", "theirs")
    assert (world.mine / "a.txt").read_text() == "theirs\n"
    S.resolve_with(world.mine, "a.txt", "ours")
    r = S.continue_after_conflict(world.mine, MSG)
    assert r.outcome is Outcome.SUCCESS and r.steps == ["pull(충돌 해결)", "push"]
    assert (world.mine / "a.txt").read_text() == "mine\n"
    g(world.other, "pull", "-q")
    assert (world.other / "a.txt").read_text() == "mine\n"
    assert S.load_state(world.mine) is None and G.get_status(world.mine).in_progress is None


def test_conflict_resolve_manual(world):
    make_conflict(world)
    S.sync_repo(world.mine, MSG)
    S.resolve_manual(world.mine, "a.txt", "both\n")
    assert S.conflict_files(world.mine)[0].choice == "manual"
    assert S.continue_after_conflict(world.mine, MSG).outcome is Outcome.SUCCESS
    assert g(world.remote, "show", "main:a.txt") == "both"


def _byte_conflict(world, base, mine, theirs):
    """바이트로 준 세 내용으로 k.txt 를 충돌시킨다."""
    def put(repo, data, msg):
        (repo / "k.txt").write_bytes(data)
        g(repo, "add", "-A")
        g(repo, "commit", "-q", "-m", msg)

    put(world.mine, base, "base")
    g(world.mine, "push", "-q")
    g(world.other, "pull", "-q")
    put(world.other, theirs, "theirs")
    g(world.other, "push", "-q")
    put(world.mine, mine, "mine")
    assert S.pull_repo(world.mine).conflicts == ["k.txt"]
    return world.mine / "k.txt"


def _drop_markers(text):
    return "".join(line for line in text.splitlines(True) if not line.startswith(("<<<<<<<", "=======", ">>>>>>>")))


@pytest.mark.parametrize("encoding, bom", [("cp949", b""), ("utf-8", b""), ("utf-8", b"\xef\xbb\xbf")])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_manual_resolve_keeps_encoding_bom_and_newlines(world, encoding, bom, newline):
    def data(*lines):
        return bom + "".join(line + newline for line in lines).encode(encoding)

    file = _byte_conflict(world, data("첫 줄", "가운데", "끝"), data("첫 줄", "내 것", "끝"), data("첫 줄", "원격 것", "끝"))
    text, reason = S.manual_text(world.mine, "k.txt")
    assert reason is None and "첫 줄" in text and "\ufeff" not in text and "\r" not in text
    S.resolve_manual(world.mine, "k.txt", _drop_markers(text).replace("원격 것", "더한 글"))
    assert file.read_bytes() == data("첫 줄", "내 것", "더한 글", "끝")
    assert not S.unmerged_files(world.mine)


def test_manual_resolve_keeps_mixed_newlines_of_untouched_lines(world):
    file = _byte_conflict(world, b"a\r\nb\nc\r\nd\n", b"a\r\nb\nmine\r\nd\n", b"a\r\nb\ntheirs\r\nd\n")
    text, _reason = S.manual_text(world.mine, "k.txt")
    S.resolve_manual(world.mine, "k.txt", _drop_markers(text) + "new\n")
    assert file.read_bytes() == b"a\r\nb\nmine\r\ntheirs\r\nd\nnew\n"


def test_manual_resolve_refuses_letters_the_encoding_cannot_hold(world):
    file = _byte_conflict(world, "가\n".encode("cp949"), "나\n".encode("cp949"), "다\n".encode("cp949"))
    before = file.read_bytes()
    with pytest.raises(G.GitError, match="CP949.*😀"):
        S.resolve_manual(world.mine, "k.txt", "나 😀\n")
    assert file.read_bytes() == before and S.unmerged_files(world.mine) == ["k.txt"]


@pytest.mark.parametrize("mine, theirs", [
    ("한글 나\n".encode("cp949"), "한글 다\n".encode("utf-8")),  # 한 파일에 두 인코딩이 섞임
    (b"\xff\xff mine\n", b"\xff\xff theirs\n"),  # 알 수 없는 인코딩
])
def test_manual_resolve_is_blocked_when_encoding_is_unsure(world, mine, theirs):
    file = _byte_conflict(world, b"base\n", mine, theirs)
    before = file.read_bytes()
    _text, reason = S.manual_text(world.mine, "k.txt")
    assert reason and "직접 편집" in reason
    with pytest.raises(G.GitError, match="직접 편집"):
        S.resolve_manual(world.mine, "k.txt", "x\n")
    assert file.read_bytes() == before
    S.resolve_with(world.mine, "k.txt", "ours")  # 한쪽 것 고르기는 그대로 쓸 수 있고 바이트도 그대로다
    assert file.read_bytes() == mine


def _bracket_conflict(world, theirs):
    """[id].tsx 만 충돌하고, 글롭으로 풀면 맞는 i.tsx 에는 커밋 안 된 변경이 있는 상태. theirs 가 None 이면 원격에서 지움."""
    for name in ("[id].tsx", "i.tsx"):
        write(world.mine, name, "old\n")
    g(world.mine, "add", "-A")
    g(world.mine, "commit", "-q", "-m", "brackets")
    g(world.mine, "push", "-q")
    g(world.other, "pull", "-q")
    if theirs is None:
        (world.other / "[id].tsx").unlink()
    else:
        write(world.other, "[id].tsx", theirs)
    g(world.other, "commit", "-q", "-a", "-m", "remote edit")
    g(world.other, "push", "-q")
    commit(world.mine, "[id].tsx", "mine\n", "my edit")
    write(world.mine, "i.tsx", "uncommitted\n")
    assert S.pull_repo(world.mine).conflicts == ["[id].tsx"]


def _bracket_neighbor_kept(world):
    st = G.get_status(world.mine)
    return ((world.mine / "i.tsx").read_text() == "uncommitted\n" and not st.conflicted
            and [c.path for c in st.unstaged] == ["i.tsx"])


def test_resolve_takes_bracket_names_literally(world):
    _bracket_conflict(world, "theirs\n")
    S.resolve_with(world.mine, "[id].tsx", "ours")
    assert _bracket_neighbor_kept(world)
    S.resolve_with(world.mine, "[id].tsx", "theirs")
    assert _bracket_neighbor_kept(world) and (world.mine / "[id].tsx").read_text() == "theirs\n"
    S.resolve_manual(world.mine, "[id].tsx", "both\n")
    assert _bracket_neighbor_kept(world)


def test_resolve_deleted_side_takes_bracket_names_literally(world):
    _bracket_conflict(world, None)
    S.resolve_with(world.mine, "[id].tsx", "theirs")
    assert not (world.mine / "[id].tsx").exists() and _bracket_neighbor_kept(world)


def test_auto_resolve_takes_bracket_names_literally(world):
    _bracket_conflict(world, "theirs\n")
    assert S.auto_resolve(world.mine, "text", "ours") == ["[id].tsx"]
    assert _bracket_neighbor_kept(world)


def test_continue_after_conflict_does_not_commit_secret(world):
    """충돌로 멈춘 동안 생긴 비밀 파일은 마무리할 때도 커밋하지 않는다. 고른 병합까지만 마치고 알린다."""
    make_conflict(world)
    S.sync_repo(world.mine, MSG)
    write(world.mine, ".env", "KEY=1\n")
    S.resolve_with(world.mine, "a.txt", "ours")
    before = g(world.remote, "rev-parse", "main")
    r = S.continue_after_conflict(world.mine, MSG)
    assert r.outcome is Outcome.SKIPPED and ".env" in r.detail and "pull(충돌 해결)" in r.detail
    st = G.get_status(world.mine)
    assert st.in_progress is None and st.untracked == [".env"] and g(world.remote, "rev-parse", "main") == before


def test_continue_after_submodule_conflict_checks_secrets_everywhere(world):
    work = _add_lib(world)
    commit(work, "l.txt", "theirs\n", "theirs")
    g(work, "push", "-q")
    lib = world.mine / "lib"
    commit(lib, "l.txt", "mine\n", "mine")
    assert S.sync_repo(world.mine, MSG).outcome is Outcome.CONFLICT
    write(lib, "key.pem", "x\n")
    S.resolve_with(lib, "l.txt", "ours")
    before = g(world.lib_remote, "rev-parse", "main")
    r = S.continue_after_conflict(world.mine, MSG)
    assert r.outcome is Outcome.SKIPPED and "서브모듈 lib" in r.detail and "key.pem" in r.detail
    assert G.get_status(lib).untracked == ["key.pem"] and g(world.lib_remote, "rev-parse", "main") == before


def test_secret_unignored_by_pull_is_not_committed(world):
    """받은 변경이 .gitignore 에서 .env 를 빼도, 이미 검사를 지났다고 그 .env 를 커밋하지 않는다."""
    commit(world.mine, ".gitignore", ".env\n", "ignore")
    g(world.mine, "push", "-q")
    g(world.other, "pull", "-q")
    write(world.mine, ".env", "KEY=1\n")
    remote_change(world, ".gitignore", "*.log\n")
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.SKIPPED and ".env" in r.detail and r.steps == ["pull"]
    assert G.get_status(world.mine).untracked == [".env"]


def test_conflict_with_uncommitted_change_commits_first_and_can_roll_back(world):
    """커밋 안 된 변경이 원격 변경과 겹치면 먼저 커밋해 충돌로 보여 주고, 취소하면 커밋 전으로 돌아간다."""
    remote_change(world, "a.txt", "theirs\n", "remote edit")
    write(world.mine, "a.txt", "mine uncommitted\n")
    write(world.mine, "extra.txt", "e\n")
    pre = S.head_sha(world.mine)
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.CONFLICT and r.steps == ["커밋"]
    S.abort_sync(world.mine)
    assert S.head_sha(world.mine) == pre
    assert (world.mine / "a.txt").read_text() == "mine uncommitted\n"
    st = G.get_status(world.mine)
    assert sorted(c.path for c in st.unstaged) == ["a.txt", "extra.txt"] and st.in_progress is None


def test_conflict_keeps_unrelated_uncommitted_change(world):
    """충돌과 상관없는 커밋 안 된 변경은 취소해도 그대로 남고, 이어가면 함께 커밋된다."""
    make_conflict(world)
    write(world.mine, "note.txt", "note\n")
    assert S.sync_repo(world.mine, MSG).outcome is Outcome.CONFLICT
    S.abort_sync(world.mine)
    assert (world.mine / "note.txt").read_text() == "note\n"
    assert S.sync_repo(world.mine, MSG).outcome is Outcome.CONFLICT
    S.resolve_with(world.mine, "a.txt", "theirs")
    r = S.continue_after_conflict(world.mine, MSG)
    assert r.steps == ["pull(충돌 해결)", "커밋", "push"]
    assert g(world.remote, "show", "main:note.txt") == "note"


def test_conflict_delete_vs_modify(world):
    g(world.other, "rm", "-q", "a.txt")
    g(world.other, "commit", "-q", "-m", "remote delete")
    g(world.other, "push", "-q")
    commit(world.mine, "a.txt", "mine\n", "my edit")
    assert S.sync_repo(world.mine, MSG).outcome is Outcome.CONFLICT
    assert S.read_side(world.mine, "a.txt", "theirs") is None
    assert "삭제됨" in S.decode_for_view(None)
    S.resolve_with(world.mine, "a.txt", "theirs")
    assert not (world.mine / "a.txt").exists()
    assert S.continue_after_conflict(world.mine, MSG).outcome is Outcome.SUCCESS


def test_pull_repo_does_not_commit_local_changes(world):
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "local.txt", "l\n")
    r = S.pull_repo(world.mine)
    assert r.outcome is Outcome.SUCCESS and G.get_status(world.mine).untracked == ["local.txt"]
    assert S.pull_repo(world.mine).detail == "이미 최신"


def test_pull_repo_refused_by_overlapping_change(world):
    remote_change(world, "a.txt", "theirs\n")
    write(world.mine, "a.txt", "mine uncommitted\n")
    r = S.pull_repo(world.mine)
    assert r.outcome is Outcome.FAILED and r.detail.startswith("pull 실패")
    assert (world.mine / "a.txt").read_text() == "mine uncommitted\n"


def test_pull_conflict_then_merge_only(world):
    make_conflict(world)
    assert S.pull_repo(world.mine).outcome is Outcome.CONFLICT
    S.resolve_with(world.mine, "a.txt", "ours")
    r = S.continue_after_conflict(world.mine, None, push=False)
    assert r.outcome is Outcome.SUCCESS and G.get_status(world.mine).ahead == 2


def test_push_repo_sets_upstream(world):
    g(world.mine, "switch", "-q", "-c", "feature")
    commit(world.mine, "f.txt", "f\n")
    assert S.push_repo(world.mine).outcome is Outcome.SUCCESS
    assert G.get_status(world.mine).upstream == "origin/feature"


def test_stale_submodule_pointer_is_not_committed(world):
    """서브모듈 폴더가 기록된 커밋보다 뒤처져 있으면 포인터를 과거로 되돌리는 커밋을 만들지 않는다."""
    lib = world.tmp / "lib"
    subprocess.run(["git", "init", "-q", str(lib)], check=True)
    commit(lib, "l.txt", "1\n", "lib1")
    commit(lib, "l.txt", "2\n", "lib2")
    g(world.mine, "submodule", "add", "-q", str(lib), "lib")
    g(world.mine, "commit", "-q", "-m", "add lib")
    recorded = g(world.mine, "rev-parse", "HEAD:lib")
    g(world.mine / "lib", "checkout", "-q", "HEAD~1")
    write(world.mine, "a.txt", "edit\n")
    assert S.stale_submodules(world.mine) == ["lib"]
    assert S.sync_repo(world.mine, MSG).outcome is Outcome.SUCCESS
    assert g(world.mine, "rev-parse", "HEAD:lib") == recorded
    assert g(world.mine, "show", "HEAD:a.txt") == "edit"


def test_check_counts_submodule_work(world):
    """서브모듈의 할 일(안쪽 변경, 뒤처진 포인터, 받을 커밋)은 동기화가 하므로 할 일로 세고, 동기화 뒤에는 최신이 된다."""
    lib = world.tmp / "lib"
    subprocess.run(["git", "init", "-q", str(lib)], check=True)
    commit(lib, "l.txt", "1\n", "lib1")
    commit(lib, "l.txt", "2\n", "lib2")
    g(world.mine, "submodule", "add", "-q", str(lib), "lib")
    g(world.mine, "commit", "-q", "-m", "add lib")
    g(world.mine, "push", "-q")
    assert S.check_repo(world.mine).state == "clean"
    write(world.mine / "lib", "l.txt", "dirty\n")  # 안쪽 파일만 바뀜
    c = S.check_repo(world.mine)
    assert c.state == "pending" and c.submodules == ["서브모듈 lib(커밋 안 된 변경 1개)"]
    g(world.mine / "lib", "checkout", "-q", "--", ".")
    g(world.mine / "lib", "checkout", "-q", "HEAD~1")  # 기록된 커밋보다 뒤처진 포인터
    c = S.check_repo(world.mine)
    assert c.state == "pending" and c.submodules == ["서브모듈 lib(가리키는 커밋보다 뒤처짐, 받을 커밋 1개)"]
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.SUCCESS and "서브모듈 lib 가지(main) 연결" in r.steps
    assert g(world.mine / "lib", "branch", "--show-current") == "main"
    assert S.check_repo(world.mine).state == "clean"


def _add_lib(world):
    """원격(bare) lib.git 을 mine 의 서브모듈 lib 로 넣고 올린다. lib 에 커밋하는 다른 컴퓨터 역할 폴더를 돌려준다."""
    remote = world.tmp / "lib.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    work = world.tmp / "libwork"
    g(world.tmp, "clone", "-q", str(remote), str(work))
    commit(work, "l.txt", "1\n", "lib1")
    g(work, "push", "-q", "-u", "origin", "main")
    g(world.mine, "submodule", "add", "-q", str(remote), "lib")
    g(world.mine, "commit", "-q", "-m", "add lib")
    g(world.mine, "push", "-q")
    world.lib_remote = remote
    return work


def test_pull_fills_empty_submodule_on_branch_at_latest(world):
    """다른 컴퓨터가 서브모듈이 든 커밋을 받으면 빈 폴더를 채우고, 가지(main)에 올려 원격 최신까지 받는다."""
    work = _add_lib(world)
    g(world.other, "pull", "-q")  # git 만으로 받으면 lib 은 빈 폴더
    assert not any((world.other / "lib").iterdir())
    commit(work, "l.txt", "2\n", "lib2")
    g(work, "push", "-q")
    c = S.check_repo(world.other)
    assert c.state == "pending" and c.submodules == ["서브모듈 lib(받지 않음)"]
    r = S.pull_repo(world.other)
    assert r.outcome is Outcome.SUCCESS and r.steps[0] == "서브모듈 lib 받기"
    assert (world.other / "lib" / "l.txt").read_text() == "2\n"
    assert g(world.other / "lib", "branch", "--show-current") == "main"
    assert g(world.other / "lib", "rev-parse", "HEAD") == g(work, "rev-parse", "HEAD")


def test_submodule_folder_with_bracket_name(world):
    """서브모듈 폴더 이름의 [ ] 도 글자 그대로 다룬다. 뒤처진 포인터를 커밋에서 뺄 때 다른 파일이 빠지지 않는다."""
    work = _add_lib(world)
    g(world.mine, "mv", "lib", "[ab]")
    commit(work, "l.txt", "2\n", "lib2")
    g(work, "push", "-q")
    g(world.mine / "[ab]", "pull", "-q")
    commit(world.mine, "r.txt", "r\n", "move and update lib")
    g(world.mine, "push", "-q")
    assert S.pull_repo(world.other).outcome is Outcome.SUCCESS
    assert (world.other / "[ab]" / "l.txt").read_text() == "2\n"
    g(world.other / "[ab]", "checkout", "-q", "HEAD^")
    write(world.other, "a", "a\n")
    assert S.commit_all(world.other, MSG)
    assert g(world.other, "show", "--name-only", "--format=").splitlines() == ["a"]


def test_pull_does_not_touch_leftover_files_in_submodule_folder(world):
    """받지 않은 서브모듈 폴더에 파일이 남아 있으면 지우지 않고, 상위 저장소만 받은 부분 성공으로 알린다.

    submodule.recurse 가 켜져 있어도 상위 저장소의 fetch 는 실패하지 않는다(hossam-blog 의 _slidev-themes 사례).
    """
    _add_lib(world)
    g(world.other, "pull", "-q")
    g(world.other, "config", "submodule.recurse", "true")
    write(world.other / "lib", "theme/.DS_Store", "x\n")
    write(world.other / "lib", "theme/notes.txt", "n\n")  # 부산물이 아닌 파일이 섞이면 부산물도 지우지 않는다
    commit(world.mine, "r.txt", "r\n", "remote")  # other 가 받을 원격 변경
    g(world.mine, "push", "-q")
    write(world.other, "local.txt", "l\n")
    r = S.sync_repo(world.other, MSG)
    assert r.outcome is Outcome.PARTIAL and r.steps == ["pull"]
    assert "서브모듈 lib" in r.detail and "theme/notes.txt" in r.detail and "커밋·push 는 하지 않음" in r.detail
    assert (world.other / "r.txt").exists() and (world.other / "lib" / "theme" / ".DS_Store").exists()
    assert (world.other / "lib" / "theme" / "notes.txt").exists()
    assert G.get_status(world.other).untracked == ["local.txt"]  # 커밋하지 않음


def test_pull_clears_only_os_junk_from_submodule_folder(world):
    """받지 않은 서브모듈 폴더에 OS 부산물과 빈 폴더만 남았으면 지우고 받으며, 지운 사실을 결과 글에 남긴다."""
    _add_lib(world)
    g(world.other, "pull", "-q")
    g(world.other, "config", "submodule.recurse", "true")
    write(world.other / "lib", ".DS_Store", "x\n")
    write(world.other / "lib", "theme/.DS_Store", "x\n")
    write(world.other / "lib", "theme/Thumbs.db", "x\n")
    (world.other / "lib" / "empty").mkdir()
    r = S.pull_repo(world.other)
    assert r.outcome is Outcome.SUCCESS and r.steps[:2] == ["서브모듈 lib 폴더의 OS 부산물 3개 지움", "서브모듈 lib 받기"]
    assert r.detail == "pull 완료 (서브모듈 lib 폴더의 OS 부산물 3개 지움)"
    assert (world.other / "lib" / "l.txt").read_text() == "1\n"
    assert not (world.other / "lib" / "theme").exists() and not (world.other / "lib" / "empty").exists()


def test_pull_keeps_local_changes_in_submodule(world):
    """서브모듈의 커밋 안 된 변경이 받을 변경과 겹치면 덮어쓰지 않고 그 서브모듈만 건너뛰어 부분 성공으로 알린다."""
    work = _add_lib(world)
    g(world.other, "pull", "-q")
    assert S.pull_repo(world.other).outcome is Outcome.SUCCESS
    commit(work, "l.txt", "2\n", "lib2")
    g(work, "push", "-q")
    write(world.other / "lib", "l.txt", "mine\n")
    r = S.pull_repo(world.other)
    assert r.outcome is Outcome.PARTIAL and "서브모듈 lib" in r.detail
    assert (world.other / "lib" / "l.txt").read_text() == "mine\n"


def test_sync_pushes_submodule_before_parent(world):
    """서브모듈 안의 변경은 서브모듈 저장소에 커밋·push 한 뒤 상위 저장소의 포인터를 커밋·push 한다."""
    _add_lib(world)
    write(world.mine / "lib", "l.txt", "mine\n")
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.SUCCESS
    assert r.steps == ["서브모듈 lib 커밋", "서브모듈 lib push", "커밋", "push"]
    pushed = g(world.lib_remote, "rev-parse", "main")
    assert g(world.mine / "lib", "rev-parse", "HEAD") == pushed
    assert g(world.remote, "rev-parse", "main:lib") == pushed
    assert S.check_repo(world.mine).state == "clean"


def test_submodule_push_failure_keeps_parent_unpushed(world):
    """서브모듈 push 가 실패하면 상위 저장소는 커밋·push 하지 않고 실패로 알린다."""
    _add_lib(world)
    g(world.mine / "lib", "remote", "set-url", "--push", "origin", str(world.tmp / "nowhere.git"))
    write(world.mine / "lib", "l.txt", "mine\n")
    before = g(world.remote, "rev-parse", "main")
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.FAILED and r.detail.startswith("서브모듈 lib push 실패")
    assert g(world.remote, "rev-parse", "main") == before
    assert "커밋" not in r.steps


def _detached_commit(world, diverged=False):
    """분리된 HEAD 에서 만든, 올리지 않은 서브모듈 커밋. diverged 면 로컬 main 도 다른 커밋을 가져 갈라진다."""
    lib = world.mine / "lib"
    if diverged:
        commit(lib, "main.txt", "main\n", "on main")
        g(lib, "checkout", "-q", "--detach", "HEAD^")
    else:
        g(lib, "checkout", "-q", "--detach")
    commit(lib, "work.txt", "work\n", "detached work")
    g(world.mine, "add", "lib")
    g(world.mine, "commit", "-q", "-m", "point at detached work")
    write(world.mine, "f.txt", "f\n")
    return g(lib, "rev-parse", "HEAD")


@pytest.mark.parametrize("action", ["commit_push", "push", "sync"])
def test_detached_submodule_commit_is_pushed_not_dropped(world, action):
    """분리된 HEAD 에 만든 서브모듈 커밋은 가지를 그 커밋까지 앞으로 옮겨 함께 올린다."""
    _add_lib(world)
    work = _detached_commit(world)
    assert S.run_action(world.mine, action, MSG).outcome is Outcome.SUCCESS
    lib = world.mine / "lib"
    assert (lib / "work.txt").exists() and g(lib, "branch", "--show-current") == "main"
    assert g(world.lib_remote, "rev-parse", "main") == work == g(world.remote, "rev-parse", "main:lib")


@pytest.mark.parametrize("action", ["commit_push", "push", "commit", "sync", "pull"])
def test_diverged_detached_submodule_commit_is_left_alone(world, action):
    """가지로 옮기면 어느 가지에도 남지 않을 커밋이 있으면 옮기지 않고 까닭을 알리며, 상위 저장소도 올리지 않는다."""
    _add_lib(world)
    work = _detached_commit(world, diverged=True)
    lib = world.mine / "lib"
    write(lib, "l.txt", "dirty\n")
    before = g(world.remote, "rev-parse", "main")
    r = S.run_action(world.mine, action, MSG)
    assert r.outcome in (Outcome.FAILED, Outcome.PARTIAL)
    assert "서브모듈 lib" in r.detail and work[:7] in r.detail and "main" in r.detail
    assert g(lib, "rev-parse", "HEAD") == work and (lib / "l.txt").read_text() == "dirty\n"
    assert g(world.remote, "rev-parse", "main") == before


@pytest.mark.parametrize("committed", [False, True])
def test_parent_is_not_pushed_while_submodule_commit_is_only_local(world, committed):
    """상위 저장소가 기록한 커밋과 갈라진 서브모듈 커밋은 올리지 못하므로, 그것을 가리키는 상위 저장소도 올리지 않는다."""
    work = _add_lib(world)
    commit(work, "l.txt", "2\n", "lib2")
    g(work, "push", "-q")
    lib = world.mine / "lib"
    g(lib, "pull", "-q")
    g(world.mine, "commit", "-q", "-a", "-m", "lib2")
    g(world.mine, "push", "-q")
    g(lib, "checkout", "-q", "-b", "side", "HEAD^")
    commit(lib, "l.txt", "side\n", "side")
    if committed:  # 포인터는 이미 커밋했고, 서브모듈은 그 커밋이 없는 가지를 보고 있음
        g(world.mine, "commit", "-q", "-a", "-m", "point at side")
        g(lib, "checkout", "-q", "main")
    before = g(world.remote, "rev-parse", "main")
    r = S.push_repo(world.mine) if committed else S.run_action(world.mine, "commit_push", MSG)
    assert r.outcome is Outcome.FAILED and "서브모듈 lib" in r.detail and ("원격에 없" if committed else "갈라져") in r.detail
    assert g(world.remote, "rev-parse", "main") == before


def test_submodule_pinned_to_remote_tag_does_not_block_parent(world):
    """원격의 태그에만 있는 커밋에 고정한 서브모듈은 옮기지 않고, 상위 저장소도 그대로 올린다."""
    work = _add_lib(world)
    g(work, "checkout", "-q", "--detach")
    commit(work, "l.txt", "tagged\n", "tagged")
    g(work, "tag", "v1")
    g(work, "push", "-q", "origin", "v1")
    lib = world.mine / "lib"
    commit(lib, "main.txt", "main\n", "main moved")
    g(lib, "push", "-q")
    g(lib, "fetch", "-q", "--tags")
    g(lib, "checkout", "-q", "v1")
    write(world.mine, "f.txt", "f\n")
    # 처음에는 포인터가 바뀐 커밋을, 다음에는 다른 파일만 바뀐 커밋을 올린다
    assert S.run_action(world.mine, "commit_push", MSG).outcome is Outcome.SUCCESS
    write(world.mine, "f.txt", "f2\n")
    assert S.run_action(world.mine, "commit_push", MSG).outcome is Outcome.SUCCESS
    assert g(lib, "rev-parse", "HEAD") == g(lib, "rev-parse", "v1") == g(world.remote, "rev-parse", "main:lib")


def test_pending_summary_names_repos(world):
    """정기작업을 묻는 까닭: 할 일이 있는 저장소와 확인에 실패한 저장소를 몇 개만 적고 나머지는 「외 N개」로 줄인다."""
    pending = [S.Check(world.home / f"r{i}", "pending", "커밋 안 된 변경 1개") for i in range(5)]
    failed = [S.Check(world.home / "x", "unknown", "원격 확인(fetch) 실패")]
    clean = [S.Check(world.home / "c", "clean", "최신")]
    text = S.pending_summary(pending + failed + clean)
    assert text.splitlines() == ["할 일 있음: r0(커밋 안 된 변경 1개), r1(커밋 안 된 변경 1개), "
                                 "r2(커밋 안 된 변경 1개) 외 2개",
                                 "확인 실패: x(원격 확인(fetch) 실패)"]
    assert S.pending_summary(clean) == ""
    assert S.all_clean(clean) and not S.all_clean([]) and not S.all_clean(clean + [S.Check(world.mine, "skip", "")])


def test_action_commit_only(world):
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "local.txt", "l\n")
    r = S.run_action(world.mine, "commit", MSG)
    assert r.outcome is Outcome.SUCCESS and r.steps == ["커밋"]
    assert subjects(world.mine)[0] == MSG and not (world.mine / "r.txt").exists()  # pull 안 함
    assert subjects(world.remote, "main")[0] == "remote change"  # push 안 함
    assert S.run_action(world.mine, "commit", MSG).detail == "변경 없음"


def test_action_commit_works_without_upstream_but_not_detached(world):
    g(world.mine, "switch", "-q", "-c", "feature")
    write(world.mine, "x.txt", "x\n")
    assert S.run_action(world.mine, "commit", MSG).steps == ["커밋"]
    assert S.run_action(world.mine, "commit_push", MSG).detail == "추적 브랜치 없음"
    assert S.run_action(world.mine, "push", MSG).detail == "추적 브랜치 없음"
    g(world.mine, "switch", "-q", "--detach")
    assert S.run_action(world.mine, "commit", MSG).detail == "분리된 HEAD"


def test_action_commit_skips_secret(world):
    write(world.mine, ".env", "K=1\n")
    for action in ("commit", "commit_push"):
        assert S.run_action(world.mine, action, MSG).outcome is Outcome.SKIPPED
    assert subjects(world.mine) == ["first"]


def test_action_push_only_leaves_uncommitted(world):
    commit(world.mine, "b.txt", "b\n", "mine")
    write(world.mine, "wip.txt", "w\n")
    r = S.run_action(world.mine, "push", MSG)
    assert r.outcome is Outcome.SUCCESS and r.steps == ["push"]
    assert subjects(world.remote, "main")[0] == "mine"
    assert G.get_status(world.mine).untracked == ["wip.txt"]
    assert S.run_action(world.mine, "push", MSG).detail == "올릴 커밋 없음"


def test_action_commit_push(world):
    write(world.mine, "a.txt", "edit\n")
    r = S.run_action(world.mine, "commit_push", MSG)
    assert r.steps == ["커밋", "push"] and subjects(world.remote, "main")[0] == MSG


def test_action_commit_push_fails_when_remote_is_ahead(world):
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "a.txt", "edit\n")
    r = S.run_action(world.mine, "commit_push", MSG)
    assert r.outcome is Outcome.FAILED and r.detail.startswith("push 실패") and r.steps == ["커밋"]


def test_action_pull_only(world):
    remote_change(world, "r.txt", "r\n")
    write(world.mine, "local.txt", "l\n")
    r = S.run_action(world.mine, "pull", MSG)
    assert r.outcome is Outcome.SUCCESS and (world.mine / "r.txt").exists()
    assert G.get_status(world.mine).untracked == ["local.txt"]


def auto(level, prefer="ours"):
    from repo_sync.core import schedule
    schedule.save(schedule.Automation(conflict_auto=level, conflict_prefer=prefer))


def test_auto_resolve_safe_only_whitespace(world):
    """1단계: 공백·줄 끝만 다른 충돌은 스스로 풀고, 내용이 다른 충돌은 멈춘다."""
    auto("safe")
    remote_change(world, "a.txt", "one \ntwo\n", "remote edit")
    commit(world.mine, "a.txt", "one\ntwo\n", "my edit")
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.SUCCESS and r.steps == ["pull(충돌 1개 자동 해결)", "push"]
    assert (world.mine / "a.txt").read_text() == "one\ntwo\n"
    assert S.load_state(world.mine) is None and G.get_status(world.mine).in_progress is None
    g(world.other, "pull", "-q")
    make_conflict(world)
    r = S.sync_repo(world.mine, MSG)
    assert r.outcome is Outcome.CONFLICT and r.conflicts == ["a.txt"]


def test_auto_resolve_text_prefers_chosen_side_and_keeps_other_changes(world):
    """2단계: 겹친 부분만 우선할 쪽 것으로 정하고, 겹치지 않은 변경은 양쪽 것이 다 들어간다."""
    body = "".join(f"line{i}\n" for i in range(20))
    commit(world.mine, "b.txt", body, "base")
    g(world.mine, "push", "-q")
    g(world.other, "pull", "-q")
    remote_change(world, "b.txt", body.replace("line0\n", "theirs0\n").replace("line19\n", "theirs19\n"))
    commit(world.mine, "b.txt", body.replace("line0\n", "mine0\n").replace("line10\n", "mine10\n"), "my edit")
    auto("text", "theirs")
    r = S.pull_repo(world.mine)
    assert r.outcome is Outcome.SUCCESS and r.steps == ["pull(충돌 1개 자동 해결)"]
    text = (world.mine / "b.txt").read_text()
    assert text.startswith("theirs0\n") and "mine10\n" in text and text.endswith("theirs19\n")
    assert "<<<<<<<" not in text and not G.get_status(world.mine).dirty


def test_auto_resolve_levels_for_delete_and_binary(world):
    """2단계는 삭제·바이너리 충돌에서 멈추고(풀 수 있는 글 파일은 풀어 둔다), 3단계는 그것까지 정한다."""
    commit(world.mine, "bin.dat", "a\0b", "bin")
    commit(world.mine, "gone.txt", "g\n", "gone")
    g(world.mine, "push", "-q")
    g(world.other, "pull", "-q")
    write(world.other, "bin.dat", "their\0s")
    write(world.other, "a.txt", "theirs\n")
    g(world.other, "rm", "-q", "gone.txt")
    g(world.other, "commit", "-q", "-am", "remote")
    g(world.other, "push", "-q")
    write(world.mine, "bin.dat", "min\0e")
    write(world.mine, "a.txt", "mine\n")
    commit(world.mine, "gone.txt", "g2\n", "mine")
    auto("text", "ours")
    r = S.pull_repo(world.mine)
    assert r.outcome is Outcome.CONFLICT and sorted(r.conflicts) == ["bin.dat", "gone.txt"]
    assert r.detail == "충돌 파일 2개 (그 밖의 1개는 자동 해결)"
    assert {f.path: (f.resolved, f.choice) for f in S.conflict_files(world.mine)} == {
        "a.txt": (True, "auto"), "bin.dat": (False, None), "gone.txt": (False, None)}
    S.abort_sync(world.mine)
    auto("all", "theirs")
    r = S.pull_repo(world.mine)
    assert r.outcome is Outcome.SUCCESS and r.steps == ["pull(충돌 3개 자동 해결)"]
    assert (world.mine / "bin.dat").read_bytes() == b"their\0s" and not (world.mine / "gone.txt").exists()
    assert (world.mine / "a.txt").read_text() == "theirs\n"


def test_check_repo_states(world):
    """정기작업을 건너뛸지 정하는 확인: 올릴 것·받을 것이 없을 때만 clean 이다."""
    assert (S.check_repo(world.mine).state, S.check_repo(world.mine).detail) == ("clean", "최신")
    write(world.mine, "new.txt", "n\n")
    assert S.check_repo(world.mine).state == "pending"
    g(world.mine, "add", "-A")
    g(world.mine, "commit", "-q", "-m", "mine")
    c = S.check_repo(world.mine)
    assert c.state == "pending" and "올릴 커밋 1개" in c.detail
    g(world.mine, "push", "-q")
    g(world.other, "pull", "-q")
    remote_change(world, "r.txt", "r\n")
    assert S.check_repo(world.mine, fetch=False).state == "clean"  # 원격을 보지 않으면 모름
    c = S.check_repo(world.mine)
    assert c.state == "pending" and "받을 커밋 1개" in c.detail
    g(world.mine, "pull", "-q")
    g(world.mine, "checkout", "-q", "--detach")
    assert S.check_repo(world.mine).state == "skip"  # 동기화가 어차피 건너뛰는 저장소
    g(world.mine, "checkout", "-q", "main")
    g(world.mine, "remote", "set-url", "origin", str(world.tmp / "없는 원격.git"))
    assert S.check_repo(world.mine).state == "unknown"  # 원격 확인에 실패하면 최신으로 보지 않는다
    assert not S.nothing_to_sync([S.check_repo(world.mine)])
    assert S.nothing_to_sync([]) and S.nothing_to_sync([S.Check(world.mine, "skip", "")])


def test_run_action_skips_repo_locked_elsewhere(world):
    """창과 명령줄이 같은 저장소를 동시에 작업하지 않는다. 잠겨 있으면 기다리지 않고 건너뛴다."""
    from repo_sync.core import lock
    write(world.mine, "a.txt", "edit\n")
    with lock.repo_lock(world.mine):
        r = S.run_action(world.mine, "sync", MSG)
        assert r.outcome is Outcome.SKIPPED and "다른 곳" in r.detail
        assert S.push_repo(world.mine).outcome is Outcome.SKIPPED
    assert S.run_action(world.mine, "sync", MSG).steps == ["커밋", "push"]


# ------------------------------------------------------------ 나-3, 나-34, 나-42, 판-2, 판-5

def test_commit_only_reaches_a_submodule_that_diverged(world):
    """기록된 커밋을 고쳐 쓴(amend) 서브모듈도 커밋만 할 때는 새 변경을 커밋한다."""
    _add_lib(world)
    lib = world.mine / "lib"
    g(lib, "commit", "-q", "--amend", "-m", "lib1 고침")
    write(lib, "new.txt", "n\n")
    r = S.run_action(world.mine, "commit", MSG)
    assert r.outcome is Outcome.SUCCESS and r.steps == ["서브모듈 lib 커밋", "커밋"], r.detail
    assert not G.get_status(lib).dirty and g(world.mine, "rev-parse", "HEAD:lib") == g(lib, "rev-parse", "HEAD")
    r = S.run_action(world.mine, "commit_push", MSG)  # 올리는 것은 여전히 막는다
    assert r.outcome is not Outcome.SUCCESS


def test_pointer_to_a_commit_not_fetched_yet_is_not_turned_back(world):
    """상위 저장소만 git 으로 받아 서브모듈에 아직 없는 커밋을 가리킬 때, 옛 커밋을 가리키게 되돌려 커밋하지 않는다."""
    work = _add_lib(world)
    g(world.other, "-c", "submodule.recurse=true", "pull", "-q")
    g(world.other, "submodule", "update", "-q", "--init")
    commit(work, "l.txt", "2\n", "lib2")
    g(work, "push", "-q")
    assert S.sync_repo(world.mine, MSG).outcome is Outcome.SUCCESS  # 포인터가 lib2 로 올라간다
    g(world.other, "-c", "fetch.recurseSubmodules=false", "pull", "-q")
    recorded = g(world.other, "rev-parse", "HEAD:lib")
    assert not G.has_commit(world.other / "lib", recorded)
    write(world.other, "o.txt", "o\n")
    S.run_action(world.other, "commit", MSG)
    assert g(world.other, "rev-parse", "HEAD:lib") == recorded
    assert g(world.other, "log", "-1", "--format=%s") == MSG


def test_repo_key_is_tried_for_its_submodules(world, monkeypatch, tmp_path):
    """앱 전체 키로 받지 못하면 상위 저장소에 지정한 키로 받고, 그 키를 서브모듈에도 적는다."""
    _add_lib(world)
    g(world.other, "pull", "-q")
    key = G.ssh_command(tmp_path / "id_repo")
    g(world.other, "config", "core.sshCommand", key)
    monkeypatch.setattr(G, "SSH_KEY", tmp_path / "id_app")
    real, used = G.run, []

    def guarded(args, *a, env=None, **kw):
        if "submodule" in args:
            used.append((env or {}).get("GIT_SSH_COMMAND"))
            if used[-1] != key:
                return G.Result(1, b"", "Permission denied (publickey).")
        return real(args, *a, env=env, **kw)
    monkeypatch.setattr(G, "run", guarded)
    r = S.pull_repo(world.other)
    assert r.outcome is Outcome.SUCCESS, r.detail
    assert used == [G.ssh_command(tmp_path / "id_app"), key]
    assert G.repo_ssh_command(world.other / "lib") == key
    # 저장소에 지정한 키가 있으면 원격과 통신하는 명령에 앱 전체 키를 넘기지 않는다
    assert "GIT_SSH_COMMAND" not in G._env(world.other, ("remote", "set-head", "origin", "--auto"))


def test_differently_named_upstream_is_explained(world):
    g(world.mine, "switch", "-q", "-c", "work", "--track", "origin/main")
    commit(world.mine, "w.txt", "w\n")
    for r in (S.push_repo(world.mine), S.push_only(world.mine), S.sync_repo(world.mine, MSG)):
        assert r.outcome is Outcome.FAILED
        assert "이름이 달라" in r.detail and "push.default upstream" in r.detail and "origin/main" in r.detail
    g(world.mine, "config", "push.default", "upstream")
    assert S.push_only(world.mine).outcome is Outcome.SUCCESS
    assert g(world.remote, "rev-parse", "main") == g(world.mine, "rev-parse", "HEAD")


@pytest.mark.parametrize("how", ["add", "intent", "rename"])
def test_staged_secret_is_not_committed_automatically(world, how):
    if how == "rename":
        g(world.mine, "mv", "a.txt", ".env")
    else:
        write(world.mine, ".env", "KEY=1\n")
        g(world.mine, "add", *(["-N"] if how == "intent" else []), ".env")
    head = g(world.mine, "rev-parse", "HEAD")
    for action in ("sync", "commit", "commit_push"):
        r = S.run_action(world.mine, action, MSG)
        assert r.outcome is Outcome.SKIPPED and ".env" in r.detail
    with pytest.raises(G.GitError, match="비밀 파일"):
        S.commit_all(world.mine, MSG)
    assert S.check_repo(world.mine).state == "skip" and g(world.mine, "rev-parse", "HEAD") == head
    if how == "add":
        G.commit(world.mine, "알고 커밋")  # 사용자가 직접 하는 커밋은 막지 않는다
