from fastapi import APIRouter, Body, Depends, HTTPException, Request
from starlette import status
from app.core.security import require_admin_session
from app.config.config import settings
from app.core.log_privacy import is_key_ref, telemetry_ref
from app.service.stats.stats_service import StatsService
from app.log.logger import get_stats_logger

logger = get_stats_logger()



router = APIRouter(
    prefix="/api",
    tags=["stats"],
    dependencies=[Depends(require_admin_session)]
)

stats_service = StatsService()

async def _usage(reference: str):
    try:
        return await stats_service.get_key_usage_details_last_24h(reference) or {}
    except Exception:
        logger.error("Key usage statistics unavailable")
        raise HTTPException(status_code=500, detail="Statistics unavailable") from None


@router.get("/key-usage-details/{reference}")
async def get_key_usage_details(reference: str):
    if not is_key_ref(reference):
        raise HTTPException(status_code=400, detail="Use a credential reference")
    return await _usage(reference)


@router.post("/key-usage-details")
async def get_key_usage_details_body(payload: dict = Body(...)):
    try:
        reference = telemetry_ref(payload.get("key"), settings)
    except ValueError:
        raise HTTPException(status_code=400, detail="Use a credential reference or configured key") from None
    return await _usage(reference)
