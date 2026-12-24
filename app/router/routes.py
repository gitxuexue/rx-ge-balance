"""
路由配置模块，负责设置和配置应用程序的路由
"""

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config.config import settings
from app.core.log_privacy import is_key_ref, telemetry_ref
from app.core.security import (
    ADMIN_COOKIE, admin_cookie_secure, attach_admin_cookie, check_login_rate, clear_login_failures,
    has_admin_session, record_login_failure, require_admin_session, require_same_origin, revoke_admin_session,
)
from app.log.logger import get_routes_logger
from app.router import (
    admin_key_routes,
    config_routes,
    error_log_routes,
    files_routes,
    gemini_routes,
    key_routes,
    openai_compatiable_routes,
    openai_routes,
    scheduler_routes,
    stats_routes,
    version_routes,
    vertex_express_routes,
)
from app.service.key.key_manager import get_key_manager_instance
from app.service.stats.stats_service import StatsService
from app.utils.static_version import get_static_url

logger = get_routes_logger()

templates = Jinja2Templates(directory="app/templates")
# 设置模板全局变量
templates.env.globals["static_url"] = get_static_url


def setup_routers(app: FastAPI) -> None:
    """
    设置应用程序的路由

    Args:
        app: FastAPI应用程序实例
    """
    app.include_router(openai_routes.router)
    app.include_router(gemini_routes.router)
    app.include_router(gemini_routes.router_v1beta)
    app.include_router(admin_key_routes.router)
    app.include_router(config_routes.router)
    app.include_router(error_log_routes.router)
    app.include_router(scheduler_routes.router)
    app.include_router(stats_routes.router)
    app.include_router(version_routes.router)
    app.include_router(openai_compatiable_routes.router)
    app.include_router(vertex_express_routes.router)
    app.include_router(files_routes.router)
    app.include_router(key_routes.router)

    setup_page_routes(app)

    setup_health_routes(app)
    setup_api_stats_routes(app)


def setup_page_routes(app: FastAPI) -> None:
    """
    设置页面相关的路由

    Args:
        app: FastAPI应用程序实例
    """

    @app.get("/", response_class=HTMLResponse)
    async def auth_page(request: Request):
        """认证页面"""
        if has_admin_session(request):
            return RedirectResponse(url="/keys", status_code=303)
        return templates.TemplateResponse(request=request, name="auth.html", context={
            "error": "管理员令牌无效或未独立配置。" if request.query_params.get("error") == "1" else None})

    @app.post("/auth")
    async def authenticate(request: Request):
        """Create a bounded server-side session; never store the admin token in a cookie."""
        require_same_origin(request)
        check_login_rate(request)
        try:
            form = await request.form()
            response = RedirectResponse(url="/keys", status_code=303)
            attach_admin_cookie(response, request, form.get("auth_token"))
            clear_login_failures(request)
        except HTTPException:
            record_login_failure(request)
            return RedirectResponse(url="/?error=1", status_code=303)
        except Exception:
            record_login_failure(request)
            logger.warning("Administrator sign-in failed")
            return RedirectResponse(url="/?error=1", status_code=303)
        return response

    @app.post("/logout", dependencies=[Depends(require_admin_session)])
    async def logout(request: Request):
        revoke_admin_session(request)
        response = RedirectResponse(url="/", status_code=303)
        response.delete_cookie(ADMIN_COOKIE, httponly=True, secure=admin_cookie_secure(request),
                               samesite="strict", path="/")
        response.delete_cookie("auth_token", path="/")
        return response

    @app.get("/keys", response_class=HTMLResponse)
    async def keys_page(request: Request):
        """密钥管理页面"""
        if not has_admin_session(request):
            return RedirectResponse(url="/", status_code=302)
        try:
            key_manager = await get_key_manager_instance()
            keys_status = await key_manager.get_keys_by_status()
            total_keys = len(keys_status["valid_keys"]) + len(
                keys_status["invalid_keys"]
            )
            valid_key_count = len(keys_status["valid_keys"])
            invalid_key_count = len(keys_status["invalid_keys"])

            stats_service = StatsService()
            try:
                api_stats = await stats_service.get_api_usage_stats()
                stats_available = True
            except Exception:
                api_stats = {name: {"total": "—", "success": None, "failure": None}
                             for name in ("calls_1m", "calls_1h", "calls_24h", "calls_month")}
                stats_available = False

            logger.info(f"Keys status retrieved successfully. Total keys: {total_keys}")
            return templates.TemplateResponse(
                request=request, name="keys_status.html", context={
                    "is_admin": True,
                    "valid_keys": {},
                    "invalid_keys": {},
                    "total_keys": total_keys,
                    "valid_key_count": valid_key_count,
                    "invalid_key_count": invalid_key_count,
                    "api_stats": api_stats, "stats_available": stats_available,
                },
            )
        except Exception as e:
            logger.error("Error retrieving keys status or API stats")
            # Even if there's an error, render the page with whatever data is available
            # or with empty/default values, so the frontend can still load.
            return templates.TemplateResponse(
                request=request, name="keys_status.html", context={
                    "is_admin": True,
                    "valid_keys": {},
                    "invalid_keys": {},
                    "total_keys": "—",
                    "valid_key_count": "—",
                    "invalid_key_count": "—",
                    "stats_available": False,
                    "api_stats": {  # Provide a default structure for api_stats
                        "calls_1m": {"total": "—", "success": None, "failure": None},
                        "calls_1h": {"total": "—", "success": None, "failure": None},
                        "calls_24h": {"total": "—", "success": None, "failure": None},
                        "calls_month": {"total": "—", "success": None, "failure": None},
                    },
                },
            )

    @app.get("/config", response_class=HTMLResponse)
    async def config_page(request: Request):
        """配置编辑页面"""
        if not has_admin_session(request):
            return RedirectResponse(url="/", status_code=302)
        try:
            logger.info("Config page accessed successfully")
            return templates.TemplateResponse(request=request, name="config_editor.html", context={"is_admin": True})
        except Exception as e:
            logger.error(f"Error accessing config page: {str(e)}")
            raise

    @app.get("/logs", response_class=HTMLResponse)
    async def logs_page(request: Request):
        """错误日志页面"""
        if not has_admin_session(request):
            return RedirectResponse(url="/", status_code=302)
        try:
            logger.info("Logs page accessed successfully")
            return templates.TemplateResponse(request=request, name="error_logs.html", context={"is_admin": True})
        except Exception as e:
            logger.error(f"Error accessing logs page: {str(e)}")
            raise


def setup_health_routes(app: FastAPI) -> None:
    """
    设置健康检查相关的路由

    Args:
        app: FastAPI应用程序实例
    """

    @app.get("/health")
    async def health_check(request: Request):
        """Readiness: reports initialization, not provider availability."""
        ready = bool(getattr(request.app.state, "ready", False))
        body = {
            "status": "healthy" if ready else "not_ready",
            "ready": ready,
            "scheduler": getattr(request.app.state, "scheduler_status", "not_started"),
        }
        return JSONResponse(content=body, status_code=200 if ready else 503)

    @app.get("/health/live")
    async def liveness_check():
        """Process liveness only; never contacts providers."""
        return {"status": "alive"}


def setup_api_stats_routes(app: FastAPI) -> None:
    """
    设置 API 统计相关的路由

    Args:
        app: FastAPI应用程序实例
    """

    @app.get("/api/stats/details", dependencies=[Depends(require_admin_session)])
    async def api_stats_details(request: Request, period: str):
        """获取指定时间段内的 API 调用详情"""
        try:
            logger.info("Fetching API call metadata")
            stats_service = StatsService()
            details = await stats_service.get_api_call_details(period)
            return details
        except ValueError as e:
            logger.warning(
                "Invalid statistics period"
            )
            raise HTTPException(status_code=400, detail="Invalid period") from None
        except Exception as e:
            logger.error(
                "Statistics query failed"
            )
            raise HTTPException(status_code=500, detail="Statistics unavailable") from None

    @app.get("/api/stats/attention-keys", dependencies=[Depends(require_admin_session)])
    async def api_stats_attention_keys(
        request: Request, limit: int = Query(20, ge=1, le=1000), status_code: int = Query(429, ge=100, le=599)
    ):
        """返回最近24小时指定错误码次数最多的Key（仅包含内存Key列表中的）。默认错误码429。"""
        try:
            # 支持所有标准HTTP状态码范围
            # if not isinstance(status_code, int) or status_code < 100 or status_code > 599:
            #     return {"error": f"Unsupported status_code: {status_code}"}, 400

            key_manager = await get_key_manager_instance()
            keys_status = await key_manager.get_keys_by_status()
            in_memory_keys = set(keys_status.get("valid_keys", [])) | set(
                keys_status.get("invalid_keys", [])
            )
            stats_service = StatsService()
            data = await stats_service.get_attention_keys_last_24h(
                in_memory_keys, limit, status_code
            )
            return data
        except Exception as e:
            logger.error("Attention statistics query failed")
            raise HTTPException(status_code=500, detail="Statistics unavailable") from None

    async def _key_details(reference: str, period: str):
        try:
            return await StatsService().get_key_call_details(reference, period)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid period") from None
        except Exception:
            logger.error("Key statistics query failed")
            raise HTTPException(status_code=500, detail="Statistics unavailable") from None

    @app.get("/api/stats/key-details", dependencies=[Depends(require_admin_session)])
    async def api_stats_key_details(key: str, period: str):
        # URLs may contain a non-secret reference only.
        if not is_key_ref(key):
            raise HTTPException(status_code=400, detail="Use a credential reference")
        return await _key_details(key, period)

    @app.post("/api/stats/key-details", dependencies=[Depends(require_admin_session)])
    async def api_stats_key_details_body(payload: dict = Body(...)):
        try:
            reference = telemetry_ref(payload.get("key"), settings)
        except ValueError:
            raise HTTPException(status_code=400, detail="Use a credential reference or configured key") from None
        return await _key_details(reference, payload.get("period"))
