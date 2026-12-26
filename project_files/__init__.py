"""
加载当前项目文件（项目py）
"""

import os, importlib, json, requests, time
from datetime import datetime
from typing import List, Dict, Optional, Callable, Any
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

# 加载环境变量
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
env_file = os.path.join(BASE_DIR, '.env')
load_dotenv(env_file)

# 导入模块
from core.settings import MYAPS_MAIN_DB, THIS_BASE_URL, MYAPS_DB_SET, MYAPS_DBSET_LIST, PROJECT_DIR
from globalobjects.globalconst import OrderStatusEnum
from globalobjects import logger as log_config
from apps.io_api.utils.common import dict_to_lower_keys
from apps.data_opt.utils.scheduler import cron_task
from apps.data_opt.utils.common import get_optimized_session
from apps.data_opt.components import ApsPayloadSponsor
from apps.common.utils.redis_pool_manager import get_redis_pool_manager


logger = log_config.get_logger(__name__)

# 创建HTTP会话，供本模块使用（使用连接池优化）
# _HTTP_SESSION = get_optimized_session(
#     retries=3,
#     pool_connections=50,
#     pool_maxsize=50,
#     connect_timeout=10.0,
#     read_timeout=30.0
# )


# 确保环境变量正确设置
if not PROJECT_DIR:
    raise ValueError("PROJECT_DIR环境变量未设置")

project_client = importlib.import_module(f'project_files.{PROJECT_DIR}.client')



try:
    hap_conn = project_client.hap_conn
except:
    hap_conn = None



#################################################################################
# ⬇️MYAPS数据库事件HOOK
#################################################################################
from enum import Enum
from apps.data_opt.utils.binlog_listener import binlog_listener
from globalobjects import EVENT_AGGREGATOR


class DbEventType(Enum):
    """数据库事件类型"""
    PL_STATUS_A2E = "pl_status_a2e"  # PL状态变为 A2E
    PL_TYPETO_MO = "pl_to_mo"  # PL类型变为 MO
    PR_STATUS_A2E = "pr_status_a2e"  # PR状态变为 A2E
    PR_DELETED = "pr_deleted"  # PR 删除
    NEW_BATCHLOG = "new_batchlog"  # 新的 一键通排 记录
    MAT_WC_INSERT = "mat_wc_insert"  # 工艺路线新增
    WORKCENTER_INSERT = "workcenter_insert"  # 工作中心新增
    MO_RELEASE_SUCCESS = "mo_release_success"  # MO 工单首次对外推送成功（apiex_firstpush 从 NULL 变为非 NULL）


# 模块级变量，用于跟踪事件是否已经注册
_events_registered = False

# 共享线程池
_shared_executor = ThreadPoolExecutor(max_workers=10)

class ApsEvent:

    def __init__(
        self,
        event_type: DbEventType,
        description: str,
        batch_size: int=10000,
        quiet_window: float=10,
        error_handler: Optional[Callable]=None,
        error_handler_kwargs: Optional[Dict[str, Any]]=None
    ):
        self.event_type = event_type
        self.description = description
        self.error_handler = error_handler
        self.error_handler_kwargs = error_handler_kwargs or {}
        self.warning_msg = ""
        self._session = get_optimized_session(retries=0)
        self._event_lock = Lock()
        self._last_request_time = 0.0
        EVENT_AGGREGATOR.register(
            event_type=self.event_type,
            handler=self.db_event_distributor,
            batch_size=batch_size,
            quiet_window=quiet_window,
            description=self.description
        )


    def _send_request_with_control(self, event_type: DbEventType, event_data: List[Dict]):
        try:
            log_config.info(f"准备发送事件到消息队列: {event_type.value}")
            event_message = {
                'event_type': event_type.value,
                'data': event_data,
                'timestamp': time.time()
            }
            message_json = json.dumps(event_message)
            pool_manager = get_redis_pool_manager()
            success = pool_manager.lpush_safe('db_events', message_json)
            if success:
                log_config.info(f"事件已发送到消息队列: {event_type.value}")
            else:
                log_config.warning(f"事件已写入本地缓冲: {event_type.value}")
        except Exception as e:
            log_config.error(f"发送事件到消息队列失败: {e}")


    def db_event_distributor(self, event_data: List[Dict]):
        """事件数据转发器（直接发送到 Redis，避免线程池）"""
        try:
            self._send_request_with_control(self.event_type, event_data)
        except Exception as e:
            log_config.error(f"事件分发失败: {e}")
            # 执行错误处理函数
            if self.error_handler:
                try:
                    self.error_handler(
                        event_type=self.event_type, 
                        event_data=event_data, 
                        msg=f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} 🚫 {str(e)}", 
                        **self.error_handler_kwargs
                    )
                except Exception as handler_error:
                    log_config.error(f"错误处理函数执行: {handler_error}")


    def add_event(self, event_data: dict):
        def convert_datetime(obj):
            if isinstance(obj, datetime):
                return obj.isoformat()
            elif isinstance(obj, dict):
                return {k: convert_datetime(v) for k, v in obj.items()}
            elif isinstance(obj, (list, tuple)):
                return [convert_datetime(item) for item in obj]
            return obj

        # 全链路追踪：事件级快照当前 trace_id（攒批不影响归属）
        # 跨 Redis 边界由消费端逐条 bind 还原，不能依赖跨边界的 contextvars
        from globalobjects.trace import current_trace_id
        event_data = {**event_data, "trace_id": current_trace_id()}

        cleaned_data = convert_datetime(event_data)
        EVENT_AGGREGATOR.add(event_type=self.event_type, event=cleaned_data)


# 只在第一次导入时注册事件
if not _events_registered:
    aps_pl_status_a2e_event = ApsEvent(event_type=DbEventType.PL_STATUS_A2E, description="下达生产工单")
    aps_pr_status_a2e_event = ApsEvent(event_type=DbEventType.PR_STATUS_A2E, description="下达采购申请")
    # aps_pl_typeto_mo_event = ApsEvent(event_type=DbEventType.PL_TYPETO_MO, description="PL 变更为 MO")
    aps_pr_deleted_event = ApsEvent(event_type=DbEventType.PR_DELETED, description="删除采购申请")
    aps_new_batchlog_event = ApsEvent(event_type=DbEventType.NEW_BATCHLOG, description="收到批处理任务", batch_size=1, quiet_window=1)
    aps_mat_wc_insert_event = ApsEvent(event_type=DbEventType.MAT_WC_INSERT, description="新增工艺路线", batch_size=100000, quiet_window=5)
    aps_workcenter_insert_event = ApsEvent(event_type=DbEventType.WORKCENTER_INSERT, description="新增工作中心", batch_size=100000, quiet_window=5)
    aps_mo_release_success_event = ApsEvent(event_type=DbEventType.MO_RELEASE_SUCCESS, description="生产工单首推成功")

    _events_registered = True
    logger.success("数据库事件注册", "", "所有事件已成功注册")
else:
    logger.debug("数据库事件注册", "", "事件已经注册，跳过重复注册")


#################################################################################
# ⬇️事件处理函数
#################################################################################
@binlog_listener.on_update_for_table("t_supply", database=MYAPS_MAIN_DB)
def handle_update_supply(database: str, table: str, data: dict, data_diff: dict):
    """处理t_supply表的更新事件"""
    from globalobjects.trace import new_trace_id
    new_trace_id()  # 全链路追踪：binlog 事件驱动链路打戳
    try:
        data_before = dict_to_lower_keys(data['old'])
        type_before = data_before['type']
        status_before = data_before['status']
        firstpush_before = data_before.get('apiex_firstpush')
        
        data_now = dict_to_lower_keys(data['new'])
        type_now = data_now['type']
        status_now = data_now['status']
        firstpush_now = data_now.get('apiex_firstpush')

        
        match (type_now, status_now, type_before, status_before, firstpush_before, firstpush_now):
            # PL 和 MO 都支持进入事件处理逻辑
            case ('PL' | 'MO', 'A2E', _, 'NEW' | 'CRE', _, _):
                # plno = data_now['supplyno']
                aps_pl_status_a2e_event.add_event(data_now)

            # case ('MO', _, 'PL', _, _, _):
            #     aps_pl_typeto_mo_event.add_event(data_now)

            # MO 首次对外推送成功：apiex_firstpush 从空（NULL/空串等）变为非空
            case ('MO', _, _, _, firstpush_before, firstpush_now) if not firstpush_before and firstpush_now:
                aps_mo_release_success_event.add_event(data_now)

            case ('PR', 'A2E', 'PR', 'NEW' | 'CRE', _, _):
                # prno = data_now['supplyno']
                aps_pr_status_a2e_event.add_event(data_now)

    except Exception as e:
        logger.fail("处理t_supply更新事件", "", str(e))


@binlog_listener.on_insert_for_table("t_batchlog", database=MYAPS_MAIN_DB)
def handle_insert_batchlog(database: str, table: str, data: dict):
    """处理t_batchlog表的插入事件"""
    from globalobjects.trace import new_trace_id
    new_trace_id()  # 全链路追踪：binlog 事件驱动链路打戳
    try:
        new_data = dict_to_lower_keys(data['new'])
        task = new_data['task']
        target = new_data['target']
        if task == 'API' and target == 'SENT':
            aps_new_batchlog_event.add_event(new_data)
    except Exception as e:
        logger.fail("处理t_batchlog插入事件", "", str(e))


@binlog_listener.on_insert_for_table("t_mat_wc", database=MYAPS_MAIN_DB)
def handle_insert_mat_wc(database: str, table: str, data: dict):
    """处理t_mat_wc表的插入事件"""
    from globalobjects.trace import new_trace_id
    new_trace_id()  # 全链路追踪：binlog 事件驱动链路打戳
    try:
        new_data = dict_to_lower_keys(data['new'])
        aps_mat_wc_insert_event.add_event(new_data)
    except Exception as e:
        logger.fail("处理工艺路线插入事件", "", str(e))


@binlog_listener.on_insert_for_table("t_workcenter", database=MYAPS_MAIN_DB)
def handle_insert_workcenter(database: str, table: str, data: dict):
    """处理t_workcenter表的插入事件"""
    from globalobjects.trace import new_trace_id
    new_trace_id()  # 全链路追踪：binlog 事件驱动链路打戳
    try:
        new_data = dict_to_lower_keys(data['new'])
        aps_workcenter_insert_event.add_event(new_data)
    except Exception as e:
        logger.fail("处理工作中心插入事件", "", str(e))


# @binlog_listener.on_insert_for_table("t_supply", database=MYAPS_MAIN_DB)
# def handle_insert_supply(database: str, table: str, data: dict):
#     """处理t_supply表的插入事件"""
#     try:
#         from apps.data_opt.components import ApsHelper

#         new_data = dict_to_lower_keys(data['new'])
#         type_ = new_data['type']
#         # status_now = new_data['status']

#         if type_ == 'PR':
#             aps_pr_status_a2e_event.add_event(new_data)
#     except Exception as e:
#         logger.fail("处理t_supply插入事件", "", str(e))
   


# @binlog_listener.on_delete_for_table("t_supply", database=MYAPS_MAIN_DB)
# def handle_delete_supply(database: str, table: str, data: dict):
#     """处理t_supply表的删除事件"""
#     from apps.data_opt.components import ApsHelpers

#     deleted_data = dict_to_lower_keys(data)
#     type_ = deleted_data['type']
#     status_now = deleted_data['status']

    # if type_ == 'PR':
    #     # TODO 当 PR 单据被删除时，删除 ERP 中的采购申请单据
    #     aps_pr_deleted_event.add_event(deleted_data)



#################################################################################
# 项目事件处理发送
#################################################################################

# async def handle_event(event_type: str, event_data: Optional[List[Dict]]):
#     if not event_data:
#         return

#     async def process_event():
#         try:
#             event_handler_name = f"batch_handle_{event_type}"
#             event_handler = getattr(project_client, event_handler_name)
#             if event_handler:
#                 await event_handler(event_data)
#         except Exception as e:
#             logger.warning(f"{project_client.__name__} 未能处理 {event_type} 事件: {str(e)}")

#     import asyncio
#     asyncio.create_task(process_event())
#     return {"status": "success"}