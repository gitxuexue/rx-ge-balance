"""Proxy only an authenticated, owner-bound resumable upload session."""
from datetime import datetime, timezone, timedelta

from fastapi import Request, Response, HTTPException
from fastapi.responses import JSONResponse
from httpx import AsyncClient

from app.core.file_access import PROVIDER_FILE_BASE, validate_file_name, validate_upload_url
from app.database import services as db_services
from app.database.models import FileState
from app.log.logger import get_files_logger

logger = get_files_logger()
_UPLOAD_HEADERS = (
    "x-goog-upload-command", "x-goog-upload-offset", "content-type", "content-length"
)
# An upstream response must never leak a provider URL, cookies or auth headers.
_RESPONSE_HEADERS = (
    "content-type", "x-goog-upload-status", "x-goog-upload-size-received",
    "x-goog-upload-chunk-granularity",
)


class FileUploadHandler:
    async def proxy_upload_request(
        self, request: Request, session_id: str, session_info, files_service, user_token: str
    ) -> Response:
        try:
            async with session_info["lock"]:
                # Check again after waiting, so a finalized or expired session cannot replay.
                if await files_service.get_upload_session(
                    session_id, user_token
                ) is not session_info:
                    raise HTTPException(status_code=404, detail="Upload session not found")

                await files_service.ensure_key_available(session_info["api_key"])
                upload_url = validate_upload_url(session_info["upload_url"])
                headers = {name: request.headers[name] for name in _UPLOAD_HEADERS if name in request.headers}
                async with AsyncClient(follow_redirects=False) as client:
                    if request.method == "GET":
                        response = await client.get(upload_url)
                    else:
                        response = await client.post(
                            upload_url, headers=headers, content=await request.body(), timeout=300.0
                        )
                if response.status_code not in (200, 201, 308):
                    await files_service.record_provider_failure(session_info["api_key"], response.status_code)
                    raise HTTPException(status_code=response.status_code, detail="Upload failed")
                outgoing = {name: response.headers[name] for name in _RESPONSE_HEADERS if name in response.headers}
                if response.status_code == 308:
                    outgoing.setdefault("x-goog-upload-status", "active")
                final = request.method != "GET" and "finalize" in headers.get("x-goog-upload-command", "")
                if final and response.status_code in (200, 201):
                    # Provider finalized; invalidate before recording to avoid replay upon DB failure.
                    await files_service.finish_upload_session(session_id, session_info)
                    try:
                        file_data = response.json()["file"]
                        name = validate_file_name(file_data["name"])
                        # A finalized resource must have a canonical provider file URI.
                        canonical_uri = PROVIDER_FILE_BASE + "/" + name
                        if file_data.get("uri", canonical_uri) != canonical_uri:
                            raise ValueError("Invalid file URI")
                        now = datetime.now(timezone.utc)
                        expires = file_data.get("expirationTime")
                        expiration_time = datetime.fromisoformat(expires.replace("Z", "+00:00")) if expires else now + timedelta(hours=48)
                        state = FileState(file_data.get("state", "PROCESSING"))
                        record = await db_services.create_file_record(
                            name=name,
                            mime_type=file_data.get("mimeType", session_info["mime_type"]),
                            size_bytes=int(file_data.get("sizeBytes", session_info["size_bytes"])),
                            api_key=session_info["api_key"],
                            uri=canonical_uri,
                            create_time=now,
                            update_time=now,
                            expiration_time=expiration_time,
                            state=state,
                            display_name=file_data.get("displayName", session_info["display_name"]),
                            sha256_hash=file_data.get("sha256Hash"),
                            user_token=session_info["user_token"],
                        )
                        if not record or record.get("user_token") != session_info["user_token"]:
                            raise ValueError("Owner binding failed")
                        # Preserve standard file metadata; do not forward arbitrary upstream fields.
                        metadata = {k: file_data[k] for k in (
                            "name", "displayName", "mimeType", "sizeBytes", "createTime", "updateTime",
                            "expirationTime", "sha256Hash", "uri", "state", "videoMetadata"
                        ) if k in file_data}
                        metadata["uri"] = canonical_uri
                        outgoing.pop("content-type", None)
                        return JSONResponse({"file": metadata}, status_code=response.status_code, headers=outgoing)
                    except Exception:
                        logger.error("Finalized file could not be bound to its owner")
                        raise HTTPException(status_code=502, detail="File ownership could not be recorded") from None
                return Response(content=response.content, status_code=response.status_code, headers=outgoing)
        except HTTPException:
            raise
        except Exception:
            logger.error("Upload transport failed")
            raise HTTPException(status_code=502, detail="Upload failed") from None


_upload_handler_instance = None


def get_upload_handler() -> FileUploadHandler:
    global _upload_handler_instance
    if _upload_handler_instance is None:
        _upload_handler_instance = FileUploadHandler()
    return _upload_handler_instance
