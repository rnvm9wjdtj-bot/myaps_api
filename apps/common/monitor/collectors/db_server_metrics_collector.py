"""
MySQL 实例级服务端指标采集器（只读）

与 db_collector.py 的应用侧连接池/探测视角互补，本模块通过现有 Tortoise 业务连接
对 MYAPS_MAIN_DB 所在 MySQL 实例执行只读的 SHOW / SELECT 系统视图查询：

- SHOW GLOBAL STATUS 两次采样差分：Aborted 窗口增量比、Questions 速率、死锁/锁等待增量等；
- information_schema.INNODB_METRICS：MySQL 8.0 上 SHOW STATUS 缺失的 deadlocks 等计数器回退；
- performance_schema.events_statements_summary_by_digest：全来源慢 SQL 模板 Top-N（含近因时间）。

安全约束：
- 仅执行 SHOW / SELECT，不写业务库、不执行 DDL / KILL；
- 累计计数器只落原值与差分，禁止直接用累计比率告警（129 天累计值会长期污染口径）；
- 采集异常只降级记录，不影响主服务与数据库健康检查循环。

持久化：监控独立 SQLite（apps.common.monitor.models 的两张快照表）。
"""

import asyncio
import contextlib
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from globalobjects import logger as log_config
from globalobjects.db_manager import get_db_managers
from core.settings import MYAPS_MAIN_DB, MYAPS_DBSET_LIST
from ..models import DbServerStatusSnapshot, DbDigestSnapshot, DbBruteforceSourceSnapshot

logger = log_config.get_logger(__name__)


# ============================ 配置（环境变量可调） ============================

def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


# ============================ 纯函数：类型转换与差分（便于单测） ============================

def _to_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _counter_delta(current: Optional[int], previous: Optional[int]) -> Optional[int]:
    """累计计数器窗口增量；基线缺失或计数器回退（实例重启/FLUSH）时返回 None。"""
    if current is None or previous is None:
        return None
    delta = current - previous
    return delta if delta >= 0 else None


def compute_status_deltas(
    cur: Dict[str, Optional[int]],
    prev: Optional[Dict[str, Optional[int]]],
    interval_seconds: Optional[float],
    min_connection_sample: int,
) -> Dict[str, Any]:
    """根据两轮归一化计数器计算窗口差分与派生比率。

    返回字段与 DbServerStatusSnapshot 的 delta/rate 列对齐。
    """
    if not prev or not interval_seconds or interval_seconds <= 0:
        return {
            "interval_seconds": interval_seconds,
            "connections_delta": None,
            "aborted_connects_delta": None,
            "aborted_clients_delta": None,
            "peer_address_errors_delta": None,
            "aborted_connect_ratio": None,
            "ratio_sample_eligible": None,
            "questions_delta": None,
            "questions_rate": None,
            "slow_queries_delta": None,
            "deadlocks_delta": None,
            "lock_timeouts_delta": None,
            "row_lock_waits_delta": None,
            "buffer_pool_wait_free_delta": None,
        }

    connections_delta = _counter_delta(cur.get("connections"), prev.get("connections"))
    aborted_connects_delta = _counter_delta(cur.get("aborted_connects"), prev.get("aborted_connects"))
    aborted_clients_delta = _counter_delta(cur.get("aborted_clients"), prev.get("aborted_clients"))
    # TCP 层中止连接增量（Connection_errors_peer_address）：TCP 握手阶段未获取到对端地址
    # 即断开的连接，典型为 SLB/健康检查探针半握手 RST；该类连接同时计入
    # Aborted_connects 与 Connections，中止率计算时分子分母同步扣除
    peer_address_errors_delta = _counter_delta(cur.get("peer_address_errors"), prev.get("peer_address_errors"))
    questions_delta = _counter_delta(cur.get("questions"), prev.get("questions"))
    slow_queries_delta = _counter_delta(cur.get("slow_queries"), prev.get("slow_queries"))
    deadlocks_delta = _counter_delta(cur.get("deadlocks"), prev.get("deadlocks"))
    lock_timeouts_delta = _counter_delta(cur.get("lock_timeouts"), prev.get("lock_timeouts"))
    row_lock_waits_delta = _counter_delta(cur.get("row_lock_waits"), prev.get("row_lock_waits"))
    wait_free_delta = _counter_delta(cur.get("wait_free"), prev.get("wait_free"))

    # 最小分母闸门：长连接池常态下窗口新连接可能为 0，此时比率不具统计意义，
    # 不得输出 0% 或累计 5.74% 之类的误导性结论。
    eligible = connections_delta is not None and connections_delta >= min_connection_sample
    ratio = None
    if eligible and aborted_connects_delta is not None and connections_delta:
        ratio = round(aborted_connects_delta / connections_delta, 6)

    questions_rate = None
    if questions_delta is not None and interval_seconds:
        questions_rate = round(questions_delta / interval_seconds, 3)

    return {
        "interval_seconds": round(interval_seconds, 3),
        "connections_delta": connections_delta,
        "aborted_connects_delta": aborted_connects_delta,
        "aborted_clients_delta": aborted_clients_delta,
        "peer_address_errors_delta": peer_address_errors_delta,
        "aborted_connect_ratio": ratio,
        "ratio_sample_eligible": eligible,
        "questions_delta": questions_delta,
        "questions_rate": questions_rate,
        "slow_queries_delta": slow_queries_delta,
        "deadlocks_delta": deadlocks_delta,
        "lock_timeouts_delta": lock_timeouts_delta,
        "row_lock_waits_delta": row_lock_waits_delta,
        "buffer_pool_wait_free_delta": wait_free_delta,
    }


def compute_roll_window_deltas(
    history: list,
    min_connection_sample: int,
) -> Dict[str, Any]:
    """基于环形缓冲（最近 N 轮累计计数器快照）计算滚动窗口差分与比率。

    history: 按时间升序的 (mono_ts, connections, aborted_connects, peer_address_errors) 元组列表，
             仅保留「当前累计值」字段（差分在调用方通过首尾相减完成）。
             兼容旧 3 元组（无 peer_address_errors 时按 None 处理，差分输出 None）。
    语义：当前累计值 - 最早一条历史累计值 = 整个滚动窗口内的增量。
    """
    if not history or len(history) < 2:
        return {
            "roll_window_seconds": None,
            "roll_connections_delta": None,
            "roll_aborted_connects_delta": None,
            "roll_peer_address_errors_delta": None,
            "roll_aborted_connect_ratio": None,
            "roll_sample_eligible": None,
        }

    (start_ts, start_conn, start_aborted) = history[0][0], history[0][1], history[0][2]
    (end_ts, end_conn, end_aborted) = history[-1][0], history[-1][1], history[-1][2]
    # 兼容旧 3 元组：无 peer_address_errors 时差分为 None，前端回退原口径
    start_peer = history[0][3] if len(history[0]) > 3 else None
    end_peer = history[-1][3] if len(history[-1]) > 3 else None

    window_seconds = (end_ts - start_ts) if end_ts > start_ts else None
    conn_delta = _counter_delta(end_conn, start_conn)
    aborted_delta = _counter_delta(end_aborted, start_aborted)
    peer_delta = _counter_delta(end_peer, start_peer)

    eligible = conn_delta is not None and conn_delta >= min_connection_sample
    roll_ratio = None
    if eligible and aborted_delta is not None and conn_delta:
        roll_ratio = round(aborted_delta / conn_delta, 6)

    return {
        "roll_window_seconds": round(window_seconds, 3) if window_seconds else None,
        "roll_connections_delta": conn_delta,
        "roll_aborted_connects_delta": aborted_delta,
        "roll_peer_address_errors_delta": peer_delta,
        "roll_aborted_connect_ratio": roll_ratio,
        "roll_sample_eligible": eligible,
    }


def _parse_db_datetime(value: Any) -> Optional[datetime]:
    """把驱动返回的 DATETIME/TIMESTAMP（datetime 或字符串）转为带 UTC 标记的 datetime。

    MySQL 返回的是服务器本地时区的朴素时间；这里仅做原样持久化，不做时区换算，
    近因小时数优先使用 SQL 内 TIMESTAMPDIFF 的结果。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        with contextlib.suppress(ValueError):
            return datetime.strptime(text, fmt)
    with contextlib.suppress(ValueError):
        return datetime.fromisoformat(text)
    return None


def _iso_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# ============================ 采集器 ============================

# INNODB_METRICS 中需要回退采集的累计计数器（MySQL 8.0.25 的 SHOW GLOBAL STATUS 缺其中一部分）
_INNODB_METRIC_NAMES = (
    "lock_deadlocks",
    "lock_timeouts",
    "lock_row_lock_waits",
    "buffer_pool_wait_free",
)


def _is_process_priv_error(exc: Exception) -> bool:
    """识别 MySQL 1227 PROCESS 权限缺失错误。

    该错误是环境性配置问题（DBA 未授全局 PROCESS 权限），而非采集代码缺陷，
    反复打 ERROR 只会刷屏且无法通过代码修复，因此单独识别做静默降级。

    MySQL 1227 错误是 PROCESS 权限专属错误码，只要同时出现错误码 1227
    与 PROCESS 关键字即可判定，不依赖完整英文文案模板。
    """
    text = str(exc)
    return "1227" in text and "PROCESS" in text.upper()

# digest 榜单查询的时间列（5.7.9+ / 8.0 支持；失败时自动降级为不含时间列的版本）
_DIGEST_COLUMNS_WITH_TIME = """
            SCHEMA_NAME AS schema_name,
            DIGEST AS digest,
            DIGEST_TEXT AS digest_text,
            COUNT_STAR AS count_star,
            AVG_TIMER_WAIT AS avg_timer_wait,
            MAX_TIMER_WAIT AS max_timer_wait,
            SUM_TIMER_WAIT AS sum_timer_wait,
            FIRST_SEEN AS first_seen,
            LAST_SEEN AS last_seen,
            TIMESTAMPDIFF(SECOND, LAST_SEEN, NOW()) AS last_seen_age_seconds,
            IFNULL(SUM_ROWS_EXAMINED, 0) AS rows_examined,
            IFNULL(SUM_ROWS_SENT, 0) AS rows_sent,
            IFNULL(SUM_NO_INDEX_USED, 0) AS no_index_used
"""

_DIGEST_COLUMNS_LEGACY = """
            SCHEMA_NAME AS schema_name,
            DIGEST AS digest,
            DIGEST_TEXT AS digest_text,
            COUNT_STAR AS count_star,
            AVG_TIMER_WAIT AS avg_timer_wait,
            MAX_TIMER_WAIT AS max_timer_wait,
            SUM_TIMER_WAIT AS sum_timer_wait,
            NULL AS first_seen,
            NULL AS last_seen,
            NULL AS last_seen_age_seconds,
            IFNULL(SUM_ROWS_EXAMINED, 0) AS rows_examined,
            IFNULL(SUM_ROWS_SENT, 0) AS rows_sent,
            IFNULL(SUM_NO_INDEX_USED, 0) AS no_index_used
"""


class DbServerMetricsCollector:
    """MySQL 实例级服务端指标采集 + SQLite 快照 + 后台周期循环。"""

    def __init__(self):
        self.enabled = _env_bool("DB_SERVER_METRICS_ENABLED", True)
        self.interval = max(15, _env_int("DB_SERVER_METRICS_INTERVAL", 60))
        self.digest_interval = max(60, _env_int("DB_DIGEST_INTERVAL", 300))
        # 撞库扫描源 IP 榜：host_cache 按来源 IP 聚合认证失败，低频采集（独立于 digest 间隔）
        self.bruteforce_interval = max(60, _env_int("DB_BRUTEFORCE_INTERVAL", 300))
        self.bruteforce_top = max(5, min(50, _env_int("DB_BRUTEFORCE_TOP", 10)))
        self.digest_top = max(5, min(100, _env_int("DB_DIGEST_TOP", 20)))
        self.digest_min_count = max(1, _env_int("DB_DIGEST_MIN_COUNT", 1))
        self.min_connection_sample = max(1, _env_int("DB_ABORTED_MIN_CONNECTIONS", 20))
        # 滚动窗口轮数：默认 10 轮（按 60s 采样 ≈ 10 分钟），
        # 长连接池低新建连接场景下单轮 n=2~5，10 轮累计 n≈20 才具备统计意义
        self.roll_window_rounds = max(2, _env_int("DB_ABORTED_ROUND_ROUNDS", 10))
        self.collect_timeout = max(10, _env_int("DB_SERVER_METRICS_TIMEOUT", 30))

        self._prev_counters: Optional[Dict[str, Optional[int]]] = None
        self._prev_ts: Optional[float] = None
        # 环形缓冲：保留最近 N 轮 (mono_ts, connections_total, aborted_connects_total)
        # 用于滚动窗口差分；实例重启时整体清空，与单轮基线重建同语义
        self._roll_history: list = []
        self._last_digest_ts: float = 0.0
        # 撞库扫描源 IP 榜：低频采集时间戳 + 上轮 auth_errors 基线（差分用）
        # 首次启动时必须显式初始化，否则首轮 collect_once 走到撞库分支会 AttributeError 被吞
        self._last_bruteforce_ts: float = 0.0
        self._prev_bruteforce: Dict[str, int] = {}
        self._running = False
        self._task: Optional[asyncio.Task] = None

        # 1227 PROCESS 权限缺失的静默标志：首次命中记一次 WARNING 后不再刷屏。
        # SHOW GLOBAL STATUS 命中时不落快照（前端无本轮数据，也无 collect_error 标注）；
        # 仅 digest 榜单命中时在快照 collect_error 字段标注"缺少 PROCESS 权限"供前端识别。
        self._process_priv_warned: bool = False

        self.managed_schemas = frozenset(s.strip() for s in MYAPS_DBSET_LIST if s and s.strip())

        # 实例静态元数据缓存（不落库）：@@version_compile_os / @@version_compile_machine
        # 纯 MySQL 协议能拿到的宿主机编译目标 OS 与架构，值在实例生命周期内不变。
        # 不进时序快照表（避免每 60s 冗余同一值），仅在 API 响应时附带给前端徽章渲染。
        self._host_meta: Dict[str, Optional[str]] = {
            "version_compile_os": None,
            "version_compile_machine": None,
        }

    # ---------- 连接 ----------

    def _get_manager(self):
        """选择主账套的 DbManager（实例级查询只需一个连接；共享实例不重复采集）。"""
        managers = get_db_managers()
        if MYAPS_MAIN_DB and MYAPS_MAIN_DB in managers:
            return managers[MYAPS_MAIN_DB]
        if managers:
            return next(iter(managers.values()))
        return None

    async def _native_query(self, manager, sql: str, params: Optional[list] = None) -> List[Dict[str, Any]]:
        # DbManager._execute_native_sql 返回 (count, rows)，rows 的 key 已转小写
        _count, rows = await manager._execute_native_sql(sql, params or [])
        return rows or []

    # ---------- 各来源采集 ----------

    async def _fetch_global_status(self, manager) -> Dict[str, str]:
        rows = await self._native_query(manager, "SHOW GLOBAL STATUS")
        status: Dict[str, str] = {}
        for row in rows:
            name = row.get("variable_name")
            if name:
                status[str(name).lower()] = row.get("value")
        return status

    async def _fetch_variables(self, manager) -> Dict[str, Any]:
        # 注意：Uptime 不是系统变量（无 @@Uptime），它从 SHOW GLOBAL STATUS 的 Uptime 取值
        # version_compile_os / version_compile_machine 用于徽章展示 MySQL 宿主机编译目标 OS 与架构
        # （这是纯 MySQL 协议能拿到的宿主机信息，真实 CPU 核数/内存/开机时间需另开通道）
        sql = (
            "SELECT VERSION() AS db_version, @@hostname AS instance_host, @@port AS instance_port, "
            "@@version_compile_os AS version_compile_os, @@version_compile_machine AS version_compile_machine, "
            "@@innodb_buffer_pool_size AS bp_size, @@innodb_page_size AS page_size, "
            "@@max_connections AS max_connections, @@long_query_time AS long_query_time"
        )
        rows = await self._native_query(manager, sql)
        return rows[0] if rows else {}

    async def _fetch_innodb_metrics(self, manager) -> Dict[str, Optional[int]]:
        placeholders = ",".join(["%s"] * len(_INNODB_METRIC_NAMES))
        sql = (
            "SELECT NAME AS metric_name, COUNT AS metric_value "
            "FROM information_schema.INNODB_METRICS "
            f"WHERE NAME IN ({placeholders})"
        )
        rows = await self._native_query(manager, sql, list(_INNODB_METRIC_NAMES))
        result: Dict[str, Optional[int]] = {name: None for name in _INNODB_METRIC_NAMES}
        for row in rows:
            name = row.get("metric_name")
            if name in result:
                result[name] = _to_int(row.get("metric_value"))
        return result

    async def _fetch_digest_rank(self, manager, order_by: str, with_time: bool) -> List[Dict[str, Any]]:
        columns = _DIGEST_COLUMNS_WITH_TIME if with_time else _DIGEST_COLUMNS_LEGACY
        sql = (
            "SELECT * FROM ("
            f"SELECT {columns} "
            "FROM performance_schema.events_statements_summary_by_digest "
            "WHERE DIGEST IS NOT NULL AND DIGEST_TEXT IS NOT NULL AND COUNT_STAR >= %s"
            f") d ORDER BY {order_by} DESC LIMIT %s"
        )
        return await self._native_query(manager, sql, [self.digest_min_count, self.digest_top])

    async def _fetch_digests(self, manager) -> List[Dict[str, Any]]:
        """两个视角（平均耗时 / 累计耗时）各取 Top-N，按 digest 合并并标注名次。"""
        try:
            avg_rows = await self._fetch_digest_rank(manager, "avg_timer_wait", True)
            sum_rows = await self._fetch_digest_rank(manager, "sum_timer_wait", True)
        except Exception as exc:  # 老版本或缺时间列时降级
            logger.warning(f"digest 近因列查询失败，降级为不含 FIRST/LAST_SEEN 的查询: {exc}")
            avg_rows = await self._fetch_digest_rank(manager, "avg_timer_wait", False)
            sum_rows = await self._fetch_digest_rank(manager, "sum_timer_wait", False)

        merged: Dict[str, Dict[str, Any]] = {}
        for rank, row in enumerate(avg_rows, start=1):
            digest = row.get("digest")
            if not digest:
                continue
            item = merged.setdefault(digest, {"row": row, "rank_avg": None, "rank_sum": None})
            item["rank_avg"] = rank
            # 平均榜优先保留该行（avg 字段更贴近慢 SQL 告警诉求）
            item["row"] = row
        for rank, row in enumerate(sum_rows, start=1):
            digest = row.get("digest")
            if not digest:
                continue
            item = merged.setdefault(digest, {"row": row, "rank_avg": None, "rank_sum": None})
            item["rank_sum"] = rank

        return list(merged.values())

    async def _fetch_bruteforce(self, manager) -> List[Dict[str, Any]]:
        """host_cache 中存在认证失败记录的来源 Top-N（按累计认证失败降序）。

        host_cache 行为 MySQL 实例启动以来的按来源 IP 聚合累计，实例重启/TRUNCATE 后清零，
        host_cache_size 满后按 LRU 驱逐；差分基线在采集器内存中维护并做负增量钳制。
        """
        sql = (
            "SELECT HOST AS host, SUM_CONNECT_ERRORS AS connect_errors, "
            "COUNT_AUTHENTICATION_ERRORS AS auth_errors, COUNT_HANDSHAKE_ERRORS AS handshake_errors, "
            "FIRST_ERROR_SEEN AS first_seen, LAST_ERROR_SEEN AS last_seen, "
            "TIMESTAMPDIFF(SECOND, LAST_ERROR_SEEN, NOW()) AS last_seen_age_seconds "
            "FROM performance_schema.host_cache "
            "WHERE COUNT_AUTHENTICATION_ERRORS > 0 "
            "ORDER BY COUNT_AUTHENTICATION_ERRORS DESC LIMIT %s"
        )
        return await self._native_query(manager, sql, [self.bruteforce_top])

    # ---------- 主采集流程 ----------

    async def collect_once(self, force_digest: bool = False) -> Optional[DbServerStatusSnapshot]:
        """执行一轮采集并落快照；任何来源失败都降级，不抛出到调用循环之外。"""
        manager = self._get_manager()
        if manager is None:
            logger.debug("MySQL 服务端指标采集跳过：无可用数据库管理器")
            return None

        errors: List[str] = []
        now_mono = time.monotonic()
        sample_dt = datetime.now(timezone.utc)

        # 1) SHOW GLOBAL STATUS（核心来源）
        #    - 1227 PROCESS 权限缺失：环境配置问题，静默降级为本轮全 None，
        #      不落空快照也不推进基线，避免差分口径污染；首次命中只记一次 WARNING。
        #    - 其他异常：保持原逻辑（本轮不落快照），但打 ERROR 便于发现真实故障。
        try:
            status: Dict[str, str] = await asyncio.wait_for(self._fetch_global_status(manager), timeout=self.collect_timeout)
        except Exception as exc:
            if _is_process_priv_error(exc):
                if not self._process_priv_warned:
                    self._process_priv_warned = True
                    logger.warning(
                        "MySQL 服务端指标采集：当前账号缺少全局 PROCESS 权限（1227），"
                        "SHOW GLOBAL STATUS / performance_schema 等系统查询将静默降级。"
                        "如需启用，请 DBA 执行 GRANT PROCESS ON *.* TO '<账号>'@'<主机段>'。"
                        f"原始错误: {exc}"
                    )
                return None
            logger.fail("MySQL 服务端指标采集", "SHOW GLOBAL STATUS", str(exc))
            return None

        # 2) 变量/配置基线（降级为空）
        variables: Dict[str, Any] = {}
        try:
            variables = await asyncio.wait_for(self._fetch_variables(manager), timeout=self.collect_timeout)
        except Exception as exc:
            errors.append(f"variables: {exc}")
            logger.warning(f"查询 MySQL 变量失败（降级）: {exc}")

        # 3) INNODB_METRICS（降级为空，回退 STATUS 同名计数器）
        metrics: Dict[str, Optional[int]] = {}
        try:
            metrics = await asyncio.wait_for(self._fetch_innodb_metrics(manager), timeout=self.collect_timeout)
        except Exception as exc:
            errors.append(f"innodb_metrics: {exc}")
            logger.warning(f"查询 INNODB_METRICS 失败（回退 STATUS）: {exc}")

        uptime = _to_int(status.get("uptime"))

        # 实例重启识别：uptime 回退 → 丢弃旧基线，本轮只存累计值
        prev = self._prev_counters
        prev_ts = self._prev_ts
        if prev is not None and uptime is not None:
            prev_uptime = prev.get("uptime")
            if prev_uptime is not None and uptime < prev_uptime:
                logger.warning(
                    f"检测到 MySQL 实例重启（Uptime {prev_uptime}s -> {uptime}s），窗口差分基线重建"
                )
                prev = None
                prev_ts = None
                # 滚动窗口缓冲同步清空：累计计数器在重启后从零开始，
                # 旧基线已不能用于差分，否则会算出巨大的负向增量
                self._roll_history = []

        cur_counters = {
            "uptime": uptime,
            "connections": _to_int(status.get("connections")),
            "aborted_connects": _to_int(status.get("aborted_connects")),
            "aborted_clients": _to_int(status.get("aborted_clients")),
            # TCP 层探针噪声计数器：中止率分子分母扣除的噪声类型。
            # 追加新噪声类型的模板（采集 → 单轮差分 → 滚动窗口 → 落库列 → 前端扣除）
            # 见 docs/maintenance/mysql-aborted-connects-troubleshooting.md 第 9 节；
            # 候选仅限 Connection_errors_* 家族（保证 ⊆ Connections 分母），
            # Connection_errors_accept 为服务器自身故障、Aborted_clients 为应用侧信号，均不得剔除
            "peer_address_errors": _to_int(status.get("connection_errors_peer_address")),
            "questions": _to_int(status.get("questions")),
            "slow_queries": _to_int(status.get("slow_queries")),
            # INNODB_METRICS 优先，缺失时回退 STATUS
            "deadlocks": metrics.get("lock_deadlocks") if metrics.get("lock_deadlocks") is not None
            else _to_int(status.get("innodb_deadlocks")),
            # SHOW GLOBAL STATUS 无 lock_timeouts 对应变量（Innodb_row_lock_time_waits 不存在），
            # INNODB_METRICS 缺失时只能为 None，不得用其他计数器冒充
            "lock_timeouts": metrics.get("lock_timeouts"),
            "row_lock_waits": metrics.get("lock_row_lock_waits") if metrics.get("lock_row_lock_waits") is not None
            else _to_int(status.get("innodb_row_lock_waits")),
            "wait_free": metrics.get("buffer_pool_wait_free") if metrics.get("buffer_pool_wait_free") is not None
            else _to_int(status.get("innodb_buffer_pool_wait_free")),
        }

        interval = (now_mono - prev_ts) if prev_ts is not None else None
        deltas = compute_status_deltas(cur_counters, prev, interval, self.min_connection_sample)

        # 先把本轮累计值推进环形缓冲，再做滚动窗口差分：
        # 窗口为「最早一轮 - 当前轮」= [N-roll_window_rounds, N]，恰好覆盖
        # 最近 roll_window_rounds 个采样区间且包含当前轮，数据不滞后
        self._roll_history.append((
            now_mono,
            cur_counters["connections"],
            cur_counters["aborted_connects"],
            cur_counters["peer_address_errors"],
        ))
        # 仅保留最近 N 轮：超过窗口即弹出最早一条
        while len(self._roll_history) > self.roll_window_rounds + 1:
            self._roll_history.pop(0)

        # 滚动窗口差分：长连接池下单轮 n=2~5，10 轮累计 n≈20，比率才有统计意义
        roll_deltas = compute_roll_window_deltas(self._roll_history, self.min_connection_sample)

        bp_size = _to_int(variables.get("bp_size"))
        # 页大小取实例实际配置（innodb_page_size 可为 4K/8K/16K/32K/64K），不得硬编码 16K
        page_size = _to_int(variables.get("page_size"))
        # 静态元数据（编译目标 OS/架构）：只更新内存缓存，不落库。
        # 这些值实例生命周期内不变，塞时序快照表会导致每 60s 冗余同一行。
        self._host_meta["version_compile_os"] = variables.get("version_compile_os")
        self._host_meta["version_compile_machine"] = variables.get("version_compile_machine")

        snapshot_fields: Dict[str, Any] = {
            "timestamp": sample_dt,
            "instance_host": variables.get("instance_host"),
            "instance_port": _to_int(variables.get("instance_port")),
            "db_version": variables.get("db_version"),
            "uptime_seconds": uptime,
            "managed_schemas": ",".join(sorted(self.managed_schemas)),
            "threads_connected": _to_int(status.get("threads_connected")),
            "threads_running": _to_int(status.get("threads_running")),
            "max_used_connections": _to_int(status.get("max_used_connections")),
            "max_connections": _to_int(variables.get("max_connections")),
            "connections_total": cur_counters["connections"],
            "aborted_connects_total": cur_counters["aborted_connects"],
            "aborted_clients_total": cur_counters["aborted_clients"],
            "peer_address_errors_total": cur_counters["peer_address_errors"],
            "questions_total": cur_counters["questions"],
            "slow_queries_total": cur_counters["slow_queries"],
            "data_pending_fsyncs": _to_int(status.get("innodb_data_pending_fsyncs")),
            "redo_pending_fsyncs": _to_int(status.get("innodb_os_log_pending_fsyncs")),
            "redo_pending_writes": _to_int(status.get("innodb_os_log_pending_writes")),
            "buffer_pool_size_bytes": bp_size,
            "buffer_pool_pages_total": (bp_size // page_size) if bp_size and page_size else None,
            "long_query_time": _to_float(variables.get("long_query_time")),
            "collect_error": "; ".join(errors)[:2000] if errors else None,
            **deltas,
            **roll_deltas,
        }

        snapshot = await DbServerStatusSnapshot.create(**snapshot_fields)

        # 4) digest 榜单（低频；失败不影响状态快照）
        should_collect_digest = force_digest or (now_mono - self._last_digest_ts >= self.digest_interval)
        digest_count = 0
        if should_collect_digest:
            try:
                merged = await asyncio.wait_for(self._fetch_digests(manager), timeout=self.collect_timeout)
                digest_objs: List[DbDigestSnapshot] = []
                for item in merged:
                    row = item["row"]
                    digest_hash = row.get("digest")
                    if not digest_hash:
                        continue
                    schema_name = row.get("schema_name")
                    timer_avg_ps = _to_float(row.get("avg_timer_wait"))
                    timer_max_ps = _to_float(row.get("max_timer_wait"))
                    timer_sum_ps = _to_float(row.get("sum_timer_wait"))
                    digest_objs.append(DbDigestSnapshot(
                        timestamp=sample_dt,
                        snapshot_id=snapshot.id,
                        schema_name=schema_name,
                        managed=bool(schema_name and schema_name in self.managed_schemas),
                        digest=str(digest_hash),
                        digest_text=row.get("digest_text"),
                        count_star=_to_int(row.get("count_star")),
                        avg_timer_ms=round(timer_avg_ps / 1e9, 3) if timer_avg_ps is not None else None,
                        max_timer_ms=round(timer_max_ps / 1e9, 3) if timer_max_ps is not None else None,
                        sum_timer_ms=round(timer_sum_ps / 1e9, 3) if timer_sum_ps is not None else None,
                        first_seen=_parse_db_datetime(row.get("first_seen")),
                        last_seen=_parse_db_datetime(row.get("last_seen")),
                        last_seen_age_hours=(
                            round(_to_float(row.get("last_seen_age_seconds")) / 3600.0, 2)
                            if _to_float(row.get("last_seen_age_seconds")) is not None else None
                        ),
                        rows_examined=_to_int(row.get("rows_examined")),
                        rows_sent=_to_int(row.get("rows_sent")),
                        no_index_used=_to_int(row.get("no_index_used")),
                        rank_avg=item.get("rank_avg"),
                        rank_sum=item.get("rank_sum"),
                    ))
                if digest_objs:
                    await DbDigestSnapshot.bulk_create(digest_objs)
                digest_count = len(digest_objs)
                self._last_digest_ts = now_mono
                snapshot.digest_collected = True
                await snapshot.save(update_fields=["digest_collected"])
            except Exception as exc:
                if _is_process_priv_error(exc):
                    # 与 SHOW GLOBAL STATUS 同一权限问题，已在首次命中时统一 WARNING，
                    # 这里只在快照里标注一次，不再重复打 ERROR。
                    if not self._process_priv_warned:
                        self._process_priv_warned = True
                        logger.warning(
                            "MySQL 服务端指标采集：当前账号缺少全局 PROCESS 权限（1227），"
                            "performance_schema digest 榜单将静默降级。"
                            f"原始错误: {exc}"
                        )
                    snapshot.collect_error = (
                        (snapshot.collect_error + "; " if snapshot.collect_error else "")
                        + "digest: 缺少 PROCESS 权限（1227），performance_schema 不可用"
                    )[:2000]
                else:
                    logger.fail("MySQL 服务端指标采集", "digest 榜单", str(exc))
                    snapshot.collect_error = (
                        (snapshot.collect_error + "; " if snapshot.collect_error else "") + f"digest: {exc}"
                    )[:2000]
                await snapshot.save(update_fields=["collect_error"])

        # 5) 撞库扫描源 IP 榜（低频；失败不影响状态快照）
        #    口径：performance_schema.host_cache 按 HOST 聚合的认证失败（公网撞库扫描观测，
        #    与 TCP 半握手探针噪声 Connection_errors_peer_address 互为印证的另一构成）
        bruteforce_count = 0
        if now_mono - self._last_bruteforce_ts >= self.bruteforce_interval:
            try:
                bf_rows = await asyncio.wait_for(self._fetch_bruteforce(manager), timeout=self.collect_timeout)
                bf_objs: List[DbBruteforceSourceSnapshot] = []
                next_baseline: Dict[str, int] = {}
                for row in bf_rows:
                    host = row.get("host")
                    if not host:
                        continue
                    auth_errors = _to_int(row.get("auth_errors"))
                    prev_auth = self._prev_bruteforce.get(str(host))
                    # 与上轮差分；新进入榜单的来源（基线无记录）无法分轮，delta 置 None；
                    # host_cache 清空/驱逐导致累计回退时钳为 0，避免负增量误导
                    if prev_auth is None or auth_errors is None:
                        auth_delta = None
                    else:
                        auth_delta = max(0, auth_errors - prev_auth)
                    bf_objs.append(DbBruteforceSourceSnapshot(
                        timestamp=sample_dt,
                        snapshot_id=snapshot.id,
                        host=str(host)[:255],
                        auth_errors=auth_errors,
                        auth_errors_delta=auth_delta,
                        handshake_errors=_to_int(row.get("handshake_errors")),
                        connect_errors=_to_int(row.get("connect_errors")),
                        first_seen=_parse_db_datetime(row.get("first_seen")),
                        last_seen=_parse_db_datetime(row.get("last_seen")),
                        last_seen_age_hours=(
                            round(_to_float(row.get("last_seen_age_seconds")) / 3600.0, 2)
                            if _to_float(row.get("last_seen_age_seconds")) is not None else None
                        ),
                    ))
                    if auth_errors is not None:
                        next_baseline[str(host)] = auth_errors
                if bf_objs:
                    await DbBruteforceSourceSnapshot.bulk_create(bf_objs)
                bruteforce_count = len(bf_objs)
                self._last_bruteforce_ts = now_mono
                # 基线整体替换：本轮未上榜（被驱逐/清空）的来源同步移除，避免陈旧基线
                self._prev_bruteforce = next_baseline
            except Exception as exc:
                if _is_process_priv_error(exc):
                    # 与 SHOW GLOBAL STATUS 同一权限问题，已在首次命中时统一 WARNING，不再重复打
                    snapshot.collect_error = (
                        (snapshot.collect_error + "; " if snapshot.collect_error else "")
                        + "bruteforce: 缺少 PROCESS 权限（1227），host_cache 不可用"
                    )[:2000]
                else:
                    logger.fail("MySQL 服务端指标采集", "撞库源 IP 榜", str(exc))
                    snapshot.collect_error = (
                        (snapshot.collect_error + "; " if snapshot.collect_error else "") + f"bruteforce: {exc}"
                    )[:2000]
                await snapshot.save(update_fields=["collect_error"])

        # 提交本轮基线（只有核心 STATUS 成功才推进，保证下轮差分连续）
        self._prev_counters = cur_counters
        self._prev_ts = now_mono

        logger.debug(
            f"MySQL 服务端指标快照已保存 id={snapshot.id} "
            f"conn_delta={snapshot.connections_delta} aborted_delta={snapshot.aborted_connects_delta} "
            f"digest_rows={digest_count}"
        )
        return snapshot

    # ---------- 后台循环 ----------

    async def start(self) -> None:
        if not self.enabled:
            logger.info("MySQL 服务端指标采样器未启用（DB_SERVER_METRICS_ENABLED=false）")
            return
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name="db_server_metrics_sampler")
        logger.info(
            f"MySQL 服务端指标采样器已启动（状态间隔 {self.interval}s，digest 间隔 {self.digest_interval}s，"
            f"Top{self.digest_top}，最小连接分母 {self.min_connection_sample}）"
        )

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        logger.info("MySQL 服务端指标采样器已停止")

    async def _run_loop(self) -> None:
        # 启动后稍等，避开应用启动期的连接池/ORM 初始化高峰
        await asyncio.sleep(5)
        while self._running:
            try:
                await self.collect_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(f"MySQL 服务端指标采样循环异常: {exc}")
            try:
                await asyncio.sleep(self.interval)
            except asyncio.CancelledError:
                raise


# ============================ 只读查询（供 API 层使用） ============================

STATUS_FIELDS: Tuple[str, ...] = (
    "id", "timestamp", "instance_host", "instance_port", "db_version", "uptime_seconds",
    "managed_schemas", "threads_connected", "threads_running", "max_used_connections", "max_connections",
    "connections_total", "aborted_connects_total", "aborted_clients_total", "questions_total",
    "slow_queries_total", "interval_seconds", "connections_delta", "aborted_connects_delta",
    "aborted_clients_delta", "peer_address_errors_total", "peer_address_errors_delta",
    "aborted_connect_ratio", "ratio_sample_eligible",
    "roll_window_seconds", "roll_connections_delta", "roll_aborted_connects_delta",
    "roll_peer_address_errors_delta",
    "roll_aborted_connect_ratio", "roll_sample_eligible",
    "questions_delta", "questions_rate", "slow_queries_delta", "deadlocks_delta", "lock_timeouts_delta",
    "row_lock_waits_delta", "buffer_pool_wait_free_delta", "data_pending_fsyncs",
    "redo_pending_fsyncs", "redo_pending_writes", "buffer_pool_size_bytes",
    "buffer_pool_pages_total", "long_query_time", "digest_collected", "collect_error",
)

DIGEST_FIELDS: Tuple[str, ...] = (
    "id", "timestamp", "snapshot_id", "schema_name", "managed", "digest", "digest_text",
    "count_star", "avg_timer_ms", "max_timer_ms", "sum_timer_ms", "first_seen", "last_seen",
    "last_seen_age_hours", "rows_examined", "rows_sent", "no_index_used", "rank_avg", "rank_sum",
)

BRUTEFORCE_FIELDS: Tuple[str, ...] = (
    "id", "timestamp", "snapshot_id", "host",
    "auth_errors", "auth_errors_delta", "handshake_errors", "connect_errors",
    "first_seen", "last_seen", "last_seen_age_hours",
)

HISTORY_FIELDS: Tuple[str, ...] = (
    "timestamp", "interval_seconds", "connections_delta", "aborted_connects_delta",
    "aborted_clients_delta", "peer_address_errors_delta",
    "aborted_connect_ratio", "ratio_sample_eligible",
    "roll_window_seconds", "roll_connections_delta", "roll_aborted_connects_delta",
    "roll_peer_address_errors_delta",
    "roll_aborted_connect_ratio", "roll_sample_eligible",
    "questions_rate", "threads_connected", "threads_running", "deadlocks_delta", "lock_timeouts_delta",
    "row_lock_waits_delta", "buffer_pool_wait_free_delta", "data_pending_fsyncs",
    "redo_pending_fsyncs",
)


def status_to_dict(obj: Optional[DbServerStatusSnapshot]) -> Optional[Dict[str, Any]]:
    if obj is None:
        return None
    return {name: _iso_or_none(getattr(obj, name, None)) if name == "timestamp"
            else getattr(obj, name, None) for name in STATUS_FIELDS}


def digest_to_dict(obj: DbDigestSnapshot) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for name in DIGEST_FIELDS:
        value = getattr(obj, name, None)
        if name in ("timestamp", "first_seen", "last_seen"):
            value = _iso_or_none(value)
        result[name] = value
    return result


def bruteforce_to_dict(obj: DbBruteforceSourceSnapshot) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for name in BRUTEFORCE_FIELDS:
        value = getattr(obj, name, None)
        if name in ("timestamp", "first_seen", "last_seen"):
            value = _iso_or_none(value)
        result[name] = value
    return result


async def get_latest_status() -> Optional[DbServerStatusSnapshot]:
    return await DbServerStatusSnapshot.all().order_by("-timestamp", "-id").first()


async def list_latest_digests(limit: int = 50) -> Tuple[Optional[int], List[Dict[str, Any]]]:
    """返回最近一轮 digest 榜单（按平均榜名次优先），以及关联的状态快照 id。"""
    latest = await DbDigestSnapshot.all().order_by("-id").first()
    if latest is None:
        return None, []

    snapshot_id = latest.snapshot_id
    if snapshot_id is not None:
        rows = await DbDigestSnapshot.filter(snapshot_id=snapshot_id)
    else:
        rows = await DbDigestSnapshot.filter(timestamp=latest.timestamp)

    def _sort_key(obj: DbDigestSnapshot):
        return (
            obj.rank_avg is None,
            obj.rank_avg if obj.rank_avg is not None else 10**9,
            obj.rank_sum if obj.rank_sum is not None else 10**9,
        )

    rows = sorted(rows, key=_sort_key)[: max(1, min(200, limit))]
    return snapshot_id, [digest_to_dict(row) for row in rows]


async def list_latest_bruteforce(limit: int = 20) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """返回最近一轮撞库扫描源 IP 榜（窗口认证失败差分降序，新来源与累计值兜底）。"""
    latest = await DbBruteforceSourceSnapshot.all().order_by("-id").first()
    if latest is None:
        return None, []

    snapshot_id = latest.snapshot_id
    if snapshot_id is not None:
        rows = await DbBruteforceSourceSnapshot.filter(snapshot_id=snapshot_id)
    else:
        rows = await DbBruteforceSourceSnapshot.filter(timestamp=latest.timestamp)
    rows = list(rows)

    def _sort_key(obj: DbBruteforceSourceSnapshot):
        delta = obj.auth_errors_delta
        return (
            not (delta is None),                             # 新进入榜单（delta=None）排最前（False<True）
            -(delta if delta is not None else 0),            # 窗口增量降序
            -(obj.auth_errors if obj.auth_errors is not None else 0),  # 累计降序兜底
        )

    rows = sorted(rows, key=_sort_key)[: max(1, min(100, limit))]
    return _iso_or_none(latest.timestamp), [bruteforce_to_dict(row) for row in rows]


async def get_status_history(hours: float = 1.0, limit: int = 2000) -> List[Dict[str, Any]]:
    hours = max(0.1, min(24 * 30, float(hours)))
    limit = max(1, min(5000, int(limit)))
    cutoff = datetime.now(timezone.utc).timestamp() - hours * 3600
    cutoff_dt = datetime.fromtimestamp(cutoff, tz=timezone.utc)
    qs = DbServerStatusSnapshot.filter(timestamp__gte=cutoff_dt).order_by("timestamp", "id").limit(limit)
    rows = await qs
    history: List[Dict[str, Any]] = []
    for obj in rows:
        item: Dict[str, Any] = {}
        for name in HISTORY_FIELDS:
            value = getattr(obj, name, None)
            item[name] = _iso_or_none(value) if name == "timestamp" else value
        history.append(item)
    return history


def filter_recent_slow(
    digests: List[Dict[str, Any]],
    active_hours: float = 24.0,
    slow_ms: float = 1000.0,
    min_calls: int = 5,
) -> List[Dict[str, Any]]:
    """近因告警候选：近 active_hours 内仍出现、平均耗时≥slow_ms、累计次数≥min_calls。

    LAST_SEEN 为空（旧版本/降级采集）时不进入实时告警榜，只保留在全量榜单中。
    """
    active_hours = max(0.1, float(active_hours))
    result = []
    for item in digests:
        age = item.get("last_seen_age_hours")
        avg_ms = item.get("avg_timer_ms")
        calls = item.get("count_star")
        if age is None or avg_ms is None or calls is None:
            continue
        if 0 <= age <= active_hours and avg_ms >= slow_ms and calls >= min_calls:
            result.append(item)
    result.sort(key=lambda d: (d.get("avg_timer_ms") or 0), reverse=True)
    return result
