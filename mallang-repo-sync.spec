# PyInstaller 빌드 설정. 맥은 mallang-repo-sync.app, 윈도우는 mallang-repo-sync.exe 한 파일을 만든다.
#   pyinstaller --noconfirm mallang-repo-sync.spec
import re
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

version = re.search(r'__version__ = "(.+?)"', Path("repo_sync/__init__.py").read_text()).group(1)

# Pygments 는 파일 종류별 분석기와 색 구성을 이름으로 찾아 불러오므로, 자동 분석에 잡히지 않는다.
a = Analysis(["run.py"], pathex=["."], excludes=["tkinter", "pytest"],
             datas=[("repo_sync/assets/icon.png", "repo_sync/assets")],  # 창·트레이 아이콘
             hiddenimports=collect_submodules("pygments.lexers") + collect_submodules("pygments.styles"))
pyz = PYZ(a.pure)

if sys.platform == "darwin":
    from PyInstaller.utils.osx import sign_binary

    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="mallang-repo-sync", console=False)
    coll = COLLECT(exe, a.binaries, a.datas, name="mallang-repo-sync")
    app = BUNDLE(
        coll,
        name="mallang-repo-sync.app",
        # 바꾸면 macOS 가 다른 앱으로 보아 허용해 둔 권한이 끊긴다
        bundle_identifier="io.github.leekh4232.repo-sync",
        version=version,
        icon="repo_sync/assets/icon.icns",
        # Finder 는 CFBundleDisplayName 이 파일 이름과 같을 때만 아래 InfoPlist.strings 의 한글 이름을 보여 준다
        info_plist={"NSHighResolutionCapable": True, "CFBundleName": "말랑말랑 Repo Sync",
                    "CFBundleDisplayName": "mallang-repo-sync", "LSHasLocalizedDisplayName": True},
    )
    contents = Path(DISTPATH) / "mallang-repo-sync.app" / "Contents"
    for lang in ("ko", "en"):
        strings = contents / "Resources" / f"{lang}.lproj" / "InfoPlist.strings"
        strings.parent.mkdir(exist_ok=True)
        strings.write_text('CFBundleDisplayName = "말랑말랑 Repo Sync";\nCFBundleName = "말랑말랑 Repo Sync";\n', encoding="utf-8")
    # 0.26.3 까지의 자동 업데이트가 찾는 실행 파일 이름. AI 지침과 MCP 등록에 적힌 옛 경로도 이 이름으로 부른다
    (contents / "MacOS" / "hossam-repo-sync").symlink_to("mallang-repo-sync")
    sign_binary(str(contents.parent), deep=True)  # 묶은 뒤에 파일을 더했으므로 다시 서명한다
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="mallang-repo-sync", console=False,
              icon="repo_sync/assets/icon.ico")
