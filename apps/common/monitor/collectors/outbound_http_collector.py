"""
对外 HTTP 请求收集器

收集和管理所有外发 HTTP 请求的指标和详细信息
"""

import time
import asyncio
import json
import threading
from typing import Dict, Any, List
from collections import deque, defaultdict
from datetime import datetime, timezone
from ..models import is_internal_url


class OutboundHTTPCollector:
    """对外 HTTP 请求收集器（单例模式）"""
    _instance = None
    _initialized = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, max_requests: int = 1000, slow_threshold: float = 1.0, max_url_stats: int = 1000, max_module_stats: int = 100):
        """
        初始化对外 HTTP 请求收集器

        Args:
            max_requests: 最大存储的请求数
            slow_threshold: 慢请求阈值（秒）
            max_url_stats: URL统计最大条目数
            max_module_stats: 模块统计最大条目数
        """
        if not self._initialized:
            self._max_requests = max_requests
            self._slow_threshold = slow_threshold
            self._max_url_stats = max_url_stats
            self._max_module_stats = max_module_stats
            self._requests: deque = deque(maxlen=max_requests)
            # 最近请求明细首屏缓存（offset=0，5 秒）
            self._recent_cache = None
            self._recent_cache_ts = 0
            self._stats = {
                "total_requests": 0,
                "total_errors": 0,
                "total_slow_requests": 0,
                "total_request_bytes": 0,
                "total_response_bytes": 0,
                "url_stats": defaultdict(lambda: {
                    "count": 0,
                    "total_time": 0.0,
                    "errors": 0,
                    "slow_requests": 0,
                }),
                "status_codes": defaultdict(int),
                "module_stats": defaultdict(lambda: {
                    "count": 0,
                    "total_time": 0.0,
                    "errors": 0,
                }),
            }
            self._lock = None  # 延迟初始化锁，确保绑定到正确的事件循环
            self._thread_lock = threading.Lock()
            self._initialized = True
            
    def _get_lock(self):
        """
        获取锁，确保锁绑定到当前事件循环
        """
        if self._lock is None or self._lock._loop is not asyncio.get_event_loop():
            self._lock = asyncio.Lock()
        return self._lock

    async def record_request(
        self,
        method: str,
        url: str,
        status_code: int,
        duration: float,
        request_headers: Dict[str, str],
        request_body: Any,
        response_headers: Dict[str, str] = None,
        response_body: Any = None,
        error_message: str = None,
        module: str = None,
        request_timestamp: float = None,
        request_size: int = 0,
        response_size: int = 0,
    ):
        """
        记录对外 HTTP 请求信息

        Args:
            method: HTTP 方法
            url: 请求 URL
            status_code: 响应状态码
            duration: 响应时间（秒）
            request_headers: 请求头
            request_body: 请求体
            response_headers: 响应头
            response_body: 响应体
            error_message: 错误信息
            module: 发起请求的模块
            request_timestamp: 请求发送时间（time.time() 格式），None 时不记录
        """
        # 限制请求体和响应体大小（不持有锁）
        max_size = 1024 * 1024 * 5  # 5MB
        try:
            if request_body is not None:
                if isinstance(request_body, (dict, list)):
                    request_body = json.dumps(request_body, ensure_ascii=False)[:max_size]
                elif isinstance(request_body, str):
                    request_body = request_body[:max_size]
        except:
            request_body = str(request_body)[:max_size] if request_body is not None else None

        try:
            if response_body is not None:
                if isinstance(response_body, (dict, list)):
                    response_body = json.dumps(response_body, ensure_ascii=False)[:max_size]
                elif isinstance(response_body, str):
                    response_body = response_body[:max_size]
        except:
            response_body = str(response_body)[:max_size] if response_body is not None else None

        # 落库字节数：优先采用调用方统计的真实载荷大小（http_client_wrapper 按 bytes 计算），
        # 未传或为 0 时回退为截断后 body 的长度；无 body 存 None（与 api_requests 口径一致）
        final_request_size = (
            int(request_size) if request_size and request_size > 0
            else (len(request_body) if request_body is not None else 0)
        )
        final_response_size = (
            int(response_size) if response_size and response_size > 0
            else (len(response_body) if response_body is not None else 0)
        )

        # 构建请求信息
        timestamp = time.time()
        is_error = bool(status_code >= 400 or error_message)
        is_slow = duration >= self._slow_threshold
        is_internal = is_internal_url(url)

        # 全链路追踪：从当前上下文读取 trace_id 落库（外呼发生在已打戳的链路上下文内）
        from globalobjects.trace import current_trace_id
        trace_id = current_trace_id()

        request_info = {
            "timestamp": timestamp,
            "request_timestamp": request_timestamp,
            "trace_id": trace_id,
            "method": method,
            "url": url,
            "status_code": status_code,
            "duration": duration,
            "request_headers": request_headers,
            "request_body": request_body,
            "response_headers": response_headers,
            "response_body": response_body,
            "error_message": error_message,
            "module": module,
            "is_error": is_error,
            "is_slow": is_slow,
            "is_internal": is_internal,
        }

        # 更新内存统计（持有锁，但只做轻量级操作）
        async with self._get_lock():
            self._requests.append(request_info)

            # 更新统计
            self._stats["total_requests"] += 1
            if is_error:
                self._stats["total_errors"] += 1
            if is_slow:
                self._stats["total_slow_requests"] += 1
            self._stats["total_request_bytes"] += max(0, final_request_size)
            self._stats["total_response_bytes"] += max(0, final_response_size)

            # URL 统计（按 base url 聚合，剥离 query string 避免动态 params 导致统计项爆炸）
            url_key = f"{method} {url.split('?')[0]}"
            self._stats["url_stats"][url_key]["count"] += 1
            self._stats["url_stats"][url_key]["total_time"] += duration
            if is_error:
                self._stats["url_stats"][url_key]["errors"] += 1
            if is_slow:
                self._stats["url_stats"][url_key]["slow_requests"] += 1

            # 状态码统计
            self._stats["status_codes"][status_code] += 1

            # 模块统计
            if module:
                self._stats["module_stats"][module]["count"] += 1
                self._stats["module_stats"][module]["total_time"] += duration
                if is_error:
                    self._stats["module_stats"][module]["errors"] += 1

            # 定期清理统计（使用计数器避免每次都清理）
            self._cleanup_counter = getattr(self, '_cleanup_counter', 0) + 1
            if self._cleanup_counter >= 100:  # 每100次请求清理一次
                self._cleanup_counter = 0
                self._cleanup_stats()

        # ---- DB 写入：锁外同步入队（put_nowait O(1)） ----
        # 实际写入由全局 outbound_request_writer 单消费者协程串行批量 flush
        self._enqueue_for_db({
            "timestamp": datetime.fromtimestamp(timestamp, timezone.utc),
            "request_timestamp": datetime.fromtimestamp(request_timestamp, timezone.utc) if request_timestamp else None,
            "method": method,
            "url": url,
            "status_code": status_code,
            "duration": duration,
            "request_headers": json.dumps(request_headers) if request_headers else None,
            "request_body": request_body,
            "payload_size": final_request_size or None,
            "response_headers": json.dumps(response_headers) if response_headers else None,
            "response_body": response_body,
            "response_size": final_response_size or None,
            "error_message": error_message,
            "module": module,
            "is_error": is_error,
            "is_slow": is_slow,
            "is_internal": is_internal,
            "trace_id": trace_id,
        })

    def _enqueue_for_db(self, save_dict: Dict[str, Any]) -> None:
        """
        同步入队：事件循环线程直接调 enqueue()，其他线程通过 scheduler_manager.main_loop
        用 call_soon_threadsafe 投递。asyncio.Queue 严格只在事件循环线程操作。
        """
        from ..sqlite_batch_writer import outbound_request_writer
        try:
            loop = asyncio.get_running_loop()
            outbound_request_writer.enqueue(save_dict)
        except RuntimeError:
            # 非事件循环线程，走 scheduler 的主循环
            try:
                from apps.data_opt.utils.scheduler import scheduler_manager
                main_loop = getattr(scheduler_manager, 'main_loop', None)
                if main_loop is not None and main_loop.is_running():
                    main_loop.call_soon_threadsafe(outbound_request_writer.enqueue, save_dict)
            except Exception:
                pass

    def _cleanup_stats(self):
        """清理统计信息，避免无限增长（必须在锁内调用）"""
        # 清理 URL 统计
        if len(self._stats["url_stats"]) > self._max_url_stats:
            sorted_urls = sorted(
                self._stats["url_stats"].items(),
                key=lambda x: x[1]["count"],
                reverse=True
            )
            for url_key, _ in sorted_urls[self._max_url_stats:]:
                del self._stats["url_stats"][url_key]

        # 清理模块统计
        if len(self._stats["module_stats"]) > self._max_module_stats:
            sorted_modules = sorted(
                self._stats["module_stats"].items(),
                key=lambda x: x[1]["count"],
                reverse=True
            )
            for module_key, _ in sorted_modules[self._max_module_stats:]:
                del self._stats["module_stats"][module_key]

        # 清理状态码统计
        common_status_codes = {200, 201, 204, 400, 401, 403, 404, 500, 502, 503, 504}
        status_codes_to_remove = [
            code for code in self._stats["status_codes"]
            if code not in common_status_codes and self._stats["status_codes"][code] < 10
        ]
        for code in status_codes_to_remove:
            del self._stats["status_codes"][code]

    def record_request_sync(
        self,
        method: str,
        url: str,
        status_code: int,
        duration: float,
        request_headers: Dict[str, str],
        request_body: Any,
        response_headers: Dict[str, str] = None,
        response_body: Any = None,
        error_message: str = None,
        module: str = None,
        request_timestamp: float = None,
        request_size: int = 0,
        response_size: int = 0,
    ):
        """
        同步记录对外 HTTP 请求信息

        Args:
            method: HTTP 方法
            url: 请求 URL
            status_code: 响应状态码
            duration: 响应时间（秒）
            request_headers: 请求头
            request_body: 请求体
            response_headers: 响应头
            response_body: 响应体
            error_message: 错误信息
            module: 发起请求的模块
            request_timestamp: 请求发送时间（time.time() 格式），None 时不记录
        """
        from globalobjects.trace import current_trace_id
        # 限制请求体和响应体大小
        # 增加大小限制到 5MB，避免频繁截断
        max_size = 1024 * 1024 * 5  # 5MB
        try:
            if request_body is not None:
                if isinstance(request_body, (dict, list)):
                    request_body = json.dumps(request_body, ensure_ascii=False)[:max_size]  # 限制为 5MB
                elif isinstance(request_body, str):
                    request_body = request_body[:max_size]  # 限制为 5MB
        except:
            request_body = str(request_body)[:max_size] if request_body is not None else None

        try:
            if response_body is not None:
                if isinstance(response_body, (dict, list)):
                    response_body = json.dumps(response_body, ensure_ascii=False)[:max_size]  # 限制为 5MB
                elif isinstance(response_body, str):
                    response_body = response_body[:max_size]  # 限制为 5MB
        except:
            response_body = str(response_body)[:max_size] if response_body is not None else None

        # 落库字节数：优先采用调用方统计的真实载荷大小（http_client_wrapper 按 bytes 计算），
        # 未传或为 0 时回退为截断后 body 的长度；无 body 存 None（与 api_requests 口径一致）
        final_request_size = (
            int(request_size) if request_size and request_size > 0
            else (len(request_body) if request_body is not None else 0)
        )
        final_response_size = (
            int(response_size) if response_size and response_size > 0
            else (len(response_body) if response_body is not None else 0)
        )

        request_info = {
            "timestamp": time.time(),
            "request_timestamp": request_timestamp,
            "trace_id": current_trace_id(),
            "method": method,
            "url": url,
            "status_code": status_code,
            "duration": duration,
            "request_headers": request_headers,
            "request_body": request_body,
            "response_headers": response_headers,
            "response_body": response_body,
            "error_message": error_message,
            "module": module,
            "is_error": bool(status_code >= 400 or error_message),
            "is_slow": duration >= self._slow_threshold,
            "is_internal": is_internal_url(url),
        }

        # 使用线程锁保护共享资源
        with self._thread_lock:
            # 先添加请求记录，确保请求记录不会丢失
            try:
                self._requests.append(request_info)
            except Exception as e:
                print(f"添加请求记录时发生异常: {e}")

            # 更新统计信息，即使发生异常也不会影响请求记录的添加
            try:
                # 更新统计
                self._stats["total_requests"] += 1
                if request_info["is_error"]:
                    self._stats["total_errors"] += 1
                if request_info["is_slow"]:
                    self._stats["total_slow_requests"] += 1
                self._stats["total_request_bytes"] += max(0, final_request_size)
                self._stats["total_response_bytes"] += max(0, final_response_size)

                # URL 统计（按 base url 聚合，剥离 query string 避免动态 params 导致统计项爆炸）
                url_key = f"{method} {url.split('?')[0]}"
                self._stats["url_stats"][url_key]["count"] += 1
                self._stats["url_stats"][url_key]["total_time"] += duration
                if request_info["is_error"]:
                    self._stats["url_stats"][url_key]["errors"] += 1
                if request_info["is_slow"]:
                    self._stats["url_stats"][url_key]["slow_requests"] += 1

                # 状态码统计
                self._stats["status_codes"][status_code] += 1

                # 模块统计
                if module:
                    self._stats["module_stats"][module]["count"] += 1
                    self._stats["module_stats"][module]["total_time"] += duration
                    if request_info["is_error"]:
                        self._stats["module_stats"][module]["errors"] += 1

                # 清理 URL 统计，避免无限增长
                if len(self._stats["url_stats"]) > self._max_url_stats:
                    # 按请求次数排序，保留请求次数多的 URL
                    sorted_urls = sorted(
                        self._stats["url_stats"].items(),
                        key=lambda x: x[1]["count"],
                        reverse=True
                    )
                    # 只保留前 max_url_stats 个
                    for url_key, _ in sorted_urls[self._max_url_stats:]:
                        del self._stats["url_stats"][url_key]

                # 清理模块统计，避免无限增长
                if len(self._stats["module_stats"]) > self._max_module_stats:
                    # 按请求次数排序，保留请求次数多的模块
                    sorted_modules = sorted(
                        self._stats["module_stats"].items(),
                        key=lambda x: x[1]["count"],
                        reverse=True
                    )
                    # 只保留前 max_module_stats 个
                    for module_key, _ in sorted_modules[self._max_module_stats:]:
                        del self._stats["module_stats"][module_key]

                # 清理状态码统计，只保留常见状态码
                common_status_codes = {200, 201, 204, 400, 401, 403, 404, 500, 502, 503, 504}
                status_codes_to_remove = []
                for code in self._stats["status_codes"]:
                    if code not in common_status_codes and self._stats["status_codes"][code] < 10:
                        status_codes_to_remove.append(code)
                for code in status_codes_to_remove:
                    del self._stats["status_codes"][code]
            except Exception as e:
                # 记录异常，确保即使发生异常也不会影响主流程
                print(f"更新统计信息时发生异常: {e}")

        # ---- DB 写入：同步记录从线程调用，走 _enqueue_for_db 的跨线程安全路径 ----
        try:
            self._enqueue_for_db({
                "timestamp": datetime.fromtimestamp(request_info["timestamp"], timezone.utc),
                "request_timestamp": datetime.fromtimestamp(request_timestamp, timezone.utc) if request_timestamp else None,
                "method": method,
                "url": url,
                "status_code": status_code,
                "duration": duration,
                "request_headers": json.dumps(request_headers) if request_headers else None,
                "request_body": request_body,
                "payload_size": final_request_size or None,
                "response_headers": json.dumps(response_headers) if response_headers else None,
                "response_body": response_body,
                "response_size": final_response_size or None,
                "error_message": error_message,
                "module": module,
                "is_error": request_info["is_error"],
                "is_slow": request_info["is_slow"],
                "is_internal": request_info["is_internal"],
                "trace_id": request_info["trace_id"],
            })
        except Exception:
            pass  # 入队失败不影响主流程


    def get_metrics(self) -> Dict[str, Any]:
        """
        获取 HTTP 指标

        Returns:
            Dict: HTTP 请求指标
        """
        # 计算 URL 平均响应时间
        url_stats = {}
        for url, stats in self._stats["url_stats"].items():
            count = stats["count"]
            url_stats[url] = {
                "count": count,
                "avg_time": round(stats["total_time"] / count, 3) if count > 0 else 0,
                "errors": stats["errors"],
                "slow_requests": stats["slow_requests"],
                "error_rate": round(stats["errors"] / count * 100, 2) if count > 0 else 0,
            }

        # 计算总体平均响应时间
        total_time = sum(r["duration"] for r in self._requests)
        avg_response_time = round(total_time / len(self._requests), 3) if self._requests else 0

        # 最近请求
        recent_requests = list(self._requests)[-20:]

        return {
            "timestamp": time.time(),
            "summary": {
                "total_requests": self._stats["total_requests"],
                "total_errors": self._stats["total_errors"],
                "total_slow_requests": self._stats["total_slow_requests"],
                "total_request_bytes": self._stats["total_request_bytes"],
                "total_response_bytes": self._stats["total_response_bytes"],
                "error_rate": round(
                    self._stats["total_errors"] / self._stats["total_requests"] * 100, 2
                ) if self._stats["total_requests"] > 0 else 0,
                "avg_response_time": avg_response_time,
                "requests_per_minute": self._calculate_rpm(),
            },
            "status_codes": dict(self._stats["status_codes"]),
            "url_stats": url_stats,
            "recent_requests": recent_requests,
        }

    def _calculate_rpm(self) -> int:
        """计算每分钟请求数"""
        if not self._requests:
            return 0

        now = time.time()
        one_minute_ago = now - 60
        recent_count = sum(1 for r in self._requests if r["timestamp"] > one_minute_ago)
        return recent_count

    def get_slow_requests(self, limit: int = 10) -> List[Dict[str, Any]]:
        """获取慢请求列表"""
        slow_requests = [r for r in self._requests if r["is_slow"]]
        return sorted(slow_requests, key=lambda x: x["duration"], reverse=True)[:limit]

    def get_error_requests(self, limit: int = 10) -> List[Dict[str, Any]]:
        """获取错误请求列表"""
        error_requests = [r for r in self._requests if r["is_error"]]
        return sorted(error_requests, key=lambda x: x["timestamp"], reverse=True)[:limit]

    def get_all_requests(self) -> List[Dict[str, Any]]:
        """获取所有请求记录"""
        return list(self._requests)

    def reset_stats(self):
        """重置统计"""
        self._requests.clear()
        self._stats = {
            "total_requests": 0,
            "total_errors": 0,
            "total_slow_requests": 0,
            "total_request_bytes": 0,
            "total_response_bytes": 0,
            "url_stats": defaultdict(lambda: {
                "count": 0,
                "total_time": 0.0,
                "errors": 0,
                "slow_requests": 0,
            }),
            "status_codes": defaultdict(int),
            "module_stats": defaultdict(lambda: {
                "count": 0,
                "total_time": 0.0,
                "errors": 0,
            }),
        }

    async def get_requests_by_date(self, date: str, limit: int = 1000) -> List[Dict[str, Any]]:
        """
        按日期获取对外请求记录

        Args:
            date: 查询日期，格式：YYYY-MM-DD
            limit: 返回数量限制

        Returns:
            List: 对外请求记录列表
        """
        from ..storage import outbound_request_storage
        requests = await outbound_request_storage.get_requests_by_date(date, limit)
        return [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "request_timestamp": req.request_timestamp.isoformat() if req.request_timestamp else None,
            "method": req.method,
            "url": req.url,
            "status_code": req.status_code,
            "duration": req.duration,
            "request_headers": req.request_headers,
            "request_body": req.request_body,
            "response_headers": req.response_headers,
            "response_body": req.response_body,
            "error_message": req.error_message,
            "module": req.module,
            "is_error": req.is_error,
            "is_slow": req.is_slow,
            "is_internal": req.is_internal
        } for req in requests]

    async def get_recent_requests(self, hours: int = 24, limit: int = 100, offset: int = 0, include_internal: bool = False) -> Dict[str, Any]:
        """最近 N 小时对外请求明细（DB 分页）。include_internal=False 排除内部请求；首屏且排除内部时缓存 5 秒。"""
        from ..storage import outbound_request_storage
        now = time.time()
        cacheable = offset == 0 and not include_internal
        if (cacheable and self._recent_cache is not None and now - self._recent_cache_ts < 5
                and self._recent_cache["hours"] == hours and self._recent_cache["limit"] == limit):
            # 缓存命中需同时匹配时间窗与页大小，避免不同参数请求互相污染
            return self._recent_cache
        total, rows = await outbound_request_storage.get_recent_requests(hours, limit, offset, include_internal)
        # 列表只返回小字段，大字段（request_headers/request_body/response_headers/response_body）在 storage 层已剔除，详情需单条懒加载
        requests = [{
            "id": r.id,
            "timestamp": r.timestamp.timestamp(),
            "request_timestamp": r.request_timestamp.timestamp() if r.request_timestamp else None,
            "method": r.method,
            "url": r.url,
            "status_code": r.status_code,
            "duration": r.duration,
            "payload_size": r.payload_size,
            "response_size": r.response_size,
            "error_message": r.error_message,
            "module": r.module,
            "is_error": r.is_error,
            "is_slow": r.is_slow,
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
        按日期获取对外慢请求记录

        Args:
            date: 查询日期，格式：YYYY-MM-DD
            limit: 返回数量限制

        Returns:
            List: 对外慢请求记录列表
        """
        from ..storage import outbound_request_storage
        slow_requests = await outbound_request_storage.get_slow_requests_by_date(date, limit)
        return [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "request_timestamp": req.request_timestamp.isoformat() if req.request_timestamp else None,
            "method": req.method,
            "url": req.url,
            "status_code": req.status_code,
            "duration": req.duration,
            "request_headers": req.request_headers,
            "request_body": req.request_body,
            "response_headers": req.response_headers,
            "response_body": req.response_body,
            "error_message": req.error_message,
            "module": req.module,
            "is_error": req.is_error,
            "is_slow": req.is_slow,
            "is_internal": req.is_internal
        } for req in slow_requests]

    async def get_error_requests_by_date(self, date: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        按日期获取对外错误请求记录

        Args:
            date: 查询日期，格式：YYYY-MM-DD
            limit: 返回数量限制

        Returns:
            List: 对外错误请求记录列表
        """
        from ..storage import outbound_request_storage
        error_requests = await outbound_request_storage.get_error_requests_by_date(date, limit)
        return [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "request_timestamp": req.request_timestamp.isoformat() if req.request_timestamp else None,
            "method": req.method,
            "url": req.url,
            "status_code": req.status_code,
            "duration": req.duration,
            "request_headers": req.request_headers,
            "request_body": req.request_body,
            "response_headers": req.response_headers,
            "response_body": req.response_body,
            "error_message": req.error_message,
            "module": req.module,
            "is_error": req.is_error,
            "is_slow": req.is_slow,
            "is_internal": req.is_internal
        } for req in error_requests]


# 全局对外 HTTP 请求收集器实例
outbound_http_collector = OutboundHTTPCollector()