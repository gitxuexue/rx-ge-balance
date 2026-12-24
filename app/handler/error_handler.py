"""Gateway failure boundary: preserve status, not provider payloads or credentials."""
import json
import logging
from contextlib import asynccontextmanager
from email.utils import parsedate_to_datetime

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse


def retry_after(value):
    """Forward only a well-formed delta-seconds or HTTP date."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    if not value.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    if value.isdigit():
        return value
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            from email.utils import format_datetime
            from datetime import timezone
            return format_datetime(date.astimezone(timezone.utc), usegmt=True)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


class ProviderFailure(Exception):
    def __init__(self, status_code, retry=None):
        self.status_code = status_code if type(status_code) is int and 400 <= status_code <= 599 else 502
        self.detail = {
            401: "Provider authentication failed",
            403: "Provider access denied",
            429: "Provider rate limit reached; retry later",
            503: "Provider temporarily unavailable",
            504: "Provider request timed out",
        }.get(self.status_code, "Provider request failed")
        value = retry_after(retry)
        self.headers = {"Retry-After": value} if value else {}
        super().__init__(self.status_code, self.detail)

    @classmethod
    def from_response(cls, response):
        return cls(response.status_code, response.headers.get("Retry-After"))


def safe_failure(exc):
    if isinstance(exc, ProviderFailure):
        return exc
    if isinstance(exc, HTTPException):
        return ProviderFailure(exc.status_code, (exc.headers or {}).get("Retry-After"))
    if isinstance(exc, httpx.TimeoutException):
        return ProviderFailure(504)
    if isinstance(exc, httpx.HTTPStatusError):
        return ProviderFailure.from_response(exc.response)
    if isinstance(exc, httpx.RequestError):
        return ProviderFailure(502)
    # Some older adapters still raise Exception(status, raw body).
    args = getattr(exc, "args", ())
    return ProviderFailure(args[0] if args and type(args[0]) is int else 502)


def failure_response(exc):
    failure = safe_failure(exc)
    return JSONResponse(
        status_code=failure.status_code,
        headers=failure.headers,
        content={"error": {"code": failure.status_code, "message": failure.detail}},
    )


async def stream_response(raw_stream):
    """Read the first frame before committing HTTP status. Never replay a stream."""
    try:
        first = await anext(raw_stream)
        if not isinstance(first, str) or not first.startswith("data:"):
            await raw_stream.aclose()
            return failure_response(ProviderFailure(502))
    except StopAsyncIteration:
        return failure_response(ProviderFailure(502))
    except Exception as exc:
        await raw_stream.aclose()
        return failure_response(exc)

    async def combined():
        try:
            yield first
            async for frame in raw_stream:
                yield frame
        except Exception as exc:
            failure = safe_failure(exc)
            error = {"error": {"code": failure.status_code, "message": failure.detail}}
            if failure.headers:
                error["error"]["retry_after"] = failure.headers["Retry-After"]
            yield "data: " + json.dumps(error) + "\n\n"
        finally:
            await raw_stream.aclose()

    return StreamingResponse(combined(), media_type="text/event-stream")


@asynccontextmanager
async def handle_route_errors(logger: logging.Logger, operation_name: str, success_message=None, failure_message=None):
    try:
        yield
        logger.info(success_message or f"{operation_name} request successful")
    except HTTPException:
        raise
    except ProviderFailure as exc:
        logger.warning("%s failed: %s", operation_name, exc.status_code)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=exc.headers) from None
    except Exception as exc:
        failure = safe_failure(exc)
        logger.warning("%s failed: %s", operation_name, failure.status_code)
        raise HTTPException(status_code=failure.status_code, detail=failure.detail, headers=failure.headers) from None
