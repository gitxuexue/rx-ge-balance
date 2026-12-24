# app/service/stats_service.py

import datetime
from typing import Union

from sqlalchemy import and_, case, func, or_, select

from app.database.connection import database
from app.config.config import settings
from app.core.log_privacy import (configured_provider_keys, credential_ref, lookup_aliases, safe_latency, safe_model, safe_status, stored_ref)
from app.database.models import RequestLog
from app.log.logger import get_stats_logger

logger = get_stats_logger()


class StatsService:
    """Service class for handling statistics related operations."""

    async def get_calls_in_last_seconds(self, seconds: int) -> dict[str, int]:
        """获取过去 N 秒内的调用次数 (总数、成功、失败)"""
        try:
            cutoff_time = datetime.datetime.now() - datetime.timedelta(seconds=seconds)
            query = select(
                func.count(RequestLog.id).label("total"),
                func.sum(
                    case(
                        (
                            and_(
                                RequestLog.is_success.is_(True),
                                RequestLog.status_code >= 200,
                                RequestLog.status_code < 300,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("success"),
                func.sum(
                    case(
                        (
                            or_(
                                RequestLog.is_success.is_(False),
                                RequestLog.status_code < 200,
                                RequestLog.status_code >= 300,
                            ),
                            1,
                        ),
                        (RequestLog.status_code.is_(None), 1),
                        else_=0,
                    )
                ).label("failure"),
            ).where(RequestLog.request_time >= cutoff_time)
            result = await database.fetch_one(query)
            if result:
                return {
                    "total": result["total"] or 0,
                    "success": result["success"] or 0,
                    "failure": result["failure"] or 0,
                }
            return {"total": 0, "success": 0, "failure": 0}
        except Exception as e:
            logger.error("Statistics query failed")
            raise

    async def get_calls_in_last_minutes(self, minutes: int) -> dict[str, int]:
        """获取过去 N 分钟内的调用次数 (总数、成功、失败)"""
        return await self.get_calls_in_last_seconds(minutes * 60)

    async def get_calls_in_last_hours(self, hours: int) -> dict[str, int]:
        """获取过去 N 小时内的调用次数 (总数、成功、失败)"""
        return await self.get_calls_in_last_seconds(hours * 3600)

    async def get_calls_in_current_month(self) -> dict[str, int]:
        """获取当前自然月内的调用次数 (总数、成功、失败)"""
        try:
            now = datetime.datetime.now()
            start_of_month = now.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            query = select(
                func.count(RequestLog.id).label("total"),
                func.sum(
                    case(
                        (
                            and_(
                                RequestLog.is_success.is_(True),
                                RequestLog.status_code >= 200,
                                RequestLog.status_code < 300,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("success"),
                func.sum(
                    case(
                        (
                            or_(
                                RequestLog.is_success.is_(False),
                                RequestLog.status_code < 200,
                                RequestLog.status_code >= 300,
                            ),
                            1,
                        ),
                        (RequestLog.status_code.is_(None), 1),
                        else_=0,
                    )
                ).label("failure"),
            ).where(RequestLog.request_time >= start_of_month)
            result = await database.fetch_one(query)
            if result:
                return {
                    "total": result["total"] or 0,
                    "success": result["success"] or 0,
                    "failure": result["failure"] or 0,
                }
            return {"total": 0, "success": 0, "failure": 0}
        except Exception as e:
            logger.error("Statistics query failed")
            raise

    async def get_api_usage_stats(self) -> dict:
        """获取所有需要的 API 使用统计数据 (总数、成功、失败)"""
        try:
            stats_1m = await self.get_calls_in_last_minutes(1)
            stats_1h = await self.get_calls_in_last_hours(1)
            stats_24h = await self.get_calls_in_last_hours(24)
            stats_month = await self.get_calls_in_current_month()

            return {
                "calls_1m": stats_1m,
                "calls_1h": stats_1h,
                "calls_24h": stats_24h,
                "calls_month": stats_month,
            }
        except Exception as e:
            logger.error("Statistics query failed")
            raise

    async def get_api_call_details(self, period: str) -> list[dict]:
        """
        获取指定时间段内的 API 调用详情

        Args:
            period: 时间段标识 ('1m', '1h', '24h')

        Returns:
            包含调用详情的字典列表，每个字典包含 timestamp, key, model, status, status_code, latency_ms, error_log_id(可选)

        Raises:
            ValueError: 如果 period 无效
        """
        now = datetime.datetime.now()
        if period == "1m":
            start_time = now - datetime.timedelta(minutes=1)
        elif period == "1h":
            start_time = now - datetime.timedelta(hours=1)
        elif period == "8h":
            start_time = now - datetime.timedelta(hours=8)
        elif period == "24h":
            start_time = now - datetime.timedelta(hours=24)
        else:
            raise ValueError(f"无效的时间段标识: {period}")

        try:
            query = (
                select(
                    RequestLog.request_time.label("timestamp"),
                    RequestLog.api_key.label("key"),
                    RequestLog.model_name.label("model"),
                    RequestLog.status_code.label("status_code"),
                    RequestLog.latency_ms.label("latency_ms"),
                    RequestLog.is_success.label("is_success"),
                )
                .where(RequestLog.request_time >= start_time)
                .order_by(RequestLog.request_time.desc())
            )

            results = await database.fetch_all(query)

            details: list[dict] = []
            for row in results:
                code = safe_status(row["status_code"])
                status = "success" if row["is_success"] and code is not None and 200 <= code < 300 else "failure"

                record = {
                    "timestamp": row["timestamp"].isoformat(),
                    "key": stored_ref(row["key"]),
                    "model": safe_model(row["model"], settings),
                    "status": status,
                    "status_code": code,
                    "latency_ms": safe_latency(row["latency_ms"]),
                }

                details.append(record)

            logger.info(
                f"Retrieved {len(details)} API call details for period '{period}'"
            )
            return details

        except Exception as e:
            logger.error("Statistics query failed")
            raise

    async def get_key_call_details(self, key: str, period: str) -> list[dict]:
        """获取指定密钥在指定时间段内的调用详情 (与 get_api_call_details 结构一致)"""
        now = datetime.datetime.now()
        if period == "1m":
            start_time = now - datetime.timedelta(minutes=1)
        elif period == "1h":
            start_time = now - datetime.timedelta(hours=1)
        elif period == "8h":
            start_time = now - datetime.timedelta(hours=8)
        elif period == "24h":
            start_time = now - datetime.timedelta(hours=24)
        else:
            raise ValueError(f"无效的时间段标识: {period}")

        try:
            query = (
                select(
                    RequestLog.request_time.label("timestamp"),
                    RequestLog.api_key.label("key"),
                    RequestLog.model_name.label("model"),
                    RequestLog.status_code.label("status_code"),
                    RequestLog.latency_ms.label("latency_ms"),
                    RequestLog.is_success.label("is_success"),
                )
                .where(RequestLog.request_time >= start_time, RequestLog.api_key.in_(lookup_aliases(key, configured_provider_keys(settings))))
                .order_by(RequestLog.request_time.desc())
            )

            results = await database.fetch_all(query)

            details: list[dict] = []
            for row in results:
                if stored_ref(row["key"]) != key:
                    continue
                code = safe_status(row["status_code"])
                status = "success" if row["is_success"] and code is not None and 200 <= code < 300 else "failure"

                record = {
                    "timestamp": row["timestamp"].isoformat(),
                    "key": stored_ref(row["key"]),
                    "model": safe_model(row["model"], settings),
                    "status": status,
                    "status_code": code,
                    "latency_ms": safe_latency(row["latency_ms"]),
                }

                details.append(record)

            logger.info("Retrieved key usage statistics")
            return details
        except Exception as e:
            logger.error("Statistics query failed")
            raise

    async def get_attention_keys_last_24h(
        self, include_keys: set[str], limit: int = 20, status_code: int = 429
    ) -> list[dict]:
        """返回最近24小时内指定状态码(默认429)最多的Key列表，仅包含include_keys中的Key。

        Returns: [{"key": str, "count": int, "status_code": int}, ...] 按次数降序
        """
        try:
            now = datetime.datetime.now()
            start_time = now - datetime.timedelta(hours=24)
            if not include_keys:
                return []
            refs = {credential_ref(key) for key in include_keys if credential_ref(key)}
            aliases = {alias for ref in refs for alias in lookup_aliases(ref, include_keys)}
            query = (
                select(RequestLog.api_key.label("key"), func.count(RequestLog.id).label("count"))
                .where(RequestLog.request_time >= start_time, RequestLog.status_code == status_code,
                       RequestLog.api_key.in_(aliases))
                .group_by(RequestLog.api_key)
            )
            rows = await database.fetch_all(query)
            counts = {}
            for row in rows:
                ref = stored_ref(row["key"])
                if ref in refs:
                    counts[ref] = counts.get(ref, 0) + row["count"]
            return [{"key": ref, "count": count, "status_code": status_code}
                    for ref, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:limit]]
        except Exception:
            logger.error("Failed to get attention key references")
            raise

    async def get_key_usage_details_last_24h(self, key: str) -> Union[dict, None]:
        """
        获取指定 API 密钥在过去 24 小时内按模型统计的调用次数。

        Args:
            key: 要查询的 API 密钥。

        Returns:
            一个字典，其中键是模型名称，值是调用次数。
            如果查询出错或没有找到记录，可能返回 None 或空字典。
            Example: {"gemini-pro": 10, "gemini-1.5-pro-latest": 5}
        """
        logger.info("Retrieved key usage statistics")
        cutoff_time = datetime.datetime.now() - datetime.timedelta(hours=24)

        try:
            query = (
                select(
                    RequestLog.model_name, func.count(RequestLog.id).label("call_count")
                )
                .where(
                    RequestLog.api_key.in_(lookup_aliases(key, configured_provider_keys(settings))),
                    RequestLog.request_time >= cutoff_time,
                    RequestLog.model_name.isnot(None),
                )
                .group_by(RequestLog.model_name)
                .order_by(func.count(RequestLog.id).desc())
            )

            results = await database.fetch_all(query)

            if not results:
                logger.info("Retrieved key usage statistics")
                return {}

            usage_details = {}
            for row in results:
                name = safe_model(row["model_name"], settings) or "other-model"
                usage_details[name] = usage_details.get(name, 0) + row["call_count"]
            logger.info("Retrieved key usage statistics")
            return usage_details

        except Exception as e:
            logger.error("Key usage statistics unavailable")
            raise
