"""Authorization and URI boundary for gateway-managed Gemini files."""
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
import re
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException

PROVIDER_FILE_BASE = "https://generativelanguage.googleapis.com/v1beta"
_OWNER_PREFIX = "rx-owner-v1:"
_FILE_NAME = re.compile(r"files/[A-Za-z0-9_-]{1,128}")


def owner_id(token: str) -> str:
    if not isinstance(token, str) or not token.strip():
        raise HTTPException(status_code=401, detail="File authorization required")
    return _OWNER_PREFIX + sha256(token.encode("utf-8")).hexdigest()


def owner_matches(stored: str, token: str) -> bool:
    if not isinstance(stored, str) or not stored:
        return False
    return any(compare_digest(stored.encode(), candidate.encode()) for candidate in owner_candidates(token))


def owner_candidates(token: str) -> tuple[str, ...]:
    """Keep previously token-bound records available; never treat a hash as a token."""
    fingerprint = owner_id(token)
    return (fingerprint,) if token.startswith(_OWNER_PREFIX) else (fingerprint, token)


def validate_file_name(name: str) -> str:
    if not isinstance(name, str) or not _FILE_NAME.fullmatch(name):
        raise HTTPException(status_code=400, detail="Invalid file name")
    return name


def validate_upload_url(url: str) -> str:
    """Only a provider-generated HTTPS resumable URL on the expected origin."""
    if not isinstance(url, str) or not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise HTTPException(status_code=502, detail="Invalid provider upload session")
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme == "https"
            and parsed.netloc == "generativelanguage.googleapis.com"
            and parsed.path == "/upload/v1beta/files"
            and not parsed.fragment
            and len(parse_qs(parsed.query).get("upload_id", [])) == 1
        ):
            return url
    except (TypeError, ValueError):
        pass
    raise HTTPException(status_code=502, detail="Invalid provider upload session")


def owned_record(record, token, *, require_current=True):
    if not record or not owner_matches(record.get("user_token"), token):
        raise HTTPException(status_code=404, detail="File not found")
    if require_current:
        try:
            expires = datetime.fromisoformat(str(record["expiration_time"]))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires <= datetime.now(timezone.utc):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            raise HTTPException(status_code=404, detail="File not found") from None
    if not record.get("api_key"):
        raise HTTPException(status_code=404, detail="File not found")
    return record


def _file_parts(payload):
    contents = payload.get("contents", []) or []
    system = payload.get("systemInstruction") or payload.get("system_instruction")
    if system:
        contents = [*contents, system]
    for content in contents:
        parts = content.get("parts", []) or []
        if isinstance(parts, dict):
            parts = [parts]
        for part in parts:
            if not isinstance(part, dict):
                continue
            fields = [key for key in ("fileData", "file_data") if key in part]
            if not fields:
                continue
            if len(fields) != 1 or not isinstance(part[fields[0]], dict):
                raise HTTPException(status_code=400, detail="Invalid file reference")
            data = part[fields[0]]
            uri_fields = [key for key in ("fileUri", "file_uri") if key in data]
            if len(uri_fields) != 1:
                raise HTTPException(status_code=400, detail="Invalid file reference")
            yield data[uri_fields[0]]


def file_names(payload, base_url):
    """Require canonical local record names, not arbitrary/partial URI matches."""
    prefixes = (PROVIDER_FILE_BASE + "/", base_url.rstrip("/") + "/")
    names = []
    for uri in _file_parts(payload):
        prefix = next((p for p in prefixes if isinstance(uri, str) and uri.startswith(p)), None)
        if prefix is None:
            raise HTTPException(status_code=400, detail="Only gateway-managed file references are supported")
        name = validate_file_name(uri[len(prefix):])
        if name not in names:
            names.append(name)
    return names


def reject_file_references(payload):
    # Different providers/TTS cannot use the gateway's Gemini file credentials.
    if any(True for _ in _file_parts(payload)):
        raise HTTPException(status_code=400, detail="File references are not supported on this route")


async def resolve_file_key(payload, base_url, default_key, token, lookup, verify_selected=None):
    names = file_names(payload, base_url)
    if not names:
        return default_key
    owner_id(token)
    keys = []
    for name in names:
        record = owned_record(await lookup(name, token), token)
        keys.append(record["api_key"])
    if any(key != keys[0] for key in keys):
        raise HTTPException(status_code=400, detail="Files belong to different provider credentials")
    if verify_selected is not None:
        await verify_selected(keys[0])
    return keys[0]
