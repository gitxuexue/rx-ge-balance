"""CORS and cache boundaries; authorization belongs to the actual route."""
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from app.config.config import settings
from app.middleware.smart_routing_middleware import SmartRoutingMiddleware


class PrivateResponseMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        # Sensitive data, login responses and admin pages must not be cached.
        path = request.url.path
        response = await call_next(request)
        if not path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "same-origin"
        return response


def setup_middlewares(app: FastAPI) -> None:
    app.add_middleware(SmartRoutingMiddleware)
    app.add_middleware(PrivateResponseMiddleware)
    # Same-origin administration needs no CORS. Explicit client API origins may opt in;
    # cross-origin cookie credentials are never enabled.
    origins = getattr(settings, "API_CORS_ORIGINS", []) or []
    def exact_origin(origin):
        try:
            parsed = urlsplit(origin)
            return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                    and parsed.username is None and parsed.password is None
                    and not parsed.path and not parsed.query and not parsed.fragment
                    and origin == f"{parsed.scheme}://{parsed.netloc}")
        except (TypeError, ValueError, AttributeError):
            return False
    origins = [origin for origin in origins if exact_origin(origin)]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Goog-Api-Key", "X-Goog-Upload-Protocol",
                           "X-Goog-Upload-Command", "X-Goog-Upload-Offset", "X-Goog-Upload-Header-Content-Length",
                           "X-Goog-Upload-Header-Content-Type"],
            expose_headers=["Retry-After", "X-Goog-Upload-URL", "X-Goog-Upload-Status", "X-Goog-Upload-Size-Received"],
            max_age=600,
        )
