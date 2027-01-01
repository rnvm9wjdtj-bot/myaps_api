"""测试"""

from re import A
import requests, uuid, asyncio, json#, logging#, os, atexit
import pandas as pd
from datetime import datetime
from typing import List, Dict, Union

from contextlib import asynccontextmanager
from fastapi import status
from dateutil.relativedelta import relativedelta

from core.settings import MYAPS_DB_SET, MYAPS_MAIN_DB, THIS_BASE_URL, SCHEDULER_HOUR
from .._base import (
    get_scheduler_minute, async_rate_limit, CacheItem,
    ApsPayloadSponsor, EventResultPoster, CLIENT_LOGGER, standard_response, get_session, event_batch_handler,
    cron_task, add_basic_auth_requests, db_delete, db_bupsert, db_query, PROJECT_JSON_FILE, pdv,
)


#################################################################################
# ⬇️定时任务设置
#################################################################################

@cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute(), description="刷新库存数据", allow_manual_trigger=False)
async def task_test():
    CLIENT_LOGGER.info("测试任务")



#################################################################################
# ⬇️APS事件
#################################################################################
from .remind import ops_reminder, bus_reminder


@event_batch_handler(reminder=bus_reminder)
async def batch_handle_pl_status_a2e(event_data_list: List[Dict], _erp: EventResultPoster, description="PL 单据下达"):
    CLIENT_LOGGER.info(f"PL 单据下达事件: {event_data_list}")


#################################################################################
# ⬇️db-admin 租户扩展（运行时猴子补丁）
#################################################################################
from apps.common.monitor.db_admin_actions import SupplyAdmin

# 测试 query：按 Type 倒序取前 50 行，验证租户 append_query 链路
SupplyAdmin.append_query({
    "id": "zest_test_query",
    "label": "ZEST测试查询",
    "description": "【ZEST租户测试】t_supply 按 Type 倒序前 50 行，验证 append_query",
    "params": [],
    "page_size": 60,
    "icon": "🧪",          # 自定义页签图标（默认 🔍）
    "filterable": ["SupplyNo", "MaterialNo", "Status", "Type"],
    "build": lambda p: (
        "SELECT SupplyNo, MaterialNo, ItemNo, Type, Status, Avail_Qty, Create_Date "
        "FROM t_supply "
        "ORDER BY Type DESC",
        [],
    ),
    "columns": ["SupplyNo", "MaterialNo", "ItemNo", "Type", "Status", "Avail_Qty", "Create_Date"],
})

# 测试 action：挂靠上面的 ZEST测试查询页签，把勾选行 Status 置为 A2E（开发环境随便写）
SupplyAdmin.append_action({
    "id": "zest_test_reset_a2e",
    "label": "ZEST测试置A2E",
    "description": "【ZEST租户测试】把勾选行 Status 置为 A2E，验证 append_action",
    "params": [],
    "for_query": ["zest_test_query"],
    "apply_sql": "UPDATE t_supply SET Status=%s, Sys_Date=NOW()",
    "apply_values": ["A2E"],
    "icon": "🔧",          # 自定义图标（默认 ⚡）
    "style": "btn-warning",  # 自定义按钮颜色 bootstrap 类（默认 btn-primary）
})


# 测试钩子：纯钩子 action（无 apply_sql，before 预检 + after 通知）
async def zest_test_before(ctx):
    """事务内预检：打印将处理哪些行（抛异常则中止整个动作）"""
    CLIENT_LOGGER.info(f"【zest_test_hooks】before：将处理 {len(ctx.keys)} 行，表={ctx.table_name}")
    # 示例：可在此 ctx.conn 上 SELECT 预检，或 raise 中止


async def zest_test_after(ctx, result):
    """提交后通知：主流程已 commit，此处异常不影响返回"""
    CLIENT_LOGGER.info(
        f"【zest_test_hooks】after：成功 {result['success']} 行，失败 {len(result['failed'])} 行"
    )


SupplyAdmin.append_action({
    "id": "zest_test_hooks",
    "label": "ZEST测试钩子",
    "description": "【ZEST租户测试】无 apply_sql，纯 before/after 钩子，验证回调链路",
    "params": [],
    "for_query": ["zest_test_query"],
    "apply_sql": None,          # 无内置 UPDATE，完全由钩子接管
    "before": zest_test_before,
    "after": zest_test_after,
})
