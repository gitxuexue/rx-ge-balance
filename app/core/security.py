from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
from time import monotonic
from urllib.parse import urlsplit
from typing import Optional

from fastapi import Header, HTTPException, Request, Response

from app.config.config import settings
from app.log.logger import get_security_logger

logger = get_security_logger()


def _matches(candidate: Optional[str], configured: Optional[str]) -> bool:
    """Fail closed for absent/blank credentials; compare real values exactly."""
    if not isinstance(candidate, str) or not isinstance(configured, str):
        return False
    if not candidate.strip() or not configured.strip():
        return False
    return compare_digest(candidate.encode("utf-8"), configured.encode("utf-8"))


def _client_tokens():
    values = settings.ALLOWED_TOKENS
    return values if isinstance(values, (list, tuple)) else ()


def verify_auth_token(token: str) -> bool:
    # A shared/legacy client token must never unlock the administration plane.
    return _matches(token, settings.AUTH_TOKEN) and not any(
        _matches(token, client) for client in _client_tokens()
    )


def _allowed_token(token: Optional[str]) -> bool:
    return any(_matches(token, allowed) for allowed in _client_tokens())


ADMIN_COOKIE = "rx_admin_session"
_MAX_SESSIONS = 1024
_MAX_LOGIN_SOURCES = 2048
_LOGIN_WINDOW = 300
_MAX_LOGIN_FAILURES = 8
_login_failures: dict[str, tuple[int, float]] = {}
_sessions: dict[str, tuple[float, str]] = {}


def _login_source(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def check_login_rate(request: Request) -> None:
    now = monotonic()
    source = _login_source(request)
    for key, (_, expiry) in list(_login_failures.items()):
        if expiry <= now:
            del _login_failures[key]
    record = _login_failures.get(source)
    if record and record[0] >= _MAX_LOGIN_FAILURES:
        raise HTTPException(status_code=429, detail="Too many sign-in attempts",
                            headers={"Retry-After": str(max(1, int(record[1] - now) + 1))})
    if not record and len(_login_failures) >= _MAX_LOGIN_SOURCES:
        raise HTTPException(status_code=429, detail="Too many sign-in attempts",
                            headers={"Retry-After": str(_LOGIN_WINDOW)})


def record_login_failure(request: Request) -> None:
    source = _login_source(request)
    if source not in _login_failures and len(_login_failures) >= _MAX_LOGIN_SOURCES:
        return
    count, expiry = _login_failures.get(source, (0, monotonic() + _LOGIN_WINDOW))
    _login_failures[source] = (count + 1, expiry)


def clear_login_failures(request: Request) -> None:
    _login_failures.pop(_login_source(request), None)


def _fingerprint(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _admin_fingerprint() -> Optional[str]:
    token = settings.AUTH_TOKEN
    return _fingerprint(token) if verify_auth_token(token) else None


def _session_id(value):
    if not isinstance(value, str) or not (1 <= len(value) <= 128):
        return None
    return _fingerprint(value)


def revoke_admin_session(request: Request) -> None:
    session = _session_id(request.cookies.get(ADMIN_COOKIE))
    if session:
        _sessions.pop(session, None)


def issue_admin_session(request: Request, credential: str) -> tuple[str, int]:
    if not verify_auth_token(credential):
        raise HTTPException(status_code=401, detail="Invalid administrator credential")
    revoke_admin_session(request)
    ttl = getattr(settings, "ADMIN_SESSION_EXPIRE", 3600)
    ttl = ttl if type(ttl) is int and 300 <= ttl <= 86400 else 3600
    now = monotonic()
    fingerprint = _fingerprint(credential)
    for key, (expiry, identity) in list(_sessions.items()):
        if expiry <= now or identity != fingerprint:
            del _sessions[key]
    if len(_sessions) >= _MAX_SESSIONS:
        del _sessions[min(_sessions, key=lambda key: _sessions[key][0])]
    value = token_urlsafe(32)
    _sessions[_fingerprint(value)] = (now + ttl, fingerprint)
    return value, ttl


def has_admin_session(request: Request) -> bool:
    session = _session_id(request.cookies.get(ADMIN_COOKIE))
    if not session:
        return False
    saved = _sessions.get(session)
    active = _admin_fingerprint()
    if not saved:
        return False
    if saved[0] <= monotonic() or active is None or not compare_digest(saved[1], active):
        _sessions.pop(session, None)
        return False
    return True


def admin_cookie_secure(request: Request) -> bool:
    # HTTPS is always secure; also permit forcing this behind a trusted proxy.
    return request.url.scheme == "https" or getattr(settings, "ADMIN_COOKIE_SECURE", False) is True


def attach_admin_cookie(response: Response, request: Request, credential: str) -> None:
    value, ttl = issue_admin_session(request, credential)
    response.set_cookie(ADMIN_COOKIE, value, httponly=True, secure=admin_cookie_secure(request),
                        samesite="strict", max_age=ttl, path="/")
    response.delete_cookie("auth_token", path="/")


def _origin(value: str):
    try:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or url.password is not None:
            return None
        return url.scheme, url.hostname.lower(), url.port or (443 if url.scheme == "https" else 80)
    except (ValueError, TypeError, AttributeError):
        return None


def require_same_origin(request: Request) -> None:
    """Protect login and all cookie-authenticated mutation routes from CSRF."""
    origin = request.headers.get("origin")
    supplied = origin if origin is not None else request.headers.get("referer")
    expected = _origin(str(request.url))
    if not expected or not supplied or _origin(supplied) != expected:
        raise HTTPException(status_code=403, detail="Same-origin request required")
    # Origin is an origin, not a full URL. A referer may include a path.
    if origin is not None and (urlsplit(origin).path not in ("", "/") or urlsplit(origin).query or urlsplit(origin).fragment):
        raise HTTPException(status_code=403, detail="Same-origin request required")


async def require_admin_session(request: Request) -> None:
    if not has_admin_session(request):
        raise HTTPException(status_code=401, detail="Administrator session required")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        require_same_origin(request)


def _bearer_token(authorization: Optional[str]) -> str:
    if not isinstance(authorization, str) or not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    scheme, sep, token = authorization.partition(" ")
    if not sep or scheme.lower() != "bearer" or not token or token != token.strip():
        raise HTTPException(status_code=401, detail="Invalid Authorization header format")
    return token


class SecurityService:
    async def verify_key(self, key: str):
        if not _allowed_token(key):
            logger.warning("Invalid key")
            raise HTTPException(status_code=401, detail="Invalid key")
        return key

    async def verify_authorization(
        self, authorization: Optional[str] = Header(None)
    ) -> str:
        token = _bearer_token(authorization)
        if not _allowed_token(token):
            logger.warning("Invalid token")
            raise HTTPException(status_code=401, detail="Invalid token")
        return token

    async def verify_goog_api_key(
        self, x_goog_api_key: Optional[str] = Header(None)
    ) -> str:
        if not _allowed_token(x_goog_api_key):
            logger.warning("Missing or invalid x-goog-api-key")
            raise HTTPException(status_code=401, detail="Invalid x-goog-api-key")
        return x_goog_api_key

    async def verify_auth_token(
        self, authorization: Optional[str] = Header(None)
    ) -> str:
        # Preserve the upstream admin client's raw-token legacy form, but never
        # remove arbitrary embedded occurrences of "Bearer ".
        token = authorization
        if isinstance(authorization, str) and authorization.lower().startswith("bearer "):
            token = _bearer_token(authorization)
        if not verify_auth_token(token):
            logger.warning("Invalid or missing admin authorization")
            raise HTTPException(status_code=401, detail="Invalid auth_token")
        return token

    async def verify_key_or_goog_api_key(
        self, key: Optional[str] = None, x_goog_api_key: Optional[str] = Header(None)
    ) -> str:
        if _allowed_token(key):
            return key
        if _allowed_token(x_goog_api_key):
            return x_goog_api_key
        logger.warning("Invalid key and missing or invalid x-goog-api-key")
        raise HTTPException(status_code=401, detail="Invalid key or x-goog-api-key")
