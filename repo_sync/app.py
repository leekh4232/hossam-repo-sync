"""프로그램 시작점."""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from .core import repos, settings


def _first_home() -> Path | None:
    """처음 실행할 때 홈 폴더를 고르게 한다."""
    default = settings.DEFAULT_HOME
    QMessageBox.information(
        None, "Hossam Repo Sync",
        "관리할 git 저장소들이 들어 있는 홈 폴더를 고르세요.\n"
        f"기본값은 {default} 이며, 나중에 「관리 대상」에서 관리 폴더를 더하거나 저장소를 하나씩 등록할 수 있습니다.")
    start = default if default.is_dir() else Path.home()
    chosen = QFileDialog.getExistingDirectory(None, "홈 폴더 선택", str(start))
    if chosen:
        return Path(chosen)
    return default if default.is_dir() else None


def main() -> int:
    from . import cli

    # 명령(status, sync, mcp …)으로 부르면 창을 띄우지 않고 명령줄로 처리한다. 앱 이름 바꾸기·중복 실행 막기도 거치지 않는다
    if len(sys.argv) > 1 and sys.argv[1] in (*cli.COMMANDS, "-h", "--help"):
        return cli.main(sys.argv[1:])
    from .core import appname

    # 옛 이름(hossam-repo-sync)으로 설치된 앱이면 새 이름으로 바꾸고 새 경로로 다시 시작한다
    if appname.migrate(sys.argv):
        return 0
    app = QApplication(sys.argv)
    app.setApplicationName("Hossam Repo Sync")
    if sys.platform == "win32":
        # 작업 표시줄이 파이썬이 아니라 이 프로그램의 아이콘으로 묶어 보여 주게 한다
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("io.github.leekh4232.repo-sync")
    from .ui import theme
    from .ui.common import app_icon

    app.setWindowIcon(app_icon())  # 모든 창과 작업 표시줄·Dock 의 아이콘

    theme.apply(app)
    from . import single
    from .core import autostart

    # 이미 실행 중이면 그 창을 띄우고 끝낸다. 컴퓨터를 켤 때 자동 시작한 경우에는 창을 띄우지 않는다
    instance = single.acquire(single.default_name("hossam-repo-sync"),
                              b"tray" if autostart.TRAY_FLAG in sys.argv else b"open", settings.config_dir())
    if instance is None:
        return 0
    home = settings.get_home()
    config = repos.load()
    # 관리 폴더가 하나도 없고 개별 저장소도 없을 때만 처음처럼 고르게 한다
    if not any(r.is_dir() for r in config.roots) and not config.repos:
        home = _first_home()
        if home is None:
            return 0
        settings.set_home(home)  # 관리 폴더를 저장한 적이 없으면 이 값이 관리 폴더가 된다
        config = repos.load()
        if all(repos.real(r) != repos.real(home) for r in config.roots):
            config.add_root(home)
            repos.save(config)

    from .core import ssh
    from .ui.main_window import MainWindow

    ssh.load_saved()
    try:
        autostart.refresh()
    except OSError:
        pass  # 자동 시작을 고치지 못해도 프로그램은 쓸 수 있어야 한다

    window = MainWindow(home)
    instance.on_message(lambda m: window.show_window() if m == b"open" else None)
    # 컴퓨터를 켤 때 자동으로 시작한 경우에는 트레이에만 둔다
    if not (autostart.TRAY_FLAG in sys.argv and window.tray is not None):
        window.show()
    # 창이 뜬 뒤에 지난 업데이트의 실패를 알리고, 새 버전을 백그라운드에서 확인한다
    # 시작할 때의 정기작업은 그 알림을 닫은 뒤에 할지 묻는다
    def opened() -> None:
        window.show_update_error()
        if window.automation.sync_on_start:
            window.ask_start_sync()

    QTimer.singleShot(0, opened)
    if window.automation.update_check:
        QTimer.singleShot(2000, lambda: window.check_update(manual=False))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
