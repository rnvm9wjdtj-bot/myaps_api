from apps.data_opt.utils.scheduler import cron_task
from apps.common.monitor.storage import clean_all_old_data, vacuum_sqlite_database
from globalobjects import logger as log_config

LOG_LEVEL = "INFO"
logger = log_config.get_logger(__name__, level=LOG_LEVEL)


@cron_task(hour="*", minute=30, description="每小时清理旧的收发请求及系统日志数据库记录", allow_manual_trigger=False)
async def task_clean_old_requests():
    """定时任务：每小时清理旧的收发请求及系统日志数据库记录（不含 VACUUM）"""
    try:
        # 调用统一的清理方法，默认使用 MONITOR_RETENTION_DAYS
        await clean_all_old_data()
    except Exception as e:
        logger.fail("定时任务执行", "清理旧请求记录", f"任务失败: {str(e)}")
        # 不抛出异常，避免影响其他任务


# VACUUM 历史上随每小时清理任务触发（见 storage.clean_all_old_data 注释），
# 持全局排他锁数十秒导致 failed_operations 轮询与 api_requests 点查恒定 56~63s 慢查询。
# 现改为每日一次、凌晨低峰（03:40）执行，与业务时段错峰。
@cron_task(hour=3, minute=40, description="每日凌晨 VACUUM 回收 SQLite 磁盘空间", allow_manual_trigger=True)
async def task_vacuum_sqlite():
    """定时任务：每日凌晨执行 VACUUM 回收 SQLite 磁盘空间（低峰错峰）"""
    try:
        await vacuum_sqlite_database()
    except Exception as e:
        logger.fail("定时任务执行", "SQLite VACUUM", f"任务失败: {str(e)}")
        # 不抛出异常，避免影响其他任务
