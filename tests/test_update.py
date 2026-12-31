"""자동 업데이트: 버전 비교, 릴리스 응답 해석, 첨부 파일 고르기, 건너뛴 버전, 받기, 보조 스크립트."""
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import zipfile
from pathlib import Path

import pytest

from repo_sync.core import settings
from repo_sync.core import update as U

ROOT = Path(__file__).parent.parent
BASE = "https://github.com/leekh4232/mallang-repo-sync/releases/download/v0.2.0/"


def release_json(version="0.2.0", **extra):
    return {"version": version, "notes": "## 바뀐 점\n- 자동 업데이트", "files": [
        {"name": "mallang-repo-sync-macos-arm64.zip", "size": 300, "sha256": "a" * 64},
        {"name": "mallang-repo-sync-windows-x64.exe", "size": 400, "sha256": "B" * 64},
        {"name": "../evil.exe", "size": 1, "sha256": "c" * 64},
    ], **extra}


def getter(data):
    return lambda url: json.dumps(data).encode()


# ------------------------------------------------------------ 버전


def test_https_uses_os_trust_store(monkeypatch):
    """묶은 프로그램에는 파이썬의 인증서 묶음이 없다. 그것 없이도 OS 저장소로 서버를 확인해야 한다."""
    import truststore
    seen = {}

    def fake_urlopen(req, timeout, context):
        seen.update(timeout=timeout, context=context)
        return io.BytesIO(b"{}")

    monkeypatch.setattr(U.urllib.request, "urlopen", fake_urlopen)
    assert U._http_get(U.LATEST_URL) == b"{}"
    assert isinstance(seen["context"], truststore.SSLContext) and seen["timeout"] == 15


@pytest.mark.parametrize("text, expected", [
    ("v0.1.0", (0, 1, 0)), ("1.20.3", (1, 20, 3)), (" v2.0.0 ", (2, 0, 0)),
    ("v1.2", None), ("v1.2.3-beta", None), ("nightly", None), ("", None),
])
def test_parse_version(text, expected):
    assert U.parse_version(text) == expected


@pytest.mark.parametrize("latest, current, newer", [
    ("0.2.0", "0.1.0", True), ("v0.10.0", "0.9.9", True), ("1.0.0", "0.99.99", True),
    ("0.1.0", "0.1.0", False), ("0.1.0", "0.2.0", False), ("이상한값", "0.1.0", False),
])
def test_is_newer_compares_numbers_not_text(latest, current, newer):
    assert U.is_newer(latest, current) is newer


# ------------------------------------------------------------ 릴리스 응답


def test_parse_release_reads_version_notes_and_own_assets_only():
    r = U.parse_release(release_json())
    assert r.version == "0.2.0" and "자동 업데이트" in r.notes and r.page.endswith("/tag/v0.2.0")
    assert [(a.name, a.url, a.size, a.sha256) for a in r.assets] == [
        ("mallang-repo-sync-macos-arm64.zip", BASE + "mallang-repo-sync-macos-arm64.zip", 300, "a" * 64),
        ("mallang-repo-sync-windows-x64.exe", BASE + "mallang-repo-sync-windows-x64.exe", 400, "b" * 64)]


@pytest.mark.parametrize("wrong", [{"size": 0}, {"size": None}, {"sha256": ""}, {"sha256": None}, {"sha256": "a" * 63}])
def test_file_without_size_or_hash_is_not_offered(wrong):
    data = release_json()
    data["files"][0].update(wrong)
    assert U.pick_asset(U.parse_release(data), "darwin") is None


def test_update_check_never_calls_the_github_api(monkeypatch):
    """로그인 없는 api.github.com 은 한 시간에 60번뿐이라 같은 공유기의 다른 앱이 다 쓰면 403 이 온다."""
    asked = []

    def fake(req, timeout):
        asked.append(req.full_url)
        return FakeResponse(json.dumps(release_json()).encode())

    monkeypatch.setattr(U, "_urlopen", fake)
    assert U.find_update("0.1.0", manual=True, get=U._http_get).version == "0.2.0"
    assert asked == ["https://github.com/leekh4232/mallang-repo-sync/releases/latest/download/latest.json"]


def test_app_reads_what_the_build_writes(tmp_path):
    """빌드가 만드는 목록 파일로 새 버전을 찾아 받기까지 된다."""
    body = app_zip()
    (tmp_path / "mallang-repo-sync-macos-arm64.zip").write_bytes(body)
    made = subprocess.run([sys.executable, ROOT / "tools/make_latest.py", "v0.2.0", tmp_path], check=True,
                          input="## 바뀐 점\n".encode(), stdout=subprocess.PIPE).stdout
    r = U.find_update("0.1.0", get=lambda url: made)
    assert r.version == "0.2.0" and r.notes == "## 바뀐 점"
    got = U.download(U.pick_asset(r, "darwin"), tmp_path / "new", opener=lambda req, timeout: FakeResponse(body))
    assert got.read_bytes() == body


def test_release_notes_are_for_this_version():
    from repo_sync import __version__
    assert (ROOT / "RELEASE_NOTES.md").read_text(encoding="utf-8").startswith(f"## {__version__}에서 바뀐 점\n")


def test_pick_asset_per_os():
    r = U.parse_release(release_json())
    assert U.pick_asset(r, "darwin").name == "mallang-repo-sync-macos-arm64.zip"
    assert U.pick_asset(r, "win32", arm=False).name == "mallang-repo-sync-windows-x64.exe"
    assert U.pick_asset(r, "linux") is None
    assert U.pick_asset(U.parse_release(release_json(files=[])), "darwin") is None


def test_pick_asset_on_arm_windows():
    r = U.parse_release(release_json())
    assert U.pick_asset(r, "win32", arm=True).name == "mallang-repo-sync-windows-x64.exe"  # ARM64 파일이 없는 릴리스
    arm = U.Asset("mallang-repo-sync-windows-arm64.exe", "https://example.com/arm64.exe", 10, "a" * 64)
    r = U.Release(r.version, r.notes, r.page, (*r.assets, arm))
    assert U.pick_asset(r, "win32", arm=True) is arm
    assert U.pick_asset(r, "win32", arm=False).name == "mallang-repo-sync-windows-x64.exe"
    assert U.pick_asset(r, "darwin", arm=True).name == "mallang-repo-sync-macos-arm64.zip"


@pytest.mark.skipif(sys.platform != "win32", reason="윈도우 전용")
def test_is_arm_windows_reads_the_real_machine():
    import winreg
    key = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
        assert U.is_arm_windows() == (winreg.QueryValueEx(k, "PROCESSOR_ARCHITECTURE")[0] == "ARM64")


def test_asset_names_match_the_build_workflow():
    workflow = (Path(__file__).parent.parent / ".github/workflows/build.yml").read_text(encoding="utf-8")
    for name in (*U.ASSET_NAMES.values(), U.ARM_WINDOWS_ASSET):
        assert f"asset: {name.removeprefix('mallang-')}\n" in workflow
    # hossam- 은 0.26.3 까지의 자동 업데이트가 찾는 이름. 맥과 윈도우에서 두 이름을 모두 만든다
    for prefix in ("mallang-", "hossam-"):
        assert len(re.findall(rf"(ditto|Copy-Item) .* {prefix}\$\{{\{{ matrix\.asset \}}\}}\n", workflow)) == 2


def test_fetch_latest_explains_what_went_wrong():
    def http(code):
        def get(url):
            raise urllib.error.HTTPError(url, code, "", None, None)
        return get

    def offline(url):
        raise urllib.error.URLError("no network")

    for bad, reason in ((http(404), "목록 파일이 없습니다"), (http(403), "HTTP 403"), (offline, "연결하지 못했습니다"),
                        (lambda url: b"<html>", "읽지 못했습니다"), (lambda url: b"[]", "읽지 못했습니다"),
                        (getter(release_json("nightly")), "읽지 못했습니다")):
        with pytest.raises(U.UpdateError, match=reason):
            U.fetch_latest(bad)


# ------------------------------------------------------------ 새 버전 찾기와 건너뛰기


def test_find_update_only_when_newer():
    assert U.find_update("0.1.0", get=getter(release_json())).version == "0.2.0"
    assert U.find_update("0.2.0", get=getter(release_json())) is None
    assert U.find_update("0.3.0", get=getter(release_json())) is None


def test_skipped_version_is_quiet_on_start_but_shown_on_manual_check():
    U.skip("0.2.0")
    assert settings.load()["update_skipped"] == "0.2.0"
    assert U.find_update("0.1.0", get=getter(release_json())) is None
    assert U.find_update("0.1.0", manual=True, get=getter(release_json())).version == "0.2.0"
    # 건너뛴 것보다 더 새 버전이 나오면 다시 알린다
    assert U.find_update("0.1.0", get=getter(release_json("0.3.0"))).version == "0.3.0"


# ------------------------------------------------------------ 받기와 확인


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def app_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mallang-repo-sync.app/Contents/MacOS/mallang-repo-sync", "#!/bin/sh\n")
    return buf.getvalue()


def asset_for(name: str, body: bytes, **kw) -> U.Asset:
    return U.Asset(name, BASE + name, kw.pop("size", len(body)), kw.pop("sha256", hashlib.sha256(body).hexdigest()))


def test_download_reports_progress_and_verifies(tmp_path):
    body = app_zip()
    seen = []
    path = U.download(asset_for("mallang-repo-sync-macos-arm64.zip", body), tmp_path, seen.append,
                      opener=lambda req, timeout: FakeResponse(body))
    assert path.read_bytes() == body and seen[-1] == (len(body), len(body))


@pytest.mark.parametrize("name, body, kw, message", [
    ("mallang-repo-sync-windows-x64.exe", b"MZ" + b"0" * 10, {"size": 99}, "크기"),
    ("mallang-repo-sync-windows-x64.exe", b"MZ" + b"0" * 10, {"sha256": "b" * 64}, "해시"),
    ("mallang-repo-sync-windows-x64.exe", b"<html>error</html>", {}, "실행 파일"),
    ("mallang-repo-sync-macos-arm64.zip", b"PK not a zip", {}, "zip"),
])
def test_download_rejects_wrong_size_hash_or_format(tmp_path, name, body, kw, message):
    with pytest.raises(U.UpdateError, match=message):
        U.download(asset_for(name, body, **kw), tmp_path, opener=lambda req, timeout: FakeResponse(body))
    assert not (tmp_path / name).exists()  # 잘못 받은 파일은 남기지 않는다


def test_download_rejects_zip_without_the_app(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "x")
    with pytest.raises(U.UpdateError, match="zip"):
        U.download(asset_for("mallang-repo-sync-macos-arm64.zip", buf.getvalue()), tmp_path,
                   opener=lambda req, timeout: FakeResponse(buf.getvalue()))


def test_download_cancel_and_network_error(tmp_path):
    body = b"MZ" + b"0" * (1 << 17)
    asset = asset_for("mallang-repo-sync-windows-x64.exe", body)
    with pytest.raises(U.Cancelled):
        U.download(asset, tmp_path, cancelled=lambda: True, opener=lambda req, timeout: FakeResponse(body))

    def offline(req, timeout):
        raise urllib.error.URLError("no network")

    with pytest.raises(U.UpdateError, match="받지 못했습니다"):
        U.download(asset, tmp_path, opener=offline)

    def cut(req, timeout):
        raise http.client.IncompleteRead(b"")

    with pytest.raises(U.UpdateError, match="받지 못했습니다"):
        U.download(asset, tmp_path, opener=cut)
    with pytest.raises(U.UpdateError, match="연결하지 못했습니다"):
        U.fetch_latest(lambda url: cut(url, 0))
    assert not (tmp_path / asset.name).exists()


# ------------------------------------------------------------ 바꿔 끼울 대상


def test_install_target(tmp_path):
    exe = tmp_path / "Applications" / "mallang-repo-sync.app" / "Contents" / "MacOS" / "mallang-repo-sync"
    exe.parent.mkdir(parents=True)
    assert U.install_target(str(exe), frozen=False, platform="darwin") is None  # 소스 실행
    assert U.install_target(str(exe), frozen=True, platform="darwin") == tmp_path / "Applications" / "mallang-repo-sync.app"
    assert U.install_target(str(tmp_path / "mallang-repo-sync.exe"), frozen=True, platform="win32") == tmp_path / "mallang-repo-sync.exe"
    moved = tmp_path / "AppTranslocation" / "X" / "d" / "mallang-repo-sync.app" / "Contents" / "MacOS" / "mallang-repo-sync"
    moved.parent.mkdir(parents=True)
    assert U.install_target(str(moved), frozen=True, platform="darwin") is None
    assert U.install_target("/usr/bin/mallang-repo-sync", frozen=True, platform="linux") is None


def test_install_target_needs_write_permission(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "access", lambda path, mode: False)
    assert U.install_target(str(tmp_path / "mallang-repo-sync.exe"), frozen=True, platform="win32") is None


def test_take_error_reads_once():
    assert U.take_error() == ""
    U.error_file().parent.mkdir(parents=True, exist_ok=True)
    U.error_file().write_text("\ufeff교체 실패\n", encoding="utf-8")  # PowerShell 은 BOM 을 붙여 쓴다
    assert U.take_error() == "교체 실패" and U.take_error() == ""


# ------------------------------------------------------------ 보조 스크립트


def test_windows_script_waits_replaces_restores_and_relaunches(tmp_path):
    s = U.windows_script(Path(r"C:\Users\O'Neil\앱\mallang-repo-sync.exe"), Path(r"C:\Temp\new.exe"), 4321,
                         Path(r"C:\cfg\update-error.txt"))
    assert "$exe = 'C:\\Users\\O''Neil\\앱\\mallang-repo-sync.exe'" in s  # 작은따옴표는 두 번 써서 넘긴다
    assert "Get-Process -Id 4321" in s
    order = [s.index(x) for x in ("Get-Process -Id", "Move-Item -LiteralPath $exe -Destination $old",
                                  "Move-Item -LiteralPath $new -Destination $exe",
                                  "Move-Item -LiteralPath $old -Destination $exe", "Set-Content -LiteralPath $err",
                                  "Start-Process -FilePath $exe")]
    assert order == sorted(order)
    assert "$old = \"$exe.old-\"" in s  # 옛 판으로 떠 있는 프로그램이 옛 파일을 잡고 있으면 다른 이름으로 옮긴다
    assert "Start-Process" not in U.windows_script(Path("a.exe"), Path("b.exe"), 1, Path("e"), relaunch=False)


def test_start_install_writes_powershell_script_with_bom(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: calls.append((args, kw)))
    for name in ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP"):
        monkeypatch.setattr(subprocess, name, 0, raising=False)
    new = tmp_path / "mallang-repo-sync-windows-x64.exe"
    U.start_install(Path(r"C:\앱\mallang-repo-sync.exe"), new, pid=7, platform="win32")
    script = tmp_path / "update.ps1"
    assert script.read_bytes().startswith(b"\xef\xbb\xbf") and "C:\\앱\\mallang-repo-sync.exe" in script.read_text("utf-8")
    args, kw = calls[0]
    assert args[0] == "powershell" and args[-1] == str(script)
    assert kw["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def fake_app(folder: Path, text: str) -> Path:
    """version.txt 로 어느 쪽인지 알아볼 수 있는 가짜 mallang-repo-sync.app."""
    app = folder / "mallang-repo-sync.app"
    binary = app / "Contents" / "MacOS" / "mallang-repo-sync"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    (app / "version.txt").write_text(text)
    return app


def zipped(app: Path, out: Path) -> Path:
    subprocess.run(["/usr/bin/ditto", "-c", "-k", "--keepParent", str(app), str(out)], check=True)
    return out


def ended_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="맥의 ditto 로 실제 교체를 해 본다")


@mac_only
def test_mac_script_replaces_app(tmp_path):
    # 경로에 공백·따옴표·한글이 있어도 된다
    installed = fake_app(tmp_path / "내 앱's 폴더", "old")
    work = tmp_path / "work"
    work.mkdir()
    archive = zipped(fake_app(tmp_path / "build", "new"), work / "mallang-repo-sync-macos-arm64.zip")
    p = U.start_install(installed, archive, pid=ended_pid(), platform="darwin", relaunch=False)
    assert p.wait(timeout=60) == 0, U.take_error()
    assert (installed / "version.txt").read_text() == "new"
    assert os.access(installed / "Contents" / "MacOS" / "mallang-repo-sync", os.X_OK)
    assert not Path(f"{installed}.old").exists() and not work.exists()  # 받은 파일과 임시 폴더도 남기지 않는다
    assert U.take_error() == ""


@mac_only
def test_mac_script_waits_for_the_app_to_exit(tmp_path):
    installed = fake_app(tmp_path / "apps", "old")
    work = tmp_path / "work"
    work.mkdir()
    archive = zipped(fake_app(tmp_path / "build", "new"), work / "a.zip")
    running = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        p = U.start_install(installed, archive, pid=running.pid, platform="darwin", relaunch=False)
        with pytest.raises(subprocess.TimeoutExpired):
            p.wait(timeout=2)
        assert (installed / "version.txt").read_text() == "old"  # 아직 손대지 않음
    finally:
        running.kill()
        running.wait()
    assert p.wait(timeout=60) == 0
    assert (installed / "version.txt").read_text() == "new"


@mac_only
def test_mac_script_keeps_old_app_when_archive_is_bad(tmp_path):
    installed = fake_app(tmp_path / "apps", "old")
    work = tmp_path / "work"
    work.mkdir()
    (work / "bad.zip").write_bytes(b"not a zip")
    p = U.start_install(installed, work / "bad.zip", pid=ended_pid(), platform="darwin", relaunch=False)
    assert p.wait(timeout=60) == 1
    assert (installed / "version.txt").read_text() == "old"
    assert "압축" in U.take_error() and not work.exists()


@mac_only
def test_mac_script_restores_old_app_when_new_one_cannot_be_placed(tmp_path):
    installed = fake_app(tmp_path / "apps", "old")
    work = tmp_path / "work"
    work.mkdir()
    archive = zipped(fake_app(tmp_path / "build", "new"), work / "a.zip")
    script = U.mac_script(installed, archive, ended_pid(), work, U.error_file(), relaunch=False)
    # 새 앱을 놓는 단계만 실패하게 만든다
    broken, n = re.subn(r'if ! mv "\$NEW" "\$APP"; then', 'if ! false; then', script)
    assert n == 1
    path = work / "update.sh"
    path.write_text(broken, encoding="utf-8")
    assert subprocess.run(["/bin/sh", str(path)], capture_output=True).returncode == 1
    assert (installed / "version.txt").read_text() == "old"
    assert not Path(f"{installed}.old").exists()
    assert "되돌렸습니다" in U.take_error()
