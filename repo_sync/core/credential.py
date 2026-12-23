"""운영체제의 자격 증명 저장소(macOS 키체인, Windows 자격 증명 관리자)에 글 하나를 보관한다.

security·cmdkey 같은 명령을 부르면 비밀값이 명령줄 인자로 다른 프로세스에 보이므로 OS 함수를 직접 부른다.
파일로는 저장하지 않는다. 저장소를 쓸 수 없으면 CredentialError 를 내고, 어떻게 할지는 부른 쪽이 정한다.
"""
from __future__ import annotations

import ctypes
import sys
from contextlib import contextmanager

SERVICE = "io.github.leekh4232.repo-sync.feedback"
ACCOUNT = "github"
LABEL = "Hossam Repo Sync"  # 키체인 접근을 묻는 창과 키체인 앱에 보이는 이름


class CredentialError(Exception):
    pass


def exists() -> bool:
    """보관한 값이 있는지. 값을 읽지 않으므로 맥에서 접근 허용을 묻지 않는다."""
    return _backend().exists()


def load() -> str | None:
    return _backend().load()


def save(value: str) -> None:
    _backend().save(value)


def delete() -> None:
    """보관한 값을 지운다. 없으면 아무 일도 하지 않는다."""
    _backend().delete()


def _backend():
    if sys.platform == "darwin":
        return _Keychain()
    if sys.platform == "win32":
        return _CredentialManager()
    raise CredentialError("이 운영체제의 자격 증명 저장소는 쓰지 않습니다.")


class _Keychain:
    """macOS 키체인(Security 프레임워크의 SecItem 함수)."""

    _NOT_FOUND = -25300  # errSecItemNotFound
    _UTF8 = 0x08000100  # kCFStringEncodingUTF8

    def __init__(self):
        frameworks = "/System/Library/Frameworks"
        try:
            self._cf = cf = ctypes.CDLL(f"{frameworks}/CoreFoundation.framework/CoreFoundation")
            self._sec = sec = ctypes.CDLL(f"{frameworks}/Security.framework/Security")
        except OSError as e:
            raise CredentialError("키체인을 쓸 수 없습니다.") from e
        ref = ctypes.c_void_p
        # 형식을 적지 않으면 ctypes 가 64비트 포인터를 int 로 잘라 넘긴다
        for fn, result, *args in (
            (cf.CFStringCreateWithCString, ref, ref, ctypes.c_char_p, ctypes.c_uint32),
            (cf.CFDataCreate, ref, ref, ctypes.c_char_p, ctypes.c_long),
            (cf.CFDataGetBytePtr, ref, ref),
            (cf.CFDataGetLength, ctypes.c_long, ref),
            (cf.CFDictionaryCreateMutable, ref, ref, ctypes.c_long, ref, ref),
            (cf.CFDictionarySetValue, None, ref, ref, ref),
            (cf.CFRelease, None, ref),
            (sec.SecItemAdd, ctypes.c_int32, ref, ref),
            (sec.SecItemCopyMatching, ctypes.c_int32, ref, ref),
            (sec.SecItemDelete, ctypes.c_int32, ref),
        ):
            fn.restype, fn.argtypes = result, args

    def exists(self) -> bool:
        with self._item() as query:
            return self._check(self._sec.SecItemCopyMatching(query, None))

    def load(self) -> str | None:
        data = ctypes.c_void_p()
        with self._item() as query:
            self._set(query, "kSecReturnData", ctypes.c_void_p.in_dll(self._cf, "kCFBooleanTrue"))
            if not self._check(self._sec.SecItemCopyMatching(query, ctypes.byref(data))):
                return None
        try:
            raw = ctypes.string_at(self._cf.CFDataGetBytePtr(data), self._cf.CFDataGetLength(data))
        finally:
            self._cf.CFRelease(data)
        return raw.decode("utf-8", errors="replace")

    def save(self, value: str) -> None:
        # 있던 항목을 고치지 않고 새로 넣는다. 접근 허용 목록이 지금 실행 중인 앱의 것으로 새로 만들어진다
        self.delete()
        raw = value.encode("utf-8")
        with self._item() as item:
            self._set_new(item, "kSecAttrLabel", self._string(LABEL))
            self._set_new(item, "kSecValueData", self._cf.CFDataCreate(None, raw, len(raw)))
            self._check(self._sec.SecItemAdd(item, None))

    def delete(self) -> None:
        with self._item() as query:
            self._check(self._sec.SecItemDelete(query))

    @contextmanager
    def _item(self):
        """이 앱의 항목을 가리키는 CFDictionary."""
        cf = self._cf
        # 콜백 구조체는 값이 아니라 주소로 넘긴다
        callbacks = [ctypes.addressof(ctypes.c_byte.in_dll(cf, name))
                     for name in ("kCFTypeDictionaryKeyCallBacks", "kCFTypeDictionaryValueCallBacks")]
        item = cf.CFDictionaryCreateMutable(None, 0, *callbacks)
        try:
            self._set(item, "kSecClass", ctypes.c_void_p.in_dll(self._sec, "kSecClassGenericPassword"))
            self._set_new(item, "kSecAttrService", self._string(SERVICE))
            self._set_new(item, "kSecAttrAccount", self._string(ACCOUNT))
            yield item
        finally:
            cf.CFRelease(item)

    def _string(self, text: str):
        return self._cf.CFStringCreateWithCString(None, text.encode("utf-8"), self._UTF8)

    def _set(self, item, key: str, value) -> None:
        self._cf.CFDictionarySetValue(item, ctypes.c_void_p.in_dll(self._sec, key), value)

    def _set_new(self, item, key: str, value) -> None:
        """새로 만든 값을 넣는다. 사전이 따로 잡아 두므로 만든 쪽의 몫은 놓는다."""
        self._set(item, key, value)
        self._cf.CFRelease(value)

    def _check(self, status: int) -> bool:
        """성공이면 True, 항목이 없으면 False. 거부·잠김 같은 나머지는 CredentialError."""
        if status not in (0, self._NOT_FOUND):
            raise CredentialError(f"키체인을 쓸 수 없습니다 (오류 {status}).")
        return status == 0


class _CredentialManager:
    """Windows 자격 증명 관리자(advapi32 의 Cred 함수)."""

    _GENERIC = 1  # CRED_TYPE_GENERIC
    _LOCAL_MACHINE = 2  # CRED_PERSIST_LOCAL_MACHINE: 이 컴퓨터의 이 사용자만. 다른 컴퓨터로 옮겨 가지 않는다
    _NOT_FOUND = 1168  # ERROR_NOT_FOUND

    def __init__(self):
        from ctypes import wintypes as w

        class Credential(ctypes.Structure):
            _fields_ = [("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", w.LPWSTR), ("Comment", w.LPWSTR),
                        ("LastWritten", w.FILETIME), ("CredentialBlobSize", w.DWORD),
                        ("CredentialBlob", ctypes.c_void_p), ("Persist", w.DWORD), ("AttributeCount", w.DWORD),
                        ("Attributes", ctypes.c_void_p), ("TargetAlias", w.LPWSTR), ("UserName", w.LPWSTR)]

        self._struct = Credential
        self._api = api = ctypes.WinDLL("advapi32", use_last_error=True)
        api.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.POINTER(Credential))]
        api.CredWriteW.argtypes = [ctypes.POINTER(Credential), w.DWORD]
        api.CredDeleteW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
        api.CredReadW.restype = api.CredWriteW.restype = api.CredDeleteW.restype = w.BOOL
        api.CredFree.argtypes, api.CredFree.restype = [ctypes.c_void_p], None

    def exists(self) -> bool:
        return self.load() is not None

    def load(self) -> str | None:
        found = ctypes.POINTER(self._struct)()
        if not self._check(self._api.CredReadW(SERVICE, self._GENERIC, 0, ctypes.byref(found))):
            return None
        try:
            c = found.contents
            raw = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
        finally:
            self._api.CredFree(found)
        return raw.decode("utf-8", errors="replace")

    def save(self, value: str) -> None:
        raw = value.encode("utf-8")
        blob = ctypes.create_string_buffer(raw, len(raw))
        c = self._struct(Type=self._GENERIC, TargetName=SERVICE, Comment=LABEL, UserName=ACCOUNT,
                         CredentialBlobSize=len(raw), CredentialBlob=ctypes.addressof(blob),
                         Persist=self._LOCAL_MACHINE)
        self._check(self._api.CredWriteW(ctypes.byref(c), 0))

    def delete(self) -> None:
        self._check(self._api.CredDeleteW(SERVICE, self._GENERIC, 0))

    def _check(self, ok: int) -> bool:
        """성공이면 True, 항목이 없으면 False. 나머지는 CredentialError."""
        if ok:
            return True
        code = ctypes.get_last_error()
        if code == self._NOT_FOUND:
            return False
        raise CredentialError(f"Windows 자격 증명 관리자를 쓸 수 없습니다 (오류 {code}).")
