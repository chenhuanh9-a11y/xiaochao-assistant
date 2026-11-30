"""Xingtu account: the same account service the Android app signs in to.

Accounts live on ``api.xingchenmap.cn`` (``/v1/auth/*``). Login returns an
opaque Bearer access token (15 minutes) and a rotating refresh token (30
days). Only the refresh token and the display name are kept between launches,
encrypted with Windows DPAPI for the current Windows user; on other systems
the session lasts until the app closes. Passwords are never stored.

Account operations block on workers; UI-readable state never waits for I/O.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from urllib import error, request
from urllib.parse import quote, urlsplit
import uuid

PRODUCTION_ROOT = "https://api.xingchenmap.cn"
USER_AGENT = "XingtuDesktop/account"
TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
REFRESH_MARGIN_SECONDS = 30
USERNAME = re.compile(r"^[a-z0-9_]{3,32}$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
RECOVERY_CODE = re.compile(r"^[A-Z0-9]{4}(-[A-Z0-9]{4}){3}$")
SESSION_FILE = "account-session.bin"
INSTALLATION_FILE = "account-installation-id.txt"
BLOCKED_CODES = {"ACCOUNT_DISABLED", "ACCOUNT_BLOCKED", "NETWORK_BLOCKED", "SESSION_INVALID"}
STATUS_MESSAGES = {401: "登录已失效，请重新登录", 403: "账号暂时不能使用", 404: "内容不存在或已下架",
                   409: "内容已变化，请刷新后再试", 413: "内容超过大小上限", 429: "操作太频繁，请稍后再试"}


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Never resend a token elsewhere; the 3xx surfaces as an HTTPError.


_OPENER = request.build_opener(_NoRedirect)


class AccountError(Exception):
    def __init__(self, message: str, status: int = 0, code: str = "", *, upload_identity=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.upload_identity = upload_identity


def api_root() -> str:
    """Use production only when no test-server override was supplied."""
    override = os.environ.get("XINGTU_ACCOUNT_API_URL")
    if override is None:
        return PRODUCTION_ROOT
    override = override.rstrip("/")
    try:
        parsed = urlsplit(override)
        _ = parsed.port  # Reject malformed ports as well as malformed hosts.
        if (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
                and parsed.username is None and parsed.password is None and "#" not in override):
            return override
    except ValueError:
        pass
    raise AccountError("账号测试服务地址无效，请修正或移除 XINGTU_ACCOUNT_API_URL")


def _error_message(status: int, body: bytes) -> tuple[str, str]:
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        data = None
    code = str(data.get("error_code") or "") if isinstance(data, dict) else ""
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message")
    if isinstance(detail, list):
        detail = "填写的内容格式不正确" if status == 422 else None
    if isinstance(detail, str) and detail.strip():
        return detail.strip()[:200], code
    return STATUS_MESSAGES.get(status, f"服务器暂时无法处理（{status}）"), code


def _account_url(root: str, path: str) -> str:
    """Stay on the validated origin. ``root + path`` is reparsed by urllib.

    A path that does not start with a single slash, such as ``@other.example``,
    becomes userinfo and a different host. Passwords and bearer tokens are
    attached only after this check.
    """
    if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
            or "\\" in path or any(ord(character) <= 32 or ord(character) == 127 for character in path)):
        raise AccountError("账号服务地址无效")
    target = root + path
    root_parts = urlsplit(root)
    try:
        parts = urlsplit(target)
        same_port = parts.port == root_parts.port
    except ValueError:
        raise AccountError("账号服务地址无效") from None
    if (parts.scheme != root_parts.scheme or parts.hostname != root_parts.hostname
            or not same_port or parts.username is not None or parts.password is not None
            or parts.fragment):
        raise AccountError("账号服务地址无效")
    return target


def call(method: str, path: str, body=None, *, token: str | None = None, installation: str | None = None):
    """One JSON request to the account service; raises AccountError."""
    root = api_root()
    target = _account_url(root, path)
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["Authorization"] = f"Bearer {token}"
        if installation:
            headers["X-Installation-ID"] = installation
    req = request.Request(target, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=TIMEOUT_SECONDS) as response:
            payload = response.read(MAX_RESPONSE_BYTES + 1)
    except error.HTTPError as failure:
        payload = failure.read(64 * 1024)
        message, code = _error_message(failure.code, payload)
        upload_identity = None
        if failure.code == 409:
            try:
                detail = json.loads(payload).get("detail")
                if (isinstance(detail, dict) and isinstance(detail.get("package_id"), str)
                        and type(detail.get("package_revision")) is int and detail["package_revision"] > 0):
                    upload_identity = (str(uuid.UUID(detail["package_id"])), detail["package_revision"])
            except (ValueError, AttributeError, TypeError):
                pass
        raise AccountError(message, failure.code, code, upload_identity=upload_identity) from None
    except (error.URLError, TimeoutError, OSError):
        raise AccountError("网络连接失败，请检查网络后重试") from None
    if len(payload) > MAX_RESPONSE_BYTES:
        raise AccountError("服务器返回的内容过大")
    if not payload:
        return None
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise AccountError("服务器返回的内容无法识别") from None


def _expiry(value) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise AccountError("服务器返回的登录信息无效") from None


@dataclass
class Session:
    username: str
    access_token: str
    refresh_token: str
    access_expires: float
    refresh_expires: float

    @classmethod
    def from_tokens(cls, username: str, tokens) -> "Session":
        if not isinstance(tokens, dict) or not all(isinstance(tokens.get(key), str) and tokens[key]
                                                   for key in ("access_token", "refresh_token")):
            raise AccountError("服务器返回的登录信息无效")
        return cls(username, tokens["access_token"], tokens["refresh_token"],
                   _expiry(tokens.get("access_expires_at")), _expiry(tokens.get("refresh_expires_at")))


# Local session storage --------------------------------------------------------
def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    buffer = ctypes.create_string_buffer(data, len(data))
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    target = Blob()
    function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    # CRYPTPROTECT_UI_FORBIDDEN: never show a prompt.
    if not function(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(target)):
        raise OSError("DPAPI failed")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(target.pbData)


class SessionVault:
    """The refresh token at rest: DPAPI on Windows, nothing elsewhere."""

    def __init__(self, path: Path, *, protect=None, unprotect=None):
        self.path = Path(path)
        if protect is None and sys.platform == "win32":
            protect, unprotect = (lambda data: _dpapi(data, True)), (lambda data: _dpapi(data, False))
        self._protect, self._unprotect = protect, unprotect

    @property
    def persistent(self) -> bool:
        return self._protect is not None

    def load(self) -> Session | None:
        if not self.persistent:
            return None
        try:
            raw = json.loads(self._unprotect(self.path.read_bytes()).decode("utf-8"))
            session = Session(str(raw["username"]), "", str(raw["refreshToken"]), 0.0, float(raw["refreshExpires"]))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            self.clear()
            return None
        if not session.refresh_token or session.refresh_expires <= time.time():
            self.clear()
            return None
        return session

    def save(self, session: Session) -> bool:
        """Return False only when a configured encrypted save fails."""
        if not self.persistent:
            return True
        payload = json.dumps(dict(username=session.username, refreshToken=session.refresh_token,
                                  refreshExpires=session.refresh_expires)).encode("utf-8")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_bytes(self._protect(payload))
            os.replace(temporary, self.path)
        except OSError:
            return False
        return True

    def clear(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


# Account ----------------------------------------------------------------------
def check_username(username: str) -> str:
    username = str(username or "").strip().lower()
    if not USERNAME.match(username):
        raise AccountError("用户名需使用 3–32 位英文小写、数字或下划线")
    return username


def check_password(password: str) -> str:
    password = str(password or "")
    if not 6 <= len(password) <= 128:
        raise AccountError("密码需为 6–128 位")
    return password


class AccountService:
    def __init__(self, state_dir: Path, *, vault: SessionVault | None = None, api=call):
        self.state_dir = Path(state_dir)
        self._vault = vault or SessionVault(self.state_dir / SESSION_FILE)
        self._api = api
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._vault_lock = threading.Lock()
        self._generation = 0
        self._auth_pending = None
        self._closed = False
        self._pending_recovery_code = ""
        self._persistence_warning = ""
        self._session = self._vault.load()
        self.revision = 0
        self._vault_revision = 0
        self.installation_id = self._installation_id()

    def _installation_id(self) -> str:
        path = self.state_dir / INSTALLATION_FILE
        try:
            value = path.read_text("utf-8").strip()
            if 16 <= len(value) <= 128 and not any(ch.isspace() for ch in value):
                return value
        except OSError:
            pass
        value = str(uuid.uuid4())
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, "utf-8")
        except OSError:
            pass
        return value

    @property
    def persistent(self) -> bool:
        return self._vault.persistent

    @property
    def username(self) -> str | None:
        with self._lock:
            return self._session.username if self._session else None

    @property
    def pending_recovery_code(self) -> str:
        """Unacknowledged registration code, in memory only for this session."""
        with self._lock:
            return self._pending_recovery_code

    @property
    def persistence_warning(self) -> str:
        with self._lock:
            return self._persistence_warning

    def acknowledge_recovery_code(self, code: str) -> bool:
        with self._lock:
            if not code or code != self._pending_recovery_code:
                return False
            self._pending_recovery_code = ""
            return True

    def _set(self, session: Session | None) -> None:
        with self._lock:
            revision = self._replace_session(session)
        self._persist_session(session, revision)

    def _replace_session(self, session: Session | None) -> int:
        # Caller owns _lock; no I/O here or in _store_session.
        self._generation += 1
        self._auth_pending = None
        self._pending_recovery_code = ""
        return self._store_session(session)

    def _store_session(self, session: Session | None) -> int:
        # Caller owns _lock. Refresh rotates tokens without changing identity.
        self._session = session
        self._persistence_warning = ""
        self.revision += 1
        self._vault_revision = self.revision
        return self.revision

    def _persist_session(self, session: Session | None, revision: int) -> None:
        # Serialize disk writes separately from UI-readable state. Read the
        # desired revision after acquiring this lock so an older worker cannot
        # overwrite a newer login/logout. shutdown leaves the desired revision
        # intact for accepted saves that are still draining.
        with self._vault_lock:
            with self._lock:
                if revision != self._vault_revision:
                    return
            warning = ""
            if session is None:
                self._vault.clear()
            elif not self._vault.save(session):
                warning = "这次没写入，重启后可能要重新登录"
            # Keep accepted tokens in memory; stale saves cannot warn a new session.
            with self._lock:
                if not self._closed and revision == self._vault_revision and warning != self._persistence_warning:
                    self._persistence_warning = warning
                    self.revision += 1

    def _begin_auth(self, *, preserve_code=False) -> int:
        with self._lock:
            if self._closed:
                raise AccountError("账号服务已关闭")
            self._generation += 1
            if not preserve_code:
                self._pending_recovery_code = ""
            self._auth_pending = self._generation
            return self._generation

    @contextmanager
    def _auth_request(self, *, preserve_code=False):
        generation = self._begin_auth(preserve_code=preserve_code)
        try:
            yield generation
        finally:
            with self._lock:
                if self._auth_pending == generation:
                    self._auth_pending = None

    def _check_generation(self, generation: int) -> None:
        if self._closed or generation != self._generation:
            raise AccountError("账号状态已变化，请重试", 401)

    def _commit_auth(self, generation: int, session: Session | None, code: str = "") -> None:
        with self._lock:
            self._check_generation(generation)
            # Calls started against the previous session while auth was in
            # flight must also be invalidated when the new identity commits.
            self._generation += 1
            committed_generation = self._generation
            revision = self._store_session(session)
            self._pending_recovery_code = code
        self._persist_session(session, revision)
        with self._lock:
            self._check_generation(committed_generation)

    def shutdown(self) -> None:
        """Invalidate workers and discard secrets in memory, not the saved login."""
        with self._lock:
            self._closed = True
            self._auth_pending = None
            self._generation += 1
            self._pending_recovery_code = ""
            self._persistence_warning = ""
            self._session = None
            self.revision += 1

    def _client(self) -> dict:
        return dict(installation_id=self.installation_id)

    # Sign in / out ------------------------------------------------------------
    def login(self, identifier: str, password: str) -> str:
        identifier = str(identifier or "").strip().lower()
        if not identifier or len(identifier) > 320:
            raise AccountError("请输入用户名或邮箱")
        if "@" not in identifier:
            identifier = check_username(identifier)
        password = check_password(password)
        with self._auth_request() as generation:
            tokens = self._api("POST", "/v1/auth/login", dict(username=identifier, password=password,
                                                             **self._client()))
            self._commit_auth(generation, Session.from_tokens(identifier, tokens))
            return identifier

    def register(self, username: str, password: str, email: str) -> str:
        """Create an account and sign in; returns the account recovery code."""
        username, password = check_username(username), check_password(password)
        email = str(email or "").strip().lower()
        if not EMAIL.match(email) or len(email) > 320:
            raise AccountError("请输入有效的邮箱")
        with self._auth_request() as generation:
            tokens = self._api("POST", "/v1/auth/register", dict(username=username, password=password, email=email,
                                                                **self._client()))
            code = tokens.get("recovery_code") if isinstance(tokens, dict) else None
            session = Session.from_tokens(username, tokens)
            code = code if isinstance(code, str) else ""
            self._commit_auth(generation, session, code)
            return code

    def recover(self, identifier: str, recovery_code: str, new_password: str) -> str:
        """Reset the password; only clear a locally matching account identity."""
        identifier = str(identifier or "").strip().lower()
        code = str(recovery_code or "").strip().upper()
        if not identifier:
            raise AccountError("请输入用户名或邮箱")
        if not RECOVERY_CODE.match(code):
            raise AccountError("恢复码格式为 XXXX-XXXX-XXXX-XXXX")
        new_password = check_password(new_password)
        with self._auth_request(preserve_code=True) as generation:
            # Keep the existing request contract. The client does not infer
            # recovery-code reuse or other-device session behavior from it.
            result = self._api("POST", "/v1/auth/password-recovery",
                               dict(identifier=identifier, recovery_code=code, new_password=new_password,
                                    preserve_recovery_code=True))
            with self._lock:
                self._check_generation(generation)
                # Login may have used an email alias. Without a canonical
                # server identity, do not guess which other account it names;
                # a later authorized response can invalidate that session.
                clear = self._session is not None and self._session.username == identifier
                if clear:
                    revision = self._replace_session(None)
            if clear:
                self._persist_session(None, revision)
            message = result.get("message") if isinstance(result, dict) else None
            return message if isinstance(message, str) and message else "密码已重置，请用新密码登录"

    def logout(self) -> None:
        # Revoke locally before HTTP; a delayed logout must not clear a new login.
        with self._lock:
            session = self._session
            revision = self._replace_session(None)
        self._persist_session(None, revision)
        if session is not None:
            try:
                # A restored vault has only a refresh token. Refresh this detached
                # session for server revocation, never publish it to current state.
                # This is best effort: an older in-flight refresh may already have
                # consumed its rotating token; local logout still always succeeds.
                with self._refresh_lock:
                    if not session.access_token or session.access_expires - REFRESH_MARGIN_SECONDS <= time.time():
                        tokens = self._api("POST", "/v1/auth/refresh",
                                           dict(refresh_token=session.refresh_token, **self._client()))
                        session = Session.from_tokens(session.username, tokens)
                    self._api("POST", "/v1/auth/logout", token=session.access_token,
                              installation=self.installation_id)
            except AccountError:
                pass

    # Authorized calls ---------------------------------------------------------
    def _refreshed(self, stale: Session, generation: int) -> Session:
        # Serialize rotating refresh tokens, but never hold the UI-readable lock
        # over the network (or while waiting for another refresh).
        with self._refresh_lock:
            with self._lock:
                self._check_generation(generation)
                if self._session is not stale:
                    if self._session is None:
                        raise AccountError("请先登录", 401)
                    return self._session
            try:
                tokens = self._api("POST", "/v1/auth/refresh", dict(refresh_token=stale.refresh_token,
                                                                   **self._client()))
                session = Session.from_tokens(stale.username, tokens)
            except AccountError as failure:
                with self._lock:
                    self._check_generation(generation)
                    clear = self._session is stale and failure.status in (400, 401, 403, 422)
                    if clear:
                        revision = self._replace_session(None)
                if clear:
                    self._persist_session(None, revision)
                    if failure.code in BLOCKED_CODES:
                        raise
                    raise AccountError("登录已失效，请重新登录", failure.status, failure.code) from None
                raise
            with self._lock:
                self._check_generation(generation)
                if self._session is not stale:
                    raise AccountError("账号状态已变化，请重试", 401)
                revision = self._store_session(session)
            self._persist_session(session, revision)
            with self._lock:
                self._check_generation(generation)
            return session

    def authorized(self, method: str, path: str, body=None):
        with self._lock:
            session, generation = self._session, self._generation
            self._check_generation(generation)
            if self._auth_pending is not None:
                raise AccountError("账号操作进行中，请稍后重试")
        if session is None:
            raise AccountError("请先登录", 401)
        if session.access_expires - REFRESH_MARGIN_SECONDS <= time.time():
            session = self._refreshed(session, generation)
        for attempt in range(2):
            try:
                result = self._api(method, path, body, token=session.access_token, installation=self.installation_id)
                break
            except AccountError as failure:
                if attempt == 0 and failure.status == 401 and not failure.code:
                    session = self._refreshed(session, generation)
                    continue
                with self._lock:
                    self._check_generation(generation)
                    clear = failure.code in BLOCKED_CODES and self._session is session
                    if clear:
                        revision = self._replace_session(None)
                if clear:
                    self._persist_session(None, revision)
                raise
        with self._lock:
            self._check_generation(generation)
        return result

    @property
    def identity_context(self):
        """Account identity epoch, stable through token refresh; no credentials."""
        with self._lock:
            return self._generation, self._session.username if self._session else None


def quoted(value: str) -> str:
    return quote(str(value), safe="")
