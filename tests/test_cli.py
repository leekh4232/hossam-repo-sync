"""명령줄(hossam-repo-sync status …)과 AI 도구(MCP). 창과 같은 core 를 부르는지, 종료 코드와 JSON 이 맞는지 본다."""
import io
import json

from conftest import commit, g, remote_change, write

from repo_sync import cli, mcp, tools
from repo_sync.core import journal


def run_cli(capsys, *args):
    code = cli.main(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_list_and_status(world, capsys):
    code, out, _ = run_cli(capsys, "list", "--home", str(world.home), "--json")
    assert code == 0 and json.loads(out)["repos"] == [{"name": "mine", "path": str(world.mine), "groups": []}]
    code, out, _ = run_cli(capsys, "status", "--home", str(world.home))
    assert code == cli.EXIT_OK and out.split() == ["mine", "최신"]  # 「최신」을 두 번 적지 않는다
    remote_change(world, "r.txt", "r\n")
    code, out, _ = run_cli(capsys, "status", "--home", str(world.home), "--no-fetch", "--json")
    assert code == cli.EXIT_OK and json.loads(out)["fetched"] is False  # 원격을 보지 않으면 모름
    code, out, _ = run_cli(capsys, "status", "mine", "--home", str(world.home), "--json")
    data = json.loads(out)
    assert code == cli.EXIT_PENDING and not data["up_to_date"]
    assert (data["repos"][0]["state"], data["repos"][0]["behind"]) == ("pending", 1)


def test_status_reports_ignored_tracked_files(world, capsys):
    """추적 중인데 무시 규칙에 걸린 파일을 JSON 에는 20개까지와 전체 수로, 글에는 셋과 「외 N개」로 알린다. 할 일 판정은 그대로다."""
    write(world.mine, ".gitignore", "*.tmp\n")
    for i in range(25):
        write(world.mine, f"f{i:02}.tmp", "x\n")
    g(world.mine, "add", "-f", "-A")
    g(world.mine, "commit", "-q", "-m", "무시할 파일까지 커밋")
    g(world.mine, "push", "-q")
    code, out, _ = run_cli(capsys, "status", "mine", "--home", str(world.home), "--json")
    r = json.loads(out)["repos"][0]
    assert code == cli.EXIT_OK and r["state"] == "clean"
    assert r["ignored_tracked"] == [f"f{i:02}.tmp" for i in range(20)] and r["ignored_tracked_count"] == 25
    code, out, _ = run_cli(capsys, "status", "mine", "--home", str(world.home))
    assert out.splitlines() == ["mine  최신",
                                "      추적 중인데 무시 규칙에 걸린 파일 25개: f00.tmp, f01.tmp, f02.tmp 외 22개"]


def test_actions_need_target_and_use_the_journal(world, capsys):
    write(world.mine, "a.txt", "edit\n")
    code, _, err = run_cli(capsys, "sync", "--home", str(world.home))
    assert code == cli.EXIT_USAGE and "--all" in err  # 바꾸는 명령은 대상을 꼭 받는다
    code, _, err = run_cli(capsys, "sync", "없는것", "--home", str(world.home))
    assert code == cli.EXIT_USAGE and "없는 저장소" in err
    code, out, _ = run_cli(capsys, "sync", "mine", "-m", "명령줄 커밋", "--home", str(world.home), "--json")
    data = json.loads(out)
    assert code == 0 and data["summary"]["success"] == 1 and data["results"][0]["steps"] == ["커밋", "push"]
    assert g(world.remote, "log", "-1", "--format=%s", "main") == "명령줄 커밋"
    assert journal.load()[0].detail == "커밋 → push" and not journal.load()[0].auto


def test_conflict_exit_code(world, capsys):
    remote_change(world, "a.txt", "theirs\n")
    commit(world.mine, "a.txt", "mine\n")
    code, out, _ = run_cli(capsys, "pull", "--all", "--home", str(world.home))
    assert code == cli.EXIT_CONFLICT and "충돌" in out


def test_mcp_lists_and_calls_tools(world, monkeypatch, capsys):
    from repo_sync.core import settings
    settings.set_home(world.home)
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
    assert names == {"list", "status", "sync", "pull", "commit", "push", "commit_push"}
    read_only = {t["name"] for t in answers[1]["result"]["tools"] if t["annotations"]["readOnlyHint"]}
    assert read_only == {"list", "status"}
    status = json.loads(answers[2]["result"]["content"][0]["text"])
    assert status["up_to_date"] and status["repos"][0]["name"] == "mine"
    assert answers[3]["result"]["isError"]  # 강제 push 같은 없는 항목은 받지 않는다


def test_tools_never_offer_destructive_actions():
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
