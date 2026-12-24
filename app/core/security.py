from hmac import compare_digest
from typing import Optional

from fastapi import Header, HTTPException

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


def verify_auth_token(token: str) -> bool:
    return _matches(token, settings.AUTH_TOKEN)


def _allowed_token(token: Optional[str]) -> bool:
    return verify_auth_token(token) or any(
        _matches(token, allowed) for allowed in (settings.ALLOWED_TOKENS or [])
    )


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
