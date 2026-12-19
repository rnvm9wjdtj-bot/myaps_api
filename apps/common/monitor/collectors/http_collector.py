"""
HTTP 指标采集器

采集 HTTP 请求相关指标
"""

import time
from typing import Dict, Any, List
from globalobjects import RemindType, remind_manager, logger
from ..middleware import http_metrics_collector
from ..storage import request_storage, HTTP_HOURLY_WINDOW_HOURS


class HTTPCollector:
    """HTTP 指标采集器"""

    def __init__(self):
        self._collector = http_metrics_collector
        # 最近 24 小时聚合缓存（避免随 /http 的 1 秒级缓存频繁查库）
        self._summary_24h = None
        self._summary_24h_ts = 0
        self._summary_24h_ttl = 30
        self._summary_24h_fail_ttl = 5  # 失败退避：无旧值可用的重试间隔（秒）
        # 最近请求明细首屏缓存（offset=0，5 秒）
        self._recent_cache = None
        self._recent_cache_ts = 0

    async def get_metrics(self) -> Dict[str, Any]:
        """
        获取 HTTP 指标（附加最近 24 小时聚合 summary_24h，聚合结果单独缓存 30 秒；
        聚合失败时按失败退避间隔重试，避免持续失败时每次调用都重打聚合查询）

        Returns:
            Dict: HTTP 请求指标
        """
        metrics = self._collector.get_metrics()
        now = time.time()
        # 有旧值（stale 可用）按正常 TTL 重试；无旧值按失败退避间隔重试
        if self._summary_24h is not None:
            interval = self._summary_24h_ttl
        else:
            interval = self._summary_24h_fail_ttl
        if now - self._summary_24h_ts >= interval:
            try:
                self._summary_24h = await request_storage.get_summary(HTTP_HOURLY_WINDOW_HOURS)
            except Exception as e:
                logger.error(f"聚合 24 小时请求指标失败: {e}")
            self._summary_24h_ts = now
        if self._summary_24h is not None:
            metrics["summary_24h"] = self._summary_24h
        return metrics


    async def get_slow_requests(self, limit: int = 10) -> List[Dict[str, Any]]:
        """
        获取慢请求列表

        Args:
            limit: 返回数量限制

        Returns:
            List: 慢请求列表
        """
        slow_requests = self._collector.get_slow_requests(limit)

        await remind_manager.trigger_remind(RemindType.REQUEST_SLOW, slow_requests)
        return slow_requests


    async def get_error_requests(self, limit: int = 10) -> List[Dict[str, Any]]:
        """
        获取错误请求列表

        Args:
            limit: 返回数量限制

        Returns:
            List: 错误请求列表
        """
        error_requests = self._collector.get_error_requests(limit)

        await remind_manager.trigger_remind(RemindType.REQUEST_ERROR, error_requests)
        return error_requests


    def reset_stats(self):
        """重置统计"""
        self._collector.reset_stats()


    async def get_requests_by_date(self, date: str, limit: int = 1000) -> List[Dict[str, Any]]:
        """
        按日期获取请求记录

        Args:
            date: 查询日期，格式：YYYY-MM-DD
            limit: 返回数量限制

        Returns:
            List: 请求记录列表
        """
        requests = await request_storage.get_requests_by_date(date, limit)
        return [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "method": req.method,
            "path": req.path,
            "query_params": req.query_params,
            "status_code": req.status_code,
            "response_time": req.response_time,
            "client_ip": req.client_ip,
            "user_agent": req.user_agent,
            "payload_size": req.payload_size,
            "response_size": req.response_size,
            "request_body": req.request_body,
            "response_body": req.response_body,
            "is_slow": req.is_slow,
            "slow_threshold": req.slow_threshold,
            "is_error": req.is_error,
            "error_message": req.error_message,
            "is_internal": req.is_internal
        } for req in requests]

    async def get_recent_requests(self, hours: int = 24, limit: int = 100, offset: int = 0, include_internal: bool = False) -> Dict[str, Any]:
        """最近 N 小时请求明细（DB 分页）。include_internal=False 排除内部请求；首屏且排除内部时缓存 5 秒。"""
        now = time.time()
        cacheable = offset == 0 and not include_internal
        if (cacheable and self._recent_cache is not None and now - self._recent_cache_ts < 5
                and self._recent_cache["hours"] == hours and self._recent_cache["limit"] == limit):
            # 缓存命中需同时匹配时间窗与页大小，避免不同参数请求互相污染
            return self._recent_cache
        total, rows = await request_storage.get_recent_requests(hours, limit, offset, include_internal)
        requests = [{
            "id": r.id,
            "timestamp": r.timestamp.timestamp(),
            "method": r.method,
            "path": r.path,
            "query_params": r.query_params,
            "status_code": r.status_code,
            "duration": (r.response_time or 0) / 1000.0,  # 毫秒->秒
            "client_ip": r.client_ip,
            "user_agent": r.user_agent,
            "payload_size": r.payload_size,
            "response_size": r.response_size,
            "request_body": r.request_body,
            "response_body": r.response_body,
            "is_slow": r.is_slow,
            "is_error": r.is_error,
            "error_message": r.error_message,
            "is_internal": r.is_internal,
        } for r in rows]
        data = {"requests": requests, "total": total, "count": len(requests),
                "limit": limit, "offset": offset, "hours": hours, "include_internal": include_internal}
        if cacheable:
            self._recent_cache = data
            self._recent_cache_ts = now
        return data


    async def get_slow_requests_by_date(self, date: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        按日期获取慢请求记录

        Args:
            date: 查询日期，格式：YYYY-MM-DD
            limit: 返回数量限制

        Returns:
            List: 慢请求记录列表
        """
        slow_requests = await request_storage.get_slow_requests_by_date(date, limit)
        return [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "method": req.method,
            "path": req.path,
            "query_params": req.query_params,
            "status_code": req.status_code,
            "response_time": req.response_time,
            "client_ip": req.client_ip,
            "user_agent": req.user_agent,
            "payload_size": req.payload_size,
            "response_size": req.response_size,
            "request_body": req.request_body,
            "response_body": req.response_body,
            "is_slow": req.is_slow,
            "slow_threshold": req.slow_threshold,
            "is_error": req.is_error,
            "error_message": req.error_message,
            "is_internal": req.is_internal
        } for req in slow_requests]


    async def get_error_requests_by_date(self, date: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        按日期获取错误请求记录

        Args:
            date: 查询日期，格式：YYYY-MM-DD
            limit: 返回数量限制

        Returns:
            List: 错误请求记录列表
        """
        error_requests = await request_storage.get_error_requests_by_date(date, limit)
        return [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "method": req.method,
            "path": req.path,
            "query_params": req.query_params,
            "status_code": req.status_code,
            "response_time": req.response_time,
            "client_ip": req.client_ip,
            "user_agent": req.user_agent,
            "payload_size": req.payload_size,
            "response_size": req.response_size,
            "request_body": req.request_body,
            "response_body": req.response_body,
            "is_slow": req.is_slow,
            "slow_threshold": req.slow_threshold,
            "is_error": req.is_error,
            "error_message": req.error_message,
            "is_internal": req.is_internal
        } for req in error_requests]