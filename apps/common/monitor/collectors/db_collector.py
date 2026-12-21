"""
数据库指标采集器

采集数据库连接状态、连接池信息等
"""

import time
import asyncio
from typing import Dict, Any, List, Optional
from globalobjects import logger as log_config, RemindType, remind_manager
from globalobjects.db_manager import get_db_managers, measure_db_latency
from core.settings import MYAPS_MAIN_DB


logger = log_config.get_logger(__name__)


def sort_databases(db_names: List[str]) -> List[str]:
    """
    对数据库名称进行排序，MYAPS_MAIN_DB 排在第一位

    Args:
        db_names: 数据库名称列表

    Returns:
        List[str]: 排序后的数据库名称列表
    """
    if MYAPS_MAIN_DB not in db_names:
        return db_names
    
    sorted_names = [MYAPS_MAIN_DB]
    for name in db_names:
        if name != MYAPS_MAIN_DB:
            sorted_names.append(name)
    return sorted_names


class DatabaseCollector:
    """数据库指标采集器"""

    def __init__(self):
        self._db_managers = get_db_managers()


    async def get_connection_status(self) -> Dict[str, Any]:
        """
        获取数据库连接状态

        Returns:
            Dict: 各数据库连接状态
        """
        status = {
            "timestamp": time.time(),
            "connections": {},
            "summary": {
                "total": 0,
                "healthy": 0,
                "unhealthy": 0,
            },
        }

        try:
            db_names = list(self._db_managers.keys())
            sorted_db_names = sort_databases(db_names)
            
            for db_name in sorted_db_names:
                manager = self._db_managers[db_name]
                try:
                    is_healthy, response_seconds = await measure_db_latency(manager)
                    response_ms = round(response_seconds * 1000, 1)
                    status["connections"][db_name] = {
                        "healthy": is_healthy,
                        "last_check": time.time(),
                        "response_time_ms": response_ms if is_healthy else None,
                    }
                    status["summary"]["total"] += 1
                    if is_healthy:
                        status["summary"]["healthy"] += 1
                    else:
                        status["summary"]["unhealthy"] += 1
                except Exception as e:
                    status["connections"][db_name] = {
                        "healthy": False,
                        "error": str(e),
                        "response_time_ms": None,
                    }
                    status["summary"]["total"] += 1
                    status["summary"]["unhealthy"] += 1
            if status["summary"]["unhealthy"] > 0:
                await remind_manager.trigger_remind(RemindType.DB_CONNECTION_BREAK, status["summary"]["unhealthy"])
        except Exception as e:
            logger.error(f"获取数据库连接状态失败: {e}")
            status["error"] = str(e)
            await remind_manager.trigger_remind(RemindType.DB_CONNECTION_BREAK, status)

        return status


    async def get_pool_status(self) -> Dict[str, Any]:
        """
        获取连接池状态

        Returns:
            Dict: 连接池信息
        """
        pool_info = {
            "timestamp": time.time(),
            "pools": {},
        }

        try:
            # 每次都获取最新的数据库管理器实例
            self._db_managers = get_db_managers()
            
            db_names = list(self._db_managers.keys())
            sorted_db_names = sort_databases(db_names)
            
            for db_name in sorted_db_names:
                manager = self._db_managers[db_name]
                try:
                    status = await manager.get_connection_pool_status()
                    status["stats"] = manager.stats if hasattr(manager, 'stats') else None
                    pool_info["pools"][db_name] = status
                except Exception as e:
                    pool_info["pools"][db_name] = {
                        "pool_available": False,
                        "error": str(e),
                    }
                    await remind_manager.trigger_remind(RemindType.DB_POOL_BREAK, pool_info)
        
        except Exception as e:
            logger.error(f"获取连接池状态失败: {e}")
            pool_info["error"] = str(e)
            await remind_manager.trigger_remind(RemindType.DB_POOL_BREAK, pool_info)
        
        return pool_info


    async def get_all_metrics(self) -> Dict[str, Any]:
        """
        获取所有数据库相关指标

        Returns:
            Dict: 完整的数据库监控指标
        """
        connections = await self.get_connection_status()
        pool = await self.get_pool_status()

        return {
            "timestamp": time.time(),
            "main_db": MYAPS_MAIN_DB,
            "connections": connections,
            "pool": pool,
        }
    async def get_query_metrics(self, since_ts: Optional[float] = None) -> Dict[str, Any]:
        """获取 SQL 查询监测聚合统计（委托给 db_query_hook.collector 单例）"""
        from ..db_query_hook import collector
        return collector.get_stats(since=since_ts)

    async def get_recent_queries(
        self,
        operation: Optional[str] = None,
        connection: Optional[str] = None,
        slow_only: bool = False,
        error_only: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """获取最近 SQL 列表（委托给 db_query_hook.collector 单例）"""
        from ..db_query_hook import collector
        return collector.get_recent(operation, connection, slow_only, error_only, limit)

    async def get_slow_queries(self, limit: int = 20) -> List[Dict[str, Any]]:
        """获取慢查询列表（委托给 db_query_hook.collector 单例）。

        不调用 trigger_remind（RemindType.DB_SLOW_QUERY 未确认存在，避免引入未定义枚举）。
        """
        from ..db_query_hook import collector
        return collector.get_recent(slow_only=True, limit=limit)
