"""
配置路由模块
"""

from typing import Any, Dict, List

from fastapi import Depends, APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.core.security import attach_admin_cookie, require_admin_session
from app.core.log_privacy import credential_ref, resolve_configured_key
from app.config.config import settings
from app.log.logger import Logger, get_config_routes_logger
from app.service.config.config_service import ConfigService
from app.service.proxy.proxy_check_service import get_proxy_check_service, ProxyCheckResult

router = APIRouter(prefix="/api/config", tags=["config"], dependencies=[Depends(require_admin_session)])

logger = get_config_routes_logger()


@router.get("", response_model=Dict[str, Any])
async def get_config(request: Request):
    return await ConfigService.get_config()


@router.put("", response_model=Dict[str, Any])
async def update_config(config_data: Dict[str, Any], request: Request, response: Response):
    # The admin credential is write-only; a blank field preserves the current value.
    if config_data.get("AUTH_TOKEN") == "":
        config_data.pop("AUTH_TOKEN")
    rotate = "AUTH_TOKEN" in config_data and config_data["AUTH_TOKEN"] != settings.AUTH_TOKEN
    admin = config_data.get("AUTH_TOKEN", settings.AUTH_TOKEN)
    clients = config_data.get("ALLOWED_TOKENS", settings.ALLOWED_TOKENS)
    if not isinstance(admin, str) or not admin.strip() or not isinstance(clients, list) or any(
        not isinstance(client, str) or not client.strip() or client == admin for client in clients
    ):
        raise HTTPException(status_code=400, detail="Set a separate non-empty administrator credential and client credentials")

    try:
        result = await ConfigService.update_config(config_data)
        # 配置更新成功后，立即更新所有 logger 的级别
        if "LOG_LEVEL" in config_data:
            Logger.update_log_levels(config_data["LOG_LEVEL"])
        logger.info("Log levels updated after configuration change.")
        if rotate:
            attach_admin_cookie(response, request, admin)
        return result
    except Exception as e:
        logger.error("Configuration update failed")
        raise HTTPException(status_code=400, detail="Configuration update failed") from None


@router.post("/reset", response_model=Dict[str, Any])
async def reset_config(request: Request):
    try:
        return await ConfigService.reset_config()
    except Exception:
        raise HTTPException(status_code=400, detail="Reset configuration conflicts with current administrator credential or is invalid") from None


class DeleteKeysRequest(BaseModel):
    keys: List[str] = Field(min_length=1, max_length=1000)


class DeleteKeyRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)


def _resolve_delete_keys(labels):
    configured = set(settings.API_KEYS or [])
    keys = [resolve_configured_key(label, configured) for label in labels]
    if not keys or any(key is None for key in keys):
        raise HTTPException(status_code=404, detail="Configured key not found")
    return list(dict.fromkeys(keys))


@router.post("/keys/delete", response_model=Dict[str, Any])
async def delete_single_key(payload: DeleteKeyRequest):
    key = _resolve_delete_keys([payload.key])[0]
    try:
        result = await ConfigService.delete_key(key)
        if not result.get("success"):
            raise HTTPException(status_code=404, detail="Configured key not found")
        return {"success": True, "message": "Key deleted"}
    except HTTPException:
        raise
    except Exception:
        logger.error("Administrative key deletion failed")
        raise HTTPException(status_code=500, detail="Key deletion failed") from None


@router.post("/keys/delete-selected", response_model=Dict[str, Any])
async def delete_selected_keys_route(delete_request: DeleteKeysRequest):
    keys = _resolve_delete_keys(delete_request.keys)
    try:
        result = await ConfigService.delete_selected_keys(keys)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail="Key deletion failed")
        return {"success": True, "deleted_count": result.get("deleted_count", 0),
                "not_found_keys": [credential_ref(key) for key in result.get("not_found_keys", [])],
                "message": "Selected keys deleted"}
    except HTTPException:
        raise
    except Exception:
        logger.error("Administrative bulk key deletion failed")
        raise HTTPException(status_code=500, detail="Key deletion failed") from None


@router.get("/ui/models")
async def get_ui_models(request: Request):

    try:
        models = await ConfigService.fetch_ui_models()
        return models
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Unexpected error in /ui/models endpoint: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"An unexpected error occurred while fetching UI models: {str(e)}",
        )


class ProxyCheckRequest(BaseModel):
    """Proxy check request"""
    proxy: str = Field(..., description="Proxy address to check")
    use_cache: bool = Field(True, description="Whether to use cached results")


class ProxyBatchCheckRequest(BaseModel):
    """Batch proxy check request"""
    proxies: List[str] = Field(..., description="List of proxy addresses to check")
    use_cache: bool = Field(True, description="Whether to use cached results")
    max_concurrent: int = Field(5, description="Maximum concurrent check count", ge=1, le=10)


@router.post("/proxy/check", response_model=ProxyCheckResult)
async def check_single_proxy(proxy_request: ProxyCheckRequest, request: Request):
    """Check if a single proxy is available"""
    
    try:
        logger.info("Checking configured proxy")
        proxy_service = get_proxy_check_service()
        result = await proxy_service.check_single_proxy(
            proxy_request.proxy, 
            proxy_request.use_cache
        )
        return result
    except Exception as e:
        logger.error("Proxy check failed")
        raise HTTPException(status_code=500, detail="Proxy check failed")


@router.post("/proxy/check-all", response_model=List[ProxyCheckResult])
async def check_all_proxies(batch_request: ProxyBatchCheckRequest, request: Request):
    """Check multiple proxies availability"""
    
    try:
        logger.info(f"Batch checking {len(batch_request.proxies)} proxies")
        proxy_service = get_proxy_check_service()
        results = await proxy_service.check_multiple_proxies(
            batch_request.proxies,
            batch_request.use_cache,
            batch_request.max_concurrent
        )
        return results
    except Exception as e:
        logger.error("Batch proxy check failed")
        raise HTTPException(status_code=500, detail="Batch proxy check failed")


@router.get("/proxy/cache-stats")
async def get_proxy_cache_stats(request: Request):
    """Get proxy check cache statistics"""
    
    try:
        proxy_service = get_proxy_check_service()
        stats = proxy_service.get_cache_stats()
        return stats
    except Exception as e:
        logger.error(f"Get proxy cache stats failed: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Get cache stats failed: {str(e)}")


@router.post("/proxy/clear-cache")
async def clear_proxy_cache(request: Request):
    """Clear proxy check cache"""
    
    try:
        proxy_service = get_proxy_check_service()
        proxy_service.clear_cache()
        return {"success": True, "message": "Proxy check cache cleared"}
    except Exception as e:
        logger.error(f"Clear proxy cache failed: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Clear cache failed: {str(e)}")
