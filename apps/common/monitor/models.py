from tortoise import fields
from tortoise.models import Model
from datetime import datetime, timezone
import ipaddress
from typing import Optional

from core.settings import SQLITE_FILE


def is_internal_ip(ip_str: str) -> bool:
    """判断IP地址是否为内部/本地地址

    判断依据：
    - 127.0.0.0/8 (127.0.0.0 - 127.255.255.255) - IPv4本地回环
    - ::1 - IPv6本地回环
    - ::ffff:127.0.0.0/104 - IPv4映射的IPv6地址
    """
    if not ip_str:
        return False

    try:
        # 处理 IPv4映射的IPv6地址 (如 ::ffff:127.0.0.1)
        if ip_str.startswith('::ffff:'):
            ip_str = ip_str[7:]

        ip = ipaddress.ip_address(ip_str)

        # 检查是否为本地回环地址
        if ip.is_loopback:
            return True

        return False
    except ValueError:
        # 如果不是有效的IP地址格式，检查特殊的主机名
        lower_ip = ip_str.lower()
        if lower_ip in ('localhost', 'localhost.localdomain'):
            return True
        return False


# 入站 HTTP 监控中完全跳过的路径前缀：精确路径及其下级子路径均不采集。
HIDDEN_INBOUND_PATH_PREFIXES = ("/api/mds",)


def is_hidden_inbound_path(path: Optional[str]) -> bool:
    """判断请求路径是否属于监控采集黑名单。"""
    if not path:
        return False

    for prefix in HIDDEN_INBOUND_PATH_PREFIXES:
        if path == prefix or path.startswith(f"{prefix}/"):
            return True
    return False


def is_internal_url(url: str) -> bool:
    """判断URL是否为内部/本地地址的请求

    通过解析URL获取主机名，然后判断是否为内部IP地址。

    Args:
        url: 请求的URL

    Returns:
        bool: True 表示是内部请求，False 表示外部请求
    """
    if not url:
        return False

    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        hostname = parsed.hostname

        if not hostname:
            return False

        # 检查主机名是否为localhost
        if hostname.lower() in ('localhost', 'localhost.localdomain'):
            return True

        # 如果主机名是IP地址，使用 is_internal_ip 判断
        try:
            return is_internal_ip(hostname)
        except ValueError:
            # 如果不是有效的IP地址，尝试解析域名
            return False
    except Exception:
        return False


def get_host_from_url(url: str) -> Optional[str]:
    """从URL中提取主机名（包含端口）

    Args:
        url: 请求的URL

    Returns:
        str: 主机名（包含端口），如果解析失败则返回None
    """
    if not url:
        return None

    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        hostname = parsed.hostname
        port = parsed.port

        if not hostname:
            return None

        if port:
            return f"{hostname}:{port}"
        return hostname
    except Exception:
        return None


class APIRequest(Model):
    """API 请求记录模型"""
    id = fields.IntField(primary_key=True, auto_generate=True)
    request_id = fields.CharField(max_length=36, null=True, description="请求唯一标识（UUID）")
    trace_id = fields.CharField(max_length=20, null=True, description="链路追踪ID（yyyymmdd-xxxxxxxx，17位短ID）")
    timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="请求时间")
    method = fields.CharField(max_length=10, description="HTTP 方法")
    path = fields.CharField(max_length=512, description="请求路径")
    query_params = fields.TextField(null=True, description="查询参数")
    status_code = fields.IntField(description="响应状态码")
    response_time = fields.FloatField(description="响应时间（毫秒）")
    client_ip = fields.CharField(max_length=64, null=True, description="客户端 IP")
    user_agent = fields.TextField(null=True, description="用户代理")
    payload_size = fields.IntField(null=True, description="请求体大小")
    response_size = fields.IntField(null=True, description="响应体大小")
    request_body = fields.TextField(null=True, description="请求体")
    response_body = fields.TextField(null=True, description="响应体")
    is_slow = fields.BooleanField(default=False, description="是否慢请求")
    slow_threshold = fields.FloatField(null=True, description="慢请求阈值（毫秒）")
    is_error = fields.BooleanField(default=False, description="是否错误请求")
    error_message = fields.TextField(null=True, description="错误信息")
    is_internal = fields.BooleanField(default=False, description="是否内部请求")

    class Meta:
        table = "api_requests"
        default_connection = SQLITE_FILE
        indexes = [
            ("timestamp",),
            ("path",),
            ("status_code",),
            ("response_time",),
            ("is_slow",),
            ("is_error",),
            ("is_internal",),
            ("request_id",),
            ("trace_id",),
            ("client_ip",),
            ("method",),
            ("timestamp", "status_code"),
        ]


class OutboundAPIRequest(Model):
    """对外 HTTP 请求记录模型"""
    id = fields.IntField(primary_key=True, auto_generate=True)
    trace_id = fields.CharField(max_length=20, null=True, description="链路追踪ID（yyyymmdd-xxxxxxxx，17位短ID）")
    timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="请求时间")
    request_timestamp = fields.DatetimeField(null=True, description="请求发送时间")
    method = fields.CharField(max_length=10, description="HTTP 方法")
    url = fields.TextField(description="请求 URL")
    status_code = fields.IntField(description="响应状态码")
    duration = fields.FloatField(description="响应时间（秒）")
    request_headers = fields.TextField(null=True, description="请求头")
    payload_size = fields.IntField(null=True, description="请求体大小（字节）")
    response_size = fields.IntField(null=True, description="响应体大小（字节）")
    request_body = fields.TextField(null=True, description="请求体")
    response_headers = fields.TextField(null=True, description="响应头")
    response_body = fields.TextField(null=True, description="响应体")
    error_message = fields.TextField(null=True, description="错误信息")
    module = fields.CharField(max_length=255, null=True, description="发起请求的模块")
    is_error = fields.BooleanField(default=False, description="是否错误请求")
    is_slow = fields.BooleanField(default=False, description="是否慢请求")
    is_internal = fields.BooleanField(default=False, description="是否内部请求")

    class Meta:
        table = "outbound_api_requests"
        default_connection = SQLITE_FILE
        indexes = [
            ("timestamp",),
            ("request_timestamp",),
            ("trace_id",),
            ("module",),
            ("status_code",),
            ("is_error",),
            ("is_slow",),
            ("is_internal",),
            ("method",),
            ("timestamp", "status_code"),
        ]


class SystemLog(Model):
    """系统日志模型"""
    id = fields.IntField(primary_key=True, auto_generate=True)
    trace_id = fields.CharField(max_length=20, null=True, description="链路追踪ID（yyyymmdd-xxxxxxxx，17位短ID）")
    timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="日志时间")
    level = fields.CharField(max_length=10, description="日志级别：DEBUG, INFO, WARNING, ERROR, CRITICAL")
    module = fields.CharField(max_length=255, description="模块名称")
    function = fields.CharField(max_length=255, description="函数名称")
    line_number = fields.IntField(description="行号")
    message = fields.TextField(description="日志消息")
    details = fields.TextField(null=True, description="详细信息")
    stack_trace = fields.TextField(null=True, description="堆栈跟踪")
    process_id = fields.IntField(null=True, description="进程ID")
    thread_id = fields.IntField(null=True, description="线程ID")
    thread_name = fields.CharField(max_length=255, null=True, description="线程名称")

    class Meta:
        table = "system_logs"
        default_connection = SQLITE_FILE
        indexes = [
            ("timestamp",),
            ("trace_id",),
            ("level",),
            ("module",),
            ("function",),
            ("timestamp", "level"),
        ]


class BinlogPosition(Model):
    """Binlog 位置记录模型"""
    
    id = fields.IntField(primary_key=True, auto_generate=True)
    server_id = fields.CharField(max_length=255, description="MySQL 服务器标识")
    log_file = fields.CharField(max_length=255, description="Binlog 文件名")
    log_pos = fields.BigIntField(description="Binlog 位置")
    created_at = fields.DatetimeField(auto_now_add=True, description="创建时间")
    updated_at = fields.DatetimeField(auto_now=True, description="更新时间")
    
    class Meta:
        table = "binlog_positions"
        default_connection = SQLITE_FILE
        indexes = [
            ("server_id",),
        ]


class ProcessedEvent(Model):
    """已处理的事件记录模型（用于去重）"""
    
    id = fields.IntField(primary_key=True, auto_generate=True)
    event_id = fields.CharField(max_length=512, unique=True, description="事件唯一标识")
    log_file = fields.CharField(max_length=255, description="Binlog 文件名")
    log_pos = fields.BigIntField(description="Binlog 位置")
    event_type = fields.CharField(max_length=100, description="事件类型")
    table_name = fields.CharField(max_length=255, description="表名")
    database_name = fields.CharField(max_length=255, description="数据库名")
    processed_at = fields.DatetimeField(auto_now_add=True, description="处理时间")
    
    class Meta:
        table = "processed_events"
        default_connection = SQLITE_FILE
        indexes = [
            ("event_id",),
            ("log_file", "log_pos"),
            ("processed_at",),
        ]


class FailedOperation(Model):
    """失败的数据库操作持久化模型"""
    
    # 基础信息
    id = fields.IntField(primary_key=True, auto_generate=True)
    operation_id = fields.CharField(max_length=64, unique=True, description="操作唯一ID (UUID)")
    timestamp = fields.DatetimeField(index=True, description="失败时间")
    
    # 操作信息
    db_name = fields.CharField(max_length=100, index=True, description="数据库名称")
    function_name = fields.CharField(max_length=255, index=True, description="调用的函数名")
    args_json = fields.TextField(description="位置参数 JSON")
    kwargs_json = fields.TextField(description="关键字参数 JSON")
    
    # 错误信息
    error_message = fields.TextField(description="错误信息")
    error_type = fields.CharField(max_length=255, description="错误类型")
    
    # 状态管理
    status = fields.CharField(max_length=50, default="pending", index=True,
                           choices=["pending", "processing", "completed", "failed"])
    retry_count = fields.IntField(default=0, description="已重试次数")
    max_retries = fields.IntField(default=10, description="最大重试次数")
    last_retry_time = fields.DatetimeField(null=True, description="最后重试时间")
    next_retry_time = fields.DatetimeField(null=True, index=True, description="下次重试时间")
    
    # 扩展信息
    event_type = fields.CharField(max_length=100, null=True, description="关联的事件类型 (如 PL_STATUS_A2E)")
    event_data = fields.TextField(null=True, description="事件数据 (如适用)")
    metadata = fields.TextField(null=True, description="元数据 JSON")

    class Meta:
        table = "failed_operations"
        default_connection = SQLITE_FILE
        indexes = [
            ("timestamp",),
            ("db_name", "status"),
            ("next_retry_time", "status"),
            ("event_type",),
        ]


class DbServerStatusSnapshot(Model):
    """MySQL 实例级服务端指标快照（SHOW GLOBAL STATUS / INNODB_METRICS 差分）。

    口径要点：
    - 累计计数器（connections_total 等）只用于审计与重启识别，速率/增量必须看 delta 列；
    - aborted_connect_ratio 仅在窗口新连接数达到最小分母时才有值，否则为 None（样本不足）；
    - 采集目标是 MYAPS_MAIN_DB 所在实例；共享实例上该快照全实例仅一份，不按账套拆分。
    """

    id = fields.IntField(primary_key=True, auto_generate=True)
    timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="采样时间(UTC)")

    # 实例身份与配置基线
    instance_host = fields.CharField(max_length=255, null=True, description="@@hostname")
    instance_port = fields.IntField(null=True, description="@@port")
    db_version = fields.CharField(max_length=64, null=True, description="VERSION()")
    uptime_seconds = fields.BigIntField(null=True, description="Uptime 累计秒数")
    managed_schemas = fields.TextField(null=True, description="本应用纳管账套列表(逗号分隔)")

    # 瞬时连接/线程
    threads_connected = fields.IntField(null=True)
    threads_running = fields.IntField(null=True)
    max_used_connections = fields.IntField(null=True)
    max_connections = fields.IntField(null=True)

    # 累计计数器原值（实例启动以来；禁止直接用于告警比率）
    connections_total = fields.BigIntField(null=True)
    aborted_connects_total = fields.BigIntField(null=True)
    aborted_clients_total = fields.BigIntField(null=True)
    questions_total = fields.BigIntField(null=True)
    slow_queries_total = fields.BigIntField(null=True)

    # 与上一采样周期的窗口差分（首条样本或实例重启后基线重建时为 None）
    interval_seconds = fields.FloatField(null=True, description="与上一样本的实际间隔(秒)")
    connections_delta = fields.IntField(null=True, description="窗口内新建连接数")
    aborted_connects_delta = fields.IntField(null=True, description="窗口内中止连接尝试增量")
    aborted_clients_delta = fields.IntField(null=True, description="窗口内异常断开客户端增量")
    aborted_connect_ratio = fields.FloatField(null=True, description="窗口 Aborted_connects/Connections；样本不足为 null")
    ratio_sample_eligible = fields.BooleanField(null=True, description="窗口新连接数是否达到最小分母")

    # 滚动窗口差分（最近 N 轮累计计数器差分，长连接池下样本量天然充足）
    # 解决单轮 60s 窗口在低新建连接场景下 n=2~5 导致 1/3=33%、3/3=96% 伪比率问题
    roll_window_seconds = fields.FloatField(null=True, description="滚动窗口实际跨度(秒)")
    roll_connections_delta = fields.IntField(null=True, description="滚动窗口内新建连接数")
    roll_aborted_connects_delta = fields.IntField(null=True, description="滚动窗口内中止连接尝试增量")
    roll_aborted_connect_ratio = fields.FloatField(null=True, description="滚动窗口 Aborted_connects/Connections；样本不足为 null")
    roll_sample_eligible = fields.BooleanField(null=True, description="滚动窗口新连接数是否达到最小分母")

    # TCP 层探针噪声剔除：Connection_errors_peer_address 记录「TCP 握手阶段未获取到对端地址」
    # 的连接（典型为 SLB 健康检查探针半握手即 RST），这类连接同时计入 Aborted_connects 与
    # Connections。计算中止率时分子分母同步扣除该增量，探针噪声不再触发告警；
    # 完成三次握手的真异常（认证失败、协议错误等）不进该计数器，仍正常计率告警
    peer_address_errors_total = fields.BigIntField(null=True, description="Connection_errors_peer_address 累计值")
    peer_address_errors_delta = fields.BigIntField(null=True, description="单轮窗口 TCP 层中止连接增量")
    roll_peer_address_errors_delta = fields.BigIntField(null=True, description="滚动窗口 TCP 层中止连接增量")
    questions_delta = fields.BigIntField(null=True)
    questions_rate = fields.FloatField(null=True, description="窗口 Questions/s")
    slow_queries_delta = fields.BigIntField(null=True)
    deadlocks_delta = fields.BigIntField(null=True, description="INNODB_METRICS lock_deadlocks 增量")
    lock_timeouts_delta = fields.BigIntField(null=True)
    row_lock_waits_delta = fields.BigIntField(null=True)
    buffer_pool_wait_free_delta = fields.BigIntField(null=True)

    # 瞬时 InnoDB / 配置基线
    data_pending_fsyncs = fields.IntField(null=True)
    redo_pending_fsyncs = fields.IntField(null=True)
    redo_pending_writes = fields.IntField(null=True)
    buffer_pool_size_bytes = fields.BigIntField(null=True)
    buffer_pool_pages_total = fields.IntField(null=True)
    long_query_time = fields.FloatField(null=True)

    # 采集状态
    digest_collected = fields.BooleanField(default=False, description="本轮是否同时采集了 digest 榜单")
    collect_error = fields.TextField(null=True, description="采集过程中的降级/错误信息")

    class Meta:
        table = "db_server_status_snapshots"
        default_connection = SQLITE_FILE
        indexes = [
            ("timestamp",),
        ]


class DbDigestSnapshot(Model):
    """performance_schema digest 模板快照（全来源 Top-N，按采样周期追加）。

    与应用 hook 的 SQL 监控互补：本表来自 MySQL 服务端，覆盖事件调度器、
    DBA 工具、外部客户端等所有来源；schema_name 为语句默认库（可能为 NULL）。
    """

    id = fields.IntField(primary_key=True, auto_generate=True)
    timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="采样时间(UTC)")
    snapshot_id = fields.IntField(null=True, index=True, description="关联的 db_server_status_snapshots.id")

    schema_name = fields.CharField(max_length=128, null=True, description="SCHEMA_NAME（语句默认库）")
    managed = fields.BooleanField(default=False, description="schema 是否属于 MYAPS_DB_SET 纳管账套")
    digest = fields.CharField(max_length=64, description="DIGEST 哈希")
    digest_text = fields.TextField(null=True, description="归一化 SQL 模板（可能超长）")

    count_star = fields.BigIntField(null=True, description="累计执行次数 COUNT_STAR")
    avg_timer_ms = fields.FloatField(null=True, description="平均耗时(ms)")
    max_timer_ms = fields.FloatField(null=True, description="最大耗时(ms)")
    sum_timer_ms = fields.FloatField(null=True, description="累计耗时(ms)")

    first_seen = fields.DatetimeField(null=True, description="FIRST_SEEN（MySQL 服务器时区）")
    last_seen = fields.DatetimeField(null=True, description="LAST_SEEN（MySQL 服务器时区）")
    last_seen_age_hours = fields.FloatField(null=True, description="距采样时 LAST_SEEN 的小时数（SQL 内 TIMESTAMPDIFF 计算，避免时区偏差）")

    rows_examined = fields.BigIntField(null=True)
    rows_sent = fields.BigIntField(null=True)
    no_index_used = fields.BigIntField(null=True)

    rank_avg = fields.IntField(null=True, description="本轮 AVG_TIMER_WAIT 榜单名次（从 1 开始）")
    rank_sum = fields.IntField(null=True, description="本轮 SUM_TIMER_WAIT 榜单名次（从 1 开始）")

    class Meta:
        table = "db_digest_snapshots"
        default_connection = SQLITE_FILE
        indexes = [
            ("timestamp",),
            ("schema_name",),
            ("digest",),
            ("last_seen",),
        ]


class DbBruteforceSourceSnapshot(Model):
    """公网撞库扫描源 IP 快照（performance_schema.host_cache，按来源 IP 聚合认证失败）。

    背景：MySQL 端口经 EIP 直接暴露公网时，互联网扫描器完成 TCP 握手后发送 MySQL
    协议包以 root/弱口令撞库，认证失败计入 Aborted_connects（不进 TCP 层的
    Connection_errors_peer_address），是中止连接率中探针噪声之外的第二构成。
    本表按采集轮次落 host_cache 中 COUNT_AUTHENTICATION_ERRORS > 0 的来源 Top-N。
    """

    id = fields.IntField(primary_key=True, auto_generate=True)
    timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="采样时间(UTC)")
    snapshot_id = fields.IntField(null=True, index=True, description="关联的 db_server_status_snapshots.id")

    host = fields.CharField(max_length=255, description="来源 IP 或主机名（host_cache.HOST）")
    auth_errors = fields.BigIntField(null=True, description="COUNT_AUTHENTICATION_ERRORS 累计值")
    auth_errors_delta = fields.BigIntField(null=True, description="与上轮采集的认证失败差分；新进入榜单的来源为 None")
    handshake_errors = fields.BigIntField(null=True, description="COUNT_HANDSHAKE_ERRORS 累计值")
    connect_errors = fields.BigIntField(null=True, description="SUM_CONNECT_ERRORS 累计值")
    first_seen = fields.DatetimeField(null=True, description="FIRST_ERROR_SEEN（MySQL 服务器时区）")
    last_seen = fields.DatetimeField(null=True, description="LAST_ERROR_SEEN（MySQL 服务器时区）")
    last_seen_age_hours = fields.FloatField(null=True, description="距采样时 LAST_ERROR_SEEN 的小时数（SQL 内 TIMESTAMPDIFF 计算，避免时区偏差）")

    class Meta:
        table = "db_bruteforce_source_snapshots"
        default_connection = SQLITE_FILE
        indexes = [
            ("timestamp",),
            ("host",),
            ("snapshot_id",),
        ]


# class APILog(Model):
#     """API 相关日志模型"""
#     id = fields.IntField(primary_key=True, auto_generate=True)
#     timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="日志时间")
#     level = fields.CharField(max_length=10, description="日志级别：DEBUG, INFO, WARNING, ERROR, CRITICAL")
#     api_request = fields.ForeignKeyField("monitor_models.APIRequest", null=True, description="关联的内部API请求")
#     outbound_api_request = fields.ForeignKeyField("monitor_models.OutboundAPIRequest", null=True, description="关联的对外API请求")
#     message = fields.TextField(description="日志消息")
#     details = fields.TextField(null=True, description="详细信息")
#     stack_trace = fields.TextField(null=True, description="堆栈跟踪")
#
#     class Meta:
#         table = "api_logs"
#         default_connection = SQLITE_FILE
#         indexes = [
#             ("timestamp",),
#             ("level",),
#             ("api_request",),
#             ("outbound_api_request",),
#         ]


# class PerformanceLog(Model):
#     """性能日志模型"""
#     id = fields.IntField(primary_key=True, auto_generate=True)
#     timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="日志时间")
#     operation = fields.CharField(max_length=255, description="操作名称")
#     duration = fields.FloatField(description="执行时间（毫秒）")
#     module = fields.CharField(max_length=255, description="模块名称")
#     function = fields.CharField(max_length=255, description="函数名称")
#     details = fields.TextField(null=True, description="详细信息")
#     is_slow = fields.BooleanField(default=False, description="是否慢操作")
#     slow_threshold = fields.FloatField(null=True, description="慢操作阈值（毫秒）")
#
#     class Meta:
#         table = "performance_logs"
#         default_connection = SQLITE_FILE
#         indexes = [
#             ("timestamp",),
#             ("operation",),
#             ("duration",),
#             ("module",),
#             ("is_slow",),
#         ]


# class SecurityLog(Model):
#     """安全日志模型"""
#     id = fields.IntField(primary_key=True, auto_generate=True)
#     timestamp = fields.DatetimeField(default=lambda: datetime.now(timezone.utc), description="日志时间")
#     event_type = fields.CharField(max_length=50, description="事件类型：登录、登出、权限变更等")
#     user = fields.CharField(max_length=255, null=True, description="用户标识")
#     ip_address = fields.CharField(max_length=64, null=True, description="IP地址")
#     action = fields.TextField(description="操作描述")
#     status = fields.CharField(max_length=20, description="状态：成功、失败")
#     details = fields.TextField(null=True, description="详细信息")
#
#     class Meta:
#         table = "security_logs"
#         default_connection = SQLITE_FILE
#         indexes = [
#             ("timestamp",),
#             ("event_type",),
#             ("user",),
#             ("ip_address",),
#             ("status",),
#         ]