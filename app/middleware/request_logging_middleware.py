"""Optional metadata-only request logging; never consumes or logs a request body."""
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from app.log.logger import get_request_logger

logger = get_request_logger()


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        route = getattr(request.scope.get("route"), "path", "unmatched")
        logger.info("%s %s %s", request.method, route, response.status_code)
        return response
