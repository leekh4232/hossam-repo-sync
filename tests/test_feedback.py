"""불편한 점 보내기: 로그인, 토큰 갱신, 이슈 등록, 쓰던 글. 실제 GitHub 과 자격 증명 저장소에는 닿지 않는다."""
import json
import time
import urllib.error
import urllib.parse
from types import SimpleNamespace

import pytest

from repo_sync.core import credential
from repo_sync.core import feedback as F

CODE = {"device_code": "DEV-SECRET", "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
        "expires_in": 900, "interval": 5}
TOKEN = {"access_token": "ghu_new", "expires_in": 28800, "refresh_token": "ghr_new",
         "refresh_token_expires_in": 15897600}
CREATED = {"number": 12, "html_url": f"https://github.com/{F.REPO}/issues/12"}
DRAFT = F.Draft("제목", "내용")


class Store:
    """메모리에만 두는 자격 증명 저장소. broken 이면 쓸 수 없는 저장소 흉내를 낸다."""

    def __init__(self, tokens=None, broken=False):
        self.value, self.broken = json.dumps(tokens) if tokens else None, broken

    def _use(self):
        if self.broken:
            raise credential.CredentialError("잠김")

    def exists(self):
        self._use()
        return self.value is not None

    def load(self):
        self._use()
        return self.value

    def save(self, value):
        self._use()
        self.value = value

    def delete(self):
        self._use()
        self.value = None


def stored(access_left=3600, refresh_left=86400):
    return dict(access="ghu_old", access_until=time.time() + access_left,
                refresh="ghr_old", refresh_until=time.time() + refresh_left)


@pytest.fixture
def server(monkeypatch):
    """정해 둔 차례대로 답하는 가짜 서버. 답은 dict(200), (상태, dict), (상태, dict, 헤더), 예외 중 하나."""
    s = SimpleNamespace(answers=[], calls=[], waits=[])

    def post(url, data, headers):
        s.calls.append((url, data.decode(), headers))
        answer = s.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body, *extra = answer if isinstance(answer, tuple) else (200, answer)
        return status, extra[0] if extra else {}, json.dumps(body).encode()

    def wait(job, seconds):
        s.waits.append(seconds)
        job.check()

    monkeypatch.setattr(F, "_http_post", post)
    monkeypatch.setattr(F.Job, "wait", wait)
    monkeypatch.setattr(F, "CLIENT_ID", "test-client")
    return s


def send(account, progress=None, draft=DRAFT, job=None):
    return F.send(account, job or F.Job(), draft, "앱 1.0 · OS 1", progress or (lambda _state: None))


def test_first_send_signs_in_then_registers(server):
    store, seen = Store(), []
    server.answers = [CODE, {"error": "authorization_pending"}, {"error": "slow_down", "interval": 10}, TOKEN,
                      (201, CREATED)]
    assert send(F.Account(store), seen.append) == F.Issue(12, CREATED["html_url"])
    assert seen == [F.DeviceCode("ABCD-1234", CODE["verification_uri"]), None]
    assert server.waits == [5, 5, 10]
    assert json.loads(store.value)["refresh"] == "ghr_new"
    url, data, headers = server.calls[-1]
    assert url == f"https://api.github.com/repos/{F.REPO}/issues" and headers["Authorization"] == "Bearer ghu_new"
    assert json.loads(data) == {"title": "제목", "body": "내용\n\n---\n\n앱 1.0 · OS 1"}
    assert F.load_draft() == F.Draft()


@pytest.mark.parametrize("error, text", [("expired_token", "시간이 지났습니다"), ("access_denied", "취소했습니다"),
                                         ("incorrect_device_code", "incorrect_device_code")])
def test_sign_in_failures_tell_why_without_secrets(server, error, text):
    server.answers = [CODE, {"error": error}]
    with pytest.raises(F.FeedbackError, match=text) as e:
        send(F.Account(Store()))
    assert "DEV-SECRET" not in str(e.value)


def test_disabled_device_flow_tells_why_and_keeps_draft(server):
    server.answers = [(400, {"error": "device_flow_disabled"})]
    F.save_draft(DRAFT)
    with pytest.raises(F.FeedbackError, match="GitHub 로그인이 꺼져 있습니다"):
        send(F.Account(Store()))
    assert F.load_draft() == DRAFT


def test_sign_in_survives_short_disconnection(server):
    server.answers = [CODE, OSError("끊김"), TOKEN, (201, CREATED)]
    assert send(F.Account(Store())).number == 12
    assert server.waits == [5, 10]


def test_cancel_during_sign_in_keeps_nothing(server):
    store, job = Store(), F.Job()
    server.answers = [CODE]
    with pytest.raises(F.Cancelled):
        send(F.Account(store), lambda _code: job.cancel(), job=job)
    assert store.value is None and len(server.calls) == 1


def test_cancel_is_refused_once_posting_started():
    job = F.Job()
    job.start_post()
    assert not job.cancel()


def test_refresh_replaces_both_tokens(server):
    store = Store(stored(access_left=10))
    server.answers = [TOKEN]
    account = F.Account(store)
    assert account.token() == "ghu_new" and account.token() == "ghu_new"
    assert len(server.calls) == 1
    sent = dict(urllib.parse.parse_qsl(server.calls[0][1]))
    assert sent == {"client_id": "test-client", "grant_type": "refresh_token", "refresh_token": "ghr_old"}
    assert json.loads(store.value)["access"] == "ghu_new"


def test_rejected_refresh_needs_sign_in_but_disconnection_keeps_login(server):
    store = Store(stored(access_left=10))
    account = F.Account(store)
    server.answers = [OSError("끊김"), {"error": "bad_refresh_token"}]
    with pytest.raises(F.FeedbackError):
        account.token()
    assert store.value is not None
    assert account.token() is None and store.value is None


def test_unusable_store_keeps_login_in_memory_only(server):
    account = F.Account(Store(broken=True))
    server.answers = [CODE, TOKEN, (201, CREATED), (201, CREATED)]
    send(account)
    assert account.signed_in() and not account.saved
    assert send(account).number == 12  # 다시 로그인하지 않는다


def test_rejected_token_signs_in_again_once(server):
    server.answers = [(401, {"message": "Bad credentials"}), CODE, TOKEN, (401, {"message": "Bad credentials"})]
    with pytest.raises(F.FeedbackError):
        send(F.Account(Store(stored())))
    assert not server.answers and not F.load_draft().uncertain


@pytest.mark.parametrize("answer, text", [
    ((403, {"message": "Resource not accessible by integration"}), "Resource not accessible"),
    ((403, {}, {"Retry-After": "60"}), "조금 뒤에"),
    ((404, {"message": "Not Found"}), "HTTP 404"),
    ((410, {}), "이슈를 받지 않습니다"),
    ((422, {}), "제목이나 내용"),
    (urllib.error.URLError(F._NotConnected("no route")), "연결하지 못해"),
])
def test_definite_failures_keep_draft_and_allow_resend(server, answer, text):
    server.answers = [answer]
    with pytest.raises(F.FeedbackError, match=text) as e:
        send(F.Account(Store(stored())))
    assert not isinstance(e.value, F.MaybeRegistered)
    assert F.load_draft() == DRAFT


@pytest.mark.parametrize("answer", [TimeoutError(), ConnectionResetError(), (502, {}), (201, {})])
def test_missing_answer_is_marked_and_never_resent(server, answer):
    server.answers = [answer]
    with pytest.raises(F.MaybeRegistered):
        send(F.Account(Store(stored())))
    assert len(server.calls) == 1
    assert F.load_draft() == F.Draft("제목", "내용", uncertain=True)


def test_later_definite_failure_does_not_hide_earlier_doubt(server):
    server.answers = [(403, {})]
    with pytest.raises(F.FeedbackError):
        send(F.Account(Store(stored())), draft=F.Draft("제목", "내용", uncertain=True))
    assert F.load_draft().uncertain


# ------------------------------------------------------------ 화면


@pytest.fixture
def dialog(monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    from repo_sync.ui import feedback as ui
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui.QDesktopServices, "openUrl", lambda _url: True)
    # 백그라운드 대신 바로 돌린다
    monkeypatch.setattr(ui, "run_async", lambda fn, done=None, failed=None, progress=None:
                        done(fn(progress) if progress else fn()))
    d = ui.FeedbackDialog(None, F.Account(Store(stored())))
    yield d
    app.aboutToQuit.disconnect(d._stop)
    d.deleteLater()


def test_dialog_shows_what_is_sent_and_result(dialog, server):
    server.answers = [(201, CREATED)]
    assert not dialog.send_btn.isEnabled()
    dialog.title.setText("제목")
    dialog.send_btn.click()
    assert "#12" in dialog.status.text() and dialog.title.text() == ""
    assert json.loads(server.calls[0][1])["body"].endswith(dialog.about)


def test_dialog_keeps_text_and_asks_before_resend(dialog, server, monkeypatch):
    server.answers = [TimeoutError()]
    dialog.title.setText("제목")
    dialog.send_btn.click()
    assert dialog.title.text() == "제목" and "이미 등록됐을 수 있습니다" in dialog.status.text()
    monkeypatch.setattr(dialog, "_confirm_again", lambda: False)
    dialog.send_btn.click()
    assert len(server.calls) == 1
    dialog.reject()
    assert F.load_draft().title == "제목" and F.load_draft().uncertain
