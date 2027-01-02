from typing import List, Dict, Any, Optional
from datetime import datetime, timezone, timedelta
import hashlib
from tortoise.expressions import Q, F
from core.settings import MONITOR_RETENTION_DAYS, LOG_LEVEL, SQLITE_DB_PATH
from .models import (
    APIRequest,
    OutboundAPIRequest,
    SystemLog,
    FailedOperation,
    DbServerStatusSnapshot,
    DbDigestSnapshot,
    DbBruteforceSourceSnapshot,
    HIDDEN_INBOUND_PATH_PREFIXES,
)
from globalobjects import logger as log_config

logger = log_config.get_logger(__name__)

# HTTP I/O 趋势图默认时间跨度（小时）—— 前后端共用的单一事实来源。
# 若后续需要调整，仅改此处即可。约束：值须为正整数；超过 24 时小时标签自然跨日（后端已处理）。
HTTP_HOURLY_WINDOW_HOURS = 12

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


def exclude_hidden_inbound_paths(queryset):
    """从入站请求查询集中排除监控黑名单路径（含历史已采集数据）。"""
    hidden_query = Q()
    for prefix in HIDDEN_INBOUND_PATH_PREFIXES:
        hidden_query |= Q(path=prefix) | Q(path__startswith=f"{prefix}/")
    return queryset.filter(Q(path__isnull=True) | ~hidden_query)


def hidden_inbound_sql_filter(column: str = "path"):
    """返回原生 SQLite 查询使用的黑名单 WHERE 片段和参数。"""
    clauses = []
    params: List[Any] = []
    for prefix in HIDDEN_INBOUND_PATH_PREFIXES:
        child_prefix = f"{prefix}/"
        clauses.append(
            f"({column} = ? OR substr({column}, 1, ?) = ?)"
        )
        params.extend([prefix, len(child_prefix), child_prefix])
    if not clauses:
        return "", []
    return "AND NOT (" + " OR ".join(clauses) + ")", params


def _empty_hourly(hours: int, start: datetime) -> List[Dict[str, Any]]:
    """空数据场景下的 hourly 占位（与 _hourly_sqlite 返回结构一致）"""
    return [
        {"hour": (start + timedelta(hours=i)).strftime("%H"),
         "requests": 0, "errors": 0, "inbound_bytes": 0, "outbound_bytes": 0}
        for i in range(hours)
    ]


def _sqlite_timestamp(dt: datetime) -> str:
    """把 datetime 转成 Tortoise ORM 在 SQLite backend 实际写入的字符串格式。

    Tortoise DatetimeField 在 SQLite 里用 str(datetime) 序列化 —— 空格分隔、
    不带 'T'、带时区后缀（如 '2026-12-19 01:46:32.774778+00:00'）。
    直接用 .isoformat() 会生成 '2026-12-19T01:46:32.774778+00:00'，
    字母 'T' 的 ASCII 码大于空格，SQLite 字符串比较会导致边界 timestamp 漏匹配。
    """
    return str(dt)


# 档位级缓存：key = "{table_name}|{hour_start_iso}"（UTC 小时起点，精度到小时），value = {"requests": int, "errors": int}
# 已完成小时档位的数据不会再变，缓存永久复用；当前小时档位每次都查库刷新
_hourly_bucket_cache: Dict[str, Dict[str, int]] = {}

# 缓存上限：避免进程长期运行时 key 无限累积（每天约 48 个 key）
# 超过上限时丢弃最老的 25% 条目
_HOURLY_BUCKET_CACHE_MAX_SIZE = 2000


def _evict_old_bucket_cache() -> None:
    """超过缓存上限时丢弃最老的 25% 条目（基于 dict 插入序）。"""
    if len(_hourly_bucket_cache) <= _HOURLY_BUCKET_CACHE_MAX_SIZE:
        return
    keys = list(_hourly_bucket_cache.keys())
    drop_count = len(keys) // 4
    for k in keys[:drop_count]:
        del _hourly_bucket_cache[k]


def _query_single_hour_bucket(
    table_name: str,
    hour_start: datetime,
    extra_where: str = "",
    extra_params: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """查询单个小时档位的请求数/错误数/字节数（无 GROUP BY，O(1) 查询）。

    bytes 聚合策略：
      - api_requests（入站事务）：payload_size=收到的请求体，response_size=返回的响应体
      - outbound_api_requests（出站外呼）：payload_size=发出的请求体，response_size=外呼响应体
      - 其他表：暂无专用字节列，返回 0
    """
    import sqlite3

    hour_end = hour_start + timedelta(hours=1)
    # bytes 聚合（仅 HTTP 出入站两张表有专用 IntField 列）
    bytes_sql = ""
    if table_name in ("api_requests", "outbound_api_requests"):
        bytes_sql = (
            f", COALESCE(SUM(payload_size), 0)  AS inbound_bytes, "
            f"COALESCE(SUM(response_size), 0) AS outbound_bytes"
        )
    sql = (
        f"SELECT COUNT(*) AS requests, "
        f"SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) AS errors"
        f"{bytes_sql} "
        f"FROM {table_name} "
        f"WHERE timestamp >= ? AND timestamp < ? {extra_where}"
    )
    # 用 _sqlite_timestamp 确保与 Tortoise 实际存储格式（空格分隔）一致
    params: List[Any] = [_sqlite_timestamp(hour_start), _sqlite_timestamp(hour_end)] + (extra_params or [])

    try:
        conn = sqlite3.connect(str(SQLITE_DB_PATH))
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(sql, params).fetchone()
        finally:
            conn.close()
    except Exception as e:
        logger.error(f"hourly single-bucket 查询失败 ({table_name}): {e}")
        return {"requests": 0, "errors": 0, "inbound_bytes": 0, "outbound_bytes": 0}

    result: Dict[str, Any] = {
        "requests": int(row["requests"] or 0),
        "errors": int(row["errors"] or 0),
    }
    # bytes 列仅 HTTP 出入站两表存在，其他监控表的聚合 SQL 不含这两列，用 row.keys() 安全探测
    if "inbound_bytes" in row.keys():
        result["inbound_bytes"] = int(row["inbound_bytes"] or 0)
        result["outbound_bytes"] = int(row["outbound_bytes"] or 0)
    else:
        result["inbound_bytes"] = 0
        result["outbound_bytes"] = 0
    return result


def _hourly_sqlite(
    table_name: str,
    start: datetime,
    end: datetime,
    hours: int,
    extra_where: str = "",
    extra_params: Optional[List[Any]] = None,
) -> List[Dict[str, Any]]:
    """SQLite 原生小时档位聚合 —— 档位级缓存优化版。

    核心优化：已完成小时档位的数据不会再变（请求只追加不改），只查当前进行中的小时档；
    其余从内存缓存直接取，DB 扫描量从"全窗口 GROUP BY 聚合"降到"单档 WHERE 查询"。

    档位构建：窗口右端锚定**当前 UTC 整点 floor**，左端向前推 hours-1 小时 —— 跨度固定 hours-1，
    循环 range(hours) 刚好覆盖到 window_end_utc，保证"当前小时档刷新"分支命中、当前进行中小时
    永远在结果里。这与 get_summary 传的 start/end 在语义上一致（summary 滑窗右端是当前时刻，
    floor 后即 window_end_utc；左端现在 - hours 向前延伸到 window_start_utc 或稍早 —— summary
    能覆盖的请求 hourly 一定能覆盖）。

    bucket_key 带完整 ISO 日期，避免跨日 strftime('%H:00') 同小时号冲突。

    Args:
        table_name: SQLite 表名（如 "api_requests" / "outbound_api_requests"）
        start: 调用方 summary 窗口左端（语义参考，hourly 窗口始终以"当前 UTC 整点"为右端）
        end: 调用方 summary 窗口右端（语义参考）
        hours: bucket 数量（由 HTTP_HOURLY_WINDOW_HOURS 常量统一管理）
        extra_where: 额外 WHERE 片段（如 "AND client_ip NOT IN (?, ?, ?)"），可为空字符串
        extra_params: 与 extra_where 的 ? 占位符一一对应的参数列表

    Returns:
        hours 个 bucket，每个 {"hour": "HH", "requests": int, "errors": int,
        "inbound_bytes": int, "outbound_bytes": int} ——
        hour 为两位十进制小时（已按 TIMEZONE_OFFSET 转当地时区），不带 ":00" 后缀。
        bytes 列仅 api_requests 表由专用 IntField 聚合得到，其余表返回 0。
        无数据的 bucket 补齐为 0，保持时间序列连续。
    """
    # 窗口构建（跨度固定 hours-1 小时，hours 个整点桶，右端永远是当前 UTC 整点）：
    #   window_end_utc   = now.floor(UTC)            ← 当前进行中小时的整点
    #   window_start_utc = window_end_utc - (hours-1)h
    #   循环 i=0..hours-1 → hour_start = window_start + i*1h
    #   → 最后一轮 hour_start == window_end_utc，刷新分支命中 ✅
    now_utc = datetime.now(timezone.utc)
    window_end_utc = now_utc.replace(minute=0, second=0, microsecond=0)
    window_start_utc = window_end_utc - timedelta(hours=hours - 1)

    # 预先触发一次缓存上限检查（仅当即将写入新条目时才可能需要）
    _evict_old_bucket_cache()

    from core.settings import TIMEZONE_OFFSET
    tz_offset = timedelta(minutes=TIMEZONE_OFFSET)

    # bucket_key 纳入过滤条件指纹：同一张表若出现不同 extra_where/params 的调用方，
    # 缓存也不会互相串数据（参数统一 repr 序列化后做短哈希，避免 key 过长）
    filter_fingerprint = hashlib.md5(
        f"{extra_where}|{[repr(p) for p in (extra_params or [])]}".encode("utf-8")
    ).hexdigest()[:8]

    result = []
    for i in range(hours):
        hour_start_utc = window_start_utc + timedelta(hours=i)
        hour_start_local = hour_start_utc + tz_offset
        hour_str = hour_start_local.strftime("%H")
        bucket_key = f"{table_name}|{hour_start_utc.isoformat()}|{filter_fingerprint}"

        if hour_start_utc == window_end_utc:
            # 最后一个小时档（通常是当前进行中小时的整点）：每次都查库刷新
            bucket = _query_single_hour_bucket(table_name, hour_start_utc, extra_where, extra_params)
            _hourly_bucket_cache[bucket_key] = bucket
        elif bucket_key in _hourly_bucket_cache:
            # 已完成小时 + 缓存命中：直接用
            bucket = _hourly_bucket_cache[bucket_key]
        else:
            # 已完成小时 + 缓存 miss（首次运行或进程重启）：查库一次后写入缓存
            bucket = _query_single_hour_bucket(table_name, hour_start_utc, extra_where, extra_params)
            _hourly_bucket_cache[bucket_key] = bucket

        result.append({
            "hour": hour_str,
            "requests": bucket["requests"],
            "errors": bucket["errors"],
            "inbound_bytes": bucket.get("inbound_bytes", 0),
            "outbound_bytes": bucket.get("outbound_bytes", 0),
        })

    return result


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
            query = exclude_hidden_inbound_paths(APIRequest.filter())
            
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
            return exclude_hidden_inbound_paths(
                APIRequest.filter(
                    timestamp__gte=start, timestamp__lte=end
                ).filter(Q(client_ip__isnull=True) | ~Q(client_ip__in=internal_ips))
            )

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
            hidden_where, hidden_params = hidden_inbound_sql_filter()
            hourly = _hourly_sqlite(
                "api_requests", start, end, hours,
                extra_where=(
                    "AND (client_ip IS NULL OR client_ip NOT IN (?, ?, ?)) "
                    + hidden_where
                ),
                extra_params=(
                    ["127.0.0.1", "localhost", "::1"] + hidden_params
                ),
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

    # 列表查询用的投影字段：剔除 request_body / response_body / user_agent 等 Text 大字段
    _RECENT_PROJECTIONS = (
        "id", "request_id", "timestamp", "method", "path", "query_params",
        "status_code", "response_time", "client_ip",
        "payload_size", "response_size",
        "is_slow", "slow_threshold", "is_error", "error_message", "is_internal",
    )

    async def get_recent_requests(self, hours: int = 24, limit: int = 100, offset: int = 0, include_internal: bool = False):
        """最近 N 小时请求明细（DB 分页）。include_internal=False 时排除内部请求（client_ip 127.0.0.1/localhost/::1）。
        仅投影小字段（不含 request_body / response_body / user_agent），详情需单条懒加载。
        返回 (total, rows)。"""
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        base = exclude_hidden_inbound_paths(
            APIRequest.filter(timestamp__gte=start, timestamp__lte=end)
        )
        if not include_internal:
            internal_ips = ["127.0.0.1", "localhost", "::1"]
            base = base.filter(Q(client_ip__isnull=True) | ~Q(client_ip__in=internal_ips))
        total = await base.count()
        rows = await base.order_by("-timestamp").offset(offset).limit(limit).only(*self._RECENT_PROJECTIONS).all()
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
            query = exclude_hidden_inbound_paths(APIRequest.filter())
            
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
            query = exclude_hidden_inbound_paths(APIRequest.filter())
            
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
            
            requests = await exclude_hidden_inbound_paths(
                APIRequest.filter(
                    timestamp__gte=start_timestamp,
                    timestamp__lt=end_timestamp
                )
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
            slow_requests = await exclude_hidden_inbound_paths(
                APIRequest.filter(
                    is_slow=True,
                    timestamp__gte=date_obj,
                    timestamp__lt=next_day
                )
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
            error_requests = await exclude_hidden_inbound_paths(
                APIRequest.filter(
                    is_error=True,
                    timestamp__gte=date_obj,
                    timestamp__lt=next_day
                )
            ).limit(limit).order_by('-timestamp').all()
            return error_requests
        except Exception as e:
            print(f"获取错误请求数据失败: {e}")
            return []

    async def get_slow_requests_by_threshold(self, threshold: float, limit: int = 100) -> List[APIRequest]:
        """按阈值获取慢请求记录"""
        slow_requests = await exclude_hidden_inbound_paths(
            APIRequest.filter(is_slow=True, slow_threshold__gte=threshold)
        ).limit(limit).order_by('-slow_threshold').all()
        return slow_requests

    async def get_error_requests_by_status(self, status_code: int, limit: int = 100) -> List[APIRequest]:
        """按状态码获取错误请求记录"""
        error_requests = await exclude_hidden_inbound_paths(
            APIRequest.filter(is_error=True, status_code=status_code)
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

    # 列表查询用的投影字段：剔除 request_headers / response_headers / request_body / response_body 等 Text 大字段
    _RECENT_PROJECTIONS = (
        "id", "timestamp", "request_timestamp", "method", "url",
        "status_code", "duration",
        "payload_size", "response_size",
        "module", "is_error", "is_slow", "is_internal", "error_message",
    )

    async def get_recent_requests(self, hours: int = 24, limit: int = 100, offset: int = 0, include_internal: bool = False):
        """最近 N 小时对外请求明细（DB 分页）。include_internal=False 时排除内部请求（is_internal=False）。
        仅投影小字段（不含 request_body / response_body / headers），详情需单条懒加载。
        返回 (total, rows)。"""
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        base = OutboundAPIRequest.filter(timestamp__gte=start, timestamp__lte=end)
        if not include_internal:
            base = base.filter(is_internal=False)
        total = await base.count()
        rows = await base.order_by("-timestamp").offset(offset).limit(limit).only(*self._RECENT_PROJECTIONS).all()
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

    # 清理 MySQL 服务端指标快照（状态快照 + digest 榜单快照 + 撞库源 IP 快照，同一保留周期）
    try:
        logger.info("开始清理 MySQL 服务端指标快照...")
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
        status_deleted = await DbServerStatusSnapshot.filter(timestamp__lt=cutoff_date).delete()
        digest_deleted = await DbDigestSnapshot.filter(timestamp__lt=cutoff_date).delete()
        bruteforce_deleted = await DbBruteforceSourceSnapshot.filter(timestamp__lt=cutoff_date).delete()
        count = (status_deleted or 0) + (digest_deleted or 0) + (bruteforce_deleted or 0)
        deleted_count += count
        logger.success(
            f"MySQL 服务端指标快照清理（状态 {status_deleted or 0} 条，digest {digest_deleted or 0} 条，撞库 {bruteforce_deleted or 0} 条）"
        )
    except Exception as e:
        logger.fail("MySQL 服务端指标快照清理", "", str(e))

    # 清理 failed_operations 队列表旧记录：
    # - completed 由 FailedOperationRecovery.cleanup_completed_operations 负责
    #   （恢复循环约每10分钟一次，独立保留期），此处不重复清理，避免双口径并存
    # - failed / processing 已终结或异常残留，按统一保留周期清理
    # - pending（待重试）原则上不动，避免误删未到期的待重试任务；
    #   仅当超过保留期且重试次数已耗尽（正常流转应为 failed，此类为流转未生效的
    #   卡死残留，如保存状态时进程中断）才兜底删除，防止永久残留
    try:
        logger.info("开始清理失败操作记录表...")
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        terminal_deleted = await FailedOperation.filter(
            status__in=["failed", "processing"],
            timestamp__lt=cutoff,
        ).delete()
        stuck_pending_deleted = await FailedOperation.filter(
            status="pending",
            timestamp__lt=cutoff,
            retry_count__gte=F("max_retries"),
        ).delete()
        fo_deleted = (terminal_deleted or 0) + (stuck_pending_deleted or 0)
        deleted_count += fo_deleted
        logger.success(f"失败操作记录表清理（删除 {fo_deleted} 条）")
    except Exception as e:
        logger.fail("失败操作记录表清理", "", str(e))

    # 清理操作审计日志（monitor_audit_log）：保留期故意比业务快照长（90 天），
    # 审计需要回溯窗口；ts 列是带 TIMEZONE_OFFSET 的本地时间串，cutoff 同口径比较
    try:
        logger.info("开始清理操作审计日志...")
        import sqlite3
        from core.settings import SQLITE_DB_PATH, TIMEZONE_OFFSET
        cutoff_local = (
            datetime.now(timezone.utc) + timedelta(minutes=TIMEZONE_OFFSET) - timedelta(days=90)
        ).strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(str(SQLITE_DB_PATH), timeout=5.0)
        try:
            cur = conn.execute("DELETE FROM monitor_audit_log WHERE ts < ?", (cutoff_local,))
            audit_deleted = cur.rowcount or 0
            conn.commit()
        finally:
            conn.close()
        deleted_count += audit_deleted
        logger.success(f"操作审计日志清理（删除 {audit_deleted} 条）")
    except Exception as e:
        logger.fail("操作审计日志清理", "", str(e))

    # 说明：VACUUM 不再随每小时清理任务触发（历史上每小时 :30 触发一次，
    # WAL 库 VACUUM 持全局排他锁可达数十秒，期间本进程所有 SQLite 读写排队，
    # 表现为 failed_operations 轮询与 api_requests 点查恒定 56~63s 慢查询）。
    # VACUUM 改为独立的每日低频任务（见 tasks.py task_vacuum_sqlite），
    # 删除产生的空闲页由后续任务的 VACUUM 统一回收。

    logger.success("清理旧请求记录", f"任务完成（共删除 {deleted_count} 条记录）")


# VACUUM 最长持锁时间（秒）。超过则判定为长事务异常，主动放弃本次 VACUUM
# 并释放全局锁，避免单次 VACUUM 无限持锁拖垮整个进程的所有 SQLite 读写。
# WAL 库日常 VACUUM 通常秒级完成；120s 覆盖绝大多数膨胀场景的上限。
VACUUM_MAX_HOLD_SECONDS = 120.0


async def vacuum_sqlite_database():
    """执行 SQLite VACUUM 命令回收磁盘空间

    VACUUM 需要重写整个数据库文件，耗时可能达数分钟，必须放到线程池执行，
    否则会同步阻塞事件循环，导致本服务的所有 HTTP 请求（含静态页面）挂起。

    长事务守护：持全局写锁超过 VACUUM_MAX_HOLD_SECONDS 仍未完成时，主动放弃等待
    （Python 写锁释放，线程任务在后台自然结束，期间 SQLite 层可能短暂 busy），
    避免 VACUUM 被异常膨胀的 WAL 或磁盘拖死时长期阻塞本进程所有 SQLite 读写。

    可观测性：超时分支与后台线程自然结束时，均落日志（库/WAL 文件大小、实际持锁时长），
    便于在不登生产服务器的前提下，仅靠监控面板时间线判断「VACUUM 跑了多久、是否 WAL 膨胀」。
    """
    import asyncio
    import os
    import time
    import sqlite3
    from core.settings import SQLITE_DB_PATH

    def _fmt_size(num_bytes: int) -> str:
        mb = num_bytes / (1024 * 1024)
        return f"{mb:.1f}MB"

    def _sizes() -> str:
        """采集主库与 WAL 文件大小，供超时/收尾日志定位 WAL 膨胀"""
        main = 0
        wal = 0
        try:
            main = os.path.getsize(str(SQLITE_DB_PATH))
        except OSError:
            pass
        try:
            wal = os.path.getsize(str(SQLITE_DB_PATH) + "-wal")
        except OSError:
            pass
        return f"db={_fmt_size(main)}, wal={_fmt_size(wal)}"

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
        started_at = time.monotonic()
        # 底层线程 future 独立于 wait_for —— 绝不能把它直接传给 wait_for，否则
        # 超时会 cancel 这个 future（Python 3.12 实测：fut.cancelled=True），收尾协程
        # 便无法 await 到真实结束时刻。改用「挂起一个带超时的观察者协程」，底层 future
        # 全程不被 cancel，后台线程自然跑完后，收尾协程能收到真实结束事件。
        vacuum_future = asyncio.ensure_future(asyncio.to_thread(_vacuum))
        try:
            await asyncio.wait_for(
                asyncio.shield(vacuum_future), timeout=VACUUM_MAX_HOLD_SECONDS
            )
            logger.info(f"SQLite VACUUM 完成，耗时 {time.monotonic() - started_at:.0f}s（{_sizes()}）")
        except asyncio.TimeoutError:
            # 超时只能放弃协程等待并释放 Python 写锁，无法中止后台 VACUUM 线程 ——
            # 它会在 vacuum_future 上自然跑完。派生一个守护协程继续 await 这个原 future，
            # 等它真正结束时落一条 INFO，把「实际持锁时长」补上，与本 WARNING 拼出完整
            # 持锁区间，无需登服务器即可还原 VACUUM 真实耗时。
            async def _await_bg_vacuum_done():
                try:
                    await vacuum_future
                    logger.info(
                        f"SQLite 后台 VACUUM 线程已自然结束，"
                        f"实际持锁 {time.monotonic() - started_at:.0f}s（{_sizes()}）"
                    )
                except Exception as e:
                    logger.warning(f"SQLite 后台 VACUUM 线程异常结束: {e}（{_sizes()}）")

            asyncio.ensure_future(_await_bg_vacuum_done())
            logger.warning(
                f"SQLite VACUUM 持锁超过 {VACUUM_MAX_HOLD_SECONDS:.0f}s，"
                "已释放进程写锁放弃等待；后台 VACUUM 线程继续执行，"
                "期间写入可能出现短暂 busy，直至其自然结束"
                f"（{_sizes()}）"
            )
