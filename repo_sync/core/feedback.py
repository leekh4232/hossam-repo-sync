"""「불편한 점 보내기」: 앱에서 GitHub 에 로그인해 이 앱의 저장소에 이슈를 등록한다.

다른 Hossam 앱도 같은 방식을 쓴다. 동작 규격은 docs/feedback-spec.md 에 있다.
토큰과 device_code 는 오류 문구에도 넣지 않는다. 화면에 보이는 글은 여기서 만든 것과 GitHub 의 message 뿐이다.
"""
from __future__ import annotations

import http.client
import json
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass

import truststore

from . import credential, settings

# 모든 Hossam 앱이 함께 쓰는 GitHub App 의 Client ID(공개해도 되는 값)
CLIENT_ID = "Iv23li9tblDqvQfLGF2q"

REPO = "leekh4232/mallang-repo-sync"
ISSUES_PAGE = f"https://github.com/{REPO}/issues"
REVOKE_PAGE = "https://github.com/settings/apps/authorizations"
_ISSUES_URL = f"https://api.github.com/repos/{REPO}/issues"
_DEVICE_URL = "https://github.com/login/device/code"
_TOKEN_URL = "https://github.com/login/oauth/access_token"
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

TITLE_MAX = 256
_TIMEOUT = 30
_REFRESH_EARLY = 300  # 만료되기 5분 전부터 갱신한다


class FeedbackError(Exception):
    """등록되지 않은 것이 확실한 실패."""


class MaybeRegistered(FeedbackError):
    """보냈지만 응답을 받지 못해 등록됐는지 모른다. 자동으로 다시 보내면 안 된다."""


class Cancelled(FeedbackError):
    pass


class _Unreachable(FeedbackError):
    """로그인 서버에 닿지 못했거나 서버가 잠시 답하지 못한다."""


class _Unauthorized(FeedbackError):
    """토큰이 더는 통하지 않는다(HTTP 401)."""


@dataclass(frozen=True)
class Issue:
    number: int
    url: str


@dataclass(frozen=True)
class DeviceCode:
    """사용자가 브라우저에 입력할 코드. device_code 는 화면으로 넘기지 않는다."""
    user_code: str
    url: str


# ------------------------------------------------------------ 쓰던 글


@dataclass
class Draft:
    title: str = ""
    body: str = ""
    uncertain: bool = False  # 보냈지만 등록됐는지 모르는 글


def _draft_file():
    return settings.config_dir() / "feedback-draft.json"


def load_draft() -> Draft:
    try:
        return Draft(**json.loads(_draft_file().read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return Draft()


def save_draft(draft: Draft) -> None:
    """쓰던 글을 남긴다. 저장하지 못해도 글은 창에 남아 있으므로 막지 않는다."""
    try:
        if not (draft.title.strip() or draft.body.strip()):
            _draft_file().unlink(missing_ok=True)
            return
        settings.config_dir().mkdir(parents=True, exist_ok=True)
        _draft_file().write_text(json.dumps(asdict(draft), ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


# ------------------------------------------------------------ 통신


class _NotConnected(OSError):
    """서버에 연결하기 전에 실패했다. 요청은 나가지 않았다."""


class _Connection(http.client.HTTPSConnection):
    def connect(self):
        try:
            super().connect()
        except OSError as e:
            raise _NotConnected(str(e)) from e


class _Https(urllib.request.HTTPSHandler):
    def https_open(self, req):
        # OS 의 인증서 저장소로 서버를 확인한다(update._urlopen 과 같은 까닭)
        return self.do_open(_Connection, req, context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """다른 주소로 넘어가지 않는다. 넘어가면 토큰이 든 헤더까지 그 주소로 보낸다."""

    def redirect_request(self, *_args):
        return None


def _http_post(url: str, data: bytes, headers: dict[str, str]) -> tuple[int, dict, bytes]:
    """(상태 코드, 응답 헤더, 본문). 응답을 받지 못하면 OSError 나 HTTPException."""
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"User-Agent": "mallang-repo-sync", **headers})
    try:
        with urllib.request.build_opener(_Https, _NoRedirect).open(req, timeout=_TIMEOUT) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        with e:
            try:
                body = e.read()
            except (OSError, http.client.HTTPException):
                body = b""  # 상태 코드만으로도 까닭을 알 수 있다
            return e.code, dict(e.headers), body


def _json(raw: bytes) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _login_post(url: str, **fields: str) -> dict:
    """로그인 서버에 묻는다. GitHub 은 실패도 {"error": …} 로 답하므로 그대로 돌려준다."""
    try:
        status, _headers, raw = _http_post(url, urllib.parse.urlencode({"client_id": CLIENT_ID, **fields}).encode(),
                                           {"Accept": "application/json"})
    except (OSError, http.client.HTTPException):
        raise _Unreachable("GitHub 에 연결하지 못했습니다. 인터넷 연결을 확인한 뒤 다시 보내세요.") from None
    if status == 429 or status >= 500:
        raise _Unreachable(f"GitHub 로그인이 잠시 되지 않습니다 (HTTP {status}). 조금 뒤에 다시 보내세요.")
    data = _json(raw)
    if status != 200 and "error" not in data:
        raise FeedbackError(f"GitHub 로그인을 시작하지 못했습니다 (HTTP {status}).")
    return data


# ------------------------------------------------------------ 보내기 한 번


class Job:
    """보내기 한 번의 취소와 전송. 취소와 전송 시작이 겹쳐도 둘 중 하나만 일어나게 한다."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self.posting = False  # 이슈 등록 요청을 보내기 시작했다. 이때부터는 취소할 수 없다

    def cancel(self) -> bool:
        """취소했으면 True. 이미 보내기 시작했으면 False."""
        with self._lock:
            if self.posting:
                return False
            self._cancel.set()
            return True

    def start_post(self) -> None:
        with self._lock:
            self.check()
            self.posting = True

    def check(self) -> None:
        if self._cancel.is_set():
            raise Cancelled("취소했습니다.")

    def wait(self, seconds: float) -> None:
        self._cancel.wait(seconds)
        self.check()


# ------------------------------------------------------------ 로그인


@dataclass
class _Tokens:
    access: str
    access_until: float  # 만료 시각(time.time 기준). 0 이면 만료 없음
    refresh: str
    refresh_until: float

    @classmethod
    def parse(cls, data: dict) -> _Tokens | None:
        """토큰 응답을 읽는다. 토큰이 없으면(오류 응답) None."""
        if not data.get("access_token"):
            return None

        def until(key: str) -> float:
            return time.time() + float(data[key]) if data.get(key) else 0

        return cls(str(data["access_token"]), until("expires_in"),
                   str(data.get("refresh_token") or ""), until("refresh_token_expires_in"))


def _alive(until: float, early: float = 0) -> bool:
    return not until or time.time() < until - early


class Account:
    """이 앱의 GitHub 로그인. OS 의 자격 증명 저장소에 보관하고, 쓸 수 없으면 앱이 켜져 있는 동안만 기억한다."""

    def __init__(self, store=credential):
        self._store = store
        self._lock = threading.Lock()  # 갱신을 동시에 두 번 하면 한쪽의 새 토큰이 무효가 된다
        self._tokens: _Tokens | None = None
        self.saved = True  # 거짓이면 보관하지 못해 앱을 끄면 로그아웃된다

    def signed_in(self) -> bool:
        if self._tokens is not None:
            return True
        try:
            return self._store.exists()
        except credential.CredentialError:
            return False

    def token(self) -> str | None:
        """쓸 수 있는 토큰. 만료됐으면 갱신한다. 로그인해야 하면 None."""
        with self._lock:
            tokens = self._tokens = self._tokens or self._load()
            if tokens is None:
                return None
            if _alive(tokens.access_until, _REFRESH_EARLY):
                return tokens.access
            fresh = None
            if tokens.refresh and _alive(tokens.refresh_until):
                fresh = _Tokens.parse(_login_post(_TOKEN_URL, grant_type="refresh_token",
                                                  refresh_token=tokens.refresh))
            self._keep(fresh)
            return fresh.access if fresh else None

    def sign_in(self, job: Job, on_code) -> str:
        """기기 로그인. 코드를 on_code 로 넘기고, 사용자가 브라우저에서 마칠 때까지 기다려 토큰을 돌려준다."""
        d = _login_post(_DEVICE_URL)
        job.check()
        url = str(d.get("verification_uri") or "")
        if not (d.get("device_code") and d.get("user_code") and url.startswith("https://github.com/")):
            raise FeedbackError(_login_error(d))
        deadline = time.monotonic() + float(d.get("expires_in") or 900)
        interval = float(d.get("interval") or 5)
        on_code(DeviceCode(str(d["user_code"]), url))
        while True:
            job.wait(interval)
            if time.monotonic() >= deadline:
                raise FeedbackError(_login_error({"error": "expired_token"}))
            try:
                answer = _login_post(_TOKEN_URL, device_code=str(d["device_code"]), grant_type=_DEVICE_GRANT)
            except _Unreachable:
                interval += 5  # 잠깐 끊긴 것일 수 있어, 코드가 만료될 때까지 천천히 다시 묻는다
                continue
            job.check()  # 취소한 뒤에 도착한 토큰은 보관하지 않는다
            tokens = _Tokens.parse(answer)
            if tokens is not None:
                with self._lock:
                    self._keep(tokens)
                return tokens.access
            error = answer.get("error")
            if error == "slow_down":
                interval = max(interval + 5, float(answer.get("interval") or 0))
            elif error != "authorization_pending":
                raise FeedbackError(_login_error(answer))

    def sign_out(self) -> None:
        """이 컴퓨터의 로그인 정보를 지운다. 저장소에서 지우지 못하면 CredentialError."""
        with self._lock:
            self._tokens = None
            self.saved = True
            self._store.delete()

    def expire(self) -> None:
        """서버가 받지 않는 토큰을 버린다."""
        with self._lock:
            self._keep(None)

    def _load(self) -> _Tokens | None:
        try:
            return _Tokens(**json.loads(self._store.load() or ""))
        except (credential.CredentialError, ValueError, TypeError):
            return None  # 접근을 거부했거나 읽을 수 없는 값이면 다시 로그인한다

    def _keep(self, tokens: _Tokens | None) -> None:
        """새 토큰으로 바로 바꿔 둔다. None 이면 버린다. 저장하지 못하면 메모리에만 둔다."""
        self._tokens = tokens
        self.saved = True
        if tokens is not None:
            try:
                self._store.save(json.dumps(asdict(tokens)))
                return
            except credential.CredentialError:
                self.saved = False
        try:
            self._store.delete()  # 무효가 된 옛 토큰을 남기지 않는다
        except credential.CredentialError:
            pass


def _login_error(data: dict) -> str:
    error = str(data.get("error") or "")
    known = {
        "expired_token": "로그인 코드의 시간이 지났습니다. 다시 보내면 새 코드를 받습니다.",
        "access_denied": "GitHub 에서 로그인을 취소했습니다. 다시 보내면 새 코드를 받습니다.",
        "device_flow_disabled": "이 앱의 GitHub 로그인이 꺼져 있습니다. 앱을 만든 사람이 설정을 고쳐야 합니다.",
        "incorrect_client_credentials": "이 앱의 GitHub 로그인 설정이 맞지 않습니다. 앱을 만든 사람이 고쳐야 합니다.",
    }
    return known.get(error) or "GitHub 로그인에 실패했습니다" + (f" ({error})." if error else ".")


# ------------------------------------------------------------ 이슈 등록


_REASONS = {
    403: "이 계정으로는 이슈를 등록할 수 없다고 GitHub 이 답했습니다. 앱의 권한이나 저장소·계정의 제한 때문일 수 있습니다",
    404: "저장소를 찾지 못했거나, 이 로그인으로는 그 저장소에 이슈를 등록할 수 없습니다",
    410: "이 저장소는 지금 이슈를 받지 않습니다",
    422: "GitHub 이 제목이나 내용을 받지 않았습니다",
}


def issue_body(body: str, about: str) -> str:
    """이슈의 본문. about(앱 버전과 운영체제) 말고는 아무것도 붙이지 않는다."""
    return f"{body.strip()}\n\n---\n\n{about}".lstrip()


def _create_issue(token: str, title: str, body: str) -> Issue:
    unknown = MaybeRegistered("GitHub 의 응답을 받지 못해 등록됐는지 알 수 없습니다.")
    try:
        status, headers, raw = _http_post(
            _ISSUES_URL, json.dumps({"title": title, "body": body}).encode(),
            {"Accept": "application/vnd.github+json", "Content-Type": "application/json",
             "X-GitHub-Api-Version": "2026-03-10", "Authorization": f"Bearer {token}"})
    except (OSError, http.client.HTTPException) as e:
        if isinstance(getattr(e, "reason", None), _NotConnected):
            raise FeedbackError("GitHub 에 연결하지 못해 보내지 못했습니다. 인터넷 연결을 확인한 뒤 다시 보내세요.") from None
        raise unknown from None
    data = _json(raw)
    if status < 300:
        number, url = data.get("number"), str(data.get("html_url") or "")
        if not isinstance(number, int) or not url.startswith("https://github.com/"):
            raise unknown
        return Issue(number, url)
    if status >= 500:
        raise unknown  # 등록한 뒤에 응답만 실패했을 수 있다
    if status == 401:
        raise _Unauthorized("GitHub 이 로그인을 받지 않았습니다. 로그아웃한 뒤 다시 보내세요.")
    limits = {k.lower(): v for k, v in headers.items()}
    if status == 429 or "retry-after" in limits or limits.get("x-ratelimit-remaining") == "0":
        reason = "짧은 시간에 요청이 많아 GitHub 이 잠시 막았습니다. 조금 뒤에 다시 보내세요"
    else:
        reason = _REASONS.get(status, "GitHub 이 요청을 받지 않았습니다")
    message = str(data.get("message") or "")[:300]
    raise FeedbackError(f"{reason} (HTTP {status})." + (f"\nGitHub 의 답: {message}" if message else ""))


def send(account: Account, job: Job, draft: Draft, about: str, progress) -> Issue:
    """로그인이 필요하면 이어서 하고 이슈를 등록한다.

    progress 로 DeviceCode(코드를 보여 줄 때)와 None(로그인을 마치고 보내기 시작할 때)을 알린다.
    """
    token = account.token()
    signed_in_now = token is None
    while True:
        if token is None:
            token = account.sign_in(job, progress)
        job.start_post()
        progress(None)
        # 응답을 받기 전에 앱이 꺼져도 다음에 켤 때 「이미 등록됐을 수 있음」으로 알 수 있게 먼저 적어 둔다
        save_draft(Draft(draft.title, draft.body, uncertain=True))
        try:
            issue = _create_issue(token, draft.title.strip(), issue_body(draft.body, about))
        except MaybeRegistered:
            raise
        except FeedbackError as e:
            save_draft(draft)  # 등록되지 않은 것이 확실하므로 보내기 전 상태로 되돌린다
            if not isinstance(e, _Unauthorized) or signed_in_now:
                raise
            account.expire()
            token, signed_in_now, job.posting = None, True, False
            continue
        save_draft(Draft())
        return issue
