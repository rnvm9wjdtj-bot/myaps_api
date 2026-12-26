# from tortoise import Tortoise

import os
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv

# 先加载环境变量，确保 USE_LOGURU 在 logger 导入前就已设置
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(os.getenv('ENV_FILE', os.path.join(BASE_DIR, '.env')), override=False)

from globalobjects.json_manager import JSONManager
from globalobjects import logger as log_config, PROJECT_JSON_FILE


logger = log_config.get_logger(__name__)



# 时区，默认东八区（使用 IANA 格式）
TIMEZONE = os.getenv("TIMEZONE", "Asia/Shanghai")


# 项目目录
PROJECT_DIR = os.getenv("PROJECT_DIR")
if PROJECT_DIR is None:
    raise ValueError("❌ PROJECT_DIR 环境变量未设置，请在 .env 文件中设置 PROJECT_DIR")
# JSON文件中记录的配置项
PROJECT_JSON = (os.getenv("PROJECT_JSON") or "dev") + ".json"
# 统一复用 globalobjects 的配置管理实例（内存态单例），避免多实例读写不同步
json_env_config = PROJECT_JSON_FILE.get("env") or {}
MYAPS_VERSION = (os.getenv("MYAPS_VERSION") or json_env_config.get("MYAPS_VERSION") or "L").upper()
MYAPS_BASE_URL = os.getenv("MYAPS_BASE_URL") or json_env_config.get("MYAPS_BASE_URL")
MYAPS_DB_HOST = os.getenv("MYAPS_DB_HOST") or json_env_config.get("MYAPS_DB_HOST")
MYAPS_DB_PORT = int(os.getenv("MYAPS_DB_PORT") or json_env_config.get("MYAPS_DB_PORT") or 3333)
MYAPS_DB_USER = os.getenv("MYAPS_DB_USER") or json_env_config.get("MYAPS_DB_USER")
MYAPS_DB_PASSWORD = os.getenv("MYAPS_DB_PASSWORD") or json_env_config.get("MYAPS_DB_PASSWORD")
MYAPS_DB_SET = os.getenv("MYAPS_DB_SET") or json_env_config.get("MYAPS_DB_SET")
if not MYAPS_DB_SET:
    logger.warning_msg("环境变量配置", "MYAPS_DB_SET 未设置")
    MYAPS_DB_SET = ""
MYAPS_DBSET_LIST = MYAPS_DB_SET.split(",")
MYAPS_MAIN_DB = os.getenv("MYAPS_MAIN_DB") or json_env_config.get("MYAPS_MAIN_DB")
if MYAPS_MAIN_DB is None:
    MYAPS_MAIN_DB = MYAPS_DBSET_LIST[0]


# 作为开发者提示，不要改动硬编码值
STAGING_DB_NAME = "--s"


# 本API数据库配置<postgreSQL>
THIS_DB_HOST = os.getenv("THIS_DB_HOST") or json_env_config.get("THIS_DB_HOST")
THIS_DB_PORT = int(os.getenv("THIS_DB_PORT") or json_env_config.get("THIS_DB_PORT") or 5432)
THIS_DB_USER = os.getenv("THIS_DB_USER") or json_env_config.get("THIS_DB_USER")
THIS_DB_PASSWORD = os.getenv("THIS_DB_PASSWORD") or json_env_config.get("THIS_DB_PASSWORD")
THIS_DB_NAME = os.getenv("THIS_DB_NAME") or json_env_config.get("THIS_DB_NAME")


# Redis 配置
REDIS_HOST = os.getenv("REDIS_HOST") or json_env_config.get("REDIS_HOST") or "127.0.0.1"
REDIS_PORT = int(os.getenv("REDIS_PORT") or json_env_config.get("REDIS_PORT") or 6379)
REDIS_DB = int(os.getenv("REDIS_DB") or json_env_config.get("REDIS_DB") or 0)
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or json_env_config.get("REDIS_PASSWORD") or ""


# 定时任务执行时间
SCHEDULER_HOUR = os.getenv("SCHEDULER_HOUR") or json_env_config.get("SCHEDULER_HOUR") or "6,8,10,12,14,16"
SCHEDULER_MINUTE = os.getenv("SCHEDULER_MINUTE") or json_env_config.get("SCHEDULER_MINUTE") or "55"


def get_timezone_name(timezone_str):
    """
    将时区字符串转换为标准 IANA 时区名称
    
    支持两种格式：
    1. IANA 时区格式（如 Asia/Shanghai）- 直接返回
    2. 偏移量格式（如 +8, -5）- 转换为对应的 IANA 时区名称
    
    Args:
        timezone_str: 时区字符串，格式为 "Asia/Shanghai" 或 "+8" 或 "-5"
    
    Returns:
        标准 IANA 时区名称，如 "Asia/Shanghai"
    """
    # 如果已经是 IANA 格式（包含 '/'），直接返回
    if "/" in timezone_str:
        return timezone_str
    
    # 偏移量格式转换映射
    offset_map = {
        "-12": "Etc/GMT+12",
        "-11": "Etc/GMT+11",
        "-10": "Pacific/Honolulu",
        "-9": "America/Anchorage",
        "-8": "America/Los_Angeles",
        "-7": "America/Denver",
        "-6": "America/Chicago",
        "-5": "America/New_York",
        "-4": "America/Halifax",
        "-3": "America/Argentina/Buenos_Aires",
        "-2": "Atlantic/South_Georgia",
        "-1": "Atlantic/Azores",
        "+0": "Europe/London",
        "+1": "Europe/Paris",
        "+2": "Europe/Helsinki",
        "+3": "Europe/Moscow",
        "+4": "Asia/Dubai",
        "+5": "Asia/Karachi",
        "+5.5": "Asia/Kolkata",
        "+6": "Asia/Dhaka",
        "+7": "Asia/Bangkok",
        "+8": "Asia/Shanghai",
        "+9": "Asia/Tokyo",
        "+9.5": "Australia/Adelaide",
        "+10": "Australia/Sydney",
        "+11": "Pacific/Auckland",
        "+12": "Pacific/Fiji",
    }
    
    return offset_map.get(timezone_str, "Asia/Shanghai")

TIMEZONE_NAME = get_timezone_name(TIMEZONE)


def get_timezone_offset() -> int:
    """从 TIMEZONE 配置计算 UTC 偏移分钟数，消除硬编码 480。

    支持两种配置格式：
    - 偏移量格式（如 "+8"、"-5"）：直接换算
    - IANA 格式（如 Asia/Shanghai）：用 zoneinfo 算真实偏移

    解析失败回退 UTC(0)，让异常显式可识别而非悄悄按东八区。
    """
    # 1. 偏移量格式（如 "+8"、"-5"）
    try:
        tz_hours = float(TIMEZONE)
        return int(tz_hours * 60)
    except (ValueError, TypeError):
        pass
    # 2. IANA 格式（如 Asia/Shanghai），用 zoneinfo 算真实偏移
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(TIMEZONE_NAME))
        off = now.utcoffset()
        if off is not None:
            return int(off.total_seconds() // 60)
    except Exception as e:
        logger.warning("zoneinfo 解析时区失败 TIMEZONE_NAME=%s: %s", TIMEZONE_NAME, e)
    # 3. 解析失败回退 UTC，而非硬编码东八区
    logger.warning("无法解析时区配置 TIMEZONE=%s, TIMEZONE_NAME=%s，回退 UTC(0)", TIMEZONE, TIMEZONE_NAME)
    return 0


# 时区偏移分钟数（UTC+8 = 480），启动时算一次（TIMEZONE 来自环境变量，运行期不变）
TIMEZONE_OFFSET = get_timezone_offset()


# 数据库监控开关，默认关闭
TURNON_BINLOG_LISTENER = os.getenv("TURNON_BINLOG_LISTENER", "False").lower().strip() == "true"
# Binlog 位置管理器开关，默认关闭
ENABLE_BINLOG_POSITION = os.getenv("ENABLE_BINLOG_POSITION", "False").lower().strip() == "true"
# Binlog 监听表+事件类型配置（格式: t_supply:u,t_batchlog:i,t_mat_wc:i,t_workcenter:i）
# u=update, i=insert, d=delete，多类型用+连接（如 t_supply:u+d）；未配置时使用内置默认表
_DEFAULT_BINLOG_TABLES = {"t_supply": ["update"], "t_batchlog": ["insert"],
                          "t_mat_wc": ["insert"], "t_workcenter": ["insert"]}
_binlog_tables_raw = os.getenv("BINLOG_TABLES", "").strip()
if _binlog_tables_raw:
    _event_abbr = {"u": "update", "i": "insert", "d": "delete"}
    _parsed_binlog_tables = {}
    for _seg in _binlog_tables_raw.split(","):
        _seg = _seg.strip()
        if not _seg or ":" not in _seg:
            continue
        _table, _types_str = _seg.split(":", 1)
        _types = [_event_abbr[_c.strip().lower()] for _c in _types_str.split("+") if _c.strip().lower() in _event_abbr]
        if _table.strip() and _types:
            _parsed_binlog_tables[_table.strip()] = _types
    if _parsed_binlog_tables:
        BINLOG_TABLES = _parsed_binlog_tables
    else:
        logger.warning(f"⚠️ BINLOG_TABLES 配置无法解析，已回退内置默认表: {_binlog_tables_raw}")
        BINLOG_TABLES = dict(_DEFAULT_BINLOG_TABLES)
else:
    BINLOG_TABLES = dict(_DEFAULT_BINLOG_TABLES)
# 定时任务开关，默认关闭
TRUNON_SCHEDULER = os.getenv("TRUNON_SCHEDULER", "False").lower().strip() == "true"


# DB 查询监测
DB_QUERY_MONITOR_ENABLED = os.getenv("DB_QUERY_MONITOR_ENABLED", "true").lower().strip() == "true"
DB_QUERY_SLOW_THRESHOLD = float(os.getenv("DB_QUERY_SLOW_THRESHOLD", "1.0"))
DB_QUERY_LOG_ALL = os.getenv("DB_QUERY_LOG_ALL", "true").lower().strip() == "true"
DB_QUERY_HISTORY_SIZE = max(100, min(10000, int(os.getenv("DB_QUERY_HISTORY_SIZE", "2000"))))
DB_QUERY_SAMPLE_RATE = max(0.0, min(1.0, float(os.getenv("DB_QUERY_SAMPLE_RATE", "1.0"))))


LOG_LEVEL = os.getenv("LOG_LEVEL", "").strip() or "INFO"

# 日志文件保留天数，默认15
LOG_RETENTION_DAYS = int(os.getenv("LOG_RETENTION_DAYS", 15))

# 监控数据保留天数，默认15（含出站日志 OutboundAPIRequest 的清理，补偿取证依赖它）
MONITOR_RETENTION_DAYS = int(os.getenv("MONITOR_RETENTION_DAYS", 15))

# 日志引擎开关：使用 loguru (V2) 还是原生 logging (V1)
# 默认 True，使用 loguru；设置为 False 切换到原生 logging
# 注意：如果 loguru 未安装，会自动回退到原生 logging
USE_LOGURU = os.getenv("USE_LOGURU", "true").lower().strip() == "true"


# 本地 SQLite 数据库名称
SQLITE_FILE = os.getenv("SQLITE_FILE", "").replace(".sqlite3", "").strip() or "local_data"

# SQLite 数据库完整路径（公共变量，供其他模块复用）
SQLITE_DB_PATH = BASE_DIR / "storage" / f"{SQLITE_FILE}.sqlite3"

# 防御性守卫：清理根目录可能被一次性相对路径触碰产生的空壳文件。
# 背景：启动早期若某段逻辑以相对名 `local_data`（无 .sqlite3 后缀）触碰 SQLite，
# 因 cwd=项目根目录，会在根目录生成空壳（0 字节 touch 型，或 4KB 有效 SQLite 空库）。
# 真实库恒为 SQLITE_DB_PATH（storage/ 下），此处仅清理根目录的同名空壳。
_STRAY_SHELL_MAX_BYTES = 4096  # 一页上限：SQLite 默认页大小 4096，带头且 ≤ 一页必为无数据的空库

def _cleanup_stray_sqlite_shell() -> None:
    """启动时清理根目录同名 SQLite 空壳（防御一次性相对路径误建）。

    安全性：仅删除体积 ≤ 一页（4096 字节）的文件。SQLite 库只要有表，
    schema 占据首页、数据从第二页起，必然 > 4096 字节——真库不可能被误删。
    覆盖两类残留：0 字节 touch 型空壳、4KB 有效 SQLite 空库（带头无表）。
    """
    stray = BASE_DIR / SQLITE_FILE  # 根目录同名、无后缀
    try:
        if not stray.exists() or stray.is_dir():
            return
        size = stray.stat().st_size
        if size > _STRAY_SHELL_MAX_BYTES:
            return  # 超过一页必有真实数据（真库三表+数据远超此值），不动
        stray.unlink()
        logger.warning(
            f"已清理根目录 SQLite 空壳 {stray}（size={size}，真实库在 {SQLITE_DB_PATH}）"
        )
    except OSError as e:
        # 仅捕获文件操作异常，避免影响 settings 加载；其他异常正常抛出
        logger.warning(f"清理 SQLite 空壳失败（可能权限不足）: {e}")

_cleanup_stray_sqlite_shell()


PROTOCOL = os.getenv("PROTOCOL", "http://")
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", 8000))

THIS_BASE_URL = PROTOCOL + "127.0.0.1:" + str(PORT)


# 事件流量控制
MAX_EVENTS_BATCH_SIZE = max(1, int(os.getenv("MAX_EVENTS_BATCH_SIZE") or 1))
MAX_EVENTS_PER_SECOND = max(1, int(os.getenv("MAX_EVENTS_PER_SECOND") or 1))


MDS_MANUAL_REMOVE = str(os.getenv("MDS_MANUAL_REMOVE", "never")).lower()

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()

# Docker 部署/运维配置（om 页面容器自定位、旁路重建用）
# 与 docker-compose.yml 的 COMPOSE_PROJECT_NAME / APP_CONTAINER_NAME 插值同源
# 默认 myaps_api 兼容存量部署；改租户或多套并存时在 .env 覆盖
APP_CONTAINER_NAME = os.getenv("APP_CONTAINER_NAME", "myaps_api").strip()
COMPOSE_PROJECT_NAME = os.getenv("COMPOSE_PROJECT_NAME", "myaps_api").strip()

# 监控阈值配置
MONITOR_THRESHOLDS = {
    # 资源监控阈值
    "resource": {
        "cpu": 80.0,      # 系统CPU使用率阈值（百分比，反映整机紧张程度）
        "memory": 80.0,   # 内存使用率阈值（百分比）
        "threads": 200,    # 线程数阈值
        "disk": 85.0,     # 磁盘空间使用率阈值（百分比）
        "load": None,     # 系统负载load5阈值（None=自动取CPU核心数×2）
        "swap": 50.0,     # Swap使用率阈值（百分比，少量swap占用属正常，达一半以上才视为内存压力）
        "loop_lag": 1.0,  # 事件循环阻塞阈值（秒，窗口内平均调度延迟，避免单次抖动粘连告警）
        "fd": 70.0,       # 进程文件描述符使用率阈值（百分比，current / RLIMIT_NOFILE.soft）

        "alert_cooldown": 1800,  # 同类资源告警冷却/提醒间隔（秒），冷却期内降级DEBUG不刷屏
    },
    
    # 数据库监控阈值
    "database": {
        "connection_timeout": 30,      # 数据库连接超时时间（秒）
        "max_connection_attempts": 3,   # 最大连接尝试次数
        "slow_query_threshold": 1.0,    # 慢查询阈值（秒）
    },
    
    # HTTP监控阈值
    "http": {
        "error_rate": 5.0,              # HTTP错误率阈值（百分比）
        "response_time": 5.0,           # HTTP响应时间阈值（秒）
    },
    
    # 调度器监控阈值
    "scheduler": {
        "job_delay_threshold": 60,      # 任务延迟阈值（秒）
        "max_running_jobs": 10,         # 最大运行中任务数
    },
}

# 资源清理配置
RESOURCE_CLEANUP_CONFIG = {
    "interval": 300,  # 资源清理间隔（秒）
    "memory_threshold": 600.0,  # 触发清理的内存阈值（MB）
}

# 资源监控采样配置
RESOURCE_CPU_SAMPLE_INTERVAL = max(0.1, float(os.getenv("RESOURCE_CPU_SAMPLE_INTERVAL", "1.0")))



