"""Management-only key maintenance. Client API credentials never reach these routes."""
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.config.config import settings
from app.core.constants import API_VERSION
from app.core.security import require_admin_session
from app.core.log_privacy import resolve_configured_key
from app.core.provider_credentials import normalize_provider_keys
from app.domain.gemini_models import GeminiContent, GeminiRequest
from app.handler.error_handler import safe_failure
from app.router.gemini_routes import get_chat_service, get_key_manager
from app.service.chat.gemini_chat_service import GeminiChatService
from app.service.key.key_manager import KeyManager

router = APIRouter(prefix=f"/gemini/{API_VERSION}", tags=["Admin key maintenance"],
                   dependencies=[Depends(require_admin_session)])


class KeyRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)


class KeyBatchRequest(BaseModel):
    keys: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(min_length=1, max_length=100)
    key_type: Literal["valid", "invalid", "all"] = "all"


def _configured_keys():
    return frozenset(normalize_provider_keys(settings.API_KEYS))


def _validate_keys(keys):
    # Resolve public telemetry references to configured keys only inside admin operations.
    configured = _configured_keys()
    resolved = {}
    for label in keys:
        key = resolve_configured_key(label, configured)
        if key is None:
            raise HTTPException(status_code=404, detail="Configured key not found")
        resolved.setdefault(key, label)
    if not resolved:
        raise HTTPException(status_code=404, detail="Configured key not found")
    return [(label, key) for key, label in resolved.items()]


@router.post("/reset-fail-count")
async def reset_key_fail_count(request: KeyRequest, key_manager: KeyManager = Depends(get_key_manager)):
    _, key = _validate_keys([request.key])[0]
    if not await key_manager.reset_key_failure_count(key):
        raise HTTPException(status_code=404, detail="Configured key not found")
    return {"success": True, "message": "Failure count reset"}


@router.post("/reset-selected-fail-counts")
async def reset_selected_key_fail_counts(request: KeyBatchRequest, key_manager: KeyManager = Depends(get_key_manager)):
    keys = _validate_keys(request.keys)
    reset_count = 0
    for _, key in keys:
        if await key_manager.reset_key_failure_count(key):
            reset_count += 1
    return {"success": reset_count == len(keys), "reset_count": reset_count, "message": "Failure counts reset"}


@router.post("/reset-all-fail-counts")
async def reset_all_key_fail_counts(key_type: Literal["valid", "invalid", "all"] = "all",
                                    key_manager: KeyManager = Depends(get_key_manager)):
    current = await key_manager.get_keys_by_status()
    if key_type == "all":
        await key_manager.reset_failure_counts()
        return {"success": True, "reset_count": len(current.get("valid_keys", {})) + len(current.get("invalid_keys", {})), "message": "Failure counts reset"}
    group = set(current.get("valid_keys", {})) if key_type == "valid" else (
        set(current.get("invalid_keys", {})) if key_type == "invalid" else
        set(current.get("valid_keys", {})) | set(current.get("invalid_keys", {}))
    )
    reset_count = 0
    for key in group.intersection(_configured_keys()):
        if await key_manager.reset_key_failure_count(key):
            reset_count += 1
    return {"success": True, "reset_count": reset_count, "message": "Failure counts reset"}


async def _verify_one(key, chat_service, key_manager):
    # An explicit authenticated operator action; no replay, fallback or rotation.
    try:
        request = GeminiRequest(contents=[GeminiContent(role="user", parts=[{"text": "hi"}])],
                                generation_config={"temperature": 0.7, "topP": 1.0, "maxOutputTokens": 10})
        result = await chat_service.generate_content(settings.TEST_MODEL, request, key)
        if not result:
            return {"error_message": "Provider returned no result", "error_code": 502}
        await key_manager.reset_key_failure_count(key)
        return None
    except Exception as exc:
        failure = safe_failure(exc)
        # A temporary/429 error is not proof that this configured credential is invalid.
        return {"error_message": failure.detail, "error_code": failure.status_code}


@router.post("/verify-key")
async def verify_key(request: KeyRequest, chat_service: GeminiChatService = Depends(get_chat_service),
                     key_manager: KeyManager = Depends(get_key_manager)):
    _, key = _validate_keys([request.key])[0]
    failure = await _verify_one(key, chat_service, key_manager)
    if failure:
        return {"status": "invalid" if failure["error_code"] in (401, 403) else "unverified",
                "error": failure["error_message"], "error_code": failure["error_code"]}
    return {"status": "valid"}


@router.post("/verify-selected-keys")
async def verify_selected_keys(request: KeyBatchRequest, chat_service: GeminiChatService = Depends(get_chat_service),
                               key_manager: KeyManager = Depends(get_key_manager)):
    keys = _validate_keys(request.keys)
    successful, failed = [], {}
    # Bounded sequential calls: avoid an uncontrolled provider request burst.
    for label, key in keys:
        failure = await _verify_one(key, chat_service, key_manager)
        if failure:
            failed[label] = failure
        else:
            successful.append(label)
    return {"success": True, "message": "Key verification finished", "successful_keys": successful,
            "failed_keys": failed, "valid_count": len(successful), "invalid_count": len(failed)}
