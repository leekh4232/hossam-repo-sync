"""프로그램 시작점."""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import QLibraryInfo, QTimer, QTranslator
from PySide6.QtWidgets import QApplication

from .core import settings
from .core.proc import forget_outer_repo


def isolate_children() -> None:
    """이 프로그램이 띄운 Claude·터미널·VS Code 가 다시 띄운 이 실행 파일(MCP 서버, 명령줄)이 이 프로세스의
    임시 폴더(윈도우의 _MEI…)를 함께 쓰지 않게 한다. 함께 쓰면 업데이트로 이 프로그램이 끝나 폴더가 지워질 때
    …\\base_library.zip 을 못 찾아 깨진다. os.startfile·Qt 처럼 환경을 따로 줄 수 없는 경로가 있어 이 프로세스 환경에 넣는다.
    같은 까닭으로, 다른 저장소를 가리키는 git 환경 변수도 여기서 지운다.
    """
    forget_outer_repo(os.environ)
    if getattr(sys, "frozen", False):
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"


def use_korean(app: QApplication) -> None:
    """Qt 가 스스로 넣는 글(확인 창의 「예」「취소」 단추, 글 칸의 오른쪽 클릭 메뉴 등)을 한국어로 바꾼다."""
    translator = QTranslator(app)
    translator.load("qtbase_ko", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))
    app.installTranslator(translator)


def main() -> int:
    isolate_children()
    from . import cli

    # 명령(status, sync, mcp …)으로 부르면 창을 띄우지 않고 명령줄로 처리한다. 앱 이름 바꾸기·중복 실행 막기도 거치지 않는다
    # 없는 명령도 명령줄이 잘못 부름으로 알린다. 실행 파일에 폴더를 끌어다 놓으면 오는 절대 경로는 예전처럼 창을 연다
    first = sys.argv[1] if len(sys.argv) > 1 else "-"
    if first in ("-h", "--help") or not (first.startswith("-") or os.path.isabs(first)):
        return cli.main(sys.argv[1:])
    from .core import appname

    # 옛 이름이나 받은 그대로의 이름이면 지금 이름으로 바꾸고 새 경로로 다시 시작한다
    if appname.migrate(sys.argv):
        return 0
    app = QApplication(sys.argv)
    app.setApplicationName("말랑말랑 Repo Sync")
    use_korean(app)
    if sys.platform == "win32":
        # 작업 표시줄이 파이썬이 아니라 이 프로그램의 아이콘으로 묶어 보여 주게 한다
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("io.github.leekh4232.repo-sync")
    from .ui import theme
    from .ui.common import app_icon, is_running, run_async

    app.setWindowIcon(app_icon())  # 모든 창과 작업 표시줄·Dock 의 아이콘

    theme.apply(app)
    from . import single
    from .core import autostart

    # 이미 실행 중이면 그 창을 띄우고 끝낸다. 컴퓨터를 켤 때 자동 시작한 경우에는 창을 띄우지 않는다
    # 잠금 이름을 바꾸면 0.26.3 이하의 창과 함께 켜져 같은 저장소를 두 번 동기화하므로 그대로 둔다
    instance = single.acquire(single.default_name("hossam-repo-sync"),
                              b"tray" if autostart.TRAY_FLAG in sys.argv else b"open", settings.config_dir())
    if instance is None:
        return 0
    settings.adopt_old_dir()
    appname.keep_old_path()
    from .core import mcp_setup, ssh
    from .ui.main_window import MainWindow

    broken = settings.set_aside_broken()
    ssh.load_saved()
    try:
        autostart.refresh()
    except OSError:
        pass  # 자동 시작을 고치지 못해도 프로그램은 쓸 수 있어야 한다

    window = MainWindow()
    instance.on_message(lambda m: window.show_window() if m == b"open" else None)
    # 컴퓨터를 켤 때 자동으로 시작한 경우에는 트레이에만 둔다
    if autostart.TRAY_FLAG in sys.argv and window.tray is not None:
        window.hide_to_tray()
    else:
        window.show()
    # 창이 뜬 뒤에 지난 업데이트의 실패를 알리고, 새 버전을 백그라운드에서 확인한다
    # 시작할 때의 정기작업은 그 알림을 닫은 뒤에 할지 묻는다
    def opened() -> None:
        window.show_settings_error(broken)
        window.show_update_error()
        if window.automation.sync_on_start:
            window.ask_start_sync()

    QTimer.singleShot(0, opened)
    if window.automation.update_check:
        QTimer.singleShot(2000, lambda: window.check_update(manual=False))
    QTimer.singleShot(5000, lambda: run_async(mcp_setup.adopt_old))
    code = app.exec()
    if is_running():  # 응답 없는 원격을 기다리는 작업이 남아 있으면 정상 종료는 그것이 끝날 때까지 멈춘다
        if window.tray is not None:
            window.tray.hide()  # 그냥 끝내면 윈도우의 트레이에 아이콘이 남는다
        os._exit(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
