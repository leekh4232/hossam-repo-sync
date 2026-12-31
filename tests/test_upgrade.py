"""0.26.3 을 쓰던 컴퓨터가 지금 빌드로 이어지는지, 묶은 앱을 임시 홈에서 실제로 켜서 본다.

빌드 워크플로만 돌린다. 윈도우의 자동 시작은 레지스트리(HKCU)라 임시 홈으로 가둘 수 없으므로 쓰던 컴퓨터에서 돌리지 않는다.
    UPGRADE_OLD      0.26.3 릴리스 파일(맥 zip, 윈도우 exe)
    UPGRADE_NEW      같은 이름으로 만든 지금 빌드
    UPGRADE_OLD_SRC  0.26.3 소스 폴더. 옛 버전의 업데이트 코드로 바꿔 끼운다
"""
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import time
import tomllib
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import commit, g
from repo_sync.core.appname import NEW_MAC, NEW_WIN, OLD_MAC, OLD_WIN

pytestmark = pytest.mark.skipif(not (os.environ.get("CI") and os.environ.get("UPGRADE_OLD")),
                                reason="빌드 워크플로에서만")

WIN = sys.platform == "win32"
OLD_APP, NEW_APP = (OLD_WIN, NEW_WIN) if WIN else (OLD_MAC, NEW_MAC)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "repo-sync"
PLIST = "io.github.leekh4232.repo-sync.plist"

# claude·codex 대신 쓰는 명령. mcp add·remove 를 진짜처럼 각 도구의 설정 파일에 적는다
FAKE_TOOL = '''
import json, sys, tomllib
from pathlib import Path
tool, _mcp, verb, *rest = sys.argv[1:]
if rest[0] == "--scope":
    rest = rest[2:]
file = Path.home() / (".claude.json" if tool == "claude" else ".codex/config.toml")
key = "mcpServers" if tool == "claude" else "mcp_servers"
text = file.read_text(encoding="utf-8")
servers = (json.loads(text) if tool == "claude" else tomllib.loads(text)).get(key, {})
if verb == "add":
    assert rest[1] == "--"
    servers[rest[0]] = {"command": rest[2], "args": rest[3:]}
else:
    del servers[rest[0]]
if tool == "claude":
    text = json.dumps({key: servers})
else:
    text = "".join(f"[{key}.{n}]\\ncommand = {json.dumps(s['command'])}\\nargs = {json.dumps(s['args'])}\\n"
                   for n, s in servers.items())
new = file.with_suffix(".new")
new.write_text(text, encoding="utf-8")
new.replace(file)
'''


def wait_for(what: str, ready, seconds: int = 120):
    end = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < end, f"{seconds}초 안에 되지 않음: {what}"
        time.sleep(0.5)


class Mcp:
    """AI 대화가 띄워 둔 MCP 서버."""

    def __init__(self, exe: Path, env: dict) -> None:
        self.p = subprocess.Popen([str(exe), "mcp"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.id = 0
        self.name = self.ask("initialize", {})["serverInfo"]["name"]

    def ask(self, method: str, params: dict) -> dict:
        self.id += 1
        line = json.dumps({"jsonrpc": "2.0", "id": self.id, "method": method, "params": params}) + "\n"
        self.p.stdin.write(line.encode())
        self.p.stdin.flush()
        answer = json.loads(self.p.stdout.readline())
        assert answer["id"] == self.id
        return answer["result"]

    def repos(self) -> dict:
        return json.loads(self.ask("tools/call", {"name": "list", "arguments": {}})["content"][0]["text"])


class Computer:
    """0.26.3 으로 저장소 둘을 등록해 쓰던 컴퓨터."""

    def __init__(self, tmp: Path) -> None:
        self.tmp, self.home, self.apps = tmp, tmp / "home", tmp / "apps"
        self.base = self.home / ("AppData/Roaming" if WIN else "Library/Application Support")
        self.old_dir, self.new_dir = self.base / "repo-sync", self.base / "mallang-repo-sync"
        self.old_app, self.new_app = self.apps / OLD_APP, self.apps / NEW_APP
        tools, temp = tmp / "bin", tmp / "temp"
        for d in (self.apps, self.base, self.home / ".codex", tools, temp):
            d.mkdir(parents=True)
        self.env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
                    "HOME": str(self.home), "USERPROFILE": str(self.home), "APPDATA": str(self.base),
                    "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
        for name in ("REPO_SYNC_CONFIG_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            self.env.pop(name, None)
        (tools / "fake.py").write_text(FAKE_TOOL, encoding="utf-8")
        for tool in ("claude", "codex"):
            if WIN:
                (tools / f"{tool}.cmd").write_text(f'@"{sys.executable}" "{tools / "fake.py"}" {tool} %*\n')
            else:
                (tools / tool).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{tools / "fake.py"}" {tool} "$@"\n')
                (tools / tool).chmod(0o755)

        self.install(os.environ["UPGRADE_OLD"], self.old_app)
        self.repos = [self.home / "work" / name for name in ("alpha", "한글 저장소")]
        for repo in self.repos:
            repo.mkdir(parents=True)
            g(repo, "init", "-q")
            commit(repo, "a.txt", "1\n")
        self.cli(self.old_app, "register", *map(str, self.repos))
        file = self.old_dir / "settings.json"
        data = json.loads(file.read_text(encoding="utf-8"))
        away = datetime.now() + timedelta(hours=12)  # 시험하는 동안 정기작업이 돌지 않을 시각
        data |= {
            "groups": [{"name": "수업", "repos": data["repos"][:1], "sync_mode": "interval", "sync_minutes": 9000,
                        "sync_time": "09:00"}],
            "automation": {"sync_mode": "daily", "sync_time": f"{away:%H:%M}", "sync_minutes": 45, "remote_minutes": 0,
                           "conflict_auto": "safe", "update_check": False},
            # 지금 연결되지 않은 디스크의 관리 폴더와 관리 제외. 디스크가 다시 보일 때까지 설정에 남는다
            "roots": [str(self.tmp / "unplugged")], "excludes": [str(self.tmp / "unplugged" / "skip")]}
        file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": {"hrs": self.entry(self.old_app)}}))
        (self.home / ".codex" / "config.toml").write_text(
            f"[mcp_servers.hrs]\ncommand = {json.dumps(str(self.exe(self.old_app)))}\nargs = [\"mcp\"]\n")

    def exe(self, app: Path) -> Path:
        """등록과 지침에 적는 실행 파일 경로. 맥의 옛 앱은 안의 파일 이름도 옛 이름이다."""
        name = "hossam-repo-sync" if app == self.old_app else "mallang-repo-sync"
        return app if WIN else app / "Contents" / "MacOS" / name

    def entry(self, app: Path) -> dict:
        return {"command": str(self.exe(app)), "args": ["mcp"]}

    def install(self, asset: str, at: Path) -> None:
        if WIN:
            shutil.copy(asset, at)
            return
        out = self.tmp / "unzip"
        subprocess.run(["ditto", "-x", "-k", asset, str(out)], check=True)
        next(out.glob("*.app")).rename(at)
        out.rmdir()

    def cli(self, app: Path, *args: str) -> dict:
        r = subprocess.run([str(self.exe(app)), *args, "--json"], env=self.env, capture_output=True, timeout=120)
        assert r.returncode == 0, (r.stdout + r.stderr).decode("utf-8", "replace")
        return json.loads(r.stdout.decode("utf-8"))

    def open(self, app: Path, *args: str) -> subprocess.Popen:
        return subprocess.Popen([str(self.exe(app)), *args], env=self.env)

    def processes(self) -> dict[int, tuple[int, str]]:
        """이 컴퓨터의 앱 프로세스. {번호: (부모 번호, 명령)}"""
        if WIN:
            out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "Get-CimInstance Win32_Process | Where-Object ExecutablePath | ForEach-Object "
                                  "{ '{0} {1} {2} {3}' -f $_.ProcessId, $_.ParentProcessId, $_.ExecutablePath, $_.CommandLine }"],
                                 capture_output=True, check=True).stdout
        else:
            out = subprocess.run(["ps", "-axwwo", "pid=,ppid=,command="], capture_output=True, check=True).stdout
        found = {}
        for line in out.decode("utf-8", "replace").splitlines():
            pid, parent, command = line.split(None, 2)
            if command.lower().startswith(str(self.apps).lower()):
                found[int(pid)] = int(parent), command
        return found

    def windows(self) -> list[str]:
        """떠 있는 창의 명령. 윈도우의 한 파일 앱은 한 번 켤 때 프로세스가 둘이라 부모만 센다."""
        found = self.processes()
        return [command for parent, command in found.values() if parent not in found and not command.endswith(" mcp")]

    def quit(self) -> None:
        def gone() -> bool:
            for pid in self.processes():
                if WIN:
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
                else:
                    with suppress(ProcessLookupError):
                        os.kill(pid, 9)
            return not self.processes()
        wait_for("앱 끝내기", gone)

    def lock(self) -> Path | None:
        """창이 떠 있으면서 쥐는 잠금 파일."""
        return next((self.tmp / "temp" if WIN else self.old_dir).glob("hossam-repo-sync-*.lock"), None)

    def settings(self) -> dict:
        return json.loads((self.old_dir / "settings.json").read_text(encoding="utf-8"))

    def registered(self) -> list[dict]:
        claude = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]
        codex = tomllib.loads((self.home / ".codex" / "config.toml").read_text(encoding="utf-8"))["mcp_servers"]
        return [claude, codex]

    def set_autostart(self, app: Path) -> None:
        command = [str(self.exe(app)), "--tray"]
        if WIN:
            import winreg
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, subprocess.list2cmdline(command))
            return
        file = self.home / "Library" / "LaunchAgents" / PLIST
        file.parent.mkdir()
        file.write_bytes(plistlib.dumps({"Label": PLIST.removesuffix(".plist"), "ProgramArguments": command, "RunAtLoad": True}))

    def autostart(self) -> list[str]:
        """로그인할 때 켜지게 등록된 이 앱의 명령."""
        if WIN:
            import winreg
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
                values = [winreg.EnumValue(key, i)[1] for i in range(winreg.QueryInfoKey(key)[1])]
            return [v for v in values if "repo-sync" in str(v).lower().replace(" ", "-")]
        return [subprocess.list2cmdline(plistlib.loads(f.read_bytes())["ProgramArguments"])
                for f in (self.home / "Library" / "LaunchAgents").glob("*")]

    def autostart_of(self, app: Path) -> list[str]:
        return [subprocess.list2cmdline([str(self.exe(app)), "--tray"])]

    def update_from_old(self) -> None:
        """0.26.3 의 자동 업데이트가 하는 대로 옛 자리에 새 앱을 놓고 켠다."""
        work = self.tmp / "update"
        work.mkdir()
        got = Path(shutil.copy(os.environ["UPGRADE_NEW"], work))
        code = ("import sys; from pathlib import Path; from repo_sync.core import update as U; "
                # 맥의 open 은 임시 홈을 물려주지 않으므로 다시 켜는 것만 시험이 대신 한다
                "U.start_install(Path(sys.argv[1]), Path(sys.argv[2]), pid=99999999, relaunch=sys.platform == 'win32').wait()")
        subprocess.run([sys.executable, "-c", code, str(self.old_app), str(got)], env=self.env,
                       cwd=os.environ["UPGRADE_OLD_SRC"], check=True, timeout=120)
        assert not (self.old_dir / "update-error.txt").exists(), (self.old_dir / "update-error.txt").read_text("utf-8-sig")
        if not WIN:
            self.open(self.old_app)

    @contextmanager
    def blocked(self):
        """앱 이름과 설정 폴더 이름을 바꿀 수 없는 동안. 윈도우는 열린 파일, 맥은 쓸 수 없는 폴더로 막는다."""
        if WIN:
            with self.old_app.open("rb"), (self.old_dir / "opened.txt").open("w"):
                yield
            return
        for d in (self.apps, self.base):
            d.chmod(0o555)
        try:
            yield
        finally:
            for d in (self.apps, self.base):
                d.chmod(0o755)

    def moved(self) -> bool:
        """설정 폴더가 새 이름이고 옛 이름은 그 폴더를 가리키는 링크인지."""
        link = os.path.isjunction(self.old_dir) if WIN else self.old_dir.is_symlink()
        return link and (self.new_dir / "settings.json").exists() and self.old_dir.samefile(self.new_dir)


@pytest.fixture
def computer(tmp_path):
    c = Computer(tmp_path.resolve())
    yield c
    c.quit()
    if WIN:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            with suppress(FileNotFoundError):
                winreg.DeleteValue(key, RUN_NAME)


@pytest.mark.parametrize("autostart", [False, True])
def test_upgrade_and_go_back(computer, autostart):
    c = computer
    if autostart:
        c.set_autostart(c.old_app)
    listed = c.cli(c.old_app, "list")
    assert len(listed["repos"]) == 2 and len(listed["groups"]) == 1

    # 옛 창이 떠 있으면 새 앱은 아무것도 옮기지 않고 물러난다
    c.open(c.old_app)
    wait_for("옛 창", c.lock)
    other = c.tmp / "other" / NEW_APP
    other.parent.mkdir()
    c.install(os.environ["UPGRADE_NEW"], other)
    assert c.open(other).wait(120) == 0
    assert not c.new_dir.exists() and not c.moved() and len(c.windows()) == 1
    c.quit()
    before = c.settings()

    chat = Mcp(c.exe(c.old_app), c.env)
    assert chat.name == "hossam-repo-sync" and chat.repos() == listed
    c.update_from_old()
    wait_for("새 이름", lambda: c.new_app.exists() and c.moved())
    wait_for("옛 앱 자리의 링크", lambda: c.old_app.exists() and c.old_app.samefile(c.new_app))
    wait_for("MCP 등록", lambda: c.registered() == [{"mallang-repo-sync": c.entry(c.new_app)}] * 2)
    if not WIN:
        assert c.old_app.is_symlink() and c.old_app.lstat().st_flags & stat.UF_HIDDEN
    assert c.settings() == before
    assert c.autostart() == (c.autostart_of(c.new_app) if autostart else [])

    # 옛 경로와 새 경로의 명령, 열려 있던 AI 대화가 같은 자료를 본다
    assert c.cli(c.old_app, "list") == c.cli(c.new_app, "list") == chat.repos() == listed
    assert Mcp(c.exe(c.old_app), c.env).name == "mallang-repo-sync"
    # 옛 경로로 다시 켜도 창은 하나다
    assert c.open(c.old_app).wait(120) == 0
    wait_for("창 하나", lambda: len(c.windows()) == 1)

    # 되돌리기: 링크를 치우고 0.26.3 을 옛 자리에 놓은 뒤 새 앱을 지운다
    c.quit()
    c.old_app.unlink()
    c.install(os.environ["UPGRADE_OLD"], c.old_app)
    c.new_app.unlink() if WIN else shutil.rmtree(c.new_app)
    c.lock().unlink()
    c.open(c.old_app)
    wait_for("되돌린 옛 창", c.lock)
    wait_for("자동 시작 경로", lambda: c.autostart() == (c.autostart_of(c.old_app) if autostart else []))
    assert c.cli(c.old_app, "list") == listed and c.settings() == before
    c.quit()
    # 설정 폴더 이름까지 되돌리기
    os.rmdir(c.old_dir) if WIN else c.old_dir.unlink()
    c.new_dir.rename(c.old_dir)
    assert c.cli(c.old_app, "list") == listed and c.settings() == before


def test_keeps_old_data_when_it_cannot_move(computer):
    c = computer
    listed, before, tools = c.cli(c.old_app, "list"), c.settings(), c.registered()
    c.old_app.unlink() if WIN else shutil.rmtree(c.old_app)
    c.install(os.environ["UPGRADE_NEW"], c.old_app)
    with c.blocked():
        c.open(c.old_app)
        wait_for("옛 이름으로 켜진 창", c.lock)
        time.sleep(10)  # 설정 폴더 옮기기와 5초 뒤의 MCP 등록 옮기기를 해 볼 시간
        assert len(c.windows()) == 1 and not c.new_app.exists() and not c.new_dir.exists() and not c.moved()
        now = c.settings()
        now.pop("keep_app_name", None)  # 윈도우는 이름을 바꾸지 못한 경로를 적어 둔다
        assert now == before and c.registered() == tools and c.autostart() == []
        assert c.cli(c.old_app, "list") == listed
    c.quit()
    # 막은 것이 풀리면 다음에 켤 때 옮긴다
    c.open(c.old_app)
    wait_for("설정 폴더", c.moved)
    assert c.cli(c.old_app, "list") == listed and c.settings()["groups"] == before["groups"]
