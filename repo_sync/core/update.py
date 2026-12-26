"""자동 업데이트: GitHub 릴리스에서 새 버전을 찾아 받고, 프로그램이 끝난 뒤 실행 파일을 바꿔 다시 시작한다.

실행 중인 자기 파일은 스스로 바꿀 수 없으므로, 바꾸는 일은 따로 띄운 보조 스크립트가 한다.
보조 스크립트는 프로그램이 끝나기를 기다렸다가 파일을 바꾸고, 실패하면 원래 파일을 되돌린 뒤
오류를 파일에 적어 둔다. 다시 시작한 프로그램이 그 파일을 읽어 알려 준다.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import truststore

from . import settings

REPO = "leekh4232/hossam-repo-sync"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
PAGE_URL = f"https://github.com/{REPO}/releases/latest"
_DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
# .github/workflows/build.yml 이 릴리스에 붙이는 파일 이름과 같아야 한다
ASSET_NAMES = {"darwin": "hossam-repo-sync-macos-arm64.zip", "win32": "hossam-repo-sync-windows-x64.exe"}
ARM_WINDOWS_ASSET = "hossam-repo-sync-windows-arm64.exe"
_MACHINE_ARM64 = 0xAA64  # IMAGE_FILE_MACHINE_ARM64
_APP_NAME = "hossam-repo-sync.app"  # zip 안의 앱 이름
_MAC_BINARY = "Contents/MacOS/hossam-repo-sync"


class UpdateError(Exception):
    pass


class Cancelled(UpdateError):
    pass


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str = ""  # GitHub 이 알려 줄 때만 있다


@dataclass(frozen=True)
class Release:
    version: str  # 앞의 v 를 뗀 것
    notes: str
    page: str
    assets: tuple[Asset, ...] = field(default_factory=tuple)


# ------------------------------------------------------------ 버전


def parse_version(text: str) -> tuple[int, int, int] | None:
    """`v1.2.3` 또는 `1.2.3` → (1, 2, 3). 그 밖의 모양은 None."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(latest: str, current: str) -> bool:
    a, b = parse_version(latest), parse_version(current)
    return a is not None and b is not None and a > b


# ------------------------------------------------------------ 릴리스 읽기


def parse_release(data: dict) -> Release | None:
    """GitHub API 의 릴리스 응답을 해석한다. 초안·시험판이거나 태그가 vX.Y.Z 꼴이 아니면 None."""
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    version = parse_version(str(data.get("tag_name", "")))
    if version is None:
        return None
    assets = []
    for a in data.get("assets") or []:
        url = str(a.get("browser_download_url", ""))
        if not url.startswith(_DOWNLOAD_PREFIX):
            continue  # 이 저장소의 릴리스 첨부 파일만 받는다
        digest = str(a.get("digest") or "")
        assets.append(Asset(str(a.get("name", "")), url, int(a.get("size") or 0),
                            digest.removeprefix("sha256:") if digest.startswith("sha256:") else ""))
    return Release(".".join(map(str, version)), str(data.get("body") or "").strip(),
                   str(data.get("html_url") or PAGE_URL), tuple(assets))


def _urlopen(req, timeout: float):
    """OS 의 인증서 저장소로 서버를 확인하며 연다.

    PyInstaller 로 묶은 프로그램에는 파이썬이 기본으로 찾는 인증서 묶음이 없어,
    그대로 열면 CERTIFICATE_VERIFY_FAILED 로 실패한다.
    """
    return urllib.request.urlopen(req, timeout=timeout, context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT))


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "hossam-repo-sync",
                                               "Accept": "application/vnd.github+json"})
    with _urlopen(req, timeout=15) as r:
        return r.read()


def fetch_latest(get=_http_get) -> Release | None:
    """가장 새 릴리스. 릴리스가 하나도 없으면 None, 네트워크 오류는 UpdateError."""
    try:
        raw = get(API_URL)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise UpdateError(f"GitHub 이 요청을 받지 않았습니다 (HTTP {e.code}).") from e
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise UpdateError(f"GitHub 에 연결하지 못했습니다.\n{e}") from e
    try:
        return parse_release(json.loads(raw))
    except ValueError as e:
        raise UpdateError("GitHub 의 응답을 읽지 못했습니다.") from e


def is_arm_windows() -> bool:
    """컴퓨터가 ARM64 Windows 인지. 변환된 x64 프로그램으로 돌고 있어도 컴퓨터의 실제 구조를 본다."""
    if sys.platform != "win32":
        return False
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32")
    process, native = ctypes.c_ushort(), ctypes.c_ushort()
    ok = kernel32.IsWow64Process2(ctypes.c_void_p(-1), ctypes.byref(process), ctypes.byref(native))  # -1 은 지금 프로그램
    return bool(ok) and native.value == _MACHINE_ARM64


def pick_asset(release: Release, platform: str | None = None, arm: bool | None = None) -> Asset | None:
    """이 컴퓨터에서 쓸 첨부 파일. ARM64 Windows 인데 그 파일이 없는 릴리스면 x64 파일을 쓴다. 없으면 None."""
    platform = platform or sys.platform
    found = {a.name: a for a in release.assets}
    if platform == "win32" and (is_arm_windows() if arm is None else arm) and ARM_WINDOWS_ASSET in found:
        return found[ARM_WINDOWS_ASSET]
    return found.get(ASSET_NAMES.get(platform))


# ------------------------------------------------------------ 건너뛴 버전


def skipped() -> str:
    return str(settings.load().get("update_skipped") or "")


def skip(version: str) -> None:
    data = settings.load()
    data["update_skipped"] = version
    settings.save(data)


def find_update(current: str, manual: bool = False, get=_http_get) -> Release | None:
    """current 보다 새 릴리스가 있으면 돌려준다.

    「이 버전 건너뛰기」로 넘긴 버전은 시작할 때의 자동 확인에서는 알리지 않는다.
    메뉴에서 직접 확인했을 때(manual)는 건너뛴 버전도 알린다.
    """
    release = fetch_latest(get)
    if release is None or not is_newer(release.version, current):
        return None
    if not manual and release.version == skipped():
        return None
    return release


# ------------------------------------------------------------ 받기


def verify(path: Path, asset: Asset) -> None:
    """받은 파일의 크기·해시·형식을 확인한다. 맞지 않으면 UpdateError."""
    size = path.stat().st_size
    if asset.size and size != asset.size:
        raise UpdateError(f"받은 파일의 크기가 다릅니다 ({size:,} / {asset.size:,} 바이트).")
    if asset.sha256:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != asset.sha256.lower():
            raise UpdateError("받은 파일이 릴리스에 올라간 파일과 다릅니다 (해시 불일치).")
    if asset.name.endswith(".zip"):
        ok = zipfile.is_zipfile(path)
        if ok:
            with zipfile.ZipFile(path) as z:
                ok = f"{_APP_NAME}/{_MAC_BINARY}" in z.namelist()
        if not ok:
            raise UpdateError("받은 파일이 Hossam Repo Sync 앱을 담은 zip 이 아닙니다.")
    elif asset.name.endswith(".exe"):
        with path.open("rb") as f:
            if f.read(2) != b"MZ":
                raise UpdateError("받은 파일이 Windows 실행 파일이 아닙니다.")


def download(asset: Asset, folder: Path, progress=None, cancelled=None, opener=_urlopen) -> Path:
    """첨부 파일을 folder 에 받고 확인까지 마친 경로를 돌려준다.

    progress(받은 바이트, 전체 바이트) 로 진행 상황을 알리고, cancelled() 가 참이면 멈춘다.
    """
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / asset.name
    req = urllib.request.Request(asset.url, headers={"User-Agent": "hossam-repo-sync"})
    try:
        with opener(req, timeout=30) as r, path.open("wb") as f:
            done = 0
            while chunk := r.read(1 << 16):
                if cancelled and cancelled():
                    raise Cancelled("받기를 취소했습니다.")
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress((done, asset.size))
        verify(path, asset)
    except UpdateError:
        path.unlink(missing_ok=True)
        raise
    except (OSError, ValueError, http.client.HTTPException) as e:
        path.unlink(missing_ok=True)
        raise UpdateError(f"업데이트 파일을 받지 못했습니다.\n{e}") from e
    return path


# ------------------------------------------------------------ 바꿔 끼우기


def is_frozen() -> bool:
    """PyInstaller 로 만든 실행 파일로 돌고 있는지. 소스로 실행 중이면 거짓."""
    return bool(getattr(sys, "frozen", False))


def install_target(executable: str | None = None, frozen: bool | None = None,
                   platform: str | None = None) -> Path | None:
    """바꿔 끼울 대상(맥은 .app 폴더, 윈도우는 exe). 스스로 바꿀 수 없는 실행 방식이면 None.

    소스로 실행 중이거나, 맥에서 앱이 읽기 전용 임시 위치(App Translocation)에서 돌고 있으면 바꾸지 않는다.
    """
    frozen = is_frozen() if frozen is None else frozen
    platform = platform or sys.platform
    if not frozen:
        return None
    exe = Path(executable or sys.executable)
    if platform == "win32":
        target = exe
    elif platform == "darwin":
        target = next((p for p in exe.parents if p.suffix == ".app"), None)
        if target is None or "AppTranslocation" in target.parts:
            return None
    else:
        return None
    return target if os.access(target.parent, os.W_OK) else None


def error_file() -> Path:
    return settings.config_dir() / "update-error.txt"


def take_error() -> str:
    """지난 업데이트가 실패해 보조 스크립트가 남긴 오류. 읽고 나면 지운다. 없으면 빈 문자열."""
    path = error_file()
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""
    path.unlink(missing_ok=True)
    return text


def _sh(value) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


def _ps(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def mac_script(app: Path, archive: Path, pid: int, work: Path, error: Path, relaunch: bool = True) -> str:
    """맥용 보조 스크립트(sh). 앱이 끝나기를 기다렸다가 zip 을 풀어 .app 을 바꾸고 다시 연다."""
    return f"""#!/bin/sh
APP={_sh(app)}
ZIP={_sh(archive)}
WORK={_sh(work)}
ERR={_sh(error)}
PID={int(pid)}
NEW="$WORK/new/{_APP_NAME}"
OLD="$APP.old"

finish() {{
    rm -rf "$WORK/new" "$ZIP" "$WORK/update.sh" "$WORK/update.log"
    rmdir "$WORK" 2>/dev/null
    {'open "$APP"' if relaunch else ':'}
    exit "$1"
}}
fail() {{
    mkdir -p "$(dirname "$ERR")"
    printf '%s\\n' "$1" > "$ERR"
    finish 1
}}

i=0
while kill -0 "$PID" 2>/dev/null; do
    i=$((i + 1))
    [ "$i" -gt 120 ] && fail "프로그램이 끝나지 않아 업데이트하지 못했습니다."
    sleep 0.5
done

rm -rf "$WORK/new"
/usr/bin/ditto -x -k "$ZIP" "$WORK/new" || fail "받은 파일의 압축을 풀지 못했습니다."
[ -x "$NEW/{_MAC_BINARY}" ] || fail "받은 파일 안에 실행할 수 있는 앱이 없습니다."
/usr/bin/xattr -dr com.apple.quarantine "$NEW" 2>/dev/null

rm -rf "$OLD"
mv "$APP" "$OLD" || fail "지금 앱을 옮기지 못했습니다. 앱이 있는 폴더에 쓸 권한이 있는지 확인하세요."
if ! mv "$NEW" "$APP"; then
    rm -rf "$APP"
    mv "$OLD" "$APP"
    fail "새 앱을 제자리에 놓지 못해 원래 앱으로 되돌렸습니다."
fi
rm -rf "$OLD"
finish 0
"""


def windows_script(exe: Path, new: Path, pid: int, error: Path, relaunch: bool = True) -> str:
    """윈도우용 보조 스크립트(PowerShell). 프로그램이 끝나기를 기다렸다가 exe 를 바꾸고 다시 실행한다."""
    return f"""$exe = {_ps(exe)}
$new = {_ps(new)}
$err = {_ps(error)}
$old = "$exe.old"
try {{
    for ($i = 0; $i -lt 120 -and (Get-Process -Id {int(pid)} -ErrorAction SilentlyContinue); $i++) {{
        Start-Sleep -Milliseconds 500
    }}
    # 한 파일로 묶은 실행 파일은 뒷정리가 끝날 때까지 잠겨 있으므로 풀릴 때까지 다시 해 본다
    Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue
    # 지난 업데이트 전부터 떠 있는 프로그램(AI 도구가 띄운 MCP 서버 등)이 옛 파일을 잡고 있으면 지우지 못한다.
    # 그때는 다른 이름으로 옮기고, 지난번에 그렇게 남은 파일은 이번에 지워 본다
    Get-ChildItem -LiteralPath (Split-Path -Parent $exe) -Filter ((Split-Path -Leaf $exe) + '.old-*') -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $old) {{ $old = "$exe.old-" + (Get-Date -Format 'yyyyMMddHHmmss') }}
    $moved = $false
    for ($i = 0; $i -lt 60 -and -not $moved; $i++) {{
        try {{
            Move-Item -LiteralPath $exe -Destination $old -Force -ErrorAction Stop
            $moved = $true
        }} catch {{
            Start-Sleep -Milliseconds 500
        }}
    }}
    if (-not $moved) {{ throw '프로그램이 끝나지 않아 실행 파일을 바꾸지 못했습니다. AI 도구(Claude Code·Codex)가 띄운 Hossam Repo Sync MCP 서버가 떠 있으면 그 대화를 닫고 다시 업데이트하세요.' }}
    try {{
        Move-Item -LiteralPath $new -Destination $exe -ErrorAction Stop
    }} catch {{
        Move-Item -LiteralPath $old -Destination $exe -Force
        throw '새 실행 파일을 제자리에 놓지 못해 원래 파일로 되돌렸습니다.'
    }}
    Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue
}} catch {{
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $err) | Out-Null
    Set-Content -LiteralPath $err -Value $_.Exception.Message -Encoding UTF8
}}
Remove-Item -LiteralPath $new, $PSCommandPath -Force -ErrorAction SilentlyContinue
try {{ [IO.Directory]::Delete((Split-Path -Parent $new)) }} catch {{ }}  # 비어 있을 때만 지워진다
{'Start-Process -FilePath $exe' if relaunch else ''}
"""


def start_install(target: Path, downloaded: Path, pid: int | None = None, platform: str | None = None,
                  relaunch: bool = True) -> subprocess.Popen:
    """보조 스크립트를 만들어 따로 띄운다. 부른 쪽은 곧바로 프로그램을 끝내야 한다."""
    platform = platform or sys.platform
    pid = os.getpid() if pid is None else pid
    work = downloaded.parent
    env = dict(os.environ)
    # PyInstaller 로 묶은 프로그램이 넘겨주는 실행 환경을 새 프로그램이 물려받지 않게 한다
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if platform == "win32":
        script = work / "update.ps1"
        script.write_text(windows_script(target, downloaded, pid, error_file(), relaunch), encoding="utf-8-sig")
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        return subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                                env=env, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    script = work / "update.sh"
    script.write_text(mac_script(target, downloaded, pid, work, error_file(), relaunch), encoding="utf-8")
    log = (work / "update.log").open("wb")
    return subprocess.Popen(["/bin/sh", str(script)], env=env, start_new_session=True, close_fds=True,
                            stdin=subprocess.DEVNULL, stdout=log, stderr=log)


def work_dir() -> Path:
    """받은 파일과 보조 스크립트를 둘 임시 폴더."""
    return Path(tempfile.mkdtemp(prefix="hossam-repo-sync-update-"))
