"""
监控服务模块

整合各类采集器，提供统一的监控数据接口
"""

import json
import time
import asyncio
import threading
from typing import Dict, Any, List, Optional, Set
from fastapi import WebSocket
from .collectors import ResourceCollector, DatabaseCollector, SchedulerCollector, HTTPCollector
from .collectors.outbound_http_collector import outbound_http_collector
from .collectors.event_collector import EventCollector
from .collectors.redis_collector import redis_collector
from apps.common.utils.event_helpers import get_callback_tracker, get_dead_letter_queue, get_event_deduplicator
from apps.common.utils.alert_normalize import normalize_alert_message as _normalize_alert_message
from .storage import outbound_request_storage, HTTP_HOURLY_WINDOW_HOURS
from globalobjects import logger as log_config

logger = log_config.get_logger(__name__)


class MonitorService:
    """监控服务"""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self.resource_collector = ResourceCollector()
        self.db_collector = DatabaseCollector()
        self.scheduler_collector = SchedulerCollector()
        self.http_collector = HTTPCollector()
        self.outbound_http_collector = outbound_http_collector
        self.event_collector = EventCollector()
        self.redis_collector = redis_collector
        self._alerts: List[Dict[str, Any]] = []
        self._max_alerts = 100
        self._cache = {}
        self._cache_expiry = {
            "resource": 5,  # 5秒
            "database": 10,  # 10秒
            "scheduler": 30,  # 30秒
            "http": 1,  # 1秒
            "outbound_http": 1,  # 1秒
            "event": 5,  # 5秒
            "event_helpers": 5,  # 5秒
            "redis": 5,  # 5秒
        }
        self._log_cache = {}
        self._log_cache_lock = threading.Lock()
        self._log_cache_expiry = 120  # 120秒（优化：增加缓存时间）
        # 日志文件位置跟踪（优化：实现增量读取）
        self._log_file_position = {}
        # 日志轮转支持（优化：支持多个日志文件）
        self._log_files = []
        # 数据库连接检查缓存（优化：增加连接检查缓存）
        self._db_connection_cache = {}
        self._db_connection_cache_expiry = 60  # 60秒

        # 数据库响应缓慢告警的"连续失败计数"防抖：per-db 跟踪，连续 DB_LATENCY_FAIL_CONSECUTIVE 次超阈值才告警一次
        # （之后每次超时会继续顶替告警内容，避免误报）。任何一次未超阈值或账套消失则清零。
        self._db_latency_fail_count: Dict[str, int] = {}
        self._db_latency_fail_consecutive = 3   # 连续次数阈值
        self._db_latency_threshold_ms = 1000    # 单次延迟阈值（毫秒）

        # 资源告警（CPU/内存/磁盘/load/swap/loop_lag/threads/fd）通用连续失败防抖：
        # per-alert-key 跟踪，连续 RESOURCE_FAIL_CONSECUTIVE 次才 _add_alert；任何一次不超阈值或告警消失则清零。
        # 使用 alert_normalize 归一化 key（与 _add_alert 内口径一致），避免数值抖动导致的 key 漂移。
        self._resource_fail_count: Dict[str, int] = {}
        self._resource_fail_consecutive = 3
        # 最近一次采集判定的生效资源告警（已过连续计数门槛），供 health_check 复用铃铛口径
        self._last_confirmed_resource_alerts: List[str] = []
        # 数据库健康状态（优化：实现智能检查策略）
        self._db_health_status = {}
        # 对外请求 24 小时聚合缓存
        self._outbound_summary_24h = None
        self._outbound_summary_24h_ts = 0
        self._outbound_summary_24h_ttl = 30
        self._outbound_summary_24h_fail_ttl = 5  # 失败退避：无旧值可用的重试间隔（秒）
        # WebSocket 连接管理
        self._websocket_connections: Set[WebSocket] = set()
        self._broadcast_task: Optional[asyncio.Task] = None
        self._broadcast_running = False
        self._initialized = True

    def _get_cached_data(self, key):
        """获取缓存数据"""
        if key in self._cache:
            data, timestamp = self._cache[key]
            if time.time() - timestamp < self._cache_expiry.get(key, 5):
                return data
        return None

    def _set_cache_data(self, key, data):
        """设置缓存数据"""
        self._cache[key] = (data, time.time())

    def get_resource_metrics(self) -> Dict[str, Any]:
        """获取资源指标"""
        # 尝试从缓存获取
        cached = self._get_cached_data("resource")
        if cached:
            return cached
        
        # 缓存过期，重新采集
        metrics = self.resource_collector.get_current_metrics()
        raw_alerts = self.resource_collector.check_thresholds(metrics)

        # 连续 N 次超阈值才告警，屏蔽单次尖峰抖动
        # key 归一化复用 _add_alert 内部 alert_type 的前半段（source_归一化消息），
        # 保证 key 稳定、数值抖动不漂移
        confirmed_alerts: List[str] = []
        current_keys = set()
        for alert in raw_alerts:
            key = _normalize_alert_message(alert)
            current_keys.add(key)
            prev = self._resource_fail_count.get(key, 0)
            cur = prev + 1
            self._resource_fail_count[key] = cur
            if cur >= self._resource_fail_consecutive:
                confirmed_alerts.append(alert)

        # 本轮未出现的告警类型 → 清零连续计数（抖动被打断 / 已恢复正常）
        for stale in list(self._resource_fail_count.keys()):
            if stale not in current_keys:
                self._resource_fail_count.pop(stale, None)

        # 记录本次判定结果：铃铛在此统一 _add_alert；
        # health_check 等其他链路通过 get_resource_alert_state 只读复用，不独立推进计数
        self._last_confirmed_resource_alerts = confirmed_alerts
        for alert in confirmed_alerts:
            self._add_alert("warning", alert, "resource")

        # 设置缓存
        self._set_cache_data("resource", metrics)
        return metrics

    def get_resource_alert_state(self) -> List[str]:
        """获取当前应生效的资源告警（已过连续计数门槛）。

        供 health_check 等链路复用铃铛口径：确保判定链路已执行（5s 缓存内幂等），
        并返回最近一次采集的判定结果，避免各自调 check_thresholds 导致计数互相干扰。
        """
        self.get_resource_metrics()
        return list(self._last_confirmed_resource_alerts)

    async def get_database_metrics(self) -> Dict[str, Any]:
        """获取数据库指标"""
        # 尝试从缓存获取
        cached = self._get_cached_data("database")
        if cached:
            return cached
        
        # 缓存过期，重新采集
        metrics = await self.db_collector.get_all_metrics()

        # 响应缓慢告警（连续 DB_LATENCY_FAIL_CONSECUTIVE 次超阈值才告警，避免单次尖峰误报）
        # 口径：单次 response_time_ms > _db_latency_threshold_ms 记一次，连续计数达到阈值才 _add_alert；
        # 未超阈值或账套消失则计数器清零。告警触发后，后续持续超阈值每次都会顶替内容更新。
        _conns = ((metrics.get("connections") or {}).get("connections") or {})
        _seen_dbs = set()
        for _db_name, _conn in _conns.items():
            if not isinstance(_conn, dict):
                continue
            _seen_dbs.add(_db_name)
            _rt = _conn.get("response_time_ms")
            if _rt is not None and _rt > self._db_latency_threshold_ms:
                _prev = self._db_latency_fail_count.get(_db_name, 0)
                _cur = _prev + 1
                self._db_latency_fail_count[_db_name] = _cur
                if _cur >= self._db_latency_fail_consecutive:
                    self._add_alert(
                        "warning",
                        f"数据库 {_db_name} 响应缓慢: {_rt / 1000:.3f}秒",
                        f"database_{_db_name}",
                    )
            else:
                # 未超阈值 → 清零连续计数（抖动被打断，重新累计）
                if self._db_latency_fail_count.get(_db_name):
                    self._db_latency_fail_count.pop(_db_name, None)

        # 清理本轮未出现的账套计数（账套被移除时）
        for _stale in list(self._db_latency_fail_count.keys()):
            if _stale not in _seen_dbs:
                self._db_latency_fail_count.pop(_stale, None)

        # 设置缓存
        self._set_cache_data("database", metrics)
        return metrics
    
    async def get_cached_db_connection_status(self) -> Dict[str, Any]:
        """
        获取数据库连接状态（带缓存和智能检查策略）
        
        Returns:
            Dict: 各数据库连接状态
        """
        import time
        
        # 生成缓存键
        cache_key = "db_connection_status"
        
        # 检查缓存是否有效
        if cache_key in self._db_connection_cache:
            status, timestamp = self._db_connection_cache[cache_key]
            
            # 智能检查策略：根据数据库健康状态调整缓存时间
            unhealthy_count = status.get("summary", {}).get("unhealthy", 0)
            
            # 健康状态：使用较长的缓存时间
            if unhealthy_count == 0:
                cache_expiry = 60  # 60秒
            # 警告状态：使用中等缓存时间
            elif unhealthy_count < len(status.get("connections", {})):
                cache_expiry = 30  # 30秒
            # 异常状态：使用较短的缓存时间
            else:
                cache_expiry = 10  # 10秒
            
            if time.time() - timestamp < cache_expiry:
                return status
        
        # 缓存过期或不存在，重新检查
        status = await self.db_collector.get_connection_status()
        
        # 更新数据库健康状态
        self._update_db_health_status(status)
        
        # 设置缓存
        self._db_connection_cache[cache_key] = (status, time.time())
        
        return status
    
    def _update_db_health_status(self, status: Dict[str, Any]) -> None:
        """
        更新数据库健康状态
        
        Args:
            status: 数据库连接状态
        """
        connections = status.get("connections", {})
        for db_name, conn_status in connections.items():
            self._db_health_status[db_name] = {
                "healthy": conn_status.get("healthy", False),
                "last_check": conn_status.get("last_check", time.time()),
                "error": conn_status.get("error", None)
            }

    def get_scheduler_metrics(self) -> Dict[str, Any]:
        """获取定时任务指标"""
        # 尝试从缓存获取
        cached = self._get_cached_data("scheduler")
        if cached:
            return cached
        
        # 缓存过期，重新采集
        metrics = self.scheduler_collector.get_all_metrics()
        
        # 设置缓存
        self._set_cache_data("scheduler", metrics)
        return metrics

    async def get_http_metrics(self) -> Dict[str, Any]:
        """获取 HTTP 指标"""
        # 尝试从缓存获取
        cached = self._get_cached_data("http")
        if cached:
            return cached
        
        # 缓存过期，重新采集
        metrics = await self.http_collector.get_metrics()
        
        # 设置缓存
        self._set_cache_data("http", metrics)
        return metrics

    async def get_outbound_http_metrics(self) -> Dict[str, Any]:
        """获取对外 HTTP 请求指标（附加最近 24 小时聚合 summary_24h，聚合单独缓存 30 秒；
        聚合失败时按失败退避间隔重试，避免持续失败时每次调用都重打聚合查询）"""
        # 尝试从缓存获取
        cached = self._get_cached_data("outbound_http")
        if cached:
            return cached

        # 缓存过期，重新采集
        metrics = self.outbound_http_collector.get_metrics()
        now = time.time()
        # 有旧值（stale 可用）按正常 TTL 重试；无旧值按失败退避间隔重试
        if self._outbound_summary_24h is not None:
            interval = self._outbound_summary_24h_ttl
        else:
            interval = self._outbound_summary_24h_fail_ttl
        if now - self._outbound_summary_24h_ts >= interval:
            try:
                self._outbound_summary_24h = await outbound_request_storage.get_summary(HTTP_HOURLY_WINDOW_HOURS)
            except Exception as e:
                logger.error(f"聚合 24 小时对外请求指标失败: {e}")
            self._outbound_summary_24h_ts = now
        if self._outbound_summary_24h is not None:
            metrics["summary_24h"] = self._outbound_summary_24h

        # 设置缓存
        self._set_cache_data("outbound_http", metrics)
        return metrics

    def get_event_metrics(self) -> Dict[str, Any]:
        """获取事件监控指标"""
        # 尝试从缓存获取
        cached = self._get_cached_data("event")
        if cached:
            return cached
        
        # 缓存过期，重新采集
        metrics = self.event_collector.get_event_metrics()
        
        # 设置缓存
        self._set_cache_data("event", metrics)
        return metrics

    def get_event_helpers_metrics(self) -> Dict[str, Any]:
        """获取事件辅助模块监控指标"""
        # 尝试从缓存获取
        cached = self._get_cached_data("event_helpers")
        if cached:
            return cached
        
        # 缓存过期，重新采集
        try:
            tracker = get_callback_tracker()
            dlq = get_dead_letter_queue()
            deduplicator = get_event_deduplicator()
            
            metrics = {
                "timestamp": time.time(),
                "callback_tracker": tracker.get_stats(),
                "dead_letter_queue": dlq.get_stats(),
                "event_deduplicator": deduplicator.get_stats()
            }
        except Exception as e:
            logger.error(f"获取事件辅助模块监控指标失败: {e}")
            metrics = {
                "timestamp": time.time(),
                "error": str(e),
                "callback_tracker": {},
                "dead_letter_queue": {},
                "event_deduplicator": {}
            }
        
        # 设置缓存
        self._set_cache_data("event_helpers", metrics)
        return metrics

    def get_binlog_listener_status(self) -> Dict[str, Any]:
        """获取binlog listener状态"""
        try:
            from apps.data_opt.utils.binlog_listener import binlog_listener
            status = binlog_listener.get_status()
            return {
                "timestamp": time.time(),
                "binlog_listener": status
            }
        except Exception as e:
            logger.error(f"获取binlog listener状态失败: {e}")
            return {
                "timestamp": time.time(),
                "error": str(e)
            }

    def get_redis_metrics(self) -> Dict[str, Any]:
        """获取 Redis 监控指标"""
        # 尝试从缓存获取
        cached = self._get_cached_data("redis")
        if cached:
            return cached
        
        # 缓存过期，重新采集
        metrics = self.redis_collector.collect()
        metrics["timestamp"] = time.time()
        
        # 检查是否需要告警
        if metrics.get("needs_alert", False):
            alerts = metrics.get("alerts", [])
            for alert in alerts:
                self._add_alert("warning", alert, "redis")
        
        # 设置缓存
        self._set_cache_data("redis", metrics)
        return metrics

    def get_dead_letter_events(self, limit: int = 50) -> Dict:
        """获取DeadLetter队列事件"""
        try:
            dlq = get_dead_letter_queue()
            events = dlq.get_events(limit)
            stats = dlq.get_stats()
            
            return {
                "dead_letters": events,
                "stats": stats,
                "success": True
            }
        except Exception as e:
            logger.error(f"获取DeadLetter队列事件失败: {e}")
            return {
                "error": str(e),
                "success": False
            }

    def clear_dead_letters(self) -> Dict:
        """清空DeadLetter队列"""
        try:
            dlq = get_dead_letter_queue()
            dlq.clear()
            return {"success": True, "message": "DeadLetter队列已清空"}
        except Exception as e:
            logger.error(f"清空DeadLetter队列失败: {e}")
            return {"success": False, "error": str(e)}

    def flush_events_now(self, event_type: str = None):
        """立即刷新事件聚合器"""
        self.event_collector.flush_now(event_type)

    def reset_event_stats(self, event_type: str = None):
        """重置事件统计数据"""
        self.event_collector.reset_stats(event_type)

    async def get_overview(self) -> Dict[str, Any]:
        """获取监控总览"""
        try:
            # 分别获取各个指标，每个指标都有异常处理
            resource_metrics = {}
            try:
                resource_metrics = self.get_resource_metrics()
            except Exception as e:
                logger.error(f"获取资源指标失败: {e}")
                resource_metrics = {"error": str(e)}
            
            database_metrics = {}
            try:
                database_metrics = await self.get_database_metrics()
            except Exception as e:
                logger.error(f"获取数据库指标失败: {e}")
                database_metrics = {"error": str(e)}
            
            scheduler_metrics = {}
            try:
                scheduler_metrics = self.get_scheduler_metrics()
            except Exception as e:
                logger.error(f"获取调度器指标失败: {e}")
                scheduler_metrics = {"error": str(e)}
            
            http_metrics = {}
            try:
                http_metrics = await self.get_http_metrics()
            except Exception as e:
                logger.error(f"获取 HTTP 指标失败: {e}")
                http_metrics = {"error": str(e)}
            
            outbound_http_metrics = {}
            try:
                outbound_http_metrics = await self.get_outbound_http_metrics()
            except Exception as e:
                logger.error(f"获取对外 HTTP 请求指标失败: {e}")
                outbound_http_metrics = {"error": str(e)}
            
            redis_metrics = {}
            try:
                redis_metrics = self.get_redis_metrics()
            except Exception as e:
                logger.error(f"获取 Redis 指标失败: {e}")
                redis_metrics = {"error": str(e)}
            
            alerts = []
            try:
                alerts = self.get_recent_alerts(10)
            except Exception as e:
                logger.error(f"获取告警失败: {e}")
                alerts = []
            
            return {
                "timestamp": time.time(),
                "resource": resource_metrics,
                "database": database_metrics,
                "scheduler": scheduler_metrics,
                "http": http_metrics,
                "outbound_http": outbound_http_metrics,
                "redis": redis_metrics,
                "alerts": alerts,
            }
        except Exception as e:
            logger.error(f"获取监控总览失败: {e}")
            return {
                "timestamp": time.time(),
                "error": str(e),
                "resource": {},
                "database": {},
                "scheduler": {},
                "http": {},
                "outbound_http": {},
                "redis": {},
                "alerts": [],
            }

    async def get_health_status(self) -> Dict[str, Any]:
        """获取健康检查状态"""
        checks = {}
        healthy_count = 0
        total_count = 0
        resource_alerts: List[str] = []

        # 检查资源
        try:
            # 复用 get_resource_metrics 的连续计数判定结果（铃铛口径唯一），
            # 不在此独立调 check_thresholds：单次尖峰不应进铃铛，也不应影响健康度
            resource_alerts = self.get_resource_alert_state()
            checks["resource"] = {
                "status": "healthy" if not resource_alerts else "warning",
                "message": "资源使用正常" if not resource_alerts else f"有 {len(resource_alerts)} 个告警",
            }
            if not resource_alerts:
                healthy_count += 1
            total_count += 1
        except Exception as e:
            error_msg = f"资源检查失败: {str(e)}"
            checks["resource"] = {"status": "error", "message": error_msg}
            self._add_alert("error", error_msg, "resource")
            total_count += 1

        # 检查数据库
        try:
            db_status = await self.get_cached_db_connection_status()
            summary = db_status.get("summary", {})
            if summary.get("unhealthy", 0) == 0:
                checks["database"] = {"status": "healthy", "message": "所有数据库连接正常"}
                healthy_count += 1
            else:
                checks["database"] = {
                    "status": "warning",
                    "message": f"{summary.get('unhealthy', 0)} 个数据库连接异常",
                }
                self._add_alert("warning", f"{summary.get('unhealthy', 0)} 个数据库连接异常", "database")
            total_count += 1
        except Exception as e:
            error_msg = f"数据库检查失败: {str(e)}"
            checks["database"] = {"status": "error", "message": error_msg}
            self._add_alert("error", error_msg, "database")
            total_count += 1

        # 检查调度器
        try:
            scheduler = self.scheduler_collector.get_scheduler_status()
            if scheduler.get("running", False):
                checks["scheduler"] = {"status": "healthy", "message": "调度器运行正常"}
                healthy_count += 1
            else:
                checks["scheduler"] = {"status": "warning", "message": "调度器未运行"}
                self._add_alert("warning", "调度器未运行", "scheduler")
            total_count += 1
        except Exception as e:
            error_msg = f"调度器检查失败: {str(e)}"
            checks["scheduler"] = {"status": "error", "message": error_msg}
            self._add_alert("error", error_msg, "scheduler")
            total_count += 1

        # 检查入站 HTTP：错误率仅作观测与告警提示，不计入系统健康度聚合。
        # 4xx/5xx 多为调用方行为或上游依赖波动，不应决定本服务的 overall 状态。
        # affects_overall=False 表示该项不参与 healthy_count/total_count 统计。
        try:
            http_metrics = await self.get_http_metrics()
            summary = http_metrics.get("summary", {})
            # 这里只统计 5xx 服务端错误：4xx（如 422 数据校验失败）属调用方问题；
            # 监控列表展示仍用 error_rate（>=400）
            server_error_rate = summary.get("server_error_rate", 0)
            if server_error_rate < 5:
                checks["http"] = {
                    "status": "healthy",
                    "affects_overall": False,
                    "message": f"HTTP 服务正常 (服务端错误率: {server_error_rate}%)，该项不计入系统健康度",
                }
            else:
                checks["http"] = {
                    "status": "warning",
                    "affects_overall": False,
                    "message": f"HTTP 服务端错误率较高: {server_error_rate}%（仅告警提示，不计入系统健康度）",
                }
                self._add_alert("warning", f"HTTP 服务端错误率较高: {server_error_rate}%", "http")
        except Exception as e:
            error_msg = f"HTTP 检查失败: {str(e)}"
            checks["http"] = {"status": "error", "affects_overall": False, "message": error_msg}
            self._add_alert("error", error_msg, "http")

        # 检查对外 HTTP 请求：同样仅作观测与告警提示，不参与系统健康度聚合。
        # 外发请求错误率受外部系统/网络影响，不代表本进程自身健康。
        try:
            outbound_http_metrics = await self.get_outbound_http_metrics()
            summary = outbound_http_metrics.get("summary", {})
            error_rate = summary.get("error_rate", 0)
            if error_rate < 5:
                checks["outbound_http"] = {
                    "status": "healthy",
                    "affects_overall": False,
                    "message": f"对外 HTTP 请求正常 (错误率: {error_rate}%)，该项不计入系统健康度",
                }
            else:
                checks["outbound_http"] = {
                    "status": "warning",
                    "affects_overall": False,
                    "message": f"对外 HTTP 请求错误率较高: {error_rate}%（仅告警提示，不计入系统健康度）",
                }
                self._add_alert("warning", f"对外 HTTP 请求错误率较高: {error_rate}%", "outbound_http")
        except Exception as e:
            error_msg = f"对外 HTTP 请求检查失败: {str(e)}"
            checks["outbound_http"] = {"status": "error", "affects_overall": False, "message": error_msg}
            self._add_alert("error", error_msg, "outbound_http")

        # 检查 Redis
        try:
            redis_metrics = self.get_redis_metrics()
            if redis_metrics.get("healthy", False):
                checks["redis"] = {"status": "healthy", "message": "Redis 连接正常"}
                healthy_count += 1
            else:
                checks["redis"] = {"status": "warning", "message": "Redis 连接异常"}
                self._add_alert("warning", "Redis 连接异常", "redis")
            total_count += 1
        except Exception as e:
            error_msg = f"Redis 检查失败: {str(e)}"
            checks["redis"] = {"status": "error", "message": error_msg}
            self._add_alert("error", error_msg, "redis")
            total_count += 1

        # 确定整体状态：仅聚合资源、数据库、调度器、Redis 四个基础检查项；
        # 入站/出站 HTTP 属于流量质量指标（checks 中 affects_overall=False），不参与计数。
        # total_count 正常应为 4（每个基础检查成功或异常都计 1）。
        if healthy_count == total_count:
            status = "healthy"
            message = "所有系统运行正常"
        elif healthy_count >= total_count - 1:  # 最多只有一个基础检查项异常
            status = "degraded"
            message = "部分系统存在警告"
        else:
            status = "unhealthy"
            message = "多个系统异常，需要关注"

        self._ensure_baseline_health_alerts(checks, resource_alerts=resource_alerts)

        return {
            "status": status,
            "timestamp": time.time(),
            "checks": checks,
            "message": message,
        }

    def _ensure_baseline_health_alerts(
        self,
        checks: Dict[str, Dict[str, Any]],
        resource_alerts: Optional[List[str]] = None,
    ) -> None:
        """确保健康度四个基础检查项的异常均在铃铛告警列表中有对应来源。"""
        resource_messages = list(resource_alerts or [])

        for source in ("resource", "database", "scheduler", "redis"):
            check = checks.get(source) or {}
            check_status = check.get("status")
            if check_status not in ("warning", "error"):
                continue

            # 已存在同 source 的具体告警时保留原文，避免再追加“有 N 个告警”之类汇总项
            if any(alert.get("source") == source for alert in self._alerts):
                continue

            level = "error" if check_status == "error" else "warning"

            # resource 的 check.message 只是“有 N 个告警”的汇总句；
            # clear 后缓存命中时，需要用已确认的具体阈值告警重建铃铛条目。
            if source == "resource" and check_status == "warning":
                if not resource_messages:
                    resource_messages = self.get_resource_alert_state()
                if resource_messages:
                    for message in resource_messages:
                        self._add_alert(level, message, source)
                    continue

            self._add_alert(level, check.get("message") or f"{source} 检查异常", source)

    def _add_alert(self, level: str, message: str, source: str):
        """添加告警"""
        # 生成告警类型标识（来源 + 归一化类别），同类型新告警顶替旧告警，避免重复堆积
        alert_type = f"{source}_{_normalize_alert_message(message)}"
        
        # 检查是否存在相同类型的告警
        for i, existing_alert in enumerate(self._alerts):
            existing_type = f"{existing_alert['source']}_{_normalize_alert_message(existing_alert['message'])}"
            if existing_type == alert_type:
                # 替换为新的告警
                self._alerts[i] = {
                    "level": level,
                    "message": message,
                    "timestamp": time.time(),
                    "source": source,
                }
                return
        
        # 如果不存在相同类型的告警，添加新告警
        alert = {
            "level": level,
            "message": message,
            "timestamp": time.time(),
            "source": source,
        }
        self._alerts.append(alert)

        # 限制告警数量
        if len(self._alerts) > self._max_alerts:
            self._alerts = self._alerts[-self._max_alerts:]

    def get_recent_alerts(self, limit: int = 10) -> List[Dict[str, Any]]:
        """获取最近告警"""
        # 定义告警级别优先级
        level_priority = {
            "critical": 4,
            "error": 3,
            "warning": 2,
            "info": 1
        }
        
        # 先按级别优先级排序，再按时间戳排序
        return sorted(
            self._alerts,
            key=lambda x: (level_priority.get(x["level"], 0), x["timestamp"]),
            reverse=True
        )[:limit]

    def clear_alerts(self):
        """清空告警"""
        self._alerts = []

    def _read_logs_reverse(self, file_path: str, max_logs: int, level_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        反向读取日志文件，从文件末尾开始读取
        
        Args:
            file_path: 日志文件路径
            max_logs: 最大日志数量
            level_filter: 日志级别过滤
            
        Returns:
            日志列表
        """
        import os
        from datetime import datetime
        import re
        
        logs = []
        CHUNK_SIZE = 64 * 1024
        
        # 优化：支持日志轮转，获取所有相关日志文件
        log_files = self._get_log_files(file_path)
        
        for log_file in log_files:
            if len(logs) >= max_logs:
                break
            
            try:
                file_size = os.path.getsize(log_file)
                if file_size == 0:
                    continue
                
                # 优化：增量读取，从上次读取的位置开始
                last_position = self._log_file_position.get(log_file, file_size)
                start_position = min(last_position, file_size)
                
                with open(log_file, 'r', encoding='utf-8', errors='ignore') as f:
                    position = start_position
                    buffer = ""
                    lines_buffer = []
                    
                    while position > 0 and len(logs) < max_logs:
                        read_size = min(CHUNK_SIZE, position)
                        position -= read_size
                        f.seek(position)
                        chunk = f.read(read_size)
                        
                        buffer = chunk + buffer
                        
                        lines = buffer.split('\n')
                        
                        if position > 0:
                            buffer = lines[0]
                            lines_to_process = lines[1:]
                        else:
                            lines_to_process = lines
                        
                        for line in reversed(lines_to_process):
                            if not line.strip():
                                continue
                            lines_buffer.append(line)
                            
                            if len(lines_buffer) >= 100:
                                self._parse_log_lines(lines_buffer, logs, max_logs, level_filter, datetime)
                                lines_buffer = []
                                
                                if len(logs) >= max_logs:
                                    break
                    
                    if lines_buffer and len(logs) < max_logs:
                        self._parse_log_lines(lines_buffer, logs, max_logs, level_filter, datetime)
                    
                    # 更新文件读取位置
                    self._log_file_position[log_file] = file_size
                    
            except Exception as e:
                logger.error(f"反向读取日志文件失败: {e}")
        
        return logs
    
    def _get_log_files(self, base_file: str) -> List[str]:
        """
        获取所有相关的日志文件（支持日志轮转）
        
        Args:
            base_file: 基础日志文件路径
            
        Returns:
            日志文件列表，按时间从新到旧排序
        """
        import os
        import glob
        
        log_files = []
        base_dir = os.path.dirname(base_file)
        base_name = os.path.basename(base_file)
        
        # 查找所有相关的日志文件
        pattern = os.path.join(base_dir, f"{base_name}*")
        all_files = glob.glob(pattern)
        
        # 按修改时间从新到旧排序
        all_files.sort(key=lambda x: os.path.getmtime(x), reverse=True)
        
        return all_files
    
    def _parse_log_lines(self, lines: List[str], logs: List[Dict], max_logs: int, 
                         level_filter: Optional[str], datetime) -> None:
        """
        解析日志行并添加到日志列表
        
        Args:
            lines: 日志行列表
            logs: 日志结果列表
            max_logs: 最大日志数量
            level_filter: 日志级别过滤
            datetime: datetime 模块
        """
        from collections import OrderedDict
        
        log_entries = OrderedDict()
        current_key = None
        
        for line in lines:
            # 优化：使用字符串方法替代正则表达式判断是否为日志开头
            if line and line[0].isdigit() and len(line) > 20:
                # 尝试提取时间戳部分
                timestamp_part = line[:23]
                try:
                    # 验证时间戳格式
                    datetime.strptime(timestamp_part, '%Y-%m-%d %H:%M:%S,%f')
                    # 是日志开头
                    current_key = line
                    log_entries[current_key] = line
                except ValueError:
                    # 不是日志开头，作为多行日志的一部分
                    if current_key and line.strip():
                        log_entries[current_key] += '\n' + line
            elif current_key and line.strip():
                # 不是日志开头，作为多行日志的一部分
                log_entries[current_key] += '\n' + line
        
        for full_log_entry in reversed(list(log_entries.values())):
            if len(logs) >= max_logs:
                break
                
            # 优化：使用字符串方法解析日志
            try:
                # 提取时间戳
                timestamp_str = full_log_entry[:23]
                timestamp = datetime.strptime(timestamp_str, '%Y-%m-%d %H:%M:%S,%f').timestamp()
                
                # 提取时间戳后的内容，去掉开头的 ' - '
                # 日志格式：2026-06-11 04:31:19,274 - WARNING - module - function:line - message
                content_after_timestamp = full_log_entry[24:].lstrip('- ')
                
                # 提取模块、函数、行号和日志级别
                # 实际格式：WARNING - apps.common.utils.resource_monitor - _monitor_loop:185 - 消息
                parts = content_after_timestamp.split(' - ')
                
                # 定义已知的日志级别
                known_levels = {'debug', 'info', 'warning', 'error', 'critical'}
                
                if len(parts) >= 4:
                    # 检查第一位是否为日志级别（实际格式）
                    first_part = parts[0].strip().lower()
                    if first_part in known_levels:
                        # 实际格式：LEVEL 在第一位
                        log_level_str = parts[0].strip()
                        module = parts[1].strip()
                        function_line = parts[2].strip() if len(parts) > 2 else ''
                        message = ' - '.join(parts[3:]).strip() if len(parts) > 3 else ''
                        module_with_location = f"{module} - {function_line}" if function_line else module
                    else:
                        # 旧格式：2026-04-15 10:59:43,123 - module - function:line - LEVEL - message
                        module = parts[0].strip()
                        function_line = parts[1].strip()
                        log_level_str = parts[2].strip()
                        message = ' - '.join(parts[3:]).strip()
                        module_with_location = f"{module} - {function_line}"
                elif len(parts) >= 3:
                    # 检查第一位是否为日志级别
                    first_part = parts[0].strip().lower()
                    if first_part in known_levels:
                        # 格式：WARNING - module - message
                        log_level_str = parts[0].strip()
                        module = parts[1].strip()
                        message = ' - '.join(parts[2:]).strip() if len(parts) > 2 else ''
                        module_with_location = module
                    else:
                        # 兼容旧格式：module - LEVEL - message
                        module = parts[0].strip()
                        log_level_str = parts[1].strip()
                        message = ' - '.join(parts[2:]).strip()
                        module_with_location = module
                else:
                    continue
                
                module = module.replace('.log', '')
                module_with_location = module_with_location.replace('.log', '')
                log_level_str = log_level_str.lower()
                
                if level_filter and log_level_str != level_filter:
                    continue
                
                logs.append({
                    "level": log_level_str,
                    "message": message,
                    "timestamp": timestamp,
                    "module": module_with_location,
                    "traceback": None
                })
            except Exception:
                continue

    def get_recent_logs(self, limit: int = 50, level: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        获取最近的日志（使用反向读取优化）

        Args:
            limit: 返回日志数量限制
            level: 日志级别过滤 (warning, error)

        Returns:
            日志列表
        """
        import os
        
        # 生成缓存键
        cache_key = f"logs_{limit}_{level}"
        
        # 尝试从缓存获取（线程安全）
        with self._log_cache_lock:
            if cache_key in self._log_cache:
                logs, timestamp = self._log_cache[cache_key]
                if time.time() - timestamp < self._log_cache_expiry:
                    return logs

        # 缓存过期，重新读取
        logs = []
        current_dir = os.path.dirname(os.path.abspath(__file__))
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(current_dir)))
        log_dir = os.path.join(project_root, "logs")

        # 支持按日期命名的日志文件格式：YYYYMMDD_app.log 和 YYYYMMDD_error.log
        import glob
        app_log_files = glob.glob(os.path.join(log_dir, "*_app.log"))
        error_log_files = glob.glob(os.path.join(log_dir, "*_error.log"))
        
        # 合并日志文件
        log_files = app_log_files + error_log_files
        
        # 按修改时间从新到旧排序
        log_files.sort(key=lambda x: os.path.getmtime(x), reverse=True)

        # 读取日志文件
        for log_file in log_files:
            if len(logs) >= limit:
                break
            if os.path.exists(log_file):
                logs.extend(self._read_logs_reverse(log_file, limit - len(logs), level))

        logs.sort(key=lambda x: x["timestamp"], reverse=True)
        
        # 去重：ERROR日志会同时写入app.log和error.log，需要去重
        seen = set()
        unique_logs = []
        for log in logs:
            # 使用时间戳、级别、模块、消息作为唯一标识
            log_key = (log.get("timestamp"), log.get("level"), log.get("module"), log.get("message"))
            if log_key not in seen:
                seen.add(log_key)
                unique_logs.append(log)
        
        result = unique_logs[:limit]
        
        # 设置缓存（线程安全）
        with self._log_cache_lock:
            self._log_cache[cache_key] = (result, time.time())

        return result

    async def register_websocket(self, websocket: WebSocket):
        """注册 WebSocket 连接"""
        await websocket.accept()
        self._websocket_connections.add(websocket)
        logger.info(f"新的 WebSocket 连接已注册，当前连接数: {len(self._websocket_connections)}")
        
        # 如果广播任务未启动，启动它
        if not self._broadcast_running:
            await self.start_broadcast()

    def unregister_websocket(self, websocket: WebSocket):
        """注销 WebSocket 连接"""
        if websocket in self._websocket_connections:
            self._websocket_connections.remove(websocket)
            logger.info(f"WebSocket 连接已注销，当前连接数: {len(self._websocket_connections)}")
            
            # 如果没有连接了，停止广播任务
            if len(self._websocket_connections) == 0 and self._broadcast_running:
                self.stop_broadcast()

    async def broadcast_data(self, data: Dict[str, Any]):
        """广播数据到所有 WebSocket 连接（先序列化一次，再逐个发送，避免按连接重复 dump）"""
        try:
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
        except Exception as e:
            logger.error(f"广播数据序列化失败: {e}")
            return
        disconnected = []
        for connection in self._websocket_connections:
            try:
                await connection.send_text(payload)
            except Exception as e:
                logger.error(f"发送数据到 WebSocket 失败: {e}")
                disconnected.append(connection)
        
        # 移除断开的连接
        for connection in disconnected:
            self.unregister_websocket(connection)

    async def start_broadcast(self):
        """启动广播任务"""
        if self._broadcast_running:
            return
        
        self._broadcast_running = True
        self._broadcast_task = asyncio.create_task(self._broadcast_loop())
        logger.info("WebSocket 广播任务已启动")

    def stop_broadcast(self):
        """停止广播任务"""
        if not self._broadcast_running:
            return
        
        self._broadcast_running = False
        if self._broadcast_task:
            self._broadcast_task.cancel()
            self._broadcast_task = None
        logger.info("WebSocket 广播任务已停止")

    async def _broadcast_loop(self):
        """广播循环，定期发送监控数据"""
        from datetime import datetime, timezone
        try:
            while self._broadcast_running:
                # 收集监控数据
                try:
                    # 并行收集数据，提高效率
                    loop = asyncio.get_event_loop()
                    
                    # 使用UTC时间，避免时区问题
                    utc_now = datetime.now(timezone.utc)
                    date_str = utc_now.strftime('%Y-%m-%d')
                    
                    # 创建并行任务（API/发送请求列表改由前端走 DB 分页接口，WS 不再下发，减少 DB 压力）
                    overview_task = asyncio.create_task(self.get_overview())
                    logs_task = loop.run_in_executor(None, self.get_recent_logs, 100)

                    # 等待所有任务完成
                    overview = await overview_task
                    logs = await logs_task

                    data = {
                        "type": "monitor_data",
                        "data": {
                            **overview,
                            "logs": logs,
                            "event_helpers": self.get_event_helpers_metrics(),
                            "events": {"summary": self.get_event_metrics().get("summary", {})},
                            "redis": self.get_redis_metrics(),
                            "binlog_listener": self.get_binlog_listener_status().get("binlog_listener", {}),
                        }
                    }
                    # 广播数据
                    await self.broadcast_data(data)
                except Exception as e:
                    logger.error(f"广播数据收集失败: {e}")
                
                # 等待一段时间后再次广播
                await asyncio.sleep(3)  # 每 3 秒广播一次（降低后端压力）
        except asyncio.CancelledError:
            logger.info("广播循环已取消")
        except Exception as e:
            logger.error(f"广播循环异常: {e}")
        finally:
            self._broadcast_running = False


# 全局监控服务实例
monitor_service = MonitorService()
