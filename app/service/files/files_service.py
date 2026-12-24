"""
文件管理服务
"""
import json
import secrets
from urllib.parse import urlencode
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, Tuple
from httpx import AsyncClient
import asyncio

from app.config.config import settings
from app.core.file_access import owner_id, owned_record, validate_file_name, validate_upload_url
from app.database import services as db_services
from app.database.models import FileState
from app.domain.file_models import FileMetadata, ListFilesResponse
from fastapi import HTTPException
from app.log.logger import get_files_logger
from app.service.key.key_manager import get_key_manager_instance

logger = get_files_logger()

# 全局上傳會話存儲
_upload_sessions: Dict[str, Dict[str, Any]] = {}
_upload_sessions_lock = asyncio.Lock()


class FilesService:
    """文件管理服务类"""
    
    async def _get_key_manager(self):
        return await get_key_manager_instance()

    async def ensure_key_available(self, key):
        manager = await self._get_key_manager()
        return await manager.ensure_gemini_key(key)

    async def record_provider_failure(self, key, status):
        if status == 401:
            manager = await self._get_key_manager()
            await manager.note_provider_failure(key, status)

    async def initialize_upload(
        self, headers: Dict[str, str], body: Optional[bytes], user_token: str,
        request_host: str
    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
        """Create an opaque gateway upload session, bound to the authenticated owner."""
        owner = owner_id(user_token)
        if not request_host:
            raise HTTPException(status_code=500, detail="Missing gateway origin")
        try:
            size = int(headers.get("x-goog-upload-header-content-length", "0"))
            if size < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid upload length") from None
        if headers.get("x-goog-upload-protocol", "resumable") != "resumable" or headers.get("x-goog-upload-command", "start") != "start":
            raise HTTPException(status_code=400, detail="Expected resumable upload start")
        try:
            key_manager = await self._get_key_manager()
            api_key = await key_manager.get_next_working_key()
            if not api_key:
                raise HTTPException(status_code=503, detail="No available API keys")
            forward = {
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "Content-Type": "application/json",
            }
            for name in ("x-goog-upload-header-content-length", "x-goog-upload-header-content-type"):
                if name in headers:
                    forward[name] = headers[name]
            async with AsyncClient(follow_redirects=False) as client:
                response = await client.post(
                    "https://generativelanguage.googleapis.com/upload/v1beta/files",
                    headers=forward, content=body, params={"key": api_key},
                )
            if response.status_code != 200:
                await self.record_provider_failure(api_key, response.status_code)
                raise HTTPException(status_code=response.status_code, detail="Upload initialization failed")
            upload_url = validate_upload_url(response.headers.get("x-goog-upload-url", ""))
            display_name = ""
            if body:
                try:
                    display_name = json.loads(body).get("displayName", "")
                except (ValueError, AttributeError):
                    pass
            await self._cleanup_expired_sessions()
            session_id = secrets.token_urlsafe(32)
            async with _upload_sessions_lock:
                _upload_sessions[session_id] = {
                    "api_key": api_key,
                    "user_token": owner,
                    "display_name": display_name,
                    "mime_type": headers.get("x-goog-upload-header-content-type", "application/octet-stream"),
                    "size_bytes": size,
                    "created_at": datetime.now(timezone.utc),
                    "upload_url": upload_url,
                    "lock": asyncio.Lock(),
                }
            # Never pass the provider's capability URL or either credential to the caller.
            # The same client must authenticate each subsequent gateway request.
            proxy_url = request_host.rstrip("/") + "/upload/v1beta/files?" + urlencode({"upload_id": session_id})
            return {}, {"X-Goog-Upload-URL": proxy_url, "X-Goog-Upload-Status": "active"}
        except HTTPException:
            raise
        except Exception:
            logger.error("Failed to initialize upload")
            raise HTTPException(status_code=502, detail="Upload initialization failed") from None

    async def _cleanup_expired_sessions(self):
        async with _upload_sessions_lock:
            now = datetime.now(timezone.utc)
            expired = [key for key, session in _upload_sessions.items()
                       if now - session["created_at"] >= timedelta(hours=1)]
            for key in expired:
                del _upload_sessions[key]

    async def get_upload_session(self, key: str, user_token: str) -> Optional[Dict[str, Any]]:
        owner = owner_id(user_token)
        async with _upload_sessions_lock:
            session = _upload_sessions.get(key)
            if not session or session["user_token"] != owner:
                return None
            if datetime.now(timezone.utc) - session["created_at"] >= timedelta(hours=1):
                del _upload_sessions[key]
                return None
            return session

    async def finish_upload_session(self, key: str, session: Dict[str, Any]):
        async with _upload_sessions_lock:
            if _upload_sessions.get(key) is session:
                del _upload_sessions[key]

    async def get_file(self, file_name: str, user_token: str) -> FileMetadata:
        """
        获取文件信息
        
        Args:
            file_name: 文件名称 (格式: files/{file_id})
            user_token: 用户令牌
            
        Returns:
            FileMetadata: 文件元数据
        """
        try:
            # 查询文件记录
            validate_file_name(file_name)
            file_record = owned_record(await db_services.get_owned_file_record_by_name(file_name, user_token), user_token)
            
            # 使用原始 API key 获取文件信息
            api_key = await self.ensure_key_available(file_record["api_key"])
            
            async with AsyncClient() as client:
                response = await client.get(
                    f"{settings.BASE_URL}/{file_name}",
                    params={"key": api_key}
                )
                
                if response.status_code != 200:
                    await self.record_provider_failure(api_key, response.status_code)
                    logger.error(f"Failed to get file: {response.status_code}")
                    raise HTTPException(status_code=response.status_code, detail="Failed to get file")
                
                file_data = response.json()
                
                # 檢查並更新文件狀態
                google_state = file_data.get("state", "PROCESSING")
                if google_state != getattr(file_record.get("state"), "value", None):
                    logger.info(f"File state changed from {file_record.get('state')} to {google_state}")
                    # 更新數據庫中的狀態
                    if google_state == "ACTIVE":
                        await db_services.update_file_record_state(
                            file_name=file_name,
                            state=FileState.ACTIVE,
                            update_time=datetime.now(timezone.utc)
                        )
                    elif google_state == "FAILED":
                        await db_services.update_file_record_state(
                            file_name=file_name,
                            state=FileState.FAILED,
                            update_time=datetime.now(timezone.utc)
                        )
                
                # 构建响应
                return FileMetadata(
                    name=file_data["name"],
                    displayName=file_data.get("displayName"),
                    mimeType=file_data["mimeType"],
                    sizeBytes=str(file_data["sizeBytes"]),
                    createTime=file_data["createTime"],
                    updateTime=file_data["updateTime"],
                    expirationTime=file_data["expirationTime"],
                    sha256Hash=file_data.get("sha256Hash"),
                    uri=file_data["uri"],
                    state=google_state
                )
                
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Failed to get file")
            raise HTTPException(status_code=500, detail="File operation failed")
    
    async def list_files(
        self, 
        page_size: int = 10,
        page_token: Optional[str] = None,
        user_token: Optional[str] = None
    ) -> ListFilesResponse:
        """
        列出文件
        
        Args:
            page_size: 每页大小
            page_token: 分页标记
            user_token: 用户令牌（可选，如果提供则只返回该用户的文件）
            
        Returns:
            ListFilesResponse: 文件列表响应
        """
        try:
            logger.debug("Listing owned files")
            
            owner_id(user_token)
            # 从数据库获取文件列表
            files, next_page_token = await db_services.list_file_records(
                user_token=user_token,
                page_size=page_size,
                page_token=page_token
            )
            
            logger.debug(f"Database returned {len(files)} files, next_page_token={next_page_token}")
            
            # 转换为响应格式
            file_list = []
            for file_record in files:
                owned_record(file_record, user_token)
                file_list.append(FileMetadata(
                    name=file_record["name"],
                    displayName=file_record.get("display_name"),
                    mimeType=file_record["mime_type"],
                    sizeBytes=str(file_record["size_bytes"]),
                    createTime=file_record["create_time"].isoformat() + "Z",
                    updateTime=file_record["update_time"].isoformat() + "Z",
                    expirationTime=file_record["expiration_time"].isoformat() + "Z",
                    sha256Hash=file_record.get("sha256_hash"),
                    uri=file_record["uri"],
                    state=file_record["state"].value if file_record.get("state") else "ACTIVE"
                ))
            
            response = ListFilesResponse(
                files=file_list,
                nextPageToken=next_page_token
            )
            
            logger.debug(f"Returning response with {len(response.files)} files, nextPageToken={response.nextPageToken}")
            
            return response
            
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Failed to list files")
            raise HTTPException(status_code=500, detail="File operation failed")
    
    async def delete_file(self, file_name: str, user_token: str) -> bool:
        """
        删除文件
        
        Args:
            file_name: 文件名称
            user_token: 用户令牌
            
        Returns:
            bool: 是否删除成功
        """
        try:
            # 查询文件记录
            validate_file_name(file_name)
            file_record = owned_record(await db_services.get_owned_file_record_by_name(file_name, user_token), user_token, require_current=False)
            
            # 使用原始 API key 删除文件
            api_key = await self.ensure_key_available(file_record["api_key"])
            
            async with AsyncClient() as client:
                response = await client.delete(
                    f"{settings.BASE_URL}/{file_name}",
                    params={"key": api_key}
                )
                
                if response.status_code not in [200, 204]:
                    await self.record_provider_failure(api_key, response.status_code)
                    logger.error(f"Failed to delete file: {response.status_code}")
                    # 如果 API 删除失败，但文件已过期，仍然删除数据库记录
                    expiration_time = datetime.fromisoformat(str(file_record["expiration_time"]))
                    if expiration_time.tzinfo is None:
                        expiration_time = expiration_time.replace(tzinfo=timezone.utc)
                    if expiration_time <= datetime.now(timezone.utc):
                        if not await db_services.delete_file_record(file_name):
                            raise HTTPException(status_code=502, detail="Failed to remove file record")
                        return True
                    raise HTTPException(status_code=response.status_code, detail="Failed to delete file")
            
            # 删除数据库记录
            if not await db_services.delete_file_record(file_name):
                raise HTTPException(status_code=502, detail="Failed to remove file record")
            return True
            
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Failed to delete file")
            raise HTTPException(status_code=500, detail="File operation failed")
    
    async def check_file_state(self, file_name: str, api_key: str) -> str:
        """
        檢查並更新文件狀態
        
        Args:
            file_name: 文件名稱
            api_key: API密鑰
            
        Returns:
            str: 當前狀態
        """
        try:
            validate_file_name(file_name)
            await self.ensure_key_available(api_key)
            async with AsyncClient() as client:
                response = await client.get(
                    f"{settings.BASE_URL}/{file_name}",
                    params={"key": api_key}
                )
                
                if response.status_code != 200:
                    logger.error(f"Failed to check file state: {response.status_code}")
                    return "UNKNOWN"
                
                file_data = response.json()
                google_state = file_data.get("state", "PROCESSING")
                
                # 更新數據庫狀態
                if google_state == "ACTIVE":
                    await db_services.update_file_record_state(
                        file_name=file_name,
                        state=FileState.ACTIVE,
                        update_time=datetime.now(timezone.utc)
                    )
                elif google_state == "FAILED":
                    await db_services.update_file_record_state(
                        file_name=file_name,
                        state=FileState.FAILED,
                        update_time=datetime.now(timezone.utc)
                    )
                
                return google_state
                
        except Exception as e:
            logger.error("Failed to check file state")
            return "UNKNOWN"
    
    async def cleanup_expired_files(self) -> int:
        """
        清理过期文件
        
        Returns:
            int: 清理的文件数量
        """
        try:
            # 获取过期文件
            expired_files = await db_services.delete_expired_file_records()
            
            if not expired_files:
                return 0
            
            # 尝试从 Gemini API 删除文件
            for file_record in expired_files:
                try:
                    api_key = await self.ensure_key_available(file_record["api_key"])
                    file_name = validate_file_name(file_record["name"])
                    
                    async with AsyncClient() as client:
                        await client.delete(
                            f"{settings.BASE_URL}/{file_name}",
                            params={"key": api_key}
                        )
                except Exception as e:
                    # 记录错误但继续处理其他文件
                    logger.error("Failed to delete file")
            
            return len(expired_files)
            
        except Exception as e:
            logger.error("Failed to cleanup expired files")
            return 0


# 单例实例
_files_service_instance: Optional[FilesService] = None


async def get_files_service() -> FilesService:
    """获取文件服务单例实例"""
    global _files_service_instance
    if _files_service_instance is None:
        _files_service_instance = FilesService()
    return _files_service_instance