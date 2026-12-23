"""「불편한 점 보내기」 창: 제목과 내용을 받아 GitHub 이슈로 등록한다."""
from __future__ import annotations

from html import escape

from PySide6.QtCore import QSysInfo, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout, QLineEdit, QMessageBox, QPlainTextEdit,
                               QVBoxLayout)

from .. import __version__
from ..core import feedback as F
from ..core.credential import CredentialError
from .common import button, label, run_async


def _link(url: str, text: str) -> str:
    return f'<a href="{escape(url)}">{escape(text)}</a>'


def _html(text: str) -> str:
    return escape(text).replace("\n", "<br>")


_MAYBE = ("이미 등록됐을 수 있습니다. 다시 보내면 같은 이슈가 두 개 생길 수 있으니 먼저 "
          + _link(F.ISSUES_PAGE, "이슈 목록") + "을 확인하세요.")


class FeedbackDialog(QDialog):
    """주 창이 하나만 만들어 두고 다시 연다. 닫아도 쓰던 글이 남고, 파일에도 적어 앱을 다시 켜도 이어 쓴다."""

    def __init__(self, parent, account: F.Account | None = None):
        super().__init__(parent)
        self.setWindowTitle("불편한 점 보내기")
        self.resize(620, 560)
        self.account = account or F.Account()
        self.about = f"Hossam Repo Sync {__version__} · {QSysInfo.prettyProductName()}"
        self.job: F.Job | None = None  # 진행 중인 보내기
        self._login_url = ""
        draft = F.load_draft()
        self.uncertain = draft.uncertain

        notice = label("이 앱의 GitHub 저장소에 공개 이슈로 등록됩니다. 제목과 내용, 보낸 GitHub 계정은 누구나 볼 수 있으니 "
                       "비밀번호나 개인 정보는 적지 마세요.", "notice")
        notice.setWordWrap(True)
        self.title = QLineEdit(draft.title)
        self.title.setMaxLength(F.TITLE_MAX)
        self.title.setPlaceholderText("한 줄로 줄인 제목")
        self.body = QPlainTextEdit(draft.body)
        self.body.setPlaceholderText("무엇을 하다가 어떤 점이 불편했는지 적어 주세요.")
        self.body.setTabChangesFocus(True)
        about = label(f"함께 보내는 정보(이것뿐입니다): {self.about}", "muted")
        about.setWordWrap(True)

        self.login = QFrame()
        self.login.setObjectName("card")
        self.code = label(name="title")
        self.code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        how = label("GitHub 로그인이 필요합니다. 브라우저에서 열린 페이지에 이 코드를 입력하고 허용하면 이어서 보냅니다.")
        how.setWordWrap(True)
        code_row = QHBoxLayout()
        code_row.addWidget(self.code)
        code_row.addStretch()
        code_row.addWidget(button("코드 복사", self._copy_code))
        code_row.addWidget(button("브라우저 다시 열기", self._open_login))
        login_lay = QVBoxLayout(self.login)
        login_lay.setContentsMargins(14, 12, 14, 12)
        login_lay.addWidget(how)
        login_lay.addLayout(code_row)
        self.login.hide()

        self.status = label()
        self.status.setTextFormat(Qt.TextFormat.RichText)
        self.status.setOpenExternalLinks(True)
        self.status.setWordWrap(True)
        self.who = label(name="muted")
        self.sign_out_btn = button("로그아웃", self._sign_out)
        self.close_btn = button("닫기", self._close_or_cancel)
        self.send_btn = button("전송", self._send, "primary")
        row = QHBoxLayout()
        row.addWidget(self.who)
        row.addWidget(self.sign_out_btn)
        row.addStretch()
        row.addWidget(self.close_btn)
        row.addWidget(self.send_btn)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)
        lay.addWidget(notice)
        lay.addWidget(label("제목", "section"))
        lay.addWidget(self.title)
        lay.addWidget(label("내용", "section"))
        lay.addWidget(self.body, 1)
        lay.addWidget(about)
        lay.addWidget(self.login)
        lay.addWidget(self.status)
        lay.addLayout(row)

        self.title.textChanged.connect(self._sync_controls)
        self.sign_out_btn.hide()
        self._sync_controls()
        self._show_account()
        if self.uncertain:
            self.status.setText("지난번에 보낸 글의 결과를 받지 못했습니다. " + _MAYBE)
        QApplication.instance().aboutToQuit.connect(self._stop)

    # ------------------------------------------------------------ 화면 상태

    def _sync_controls(self) -> None:
        busy = self.job is not None
        self.title.setReadOnly(busy)
        self.body.setReadOnly(busy)
        self.sign_out_btn.setEnabled(not busy)
        self.send_btn.setEnabled(not busy and bool(self.title.text().strip()))
        self.close_btn.setText("취소" if busy else "닫기")

    def _show_account(self) -> None:
        run_async(self.account.signed_in, self._account_checked)

    def _account_checked(self, signed_in: bool) -> None:
        self.sign_out_btn.setVisible(signed_in)
        if not signed_in:
            self.who.setText("GitHub 로그인 안 됨 (전송할 때 로그인)")
        elif self.account.saved:
            self.who.setText("GitHub 로그인됨")
        else:
            self.who.setText("GitHub 로그인됨 (앱을 끄면 로그아웃)")
            self.who.setToolTip("이 컴퓨터의 자격 증명 저장소를 쓸 수 없어 로그인 정보를 저장하지 않았습니다.")

    # ------------------------------------------------------------ 보내기

    def _draft(self) -> F.Draft:
        return F.Draft(self.title.text(), self.body.toPlainText(), self.uncertain)

    def _send(self) -> None:
        if self.uncertain and not self._confirm_again():
            return
        self.job = job = F.Job()
        account, draft, about = self.account, self._draft(), self.about
        F.save_draft(draft)

        def work(progress):
            try:
                return F.send(account, job, draft, about, progress)
            except F.FeedbackError as e:
                return e  # run_async 는 오류의 글만 넘기므로, 종류를 가리려고 값으로 돌려준다

        def current(fn):
            """취소한 뒤에 늦게 온 알림은 버린다."""
            return lambda value: fn(value) if self.job is job else None

        self.status.setText("GitHub 로그인을 확인하는 중…")
        self._sync_controls()
        run_async(work, current(self._sent), current(self._crashed), current(self._progress))

    def _progress(self, code: F.DeviceCode | None) -> None:
        self.login.setVisible(code is not None)
        self.close_btn.setEnabled(code is not None)  # 보내기 시작한 뒤에는 취소할 수 없다
        if code is None:
            self.status.setText("GitHub 에 보내는 중…")
            return
        self.code.setText(code.user_code)
        self._login_url = code.url
        self.status.setText("브라우저에서 로그인을 마치기를 기다리는 중…")
        self._open_login()

    def _sent(self, result: F.Issue | F.FeedbackError) -> None:
        self._finish()
        if isinstance(result, F.Issue):
            self._clear()
            self.status.setText("보냈습니다. " + _link(result.url, f"이슈 #{result.number} 보기"))
        elif isinstance(result, F.MaybeRegistered):
            self.uncertain = True
            self.status.setText(f"{_html(str(result))} {_MAYBE}")
        else:
            self.status.setText(f"{_html(str(result))}<br>쓴 글은 그대로 있습니다.")

    def _crashed(self, _message: str) -> None:
        """예상하지 못한 오류. 오류 글에 토큰이 섞일 수 있어 내용은 보여 주지 않는다."""
        if self.job.posting:
            self._sent(F.MaybeRegistered("보내는 중에 예상하지 못한 오류가 났습니다."))
        else:
            self._sent(F.FeedbackError("예상하지 못한 오류로 보내지 못했습니다."))

    def _finish(self) -> None:
        self.job = None
        self.login.hide()
        self.close_btn.setEnabled(True)
        self._sync_controls()
        self._show_account()

    def _clear(self) -> None:
        self.uncertain = False
        self.title.clear()
        self.body.clear()
        F.save_draft(self._draft())

    def _confirm_again(self) -> bool:
        """앞서 보낸 글이 등록됐는지 모를 때, 그래도 다시 보낼지 묻는다."""
        box = QMessageBox(QMessageBox.Icon.Warning, "불편한 점 보내기", "앞서 보낸 글이 이미 등록됐을 수 있습니다.", parent=self)
        box.setInformativeText("다시 보내면 같은 이슈가 두 개 생길 수 있습니다. 이슈 목록에서 먼저 확인하세요.")
        page = box.addButton("이슈 목록 보기", QMessageBox.ButtonRole.AcceptRole)
        again = box.addButton("다시 보내기", QMessageBox.ButtonRole.DestructiveRole)
        clear = box.addButton("등록됐으니 글 지우기", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(page)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is page:
            QDesktopServices.openUrl(QUrl(F.ISSUES_PAGE))
        elif clicked is clear:
            self._clear()
            self.status.clear()
        return clicked is again

    # ------------------------------------------------------------ 로그인

    def _copy_code(self) -> None:
        QGuiApplication.clipboard().setText(self.code.text())
        self.status.setText("코드를 복사했습니다. 브라우저에서 로그인을 마치기를 기다리는 중…")

    def _open_login(self) -> None:
        QDesktopServices.openUrl(QUrl(self._login_url))

    def _sign_out(self) -> None:
        def work() -> bool:
            try:
                self.account.sign_out()
            except CredentialError:
                return False
            return True

        def done(ok: bool) -> None:
            self._show_account()
            self.status.setText(
                ("이 컴퓨터의 로그인 정보를 지웠습니다. " if ok else "이 컴퓨터의 자격 증명 저장소에서 로그인 정보를 지우지 못했습니다. ")
                + "앱에 준 허용까지 거두려면 " + _link(F.REVOKE_PAGE, "GitHub 설정") + "에서 해제하세요.")

        run_async(work, done)

    # ------------------------------------------------------------ 취소와 닫기

    def _stop(self) -> bool:
        """진행 중인 보내기를 취소하고 쓰던 글을 남긴다. 이미 보내기 시작했으면 아무것도 바꾸지 않고 False."""
        if self.job is not None:
            if not self.job.cancel():
                return False  # 글은 보내기 직전에 「등록됐는지 모름」으로 적어 두었다
            self._finish()
        F.save_draft(self._draft())
        return True

    def _close_or_cancel(self) -> None:
        if self.job is None:
            self.reject()
        elif self._stop():
            self.status.setText("취소했습니다. 쓴 글은 그대로 있습니다.")

    def reject(self) -> None:  # Esc 와 창 닫기도 여기로 온다
        if self._stop():
            if not self.uncertain:  # 이미 등록됐을 수 있다는 안내는 다시 열 때도 보여 준다
                self.status.clear()
            super().reject()
        else:
            self.status.setText("이미 GitHub 에 보내는 중입니다. 결과를 받은 뒤에 닫을 수 있습니다.")
