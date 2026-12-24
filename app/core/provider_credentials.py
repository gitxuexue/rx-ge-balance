"""Provider credential validation independent of network clients and settings."""
from fastapi import HTTPException


def usable_provider_key(value) -> bool:
    return (
        isinstance(value, str) and 1 <= len(value) <= 512 and value.isascii()
        and not any(ord(c) <= 32 or ord(c) == 127 for c in value)
        and not value.startswith(("rx-key-v1:", "rx-owner-v1:"))
    )


def require_provider_key(value) -> str:
    if not usable_provider_key(value):
        raise HTTPException(status_code=503, detail="No usable provider credential configured")
    return value


def normalize_provider_keys(values) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(key for key in values if usable_provider_key(key)))
