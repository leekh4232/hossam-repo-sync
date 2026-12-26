"""MCP 등록: 설정 파일로 상태를 읽고, 바꾸는 일은 각 도구의 등록 명령에 맡기는지 본다."""
import json
from dataclasses import replace
from pathlib import Path

from repo_sync.core import mcp_setup as M

APP = "/Apps/Hossam Repo Sync.app/Contents/MacOS/hossam-repo-sync"
CLAUDE, CODEX = M._TOOLS


def fake_tools(monkeypatch, tmp_path, found=("claude", "codex")):
    """기본 설정 폴더와 Orca 설정 폴더를 tmp_path 아래로 옮기고, 찾을 명령을 정한다."""
    tools = (replace(CLAUDE, default_dir=tmp_path / "home" / ".claude"),
             replace(CODEX, default_dir=tmp_path / "home" / ".codex"))
    monkeypatch.setattr(M, "_TOOLS", tools)
    monkeypatch.setattr(M, "orca_dir", lambda: tmp_path / "orca")
    monkeypatch.setattr(M.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(M.shutil, "which", lambda name, path=None: f"/bin/{name}" if name in found else None)
    return tools


def test_reads_claude_and_codex_registrations(monkeypatch, tmp_path):
    fake_tools(monkeypatch, tmp_path)
    profile = tmp_path / "orca" / "claude-profiles" / "p1" / "home"
    profile.mkdir(parents=True)
    (profile / ".claude.json").write_text(json.dumps(
        {"projects": {}, "mcpServers": {"hrs": {"type": "stdio", "command": APP, "args": ["mcp"]}}}))
    account = tmp_path / "orca" / "codex-accounts" / "a1" / "home"
    account.mkdir(parents=True)
    (account / "config.toml").write_text(f'model = "x"\n\n[mcp_servers.hrs]\ncommand = "/old/path"\nargs = ["mcp"]\n')
    (tmp_path / "home" / ".claude").mkdir(parents=True)  # 기본 Claude 는 있지만 등록 안 됨, 기본 Codex 는 없음
    got = {(t.tool.key, t.orca): t for t in M.find_targets(APP)}
    assert got[("claude", True)].state == M.REGISTERED
    assert got[("codex", True)].state == M.DIFFERENT and "/old/path" in got[("codex", True)].detail
    assert got[("claude", False)].state == M.MISSING
    assert got[("codex", False)].state == M.ABSENT and not got[("codex", False)].usable


def test_missing_program_makes_every_target_absent(monkeypatch, tmp_path):
    fake_tools(monkeypatch, tmp_path, found=())
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    assert {t.state for t in M.find_targets(APP)} == {M.ABSENT}


def test_register_replaces_other_path_and_passes_config_folder(monkeypatch, tmp_path):
    tools = fake_tools(monkeypatch, tmp_path)
    calls = []

    class Done:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(M, "_run", lambda t, args: calls.append((args, t.env().get("CODEX_HOME"))) or Done())
    monkeypatch.setenv("CODEX_HOME", "/somewhere/else")
    folder = tmp_path / "orca" / "codex-accounts" / "a1" / "home"
    orca = M.Target(tools[1], "Codex (Orca)", folder, True, "/bin/codex", M.DIFFERENT)
    M.register(orca, APP)
    assert calls == [(["mcp", "remove", "hrs"], str(folder)), (["mcp", "add", "hrs", "--", APP, "mcp"], str(folder))]
    calls.clear()
    default = M.Target(tools[1], "Codex (기본)", tools[1].default_dir, False, "/bin/codex", M.MISSING)
    M.register(default, APP)
    assert calls == [(["mcp", "add", "hrs", "--", APP, "mcp"], None)]  # 이 앱을 띄운 쪽의 CODEX_HOME 을 넘기지 않는다
    calls.clear()
    M.unregister(default)
    assert calls == []  # 등록돼 있지 않으면 아무것도 하지 않는다


def test_failed_command_reports_its_message(monkeypatch, tmp_path):
    tools = fake_tools(monkeypatch, tmp_path)

    class Failed:
        returncode, stdout, stderr = 1, "", "already exists"

    monkeypatch.setattr(M, "_run", lambda t, args: Failed())
    target = M.Target(tools[0], "Claude Code (기본)", Path("x"), False, "/bin/claude", M.MISSING)
    try:
        M.register(target, APP)
    except RuntimeError as e:
        assert "already exists" in str(e)
    else:
        raise AssertionError("실패를 알려야 함")


def test_failed_add_restores_the_previous_registration(monkeypatch, tmp_path):
    """나-38. 다시 등록하다 추가가 실패하면 전에 되던 등록을 되돌린다."""
    import pytest
    tools = fake_tools(monkeypatch, tmp_path)
    folder = tmp_path / "home" / ".codex"
    folder.mkdir(parents=True)
    (folder / "config.toml").write_text('[mcp_servers.hrs]\ncommand = "/old/path"\nargs = ["mcp"]\n')
    calls = []

    class Done:
        def __init__(self, code):
            self.returncode, self.stdout, self.stderr = code, "", "add 실패" if code else ""

    monkeypatch.setattr(M, "_run", lambda t, args: calls.append(args) or Done(int(APP in args)))
    target = M.Target(tools[1], "Codex (기본)", folder, False, "/bin/codex", M.DIFFERENT)
    with pytest.raises(RuntimeError, match="add 실패") as e:
        M.register(target, APP)
    assert calls[-1] == ["mcp", "add", "hrs", "--", "/old/path", "mcp"] and "되돌려" in str(e.value)
    monkeypatch.setattr(M, "_run", lambda t, args: Done(int("add" in args)))
    with pytest.raises(RuntimeError, match="되돌리지 못"):
        M.register(target, APP)


def test_unexpected_config_shapes_are_unreadable(monkeypatch, tmp_path):
    """나-39. 설정 파일의 모양이 뜻밖이어도 등록 창이 열린다."""
    fake_tools(monkeypatch, tmp_path)
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    (tmp_path / "home" / ".codex").mkdir(parents=True)
    path = tmp_path / "home" / ".claude.json"

    def state():
        return next(t.state for t in M.find_targets(APP) if t.tool.key == "claude")
    for text, expected in (("[]", M.UNREADABLE), ('{"mcpServers": [1]}', M.UNREADABLE), ('{"mcpServers": null}', M.MISSING),
                           ('{"mcpServers": {"hrs": {"command": "x", "args": 5}}}', M.DIFFERENT)):
        path.write_text(text)
        assert state() == expected, text
