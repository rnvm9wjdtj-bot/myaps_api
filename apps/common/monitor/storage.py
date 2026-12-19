from typing import List, Dict, Any, Optional
from datetime import datetime, timezone, timedelta
from tortoise.expressions import Q
from core.settings import MONITOR_RETENTION_DAYS, LOG_LEVEL, SQLITE_DB_PATH
from .models import APIRequest, OutboundAPIRequest, SystemLog
from globalobjects import logger as log_config

logger = log_config.get_logger(__name__)

# 日志级别优先级映射
LOG_LEVEL_PRIORITY = {
    'DEBUG': 10,
    'INFO': 20,
    'WARNING': 30,
    'ERROR': 40,
    'CRITICAL': 50
}

# 获取当前 LOG_LEVEL 的优先级
CURRENT_LOG_LEVEL_PRIORITY = LOG_LEVEL_PRIORITY.get(LOG_LEVEL.upper(), 20)


def should_record_to_db(required_level: str) -> bool:
    """
    判断是否应该记录到数据库
    
    Args:
        required_level: 需要的最低日志级别
        
    Returns:
        bool: 是否应该记录
    """
    required_priority = LOG_LEVEL_PRIORITY.get(required_level.upper(), 20)
    return CURRENT_LOG_LEVEL_PRIORITY <= required_priority


def _hourly_sqlite(
    table_name: str,
    start: datetime,
    end: datetime,
    hours: int,
    extra_where: str = "",
    extra_params: Optional[List[Any]] = None,
) -> List[Dict[str, Any]]:
    """SQLite 原生 GROUP BY hour 聚合：DB 返回 O(24) 行而非 O(N)。

    用 sqlite3 直连（不走 Tortoise 连接池，避免绕过 Tortoise 的事务管理），只读查询，
    不持有长连接。extra_where / extra_params 用于 IN 过滤（如排除 internal_ip / is_internal=0）。

    Args:
        table_name: SQLite 表名（如 "api_requests" / "outbound_api_requests"）
        start / end: 时间窗起止
        hours: bucket 数量（默认 24）
        extra_where: 额外 WHERE 片段（如 "AND client_ip NOT IN (?, ?, ?)"），可为空字符串
        extra_params: 与 extra_where 的 ? 占位符一一对应的参数列表

    Returns:
        24 个 bucket（与 hours 一致），每个 {"hour": "HH:00", "requests": int, "errors": int}
        无数据的 bucket 补齐为 0，保持时间序列连续。
    """
    import sqlite3

    # SQL：DB 侧完成小时分桶 + 计数，只返回 24 行
    # timestamp 是 ISO 字符串（Tortoise DatetimeField 在 SQLite backend 默认值），
    # SQLite 的 strftime 直接对 ISO 格式生效；BETWEEN 比较字符串即可
    sql = (
        f"SELECT strftime('%H:00', timestamp) AS hour, "
        f"COUNT(*) AS requests, "
        f"SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) AS errors "
        f"FROM {table_name} "
        f"WHERE timestamp >= ? AND timestamp <= ? {extra_where} "
        f"GROUP BY hour ORDER BY hour"
    )
    params: List[Any] = [start.isoformat(), end.isoformat()] + (extra_params or [])

    try:
        # sqlite3 直连，立即关闭，不持有长连接；SQLite 读锁不与 VACUUM 写锁冲突（WAL 模式）
        conn = sqlite3.connect(str(SQLITE_DB_PATH))
        try:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(sql, params)
            raw_rows = cur.fetchall()
        finally:
            conn.close()
    except Exception as e:
        logger.error(f"hourly SQLite 聚合失败 ({table_name}): {e}")
        raw_rows = []

    # 补齐缺失 bucket（保持 24 条连续时间序列，即使某些小时无请求）
    rows_map: Dict[str, int] = {}
    for r in raw_rows:
        rows_map[r["hour"]] = {"requests": r["requests"], "errors": int(r["errors"] or 0)}

    return [
        {"hour": (start + timedelta(hours=i)).strftime("%H:00"),
         "requests": rows_map.get((start + timedelta(hours=i)).strftime("%H:00"), {}).get("requests", 0),
         "errors": rows_map.get((start + timedelta(hours=i)).strftime("%H:00"), {}).get("errors", 0)}
        for i in range(hours)
    ]


def _empty_hourly(hours: int, start: datetime) -> List[Dict[str, Any]]:
    """空数据场景下的 hourly 占位（与 _hourly_sqlite 返回结构一致）"""
    return [
        {"hour": (start + timedelta(hours=i)).strftime("%H:00"), "requests": 0, "errors": 0}
        for i in range(hours)
    ]


class RequestStorage:
    """请求数据存储服务"""

    async def get_requests_by_time_range(self, start_time: datetime = None, end_time: datetime = None, limit: int = 1000) -> List[APIRequest]:
        """
        按时间范围查询请求记录
        
        Args:
            start_time: 开始时间（UTC datetime）
            end_time: 结束时间（UTC datetime）
            limit: 返回数量限制
            
        Returns:
            请求记录列表
        """
        try:
            query = APIRequest.filter()
            
            if start_time:
                query = query.filter(timestamp__gte=start_time)
            if end_time:
                query = query.filter(timestamp__lte=end_time)
            
            requests = await query.limit(limit).order_by('-timestamp').all()
            return requests
        except Exception as e:
            print(f"按时间范围获取请求数据失败: {e}")
            return []

    async def get_summary(self, hours: int = 24) -> Dict[str, Any]:
        """按时间窗（默认最近 24 小时）聚合请求指标：总数/错误率/平均响应/QPS。
        与“接收请求记录”列表默认口径一致：排除内部请求（client_ip 为 127.0.0.1/localhost/::1）。"""
        from tortoise.functions import Count, Avg
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        internal_ips = ["127.0.0.1", "localhost", "::1"]

        def _base():
            return APIRequest.filter(
                timestamp__gte=start, timestamp__lte=end
            ).filter(Q(client_ip__isnull=True) | ~Q(client_ip__in=internal_ips))

        try:
            rows = await (
                _base()
                .annotate(total=Count("id"), avg_ms=Avg("response_time"))
                .values("total", "avg_ms")
            )
            row = rows[0] if rows else {}
            total = int(row.get("total") or 0)
            avg_ms = row.get("avg_ms") or 0
            error_count = await _base().filter(status_code__gte=400).count()
            duration_seconds = max(int(hours * 3600), 1)
            # 按小时聚合 hourly trend —— 原生 SQLite GROUP BY，DB 侧完成分桶
            hourly = _hourly_sqlite(
                "api_requests", start, end, hours,
                extra_where="AND (client_ip IS NULL OR client_ip NOT IN (?, ?, ?))",
                extra_params=["127.0.0.1", "localhost", "::1"],
            )
            return {
                "window_hours": hours,
                "total_requests": total,
                "error_rate": round(error_count / total * 100, 2) if total else 0,
                "avg_response_time": round(avg_ms / 1000, 3),  # 毫秒->秒
                "qps": round(total / duration_seconds, 4),
                "requests_per_minute": round(total / (hours * 60), 2),
                "hourly": hourly,
            }
        except Exception as e:
            logger.error(f"聚合请求指标失败: {e}")
            return {
                "window_hours": hours,
                "total_requests": 0,
                "error_rate": 0,
                "avg_response_time": 0,
                "qps": 0,
                "requests_per_minute": 0,
                "hourly": _empty_hourly(hours, start),
            }

    async def get_recent_requests(self, hours: int = 24, limit: int = 100, offset: int = 0, include_internal: bool = False):
        """最近 N 小时请求明细（DB 分页）。include_internal=False 时排除内部请求（client_ip 127.0.0.1/localhost/::1）。
        返回 (total, rows)。"""
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        base = APIRequest.filter(timestamp__gte=start, timestamp__lte=end)
        if not include_internal:
            internal_ips = ["127.0.0.1", "localhost", "::1"]
            base = base.filter(Q(client_ip__isnull=True) | ~Q(client_ip__in=internal_ips))
        total = await base.count()
        rows = await base.order_by("-timestamp").offset(offset).limit(limit).all()
        return total, rows

    async def get_requests_with_filters(
        self,
        start_time: datetime = None,
        end_time: datetime = None,
        limit: int = 1000,
        filter_params: Dict[str, Any] = None
    ) -> List[APIRequest]:
        """
        按时间范围和多维度过滤条件查询请求记录（支持分页）
        
        Args:
            start_time: 开始时间（UTC datetime）
            end_time: 结束时间（UTC datetime）
            limit: 返回数量限制（无分页时使用）
            filter_params: 过滤条件字典，包含：
                - module: 模块名列表（对API请求不适用，忽略）
                - keyword: 关键词搜索（匹配path）
                - status_code_min/max: 状态码范围
                - duration_min/max: 响应时间范围（毫秒）
                - client_ip: 客户端IP
                - method: HTTP方法
                - page: 页码（从1开始）
                - page_size: 每页条数
                - sort_by: 排序字段
                - sort_order: 排序方向
        
        Returns:
            请求记录列表
        """
        try:
            query = APIRequest.filter()
            
            if start_time:
                query = query.filter(timestamp__gte=start_time)
            if end_time:
                query = query.filter(timestamp__lte=end_time)
            
            if filter_params:
                # 状态码范围过滤
                if filter_params.get('status_code_min'):
                    query = query.filter(status_code__gte=filter_params['status_code_min'])
                if filter_params.get('status_code_max'):
                    query = query.filter(status_code__lte=filter_params['status_code_max'])
                
                # 响应时间范围过滤（毫秒）
                if filter_params.get('duration_min'):
                    query = query.filter(response_time__gte=filter_params['duration_min'])
                if filter_params.get('duration_max'):
                    query = query.filter(response_time__lte=filter_params['duration_max'])
                
                # 客户端IP过滤
                if filter_params.get('client_ip'):
                    query = query.filter(client_ip=filter_params['client_ip'])
                
                # HTTP方法过滤
                if filter_params.get('method'):
                    query = query.filter(method=filter_params['method'].upper())
                
                # 关键词搜索（匹配path、request_body、response_body）
                if filter_params.get('keyword'):
                    keyword = filter_params['keyword']
                    query = query.filter(
                        Q(path__icontains=keyword) | 
                        Q(request_body__icontains=keyword) | 
                        Q(response_body__icontains=keyword)
                    )
            
            # 排序
            sort_by = (filter_params.get('sort_by') if filter_params else None) or 'timestamp'
            sort_order = (filter_params.get('sort_order') if filter_params else None) or 'asc'
            
            if sort_by == 'duration':
                sort_field = 'response_time'
            elif sort_by == 'status_code':
                sort_field = 'status_code'
            else:
                sort_field = 'timestamp'
            
            order_str = f"-{sort_field}" if sort_order == 'desc' else sort_field
            query = query.order_by(order_str)
            
            # 分页
            page = filter_params.get('page') if filter_params else None
            page_size = filter_params.get('page_size') if filter_params else None
            
            if page and page_size:
                offset = (page - 1) * page_size
                requests = await query.offset(offset).limit(page_size).all()
            else:
                requests = await query.limit(limit).all()
            
            return requests
        except Exception as e:
            print(f"多条件过滤查询请求数据失败: {e}")
            return []
    
    async def count_requests_with_filters(
        self,
        start_time: datetime = None,
        end_time: datetime = None,
        filter_params: Dict[str, Any] = None
    ) -> int:
        """计数查询（用于分页）"""
        try:
            query = APIRequest.filter()
            
            if start_time:
                query = query.filter(timestamp__gte=start_time)
            if end_time:
                query = query.filter(timestamp__lte=end_time)
            
            if filter_params:
                if filter_params.get('status_code_min'):
                    query = query.filter(status_code__gte=filter_params['status_code_min'])
                if filter_params.get('status_code_max'):
                    query = query.filter(status_code__lte=filter_params['status_code_max'])
                if filter_params.get('duration_min'):
                    query = query.filter(response_time__gte=filter_params['duration_min'])
                if filter_params.get('duration_max'):
                    query = query.filter(response_time__lte=filter_params['duration_max'])
                if filter_params.get('client_ip'):
                    query = query.filter(client_ip=filter_params['client_ip'])
                if filter_params.get('method'):
                    query = query.filter(method=filter_params['method'].upper())
                if filter_params.get('keyword'):
                    keyword = filter_params['keyword']
                    query = query.filter(
                        Q(path__icontains=keyword) | 
                        Q(request_body__icontains=keyword) | 
                        Q(response_body__icontains=keyword)
                    )
            
            return await query.count()
        except Exception as e:
            print(f"计数查询失败: {e}")
            return 0

    async def save_request(self, request_data: Dict[str, Any]) -> APIRequest:
        """
        保存单个请求数据
        - 所有请求都记录到数据库，不再根据日志级别过滤
        """
        request = await APIRequest.create(**request_data)
        return request

    async def save_requests(self, requests_data: List[Dict[str, Any]]) -> List[APIRequest]:
        """批量保存请求数据"""
        if not requests_data:
            return []
        
        # 过滤需要保存的请求
        requests_to_save = []
        for data in requests_data:
            is_error = data.get('is_error', False)
            is_slow = data.get('is_slow', False)
            if is_error or is_slow or should_record_to_db('INFO'):
                requests_to_save.append(data)
        
        if requests_to_save:
            requests = await APIRequest.bulk_create(
                [APIRequest(**data) for data in requests_to_save]
            )
            return requests
        return []

    async def get_request_by_timestamp_and_path(self, timestamp: float, path: str) -> APIRequest:
        """通过时间戳和路径获取请求记录"""
        from datetime import datetime, timedelta
        # 转换时间戳为 datetime
        timestamp_dt = datetime.fromtimestamp(timestamp)
        
        # 使用时间范围查询，避免时间戳精度问题
        return await APIRequest.filter(
            timestamp__gte=timestamp_dt - timedelta(seconds=0.1),
            timestamp__lte=timestamp_dt + timedelta(seconds=0.1),
            path=path
        ).first()
    
    async def get_request_by_request_id(self, request_id: str) -> APIRequest:
        """通过 request_id 获取请求记录"""
        return await APIRequest.filter(request_id=request_id).first()

    async def get_requests_by_date(self, date: str, limit: int = 1000) -> List[APIRequest]:
        """按日期获取请求记录"""
        try:
            from datetime import timezone, timedelta
            
            # 解析日期并设置为UTC时区，避免时区问题
            date_obj = datetime.strptime(date, '%Y-%m-%d')
            start_timestamp = datetime(date_obj.year, date_obj.month, date_obj.day, tzinfo=timezone.utc)
            end_timestamp = start_timestamp + timedelta(days=1)
            
            requests = await APIRequest.filter(
                timestamp__gte=start_timestamp,
                timestamp__lt=end_timestamp
            ).limit(limit).order_by('-timestamp').all()
            return requests
        except Exception as e:
            print(f"获取请求数据失败: {e}")
            return []

    async def get_slow_requests_by_date(self, date: str, limit: int = 100) -> List[APIRequest]:
        """按日期获取慢请求记录"""
        try:
            date_obj = datetime.strptime(date, '%Y-%m-%d')
            next_day = date_obj.replace(day=date_obj.day + 1)
            slow_requests = await APIRequest.filter(
                is_slow=True,
                timestamp__gte=date_obj,
                timestamp__lt=next_day
            ).limit(limit).order_by('-response_time').all()
            return slow_requests
        except Exception as e:
            print(f"获取慢请求数据失败: {e}")
            return []

    async def get_error_requests_by_date(self, date: str, limit: int = 100) -> List[APIRequest]:
        """按日期获取错误请求记录"""
        try:
            date_obj = datetime.strptime(date, '%Y-%m-%d')
            next_day = date_obj.replace(day=date_obj.day + 1)
            error_requests = await APIRequest.filter(
                is_error=True,
                timestamp__gte=date_obj,
                timestamp__lt=next_day
            ).limit(limit).order_by('-timestamp').all()
            return error_requests
        except Exception as e:
            print(f"获取错误请求数据失败: {e}")
            return []

    async def get_slow_requests_by_threshold(self, threshold: float, limit: int = 100) -> List[APIRequest]:
        """按阈值获取慢请求记录"""
        slow_requests = await APIRequest.filter(
            is_slow=True,
            slow_threshold__gte=threshold
        ).limit(limit).order_by('-slow_threshold').all()
        return slow_requests

    async def get_error_requests_by_status(self, status_code: int, limit: int = 100) -> List[APIRequest]:
        """按状态码获取错误请求记录"""
        error_requests = await APIRequest.filter(
            is_error=True,
            status_code=status_code
        ).limit(limit).order_by('-timestamp').all()
        return error_requests

    async def clean_old_data(self, days: int = MONITOR_RETENTION_DAYS) -> int:
        """清理指定天数前的数据
        
        Returns:
            int: 删除的记录数
        """
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
        
        # 直接删除主表数据
        deleted_count = await APIRequest.filter(timestamp__lt=cutoff_date).delete()
        return deleted_count


class OutboundRequestStorage:
    """对外请求数据存储服务"""

    async def get_requests_by_time_range(self, start_time: datetime = None, end_time: datetime = None, limit: int = 1000) -> List[OutboundAPIRequest]:
        """
        按时间范围查询对外请求记录
        
        Args:
            start_time: 开始时间（UTC datetime）
            end_time: 结束时间（UTC datetime）
            limit: 返回数量限制
            
        Returns:
            对外请求记录列表
        """
        try:
            requests = await OutboundAPIRequest.filter(
                timestamp__gte=start_time,
                timestamp__lte=end_time
            ).limit(limit).order_by('-timestamp').all()
            return requests
        except Exception as e:
            print(f"按时间范围获取对外请求数据失败: {e}")
            return []

    async def get_summary(self, hours: int = 24) -> Dict[str, Any]:
        """按时间窗（默认最近 24 小时）聚合对外请求指标（排除内部请求）。"""
        from tortoise.functions import Count, Avg
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        try:
            base = OutboundAPIRequest.filter(
                timestamp__gte=start, timestamp__lte=end, is_internal=False
            )
            rows = await (
                base.annotate(total=Count("id"), avg_sec=Avg("duration"))
                .values("total", "avg_sec")
            )
            row = rows[0] if rows else {}
            total = int(row.get("total") or 0)
            avg_sec = row.get("avg_sec") or 0
            error_count = await base.filter(status_code__gte=400).count()
            # hourly trend —— 原生 SQLite GROUP BY，DB 侧完成分桶
            hourly = _hourly_sqlite(
                "outbound_api_requests", start, end, hours,
                extra_where="AND is_internal = 0",
            )
            return {
                "window_hours": hours,
                "total_requests": total,
                "error_rate": round(error_count / total * 100, 2) if total else 0,
                "avg_response_time": round(avg_sec, 3),  # 秒
                "qps": round(total / max(int(hours * 3600), 1), 4),
                "requests_per_minute": round(total / (hours * 60), 2),
                "hourly": hourly,
            }
        except Exception as e:
            logger.error(f"聚合对外请求指标失败: {e}")
            return {
                "window_hours": hours,
                "total_requests": 0,
                "error_rate": 0,
                "avg_response_time": 0,
                "qps": 0,
                "requests_per_minute": 0,
                "hourly": _empty_hourly(hours, start),
            }

    async def get_recent_requests(self, hours: int = 24, limit: int = 100, offset: int = 0, include_internal: bool = False):
        """最近 N 小时对外请求明细（DB 分页）。include_internal=False 时排除内部请求（is_internal=False）。返回 (total, rows)。"""
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        base = OutboundAPIRequest.filter(timestamp__gte=start, timestamp__lte=end)
        if not include_internal:
            base = base.filter(is_internal=False)
        total = await base.count()
        rows = await base.order_by("-timestamp").offset(offset).limit(limit).all()
        return total, rows

    async def get_requests_with_filters(
        self,
        start_time: datetime,
        end_time: datetime,
        limit: int = 1000,
        filter_params: Dict[str, Any] = None
    ) -> List[OutboundAPIRequest]:
        """
        按时间范围和多维度过滤条件查询对外请求记录
        
        Args:
            start_time: 开始时间（UTC datetime）
            end_time: 结束时间（UTC datetime）
            limit: 返回数量限制
            filter_params: 过滤条件字典
        
        Returns:
            对外请求记录列表
        """
        try:
            query = OutboundAPIRequest.filter()
            
            if start_time:
                query = query.filter(timestamp__gte=start_time)
            if end_time:
                query = query.filter(timestamp__lte=end_time)
            
            if filter_params:
                # 模块过滤（IN查询）
                if filter_params.get('module'):
                    query = query.filter(module__in=filter_params['module'])
                
                # 状态码范围过滤
                if filter_params.get('status_code_min'):
                    query = query.filter(status_code__gte=filter_params['status_code_min'])
                if filter_params.get('status_code_max'):
                    query = query.filter(status_code__lte=filter_params['status_code_max'])
                
                # 响应时间范围过滤（毫秒转秒）
                if filter_params.get('duration_min'):
                    query = query.filter(duration__gte=filter_params['duration_min'] / 1000)
                if filter_params.get('duration_max'):
                    query = query.filter(duration__lte=filter_params['duration_max'] / 1000)
                
                # HTTP方法过滤
                if filter_params.get('method'):
                    query = query.filter(method=filter_params['method'].upper())
                
                # 关键词搜索（匹配url、request_body、response_body）
                if filter_params.get('keyword'):
                    keyword = filter_params['keyword']
                    query = query.filter(
                        Q(url__icontains=keyword) | 
                        Q(request_body__icontains=keyword) | 
                        Q(response_body__icontains=keyword)
                    )
            
            # 排序
            sort_by = filter_params.get('sort_by', 'timestamp') if filter_params else 'timestamp'
            sort_order = filter_params.get('sort_order', 'asc') if filter_params else 'asc'
            
            if sort_by == 'duration':
                sort_field = 'duration'
            elif sort_by == 'status_code':
                sort_field = 'status_code'
            else:
                sort_field = 'timestamp'
            
            order_str = f"-{sort_field}" if sort_order == 'desc' else sort_field
            query = query.order_by(order_str)
            
            # 分页
            page = filter_params.get('page') if filter_params else None
            page_size = filter_params.get('page_size') if filter_params else None
            
            if page and page_size:
                offset = (page - 1) * page_size
                requests = await query.offset(offset).limit(page_size).all()
            else:
                requests = await query.limit(limit).all()
            
            return requests
        except Exception as e:
            print(f"多条件过滤查询对外请求数据失败: {e}")
            return []
    
    async def count_requests_with_filters(
        self,
        start_time: datetime,
        end_time: datetime,
        filter_params: Dict[str, Any] = None
    ) -> int:
        """计数查询（用于分页）"""
        try:
            query = OutboundAPIRequest.filter()
            
            if start_time:
                query = query.filter(timestamp__gte=start_time)
            if end_time:
                query = query.filter(timestamp__lte=end_time)
            
            if filter_params:
                if filter_params.get('module'):
                    query = query.filter(module__in=filter_params['module'])
                if filter_params.get('status_code_min'):
                    query = query.filter(status_code__gte=filter_params['status_code_min'])
                if filter_params.get('status_code_max'):
                    query = query.filter(status_code__lte=filter_params['status_code_max'])
                if filter_params.get('duration_min'):
                    query = query.filter(duration__gte=filter_params['duration_min'] / 1000)
                if filter_params.get('duration_max'):
                    query = query.filter(duration__lte=filter_params['duration_max'] / 1000)
                if filter_params.get('method'):
                    query = query.filter(method=filter_params['method'].upper())
                if filter_params.get('keyword'):
                    keyword = filter_params['keyword']
                    query = query.filter(
                        Q(url__icontains=keyword) | 
                        Q(request_body__icontains=keyword) | 
                        Q(response_body__icontains=keyword)
                    )
            
            return await query.count()
        except Exception as e:
            print(f"计数查询失败: {e}")
            return 0

    async def save_request(self, request_data: Dict[str, Any]) -> OutboundAPIRequest:
        """
        保存单个对外请求数据
        - 普通请求：INFO 级别
        - 错误请求/慢请求：WARNING 级别（总是记录）
        """
        is_error = request_data.get('is_error', False)
        is_slow = request_data.get('is_slow', False)
        
        # 错误请求和慢请求总是记录
        if is_error or is_slow:
            request = await OutboundAPIRequest.create(**request_data)
            return request
        
        # 普通请求根据 LOG_LEVEL 决定是否记录
        if should_record_to_db('INFO'):
            request = await OutboundAPIRequest.create(**request_data)
            return request
        return None

    async def save_requests(self, requests_data: List[Dict[str, Any]]) -> List[OutboundAPIRequest]:
        """批量保存对外请求数据"""
        if not requests_data:
            return []
        
        # 过滤需要保存的请求
        requests_to_save = []
        for data in requests_data:
            is_error = data.get('is_error', False)
            is_slow = data.get('is_slow', False)
            if is_error or is_slow or should_record_to_db('INFO'):
                requests_to_save.append(data)
        
        if requests_to_save:
            requests = await OutboundAPIRequest.bulk_create(
                [OutboundAPIRequest(**data) for data in requests_to_save]
            )
            return requests
        return []

    async def get_requests_by_date(self, date: str, limit: int = 1000) -> List[OutboundAPIRequest]:
        """按日期获取对外请求记录"""
        try:
            from datetime import timezone, timedelta
            
            # 解析日期并设置为UTC时区，避免时区问题
            date_obj = datetime.strptime(date, '%Y-%m-%d')
            start_timestamp = datetime(date_obj.year, date_obj.month, date_obj.day, tzinfo=timezone.utc)
            end_timestamp = start_timestamp + timedelta(days=1)
            
            requests = await OutboundAPIRequest.filter(
                timestamp__gte=start_timestamp,
                timestamp__lt=end_timestamp
            ).limit(limit).order_by('-timestamp').all()
            return requests
        except Exception as e:
            print(f"获取对外请求数据失败: {e}")
            return []

    async def get_slow_requests_by_date(self, date: str, limit: int = 100) -> List[OutboundAPIRequest]:
        """按日期获取对外慢请求记录"""
        try:
            date_obj = datetime.strptime(date, '%Y-%m-%d')
            next_day = date_obj.replace(day=date_obj.day + 1)
            requests = await OutboundAPIRequest.filter(
                is_slow=True,
                timestamp__gte=date_obj,
                timestamp__lt=next_day
            ).limit(limit).order_by('-duration').all()
            return requests
        except Exception as e:
            print(f"获取对外慢请求数据失败: {e}")
            return []

    async def get_error_requests_by_date(self, date: str, limit: int = 100) -> List[OutboundAPIRequest]:
        """按日期获取对外错误请求记录"""
        try:
            date_obj = datetime.strptime(date, '%Y-%m-%d')
            next_day = date_obj.replace(day=date_obj.day + 1)
            requests = await OutboundAPIRequest.filter(
                is_error=True,
                timestamp__gte=date_obj,
                timestamp__lt=next_day
            ).limit(limit).order_by('-timestamp').all()
            return requests
        except Exception as e:
            print(f"获取对外错误请求数据失败: {e}")
            return []

    async def get_requests_by_module(self, module: str, limit: int = 100) -> List[OutboundAPIRequest]:
        """按模块获取对外请求记录"""
        requests = await OutboundAPIRequest.filter(
            module=module
        ).limit(limit).order_by('-timestamp').all()
        return requests

    async def clean_old_data(self, days: int = MONITOR_RETENTION_DAYS) -> int:
        """清理指定天数前的对外请求数据
        
        Returns:
            int: 删除的记录数
        """
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
        deleted_count = await OutboundAPIRequest.filter(timestamp__lt=cutoff_date).delete()
        return deleted_count


class SystemLogStorage:
    """系统日志存储服务"""
    
    async def get_logs_by_time_range(self, start_time: datetime = None, end_time: datetime = None, level: str = None, limit: int = 1000) -> List[SystemLog]:
        """
        按时间范围查询系统日志记录
        
        Args:
            start_time: 开始时间（UTC datetime）
            end_time: 结束时间（UTC datetime）
            level: 日志级别过滤（可选）
            limit: 返回数量限制
            
        Returns:
            系统日志记录列表
        """
        try:
            query = SystemLog.filter()
            
            if start_time:
                query = query.filter(timestamp__gte=start_time)
            if end_time:
                query = query.filter(timestamp__lte=end_time)
            
            if level:
                level_order = {'DEBUG': 10, 'INFO': 20, 'WARNING': 30, 'ERROR': 40, 'CRITICAL': 50}
                min_level = level_order.get(level.upper(), 0)
                valid_levels = [lv for lv, num in level_order.items() if num >= min_level]
                if valid_levels:
                    query = query.filter(level__in=valid_levels)
            
            logs = await query.limit(limit).order_by('-timestamp').all()
            return logs
        except Exception as e:
            print(f"按时间范围获取系统日志数据失败: {e}")
            return []
    
    async def get_logs_with_filters(
        self,
        start_time: datetime,
        end_time: datetime,
        level: str = None,
        limit: int = 1000,
        filter_params: Dict[str, Any] = None
    ) -> List[SystemLog]:
        """
        按时间范围和多维度过滤条件查询系统日志记录
        
        Args:
            start_time: 开始时间（UTC datetime）
            end_time: 结束时间（UTC datetime）
            level: 日志级别过滤（可选）
            limit: 返回数量限制
            filter_params: 过滤条件字典
        
        Returns:
            系统日志记录列表
        """
        try:
            query = SystemLog.filter()
            
            if start_time:
                query = query.filter(timestamp__gte=start_time)
            if end_time:
                query = query.filter(timestamp__lte=end_time)
            
            if level:
                level_order = {'DEBUG': 10, 'INFO': 20, 'WARNING': 30, 'ERROR': 40, 'CRITICAL': 50}
                min_level = level_order.get(level.upper(), 0)
                valid_levels = [lv for lv, num in level_order.items() if num >= min_level]
                if valid_levels:
                    query = query.filter(level__in=valid_levels)
            
            if filter_params:
                # 模块过滤（IN查询）
                if filter_params.get('module'):
                    query = query.filter(module__in=filter_params['module'])
                
                # 关键词搜索（匹配message）
                if filter_params.get('keyword'):
                    query = query.filter(message__icontains=filter_params['keyword'])
            
            # 排序
            sort_by = (filter_params.get('sort_by') if filter_params else None) or 'timestamp'
            sort_order = (filter_params.get('sort_order') if filter_params else None) or 'asc'
            order_str = f"-{sort_by}" if sort_order == 'desc' else sort_by
            query = query.order_by(order_str)
            
            # 分页
            page = filter_params.get('page') if filter_params else None
            page_size = filter_params.get('page_size') if filter_params else None
            
            if page and page_size:
                offset = (page - 1) * page_size
                logs = await query.offset(offset).limit(page_size).all()
            else:
                logs = await query.limit(limit).all()
            
            return logs
        except Exception as e:
            print(f"多条件过滤查询系统日志数据失败: {e}")
            return []
    
    async def count_logs_with_filters(
        self,
        start_time: datetime,
        end_time: datetime,
        level: str = None,
        filter_params: Dict[str, Any] = None
    ) -> int:
        """计数查询（用于分页）"""
        try:
            query = SystemLog.filter()
            
            if start_time:
                query = query.filter(timestamp__gte=start_time)
            if end_time:
                query = query.filter(timestamp__lte=end_time)
            
            if level:
                level_order = {'DEBUG': 10, 'INFO': 20, 'WARNING': 30, 'ERROR': 40, 'CRITICAL': 50}
                min_level = level_order.get(level.upper(), 0)
                valid_levels = [lv for lv, num in level_order.items() if num >= min_level]
                if valid_levels:
                    query = query.filter(level__in=valid_levels)
            
            if filter_params:
                if filter_params.get('module'):
                    query = query.filter(module__in=filter_params['module'])
                if filter_params.get('keyword'):
                    query = query.filter(message__icontains=filter_params['keyword'])
            
            return await query.count()
        except Exception as e:
            print(f"计数查询失败: {e}")
            return 0
    
    async def clean_old_data(self, days: int = MONITOR_RETENTION_DAYS) -> int:
        """清理指定天数前的系统日志数据
        
        Returns:
            int: 删除的记录数
        """
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
        deleted_count = await SystemLog.filter(timestamp__lt=cutoff_date).delete()
        return deleted_count


# 全局存储实例
request_storage = RequestStorage()
outbound_request_storage = OutboundRequestStorage()
system_log_storage = SystemLogStorage()


async def clean_all_old_data(days: int = MONITOR_RETENTION_DAYS):
    """统一清理所有旧的请求数据
    
    Args:
        days: 保留多少天的数据，默认使用配置文件中的 MONITOR_RETENTION_DAYS
    """
    from globalobjects import logger as log_config
    logger = log_config.get_logger(__name__)
    
    logger.start("清理旧请求记录")
    
    deleted_count = 0
    
    # 清理接收请求记录
    try:
        logger.info("开始清理接收请求记录...")
        count = await request_storage.clean_old_data(days=days)
        deleted_count += count if count else 0
        logger.success(f"接收请求记录清理（删除 {count or 0} 条）")
    except Exception as e:
        logger.fail("接收请求记录清理", "", str(e))
    
    # 清理发送请求记录
    try:
        logger.info("开始清理发送请求记录...")
        count = await outbound_request_storage.clean_old_data(days=days)
        deleted_count += count if count else 0
        logger.success(f"发送请求记录清理（删除 {count or 0} 条）")
    except Exception as e:
        logger.fail("发送请求记录清理", "", str(e))
    
    # 清理系统日志记录
    try:
        logger.info("开始清理系统日志记录...")
        count = await system_log_storage.clean_old_data(days=days)
        deleted_count += count if count else 0
        logger.success(f"系统日志记录清理（删除 {count or 0} 条）")
    except Exception as e:
        logger.fail("系统日志记录清理", "", str(e))
    
    # SQLite 优化：执行 VACUUM 回收磁盘空间
    if deleted_count > 0:
        try:
            logger.info("执行 SQLite VACUUM 回收磁盘空间...")
            await vacuum_sqlite_database()
            logger.success("SQLite VACUUM 完成")
        except Exception as e:
            logger.fail("SQLite VACUUM", "", str(e))
    
    logger.success("清理旧请求记录", f"任务完成（共删除 {deleted_count} 条记录）")


async def vacuum_sqlite_database():
    """执行 SQLite VACUUM 命令回收磁盘空间

    VACUUM 需要重写整个数据库文件，耗时可能达数分钟，必须放到线程池执行，
    否则会同步阻塞事件循环，导致本服务的所有 HTTP 请求（含静态页面）挂起。
    """
    import asyncio
    import sqlite3
    from core.settings import SQLITE_DB_PATH

    def _vacuum():
        # 加长锁等待，VACUUM 需独占锁，避免与其它写入并发时过早报 database is locked
        # （实际已被 _SQLITE_WRITE_LOCK 互斥保护，timeout 仅作为兜底）
        conn = sqlite3.connect(str(SQLITE_DB_PATH), timeout=30)
        try:
            # WAL 模式下先把 WAL 合并回主库，确保 VACUUM 后主文件空间可回收（非WAL库为no-op）
            # 其他连接占用 WAL 时 checkpoint 可能超时报 database is locked，
            # 此时仅跳过 checkpoint（WAL 文件暂不收缩），主文件 VACUUM 仍继续执行
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
            conn.execute("VACUUM")
        finally:
            conn.close()

    # VACUUM 走原生 sqlite3 连接（绕过 ORM），不持 _SQLITE_WRITE_LOCK 就会与
    # BatchedSQLiteWriter 的批量写入竞争文件级排他锁，导致 "database is locked"。
    # wal_checkpoint(TRUNCATE) + VACUUM 期间可能持独占锁数秒到数分钟，
    # 必须与所有 ORM 写入进程内互斥：包进全局写锁，批量写入在锁上排队等待。
    from apps.common.monitor.sqlite_batch_writer import _SQLITE_WRITE_LOCK

    async with _SQLITE_WRITE_LOCK:
        await asyncio.to_thread(_vacuum)
