# PyInstaller 빌드 설정. 맥은 hossam-repo-sync.app, 윈도우는 hossam-repo-sync.exe 한 파일을 만든다.
#   pyinstaller --noconfirm hossam-repo-sync.spec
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
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="hossam-repo-sync", console=False)
    coll = COLLECT(exe, a.binaries, a.datas, name="hossam-repo-sync")
    app = BUNDLE(
        coll,
        name="hossam-repo-sync.app",
        bundle_identifier="io.github.leekh4232.repo-sync",
        version=version,
        icon="repo_sync/assets/icon.icns",
        # 앱 파일 이름(hossam-repo-sync.app)은 그대로 둔다. 이전 버전의 자동 업데이트가 zip 안에서 이 이름을 찾는다
        info_plist={"NSHighResolutionCapable": True, "CFBundleName": "Hossam Repo Sync",
                    "CFBundleDisplayName": "Hossam Repo Sync"},
    )
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="hossam-repo-sync", console=False,
              icon="repo_sync/assets/icon.ico")
