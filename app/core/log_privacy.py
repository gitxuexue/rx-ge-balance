"""Minimal durable observability: references and bounded metadata, never request bodies."""
from hashlib import sha256
import re

PREFIX = "rx-key-v1:"
_REF = re.compile(r"rx-key-v1:[0-9a-f]{64}")
_MODEL = re.compile(r"(?:models/)?(?:gemini|gemma|imagen|embedding|text-embedding|aqa|tts|gpt|veo|chirp)[-A-Za-z0-9._]{0,89}")
_ERROR_TYPES = frozenset({
    "gemini-chat-non-stream", "gemini-chat-stream", "gemini-count-tokens", "gemini-embed-single",
    "gemini-embed-batch", "openai-embedding", "openai-chat-non-stream", "openai-chat-stream",
    "openai-image-stream", "openai-image-non-stream", "google-tts", "tts-api-error",
    "openai-compatiable-non-stream", "openai-compatiable-stream",
})


def is_key_ref(value) -> bool:
    return isinstance(value, str) and _REF.fullmatch(value) is not None


def credential_ref(value):
    """Hash a credential at write time; never use an incoming reference as the credential."""
    if not isinstance(value, str) or not value.strip():
        return None
    return PREFIX + sha256(value.encode("utf-8")).hexdigest()


def stored_ref(value):
    """Project old raw-key records without rewriting the user's database."""
    return value if is_key_ref(value) else credential_ref(value)


def configured_provider_keys(settings):
    keys = set()
    for field in ("API_KEYS", "VERTEX_API_KEYS"):
        values = getattr(settings, field, [])
        if isinstance(values, (tuple, list)):
            keys.update(k for k in values if isinstance(k, str) and k.strip())
    paid = getattr(settings, "PAID_KEY", "")
    if isinstance(paid, str) and paid.strip():
        keys.add(paid)
    return keys


def resolve_configured_key(value, keys):
    """References are identifiers only, and never accepted by client authentication."""
    if is_key_ref(value):
        return next((key for key in keys if credential_ref(key) == value), None)
    return value if isinstance(value, str) and value in keys else None


def lookup_aliases(reference, keys):
    """Reference equality plus legacy rows for the currently configured credential."""
    if not is_key_ref(reference):
        return ()
    key = resolve_configured_key(reference, keys)
    return (reference, key) if key and not is_key_ref(key) else (reference,)


def safe_status(value):
    return value if type(value) is int and 100 <= value <= 599 else None


def safe_latency(value):
    return value if type(value) is int and 0 <= value <= 2_147_483_647 else None


def safe_model(value, settings):
    if not isinstance(value, str) or not _MODEL.fullmatch(value):
        return "other-model" if value else None
    secrets = configured_provider_keys(settings)
    clients = getattr(settings, "ALLOWED_TOKENS", [])
    if isinstance(clients, (list, tuple)):
        secrets.update(x for x in clients if isinstance(x, str) and x)
    admin = getattr(settings, "AUTH_TOKEN", "")
    if isinstance(admin, str) and admin:
        secrets.add(admin)
    if "AIza" in value or "sk-" in value or any(secret and secret in value for secret in secrets):
        return "other-model"
    return value


def operation_types_matching(term):
    return tuple(kind for kind in _ERROR_TYPES if term.lower() in kind)


def safe_error_type(value):
    return value if isinstance(value, str) and value in _ERROR_TYPES else "other-error"


def status_summary(code):
    code = safe_status(code)
    return {
        400: "Request rejected",
        401: "Authentication failed",
        403: "Access denied",
        404: "Resource unavailable",
        408: "Request timed out",
        413: "Request too large",
        429: "Rate limit reached",
        500: "Internal error",
        502: "Provider or transport failure",
        503: "Service temporarily unavailable",
        504: "Provider request timed out",
    }.get(code, "Request failed")


def safe_error_record(row, settings):
    """Project a fixed metadata schema; never read/return request_msg or raw error_log."""
    return {
        "id": row["id"],
        "gemini_key": stored_ref(row.get("gemini_key")),
        "model_name": safe_model(row.get("model_name"), settings),
        "error_type": safe_error_type(row.get("error_type")),
        "error_code": safe_status(row.get("error_code")),
        "request_time": row.get("request_time"),
        "error_log": status_summary(row.get("error_code")),
        "request_msg": None,
    }


def telemetry_ref(value, settings):
    """A full stored reference or a configured credential passed in a private JSON body."""
    if is_key_ref(value):
        return value
    resolved = resolve_configured_key(value, configured_provider_keys(settings))
    if not resolved:
        raise ValueError("Use a credential reference or configured key")
    return credential_ref(resolved)
