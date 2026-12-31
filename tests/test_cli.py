"""명령줄(mallang-repo-sync status …)과 AI 도구(MCP). 창과 같은 core 를 부르는지, 종료 코드와 JSON 이 맞는지 본다."""
import io
import json

import pytest

from conftest import commit, g, register, registered, remote_change, write

from repo_sync import cli, mcp, tools
from repo_sync.core import journal


def run_cli(capsys, *args):
    code = cli.main(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_list_and_status(world, capsys):
    register(world.mine)
    code, out, _ = run_cli(capsys, "list", "--json")
    assert code == 0 and json.loads(out)["repos"] == [{"name": "mine", "path": str(world.mine), "groups": []}]
    code, out, _ = run_cli(capsys, "status")
    assert code == cli.EXIT_OK and out.split() == ["mine", "최신"]  # 「최신」을 두 번 적지 않는다
    remote_change(world, "r.txt", "r\n")
    code, out, _ = run_cli(capsys, "status", "--no-fetch", "--json")
    assert code == cli.EXIT_OK and json.loads(out)["fetched"] is False  # 원격을 보지 않으면 모름
    code, out, _ = run_cli(capsys, "status", "mine", "--json")
    data = json.loads(out)
    assert code == cli.EXIT_PENDING and not data["up_to_date"]
    assert (data["repos"][0]["state"], data["repos"][0]["behind"]) == ("pending", 1)


def test_status_reports_ignored_tracked_files(world, capsys):
    """추적 중인데 무시 규칙에 걸린 파일을 JSON 에는 20개까지와 전체 수로, 글에는 셋과 「외 N개」로 알린다. 할 일 판정은 그대로다."""
    register(world.mine)
    write(world.mine, ".gitignore", "*.tmp\n")
    for i in range(25):
        write(world.mine, f"f{i:02}.tmp", "x\n")
    g(world.mine, "add", "-f", "-A")
    g(world.mine, "commit", "-q", "-m", "무시할 파일까지 커밋")
    g(world.mine, "push", "-q")
    code, out, _ = run_cli(capsys, "status", "mine", "--json")
    r = json.loads(out)["repos"][0]
    assert code == cli.EXIT_OK and r["state"] == "clean"
    assert r["ignored_tracked"] == [f"f{i:02}.tmp" for i in range(20)] and r["ignored_tracked_count"] == 25
    code, out, _ = run_cli(capsys, "status", "mine")
    assert out.splitlines() == ["mine  최신",
                                "      추적 중인데 무시 규칙에 걸린 파일 25개: f00.tmp, f01.tmp, f02.tmp 외 22개"]


@pytest.mark.parametrize("name", ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"])
def test_outer_repository_environment_is_ignored(world, capsys, monkeypatch, name):
    """git 훅처럼 다른 저장소를 가리키는 환경 변수가 있는 곳에서 불러도, 시킨 저장소에만 커밋하고 올린다."""
    register(world.mine)
    write(world.mine, "new.txt", "n\n")
    before = g(world.other, "rev-parse", "HEAD"), g(world.other, "status", "--porcelain")
    git_dir = world.other / ".git"
    monkeypatch.setenv(name, str({"GIT_WORK_TREE": world.other, "GIT_INDEX_FILE": git_dir / "index",
                                  "GIT_OBJECT_DIRECTORY": git_dir / "objects"}.get(name, git_dir)))
    code, _, err = run_cli(capsys, "commit-push", "mine", "-m", "훅에서")
    monkeypatch.delenv(name)
    assert code == cli.EXIT_OK, err
    assert g(world.mine, "show", "--name-only", "--format=%s").split() == ["훅에서", "new.txt"]
    assert g(world.remote, "log", "-1", "--format=%s", "main") == "훅에서"
    assert (g(world.other, "rev-parse", "HEAD"), g(world.other, "status", "--porcelain")) == before


def test_every_repository_variable_git_knows_is_dropped(monkeypatch):
    """git 이 저장소에 딸린 것으로 치는 변수를 모두 지운다. git -c 로 준 사용자 설정과 사용자의 ssh·프록시 설정은 남긴다."""
    import subprocess
    from repo_sync.core.proc import build_env
    known = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True).stdout.split()
    kept = {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_SSH_COMMAND", "HTTPS_PROXY"}
    for name in {*known, *kept}:
        monkeypatch.setenv(name, "x")
    env = build_env()
    assert {n for n in {*known, *kept} if n in env} == kept
    assert build_env({"GIT_INDEX_FILE": "mine"})["GIT_INDEX_FILE"] == "mine"  # 앱이 일부러 준 값은 지킨다


def test_actions_need_target_and_use_the_journal(world, capsys):
    register(world.mine)
    write(world.mine, "a.txt", "edit\n")
    code, _, err = run_cli(capsys, "sync")
    assert code == cli.EXIT_USAGE and "--all" in err  # 바꾸는 명령은 대상을 꼭 받는다
    code, _, err = run_cli(capsys, "sync", "없는것")
    assert code == cli.EXIT_USAGE and "없는 저장소" in err
    code, out, _ = run_cli(capsys, "sync", "mine", "-m", "명령줄 커밋", "--json")
    data = json.loads(out)
    assert code == 0 and data["summary"]["success"] == 1 and data["results"][0]["steps"] == ["커밋", "push"]
    assert g(world.remote, "log", "-1", "--format=%s", "main") == "명령줄 커밋"
    assert journal.load()[0].detail == "커밋 → push" and not journal.load()[0].auto


def test_conflict_exit_code(world, capsys):
    register(world.mine)
    remote_change(world, "a.txt", "theirs\n")
    commit(world.mine, "a.txt", "mine\n")
    code, out, _ = run_cli(capsys, "pull", "--all")
    assert code == cli.EXIT_CONFLICT and "충돌" in out


def test_mcp_lists_and_calls_tools(world, monkeypatch, capsys):
    register(world.mine)
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "status", "arguments": {"fetch": False}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "push", "arguments": {"force": True}}},
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO("".join(json.dumps(m) + "\n" for m in lines)))
    mcp.serve()
    answers = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    assert [a["id"] for a in answers] == [1, 2, 3, 4]  # 알림에는 답하지 않는다
    names = {t["name"] for t in answers[1]["result"]["tools"]}
    assert names == {"list", "status", "sync", "pull", "commit", "push", "commit_push", "register", "unregister", "clone",
                     "reset_history", "delete_folder"}
    read_only = {t["name"] for t in answers[1]["result"]["tools"] if t["annotations"]["readOnlyHint"]}
    assert read_only == {"list", "status"}
    status = json.loads(answers[2]["result"]["content"][0]["text"])
    assert status["up_to_date"] and status["repos"][0]["name"] == "mine"
    assert answers[3]["result"]["isError"]  # 강제 push 같은 없는 항목은 받지 않는다


def test_no_registered_repos_is_usage_error(capsys):
    code, _, err = run_cli(capsys, "list")
    assert code == cli.EXIT_USAGE and "등록한 저장소가 없음" in err


def test_tools_never_offer_destructive_actions():
    assert [n for n, t in tools.TOOLS.items() if t["annotations"]["destructiveHint"]] == ["reset_history", "delete_folder"]
    assert not {"force", "discard", "reset", "abort", "delete"} & {
        k for t in tools.TOOLS.values() for k in t["inputSchema"]["properties"]}


def test_mcp_restarts_with_new_app_and_hands_over_the_request(monkeypatch, capsys):
    """앱이 같은 경로에서 바뀌면, 받은 요청을 넘기며 새 판으로 다시 실행한다(윈도우 제외)."""
    calls = []
    monkeypatch.setattr(mcp, "_preload", lambda: None)
    monkeypatch.setattr(mcp, "replaced", lambda: True)
    monkeypatch.setattr(mcp.sys, "platform", "darwin")
    monkeypatch.setattr(mcp.os, "access", lambda path, mode: True)
    monkeypatch.setattr(mcp.os, "execve", lambda exe, argv, env: calls.append((argv[1:], env[mcp._PENDING])))
    line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(line))
    mcp.serve()  # 시험에서는 execve 가 돌아오므로 이어서 답한다
    assert calls == [(["mcp"], line)]
    monkeypatch.setattr(mcp.sys, "platform", "win32")
    calls.clear()
    monkeypatch.setattr("sys.stdin", io.StringIO(line))
    mcp.serve()
    assert calls == []  # 윈도우는 다시 실행하지 않고 옛 판으로 계속 답한다


def test_mcp_new_process_answers_the_handed_over_request(monkeypatch, capsys):
    monkeypatch.setenv(mcp._PENDING, json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}) + "\n")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    mcp.serve()
    assert json.loads(capsys.readouterr().out)["id"] == 7


def test_mcp_explains_errors_after_the_app_was_replaced(monkeypatch):
    monkeypatch.setattr(mcp, "replaced", lambda: True)
    monkeypatch.setattr(mcp, "call", lambda name, args: (_ for _ in ()).throw(ImportError("bad local file header")))
    result = mcp._answer("tools/call", {"name": "status"})
    assert result["isError"] and result["content"][0]["text"].startswith(mcp.REPLACED)


# ---------------------------------------------------------------- 등록·등록 해제·클론

def test_register_tool_refuses_what_should_not_be_managed(world, tmp_path):
    """git 저장소만 실경로로 한 번 등록하고, 아닌 폴더·숨김 폴더·워크트리·중복은 까닭과 함께 건너뛴다."""
    plain = tmp_path / "plain"
    plain.mkdir()
    hidden = tmp_path / ".hidden" / "repo"
    g(tmp_path, "clone", "-q", str(world.remote), str(hidden))
    worktree = tmp_path / "wt"
    g(world.mine, "worktree", "add", "-q", "-b", "wt", str(worktree))
    link = tmp_path / "link"
    link.symlink_to(world.mine)
    data = tools.call("register", {"paths": [str(link), str(world.mine), str(plain), str(hidden), str(worktree),
                                             str(tmp_path / "없음")]})
    real_mine = world.mine.resolve()
    assert data["registered"] == [{"name": "mine", "path": str(real_mine)}]
    reasons = [s["reason"] for s in data["skipped"]]
    assert reasons[0] == "이미 관리 대상임" and "Git 저장소" in reasons[1] and "숨김 폴더" in reasons[2]
    assert "워크트리" in reasons[3] and reasons[4] == "폴더가 아님"
    assert registered() == [real_mine]
    with pytest.raises(tools.ToolError, match="절대 경로"):  # AI 도구는 어느 폴더에서 떴는지 모르므로 상대 경로를 받지 않는다
        tools.call("register", {"paths": ["mine"]})


def test_unregister_keeps_files_and_cleans_groups(world, tmp_path):
    from repo_sync.core import repos as R
    gone = tmp_path / "gone"
    register(world.mine, world.other)
    config = R.load()
    config.add_repo(gone)  # 폴더가 없어진 저장소
    config.groups.append(R.Group("묶음", [str(world.mine.resolve()), str(world.other.resolve())]))
    R.save(config)
    with pytest.raises(tools.ToolError, match="없는것"):
        tools.call("unregister", {"repos": ["mine", "없는것"]})
    assert len(registered()) == 3  # 하나라도 못 찾으면 아무것도 풀지 않는다
    data = tools.call("unregister", {"repos": ["mine", str(gone), "mine"]})
    assert [r["name"] for r in data["unregistered"]] == ["mine", "gone"] and data["unregistered"][0]["groups"] == ["묶음"]
    assert registered() == [world.other.resolve()]
    assert R.load().group("묶음").repos == [str(world.other.resolve())]
    assert (world.mine / "a.txt").read_text() == "one\n"  # 파일은 그대로


def test_clone_tool_registers_and_never_overwrites(world, tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    data = tools.call("clone", {"url": str(world.remote), "parent": str(parent)})
    path = parent.resolve() / "remote"
    assert data["outcome"] == "success" and data["path"] == str(path) and (path / "a.txt").exists()
    assert registered() == [path]
    marker = path / "a.txt"
    marker.write_text("내 변경\n", encoding="utf-8")
    again = tools.call("clone", {"url": str(world.remote), "parent": str(parent)})
    assert again["outcome"] == "failed" and "이미 있는 폴더" in again["detail"]
    assert marker.read_text(encoding="utf-8") == "내 변경\n" and registered() == [path]  # 덮어쓰지 않고 두 번 등록하지도 않는다
    failed = tools.call("clone", {"url": str(tmp_path / "없는원격.git"), "parent": str(parent), "name": "x"})
    assert failed["outcome"] == "failed" and not (parent / "x").exists()
    for args, words in (({"url": str(world.remote)}, "빠진 항목: parent"),
                        ({"url": str(world.remote), "parent": str(tmp_path / "없음")}, "부모 폴더가 없음"),
                        ({"url": str(world.remote), "parent": str(parent), "name": ".숨김"}, "숨김 폴더")):
        with pytest.raises(tools.ToolError, match=words):
            tools.call("clone", args)


def test_cli_register_unregister_clone(world, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(world.mine.parent)
    code, out, _ = run_cli(capsys, "register", "mine")  # 명령줄은 상대 경로를 지금 폴더 기준으로 받는다
    assert code == cli.EXIT_OK and out.startswith("mine  등록함")
    code, out, _ = run_cli(capsys, "register", "mine")
    assert code == cli.EXIT_FAILED and "이미 관리 대상임" in out
    code, out, _ = run_cli(capsys, "clone", str(world.remote), str(tmp_path), "--name", "받은것", "--json")
    assert code == cli.EXIT_OK and json.loads(out)["name"] == "받은것"
    code, out, _ = run_cli(capsys, "clone", str(world.remote), str(tmp_path), "--name", "받은것")
    assert code == cli.EXIT_FAILED and out.startswith("실패")
    code, out, _ = run_cli(capsys, "unregister", "받은것", "mine")
    assert code == cli.EXIT_OK and "그대로임" in out
    assert registered() == [] and (tmp_path / "받은것" / "a.txt").exists()
    code, _, err = run_cli(capsys, "unregister", "없는것")
    assert code == cli.EXIT_USAGE and "관리 대상에 없는 저장소" in err


def test_mcp_change_tools_schema():
    t = tools.TOOLS
    assert t["register"]["inputSchema"]["required"] == ["paths"]
    assert t["unregister"]["inputSchema"]["required"] == ["repos"]
    assert t["clone"]["inputSchema"]["required"] == ["url", "parent"]
    assert "지우지 않음" in t["unregister"]["description"]
    assert not t["register"]["annotations"]["openWorldHint"] and t["clone"]["annotations"]["openWorldHint"]


def test_mcp_refuses_booleans_given_as_text(world):
    """나-6. "false" 라는 글자가 참으로 읽혀 시키지 않은 저장소까지 바꾸지 않게 한다."""
    register(world.mine)
    write(world.mine, "n.txt", "n\n")
    head = g(world.mine, "rev-parse", "HEAD")
    for name, args in (("commit", {"all": "false"}), ("sync", {"all": 0}), ("status", {"fetch": "false"}),
                       ("reset_history", {"repos": ["mine"], "confirm": "true"}),
                       ("delete_folder", {"repos": ["mine"], "confirm": "true"})):
        with pytest.raises(tools.ToolError, match="true 나 false"):
            tools.call(name, args)
    assert g(world.mine, "rev-parse", "HEAD") == head


def test_mcp_survives_lines_that_are_not_requests(monkeypatch, capsys):
    """나-7. 객체가 아닌 JSON 한 줄에 서버가 끝나지 않는다."""
    lines = ["5", "null", "[]", '"x"', '{"jsonrpc": "2.0", "id": 9, "method": "ping"}',
             '{"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": [1]}']
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines) + "\n"))
    mcp.serve()
    answers = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    assert [a.get("error", {}).get("code") for a in answers] == [-32600] * 4 + [None, -32602]
    assert [a["id"] for a in answers] == [None] * 4 + [9, 10]


def test_tools_use_the_key_chosen_in_the_window(world, tmp_path):
    """나-33. 창에서 정한 SSH 키를 명령줄·MCP 의 상태 확인과 작업에도 쓴다."""
    from repo_sync.core import git as G, settings
    register(world.mine)
    key = tmp_path / "id_app"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    settings.save({**settings.load(), "ssh_key": str(key)})
    try:
        for name, args in (("status", {}), ("pull", {"all": True})):
            G.SSH_KEY = None
            tools.call(name, args)
            assert G.SSH_KEY == key, name
    finally:
        G.SSH_KEY = None


@pytest.mark.parametrize("args", [("reset-history", "mine", "--y"), ("delete-folder", "mine", "--y"), ("sync", "--al"), ("status", "--no")])
def test_cli_refuses_shortened_options(world, capsys, args):
    """판-1. 되돌릴 수 없는 --yes 등이 줄인 글자로 켜지지 않게, 옵션은 온전한 이름만 받는다."""
    register(world.mine)
    code, _, err = run_cli(capsys, *args)
    assert code == cli.EXIT_USAGE and args[-1] in err


def test_all_reports_registered_repos_it_could_not_find(world, tmp_path, capsys):
    """판-8. 폴더가 없어 건너뛴 저장소를 결과에 알린다. 종료 코드는 그대로다."""
    gone = tmp_path / "gone"
    g(tmp_path, "init", "-q", str(gone))
    register(world.mine, gone)
    gone.rename(tmp_path / "moved")
    code, out, _ = run_cli(capsys, "commit", "--all", "--json")
    assert code == cli.EXIT_OK and json.loads(out)["not_found"] == [str(gone)]
    code, out, _ = run_cli(capsys, "commit", "--all")
    assert code == cli.EXIT_OK and f"건너뜀  폴더가 없거나 git 저장소가 아님: {gone}" in out
    code, out, _ = run_cli(capsys, "commit", "mine", "--json")
    assert json.loads(out)["not_found"] == []


def test_mcp_answers_ping_while_a_tool_is_running(monkeypatch):
    """오래 걸리는 도구가 도는 동안에도 ping 에 답하고, 입력이 닫혀도 하던 도구의 답까지 보낸다."""
    import threading
    pinged, sent = threading.Event(), []
    monkeypatch.setattr(mcp, "call", lambda _name, _args: pinged.wait(10))

    def send(text):
        sent.append(json.loads(text))
        if sent[-1]["id"] == 2:
            pinged.set()
        return True
    monkeypatch.setattr(mcp, "_send", send)
    lines = [{"id": 1, "method": "tools/call", "params": {"name": "clone"}}, {"id": 2, "method": "ping"}]
    monkeypatch.setattr("sys.stdin", io.StringIO("".join(json.dumps(m) + "\n" for m in lines)))
    mcp.serve()
    assert [a["id"] for a in sent] == [2, 1] and sent[1]["result"]["content"][0]["text"] == "true"
