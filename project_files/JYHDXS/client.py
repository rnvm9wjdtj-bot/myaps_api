"""江阴海达橡塑"""

from re import A

import requests, uuid, asyncio, json, httpx
import pandas as pd
from datetime import datetime, timedelta
from typing import List, Dict, Union, Optional, Tuple

from contextlib import asynccontextmanager
from fastapi import status
from dateutil.relativedelta import relativedelta

from core.settings import MYAPS_DB_SET, MYAPS_MAIN_DB, THIS_BASE_URL, SCHEDULER_HOUR
from globalobjects import globalconst as gc
from .._base import (
    get_scheduler_minute, async_rate_limit, CacheItem,
    ApsPayloadSponsor, EventResultPoster, CLIENT_LOGGER, standard_response, get_session, get_async_session, event_batch_handler,
    CompensationDispatch,
    cron_task, db_delete, db_bupsert, db_query, PROJECT_JSON_FILE, pdv,
)




#################################################################################
# ⬇️对象及项目参数
#################################################################################

erp = PROJECT_JSON_FILE.get("erp", {})
sap_url1 = erp.get("base_url", "") + '/zrestful_test2?sap-client=800'  # 库存
sap_url2 = erp.get("base_url", "") + '/zrestful_plan?sap-client=' + erp.get("sap-client")  # 计划
werks = erp.get("werks", "")
sap_username = erp.get("username", "")
sap_password = erp.get("password", "")

# API 超时配置
API_TIMEOUT = 1800.0  # API 调用超时（秒）

# SAP 异步客户端（用于 sap_post 异步调用，避免线程池阻塞与超时后线程不释放问题）
_sap_async_client = httpx.AsyncClient(
    auth=httpx.BasicAuth(sap_username, sap_password),
    timeout=httpx.Timeout(connect=15, read=API_TIMEOUT, write=API_TIMEOUT, pool=15),
    transport=httpx.AsyncHTTPTransport(
        retries=3,  # 恢复瞬时连接错误自动重试（与旧 requests Session 的 Retry 对齐）
        limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
    ),
)
try:
    from apps.common.monitor.http_client_wrapper import HTTPAsyncMonitorWrapper
    # 包装监控，恢复 SAP 请求的出站 HTTP 监控记录（与 get_async_session 一致）
    sap_async_client = HTTPAsyncMonitorWrapper(_sap_async_client)
except Exception as e:
    CLIENT_LOGGER.warning("SAP异步客户端", f"监控包装初始化失败，降级为裸客户端: {e}")
    sap_async_client = _sap_async_client

_SAP_RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
_SAP_MAX_RETRIES = 3
_SAP_RETRY_BACKOFF = 1.0
_SAP_CONNECT_TIMEOUT = 15
_SAP_READ_TIMEOUT = 170
# 投料分批拉取：批间间隔（秒），节流防止压垮 SAP 网关
_SAP_INPUT_BATCH_INTERVAL = 1.5
# 投料分批拉取：单批次协程超时（秒）
_SAP_INPUT_BATCH_TIMEOUT = 180


async def _sap_get_with_retry(url: str, headers: dict):
    """SAP GET 请求，对 5xx/429 状态码应用层重试（httpx transport retries 仅覆盖连接级错误）。"""
    for attempt in range(_SAP_MAX_RETRIES + 1):
        resp = await sap_async_client.get(
            url=url,
            headers=headers,
            timeout=httpx.Timeout(connect=_SAP_CONNECT_TIMEOUT, read=_SAP_READ_TIMEOUT, write=_SAP_CONNECT_TIMEOUT, pool=_SAP_CONNECT_TIMEOUT),
        )
        if resp.status_code == status.HTTP_200_OK:
            return resp
        if resp.status_code in _SAP_RETRY_STATUS_CODES and attempt < _SAP_MAX_RETRIES:
            backoff = _SAP_RETRY_BACKOFF * (2 ** attempt)
            CLIENT_LOGGER.warning("SAP请求重试", f"状态码{resp.status_code}", f"第{attempt + 1}次重试，等待{backoff}s")
            await asyncio.sleep(backoff)
            continue
        raise Exception(f"SAP返回状态码{resp.status_code}: {resp.text}")
    raise Exception("SAP请求重试耗尽")


mes = PROJECT_JSON_FILE.get("mes", {})
mes_url = mes.get("base_url", "")


srm = PROJECT_JSON_FILE.get("srm", {})
srm_url = srm.get("base_url", "")
srm_headers = {
    "Authorization": srm.get("Authorization", ""),
    "Content-Type": "application/json",
}
# 同步HTTP会话（已废弃，仅保留用于向后兼容）
# 注意：push_pr 函数已改造为异步实现，不再使用此同步会话
srm_session = get_session()
srm_session.headers.update(srm_headers)
srm_field_map = {
    "materialno": "material_no", "description": "description", "size": "size",
    "type": "type", "abc": "abc", "planner": "planner", "datestr": "datestr",
    "物料来源": "name", "首期库存": "stock_qty", "累计盈余": "cumulative_balance",
    "期间合计需求": "total_demand", "期间合计供应": "total_supply", "期间盈余": "daily_balance",
    "期间": "original_datestr", "期间要货数": "current_order_quantity",
    "期初盈余": "initial_surplus", "期末盈余": "last_surplus", "要求交期": "datestr",
}


def get_srm_config() -> Dict:
    """
    获取SRM配置
    
    从project.json读取SRM配置，返回配置字典
    
    Returns:
        Dict: SRM配置字典，包含：
            - timeout: HTTP请求总超时时间（秒）
            - connect_timeout: 连接超时时间（秒）
            - read_timeout: 读取超时时间（秒）
            - pool_size: 连接池大小
            - url: SRM基础URL
            - headers: 请求头（包含认证信息）
    
    Raises:
        ValueError: 如果SRM配置缺失或非法
    """
    srm_config = PROJECT_JSON_FILE.get("srm", {})
    
    timeout = srm_config.get("timeout", 360)
    connect_timeout = srm_config.get("connect_timeout", 10)
    read_timeout = srm_config.get("read_timeout", 360)
    pool_size = srm_config.get("pool_size", 10)
    
    if not (30 <= timeout <= 600):
        CLIENT_LOGGER.warning("SRM配置", f"timeout={timeout} 超出范围[30, 600]，使用默认值 360")
        timeout = 360
    
    if not (1 <= connect_timeout <= 60):
        CLIENT_LOGGER.warning("SRM配置", f"connect_timeout={connect_timeout} 超出范围[1, 60]，使用默认值 10")
        connect_timeout = 10
    
    if not (30 <= read_timeout <= 600):
        CLIENT_LOGGER.warning("SRM配置", f"read_timeout={read_timeout} 超出范围[30, 600]，使用默认值 360")
        read_timeout = 360
    
    if not (1 <= pool_size <= 100):
        CLIENT_LOGGER.warning("SRM配置", f"pool_size={pool_size} 超出范围[1, 100]，使用默认值 10")
        pool_size = 10
    
    config = {
        "timeout": timeout,
        "connect_timeout": connect_timeout,
        "read_timeout": read_timeout,
        "pool_size": pool_size,
        "url": srm_config.get("base_url", ""),
        "headers": {
            "Authorization": srm_config.get("Authorization", ""),
            "Content-Type": "application/json",
        },
    }
    
    if not config["url"]:
        raise ValueError("SRM配置缺失：srm.base_url 未配置")
    
    if not config["headers"].get("Authorization"):
        CLIENT_LOGGER.warning("SRM配置", "Authorization 未配置，可能导致认证失败")
    
    CLIENT_LOGGER.debug(f"SRM配置加载完成: timeout={config['timeout']}s, pool_size={config['pool_size']}")
    return config


async def get_srm_async_session():
    """SRM异步会话单例，首次调用时初始化"""
    session = getattr(get_srm_async_session, '_session', None)
    if session is not None:
        return session
    
    lock = getattr(get_srm_async_session, '_lock', None)
    if lock is None:
        lock = asyncio.Lock()
        get_srm_async_session._lock = lock
    
    async with lock:
        session = getattr(get_srm_async_session, '_session', None)
        if session is not None:
            return session
        
        c = get_srm_config()
        get_srm_async_session._session = await get_async_session(
            pool_connections=c["pool_size"], pool_maxsize=c["pool_size"],
            connect_timeout=c["connect_timeout"], read_timeout=c["read_timeout"],
        )
        CLIENT_LOGGER.debug(f"创建SRM异步会话: pool_size={c['pool_size']}, timeout={c['timeout']}s")
        return get_srm_async_session._session


async def async_post_to_srm(url: str, json_data: dict) -> dict:
    """
    向SRM发送异步POST请求（复用单例会话，支持监控记录）
    
    Args:
        url: 请求URL（完整URL）
        json_data: JSON请求数据
    
    Returns:
        dict: 响应JSON数据
    
    Raises:
        asyncio.TimeoutError: 请求超时
        httpx.HTTPError: 连接异常
        json.JSONDecodeError: 响应解析异常
    """
    session = await get_srm_async_session()
    config = get_srm_config()
    try:
        response = await session.post(
            url, 
            json=json_data, 
            headers=config["headers"],
            timeout=httpx.Timeout(config["timeout"], connect=config["connect_timeout"])
        )
        return response.json()
    except json.JSONDecodeError as e:
        CLIENT_LOGGER.fail("SRM请求", f"响应解析失败: {str(e)}", f"原始响应: {response.text[:500]}")
        raise

#################################################################################
# ⬇️项目可复用逻辑
#################################################################################

async def sap_post(url: str, interface_id: str, data: dict, timeout: float = API_TIMEOUT):
    """
    向SAP系统发送POST请求（异步）
    url: 请求URL
    interface_id: 接口ID
    data: 请求数据
    timeout: 读取超时时间（秒）
    """
    headers = {
            "INTF_ID": interface_id,
            "SRC_SYSTEM": "APS", 
            "DEST_SYSTEM": "SAP",
            "SRC_MSGID": str(uuid.uuid4()).replace("-", ""),
            "BACKUP1": "",
            "BACKUP2": ""
    }
    response = await sap_async_client.post(
        url,
        headers=headers,
        json={"HEAD": headers, "BODY": [data]},
        timeout=httpx.Timeout(connect=15, read=timeout, write=timeout, pool=15),
    )

    response_json = {}
    if response.status_code == status.HTTP_200_OK:
        try:
            response_json = response.json()
            # CLIENT_LOGGER.success("POST请求", f"状态码{response.status_code}", f"响应{response_json}")
        except Exception as e:
            CLIENT_LOGGER.fail("POST请求", f"状态码{response.status_code}", f"解析JSON失败: {str(e)}")
            CLIENT_LOGGER.fail("POST请求", f"状态码{response.status_code}", f"响应文本: {response.text}")
            pass
    else:
        CLIENT_LOGGER.fail("POST请求", f"状态码{response.status_code}", f"响应{response.text}")
    return {
        'status_code': response.status_code,
        'response_text': response.text,
        'response_json': response_json
    }


async def close_sap_async_client():
    """关闭SAP异步客户端，释放连接池资源（应用关闭阶段调用）"""
    if sap_async_client is not None:
        try:
            await sap_async_client.aclose()
            CLIENT_LOGGER.debug("SAP异步客户端", "已关闭")
        except Exception as e:
            CLIENT_LOGGER.warning("SAP异步客户端", f"关闭失败: {e}")


class StockManager:
    """库存数据管理：SAP库存 + MTO + MI投料全量同步"""

    @staticmethod
    def _split_month_ranges(i_datum_f: str, i_datum_t: str) -> List[Tuple[str, str]]:
        """将YYYYMMDD日期区间按自然月切分为不重叠的子区间列表（投料分批拉取用）"""
        ranges = []
        cur = datetime.strptime(i_datum_f, '%Y%m%d')
        end = datetime.strptime(i_datum_t, '%Y%m%d')
        while cur <= end:
            month_end = (cur.replace(day=1) + relativedelta(months=1)) - timedelta(days=1)
            seg_end = min(month_end, end)
            ranges.append((cur.strftime('%Y%m%d'), seg_end.strftime('%Y%m%d')))
            cur = seg_end + timedelta(days=1)
        return ranges

    @staticmethod
    async def get_sap_input_stock() -> Optional[pd.DataFrame]:
        """
        从SAP获取生产投料数据(全量)，视为一般库存ST。
        起始时间: MO工单最早创建时间；截止时间: 当天。
        区间按自然月分批拉取（单批耗时恒定，规避区间随时间增长导致的SAP超时）；
        行级过滤与符号赋值逐批执行，跨批concat后统一聚合（sum满足结合律，与一次全量拉取语义等价）。
        白名单过滤: AUFNR不在MO白名单的MI数据剔除。
        """
        try:
            mo_result = await db_query(
                db_name=MYAPS_MAIN_DB,
                model_or_tablename="t_supply",
                select="SupplyNo,Create_Date",
                filter_string="`Type`='MO'",
                order_string="Create_Date ASC",
                page_size=10000,
            )
        except Exception as e:
            CLIENT_LOGGER.fail("生产投料同步", "MO白名单查询失败，跳过MI投料取数", str(e))
            return None
        if not mo_result.data:
            CLIENT_LOGGER.info("生产投料同步", "无MO工单，跳过投料取数")
            return None
        mo_whitelist = {row['supplyno'] for row in mo_result.data}
        earliest = mo_result.data[0]['create_date']
        if isinstance(earliest, str):
            i_datum_f = datetime.strptime(earliest[:10], '%Y-%m-%d').strftime('%Y%m%d')
        else:
            i_datum_f = earliest.strftime('%Y%m%d')
        i_datum_t = datetime.now().strftime('%Y%m%d')

        if i_datum_f > i_datum_t:
            CLIENT_LOGGER.info("生产投料同步", f"区间{i_datum_f}~{i_datum_t}为空，跳过")
            return None

        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        async def fetch_input_range(f: str, t: str) -> pd.DataFrame:
            """拉取单个自然月区间的投料明细，做行级过滤与字段赋值（聚合由调用方跨批统一执行）"""
            resp = await _sap_get_with_retry(
                url=sap_url1,
                headers={
                    'interface': 'order_material_input',
                    'werks': werks,
                    'i_datum_f': f,
                    'i_datum_t': t,
                },
            )
            response = resp.json()
            data = response.get('data', [])
            if not data:
                return pd.DataFrame()
            df = pd.DataFrame(data)
            df = df.astype({
                'werks': 'str', 'matnr': 'str', 'aufnr': 'str',
                'menge': 'float64', 'bwart': 'str',
            })
            df = df[df['bwart'].isin(['261', '262'])]
            if df.empty:
                return pd.DataFrame()
            before = len(df)
            df = df[df['aufnr'].isin(mo_whitelist)]
            filtered = before - len(df)
            if filtered > 0:
                CLIENT_LOGGER.info("生产投料同步", f"白名单过滤: 剔除{filtered}条(AUFNR不在MO白名单)", f"区间{f}~{t}")
            if df.empty:
                return pd.DataFrame()
            # avail_qty 符号规则：为防止接口返回的 menge 符号不可靠（261/262 均可能带负号），
            # 故统一取 abs 后按移动类型赋业务符号（上游已过滤仅剩 261/262）：
            #   261 → +abs(menge)  投料，加回作为虚拟库存
            #   262 → -abs(menge)  冲销，不作虚拟库存
            abs_qty = df['menge'].abs()
            df['avail_qty'] = abs_qty.where(df['bwart'] == '261', -abs_qty)
            df['supplyno'] = 'MI-' + df['matnr'] + '-' + df['werks']
            df['materialno'] = df['matnr']
            df['type'] = gc.SupplyTypeEnum.ST
            df['priority'] = 0
            df['avail_date'] = now_str
            df['dt_req'] = now_str
            df['status'] = gc.OrderStatusEnum.NEW
            df['category'] = ''
            df['create_date'] = now_str
            df['itemno'] = pdv.ITEMNO
            return df

        # 分批拉取（fail-fast：任一批失败/超时则整体放弃，保持全量替换ST的完整性语义）
        month_ranges = StockManager._split_month_ranges(i_datum_f, i_datum_t)
        total_batches = len(month_ranges)
        frames: List[pd.DataFrame] = []
        for idx, (f, t) in enumerate(month_ranges, start=1):
            if idx > 1:
                await asyncio.sleep(_SAP_INPUT_BATCH_INTERVAL)
            try:
                df_part = await asyncio.wait_for(
                    fetch_input_range(f, t), timeout=_SAP_INPUT_BATCH_TIMEOUT,
                )
            except asyncio.TimeoutError:
                CLIENT_LOGGER.fail("生产投料同步", "分批拉取投料数据超时", f"批次{idx}/{total_batches}, 区间{f}~{t}, 超过{_SAP_INPUT_BATCH_TIMEOUT}秒")
                return None
            except Exception as e:
                CLIENT_LOGGER.fail("生产投料同步", "分批拉取投料数据失败", f"批次{idx}/{total_batches}, 区间{f}~{t}: {e}")
                return None
            if df_part.empty:
                continue
            frames.append(df_part)
            CLIENT_LOGGER.info("生产投料同步", f"批次{idx}/{total_batches}拉取完成", f"区间{f}~{t}, {len(df_part)}条")

        if not frames:
            CLIENT_LOGGER.info("生产投料同步", f"区间{i_datum_f}~{i_datum_t}无投料数据", f"共{total_batches}批")
            return None

        # 跨批统一聚合：avail_qty求和满足结合律，与一次全量拉取后聚合等价
        df_input = (pd.concat(frames, ignore_index=True)
                    .groupby(['supplyno'], as_index=False)
                    .agg({
                        'materialno': 'first', 'avail_qty': 'sum', 'type': 'first',
                        'avail_date': 'first', 'dt_req': 'first', 'priority': 'first',
                        'status': 'first', 'category': 'first', 'create_date': 'first', 'itemno': 'first',
                    }))

        CLIENT_LOGGER.success("生产投料同步", f"获取{len(df_input)}条投料虚拟库存", f"区间{i_datum_f}~{i_datum_t}, 白名单{len(mo_whitelist)}个, 共{total_batches}批")
        return df_input

    @staticmethod
    async def refresh(dbs: str = MYAPS_DB_SET):
        """刷新库存：SAP库存+MTO+MI投料 全量替换Type='ST'"""
        async def get_sap_stock_data_async():
            now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            resp = await _sap_get_with_retry(
                url=sap_url1,
                headers={'interface': 'stock', 'werks': werks},
            )
            sap_stock_response = resp.json()
            sap_st_data = sap_stock_response.get('data', [])
            if not sap_st_data:
                CLIENT_LOGGER.fail("刷新库存任务", "SAP库存接口返回空数据", "data为空，跳过本次刷新")
                return pd.DataFrame()
            df_sap_st = pd.DataFrame(sap_st_data)
            df_sap_st = df_sap_st.astype({
                'werks': 'str', 'matnr': 'str', 'lgort': 'str',
                'labst': 'int32', 'labst2': 'int32', 'charg': 'str',
            })
            df_sap_st['avail_qty'] = df_sap_st['labst'] + df_sap_st['labst2']
            df_sap_st['supplyno'] = df_sap_st['matnr'] + '-' + df_sap_st['werks']
            df_sap_st['type'] = gc.SupplyTypeEnum.ST
            df_sap_st['priority'] = 0
            df_sap_st['avail_date'] = now
            df_sap_st['dt_req'] = now
            df_sap_st['status'] = gc.OrderStatusEnum.NEW
            df_sap_st['category'] = ''
            df_sap_st['create_date'] = now
            df_sap_st = (df_sap_st
                            .groupby(['supplyno'], as_index=False)
                            .agg({
                                'matnr': 'first', 'avail_qty': 'sum', 'type': 'first',
                                'avail_date': 'first', 'dt_req': 'first', 'priority': 'first',
                                'status': 'first', 'category': 'first', 'create_date': 'first',
                            }))
            df_sap_st = df_sap_st.rename(columns={'matnr': 'materialno'})
            df_sap_st['itemno'] = pdv.ITEMNO
            return df_sap_st

        CLIENT_LOGGER.start("刷新库存任务")
        mto_vir_st = await ApsPayloadSponsor.mto_workreport_to_virtual_stock()

        try:
            df_sap_st = await asyncio.wait_for(get_sap_stock_data_async(), timeout=180)
        except asyncio.TimeoutError:
            CLIENT_LOGGER.fail("刷新库存任务", "获取SAP库存数据超时", "超过180秒")
            return
        except Exception as e:
            CLIENT_LOGGER.fail("刷新库存任务", "获取SAP库存数据失败", str(e))
            return

        df_input_vir = await StockManager.get_sap_input_stock()

        parts = [df_sap_st]
        if mto_vir_st is not None:
            parts.append(mto_vir_st)
        if df_input_vir is not None:
            parts.append(df_input_vir)
        stock_data_total = pd.concat(parts, axis=0, ignore_index=True)

        stock_data_total.fillna('', inplace=True)
        try:
            await ApsPayloadSponsor.refresh_supply(stock_data_total.to_dict(orient='records'), dbs=dbs)
        except Exception:
            CLIENT_LOGGER.fail("刷新库存任务", "全量替换供应数据失败", "")
            raise


async def push_pr(period: int = 30, groupdates: List[str] | str = None):
    """
    推送要货计划到SRM（分批发送）
    
    Args:
        period: 期间（天数），默认30天
        groupdates: 指定日期列表，可选
    
    Note:
        已改造为异步HTTP请求，不阻塞事件循环。
        采用分批发送策略，每批100条数据，避免超时。
    """
    try:
        if groupdates:
            if isinstance(groupdates, list):
                groupdates = ','.join(groupdates)
        
        # 查询数据
        pr_data = await ApsPayloadSponsor.get_dategrouped_pr(db_name=MYAPS_MAIN_DB, period=period, field_map=srm_field_map, groupdates=groupdates)
        
        # 数据验证
        if not pr_data or len(pr_data) == 0:
            CLIENT_LOGGER.warning("推送要货计划到SRM", "查询数据为空", f"period={period}天, groupdates={groupdates}")
            return False
        
        # 补充字段
        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        for item in pr_data:
            item["plant"] = "1000"
            item["bu_code"] = werks
            item["version"] = timestamp
        
        total_count = len(pr_data)
        CLIENT_LOGGER.start(f"推送要货计划到SRM", f"共{total_count}条数据，开始分批发送")
        
        config = get_srm_config()
        url = f"{config['url']}/jbl/service/execute/SRM_RECEIVE_PUSHED_DEMAND_PLAN_SERVICE"
        
        # 并发配置
        batch_size = 100
        max_concurrent = 5  # 最大并发数
        max_retries = 2  # 每批最大重试次数
        batch_interval = 5  # 每批推送间隔（秒），节流防止下游查重更新来不及落库
        
        # 准备所有批次
        batches = []
        for i in range(0, total_count, batch_size):
            batch_num = i // batch_size + 1
            batch_data = pr_data[i:i + batch_size]
            batches.append((batch_num, batch_data))
        
        # 信号量控制并发
        semaphore = asyncio.Semaphore(max_concurrent)

        # 全局节流：保证任意两次请求间隔 >= batch_interval（下游查重落库需要时间）
        next_allowed = asyncio.get_running_loop().time()
        single_interval = 1.0  # 单条降级发送间隔（秒）：触发降级时下游查重通常已命中，竞态窗口小，可缩短间隔

        async def send_single(batch_num: int, rec: dict) -> tuple[int, int]:
            """单条降级发送，返回 (成功数, 失败数)。唯一约束冲突视为记录已存在=成功。"""
            nonlocal next_allowed
            try:
                # 降级单条同样走全局节流，避免条间查重竞态
                now = asyncio.get_running_loop().time()
                wait = next_allowed - now
                if wait > 0:
                    await asyncio.sleep(wait)
                    now = next_allowed
                next_allowed = now + single_interval

                result = await async_post_to_srm(url, {"demand_plan": [rec]})
                body = result.get("body", {})
                status = body.get("status", "").lower()
                message = str(body.get("message", ""))
                if status == "success":
                    return (1, 0)
                if "约束" in message:
                    # 竞态另一方已落库，该记录实际已存在，视为成功（version 每次运行新生成，不降级归类会导致永久失败）
                    CLIENT_LOGGER.info(f"批次 {batch_num} 单条降级", f"记录已存在(唯一约束冲突视为成功): {str(result)[:150]}")
                    return (1, 0)
                CLIENT_LOGGER.fail(f"批次 {batch_num} 单条推送失败", f"响应异常: {str(result)[:200]}, 数据: {json.dumps(rec, ensure_ascii=False, default=str)[:200]}")
                return (0, 1)
            except Exception as e:
                CLIENT_LOGGER.fail(f"批次 {batch_num} 单条推送失败", f"请求异常: {str(e)[:100]}, 数据: {json.dumps(rec, ensure_ascii=False, default=str)[:200]}")
                return (0, 1)

        async def send_batch(batch_num: int, batch_data: list) -> tuple[int, int]:
            """发送单个批次，返回 (成功数, 失败数)"""
            nonlocal next_allowed
            batch_count = len(batch_data)

            async with semaphore:  # 控制并发
                # 请求节流：等到允许发送的时间再发送
                if batch_interval > 0:
                    now = asyncio.get_running_loop().time()
                    wait = next_allowed - now
                    if wait > 0:
                        await asyncio.sleep(wait)
                        now = next_allowed
                    next_allowed = now + batch_interval

                for attempt in range(1 + max_retries):
                    try:
                        CLIENT_LOGGER.info(f"推送批次 {batch_num}", f"发送{batch_count}条数据" + (f"（第{attempt + 1}次尝试）" if attempt > 0 else ""))

                        result = await async_post_to_srm(url, {"demand_plan": batch_data})

                        if result.get("body", {}).get("status", "").lower() == "success":
                            CLIENT_LOGGER.success(f"批次 {batch_num} 推送成功", f"成功{batch_count}条")
                            return (batch_count, 0)

                        # 业务失败（含唯一约束冲突）：降级单条发送，防止一条数据污染整批。
                        # 仅对明确的 error 响应降级；超时场景对端可能已落库整批，不降级避免重复推送。
                        CLIENT_LOGGER.warning(f"批次 {batch_num} 推送失败，降级单条发送", f"响应状态异常: {str(result)[:300]}")
                        ok = fail = 0
                        for rec in batch_data:
                            s, f = await send_single(batch_num, rec)
                            ok += s
                            fail += f
                        if fail == 0:
                            CLIENT_LOGGER.success(f"批次 {batch_num} 单条降级完成", f"成功{ok}条")
                        else:
                            CLIENT_LOGGER.fail(f"批次 {batch_num} 单条降级后仍有失败", f"成功{ok}条, 失败{fail}条")
                        return (ok, fail)

                    except httpx.TimeoutException:
                        if attempt < max_retries:
                            CLIENT_LOGGER.warning(f"批次 {batch_num} 超时重试", f"第{attempt + 1}次超时，准备重试")
                            await asyncio.sleep(1.0)
                        else:
                            CLIENT_LOGGER.warning(f"批次 {batch_num} 推送失败", f"重试{max_retries}次后仍超时, 跳过降级(对端可能已落库), 超时时间: {config['timeout']}秒")
                            return (0, batch_count)

                    except Exception as e:
                        if attempt < max_retries:
                            CLIENT_LOGGER.warning(f"批次 {batch_num} 连接异常重试", f"第{attempt + 1}次异常: {str(e)[:100]}，准备重试")
                            await asyncio.sleep(1.0)
                        else:
                            CLIENT_LOGGER.warning(f"批次 {batch_num} 推送失败", f"重试{max_retries}次后仍连接异常: {str(e)}")
                            return (0, batch_count)

            return (0, batch_count)  # 兜底返回

        # 并发执行所有批次（总超时保护）
        tasks = [send_batch(batch_num, batch_data) for batch_num, batch_data in batches]
        throttle_time = (len(batches) - 1) * batch_interval if batch_interval > 0 else 0  # 节流等待总时长
        fallback_time = len(batches) * batch_size * single_interval  # 降级单条的最坏节流耗时
        total_timeout = config["timeout"] * len(batches) / max_concurrent + throttle_time + fallback_time + 60  # 总超时 = 单批超时 × 批次数 / 并发数 + 节流等待 + 降级耗时 + 缓冲时间
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=total_timeout
            )
        except asyncio.TimeoutError:
            CLIENT_LOGGER.fail("推送要货计划到SRM", f"总执行超时（{total_timeout}秒）", f"已发送批次可能部分成功")
            return False
        
        # 统计结果
        success_count = 0
        fail_count = 0
        for result in results:
            if isinstance(result, tuple):
                success, fail = result
                success_count += success
                fail_count += fail
            else:
                # 异常情况
                fail_count += batch_size
        
        # 汇总结果
        if fail_count == 0:
            CLIENT_LOGGER.success(f"推送要货计划到SRM完成", f"全部成功：{success_count}条")
            return True
        else:
            CLIENT_LOGGER.warning(f"推送要货计划到SRM完成", f"部分失败：成功{success_count}条，失败{fail_count}条")
            return False
        
    except Exception as e:
        CLIENT_LOGGER.exception("推送要货计划到SRM", f"未知异常: {str(e)}")
        return False


async def push_weekpr_to_srm():
    CLIENT_LOGGER.start("推送周要货计划到SRM任务")
    success = await push_pr(period=30)
    if success:
        CLIENT_LOGGER.success("推送周要货计划到SRM任务", "", "执行完成")
    else:
        CLIENT_LOGGER.fail("推送周要货计划到SRM任务", "", "执行失败")


async def push_monthpr_to_srm():
    CLIENT_LOGGER.start("推送月度要货计划到SRM任务")
    date_list = [
        (datetime.now().replace(day=1) + relativedelta(months=i + 1) - relativedelta(days=1)).strftime('%Y-%m-%d')
        for i in range(3)
    ]
    success = await push_pr(period=90, groupdates=date_list)
    if success:
        CLIENT_LOGGER.success("推送月度要货计划到SRM任务", "", "执行完成")
    else:
        CLIENT_LOGGER.fail("推送月度要货计划到SRM任务", "", "执行失败")


#################################################################################
# ⬇️定时任务设置
#################################################################################

@cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute(), description="刷新库存数据")
async def task_refresh_stock():
    # 异常不再吞掉：re-raise 让调度器记红（EVENT_JOB_ERROR），前端执行历史显示失败徽章
    await StockManager.refresh()



@cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute(2), description="确认报工")
async def task_confirm_workreport():
    await ApsPayloadSponsor.confirm_workreport()



CHANGED_MO_POLL_INTERVAL_MINUTES = 10

@cron_task(minute=f"*/{CHANGED_MO_POLL_INTERVAL_MINUTES}", description="查询有变化的工单号")
async def task_push_changed_mo():
    # 不传时间：横向比对 Sys_Stamp > ApiEx_LastPush，直接查所有未推送变更
    # 日志已集成在 get_changed_mo 内部
    result = await ApsPayloadSponsor.get_changed_mo(db_name=MYAPS_MAIN_DB)
    if not result["supplynos"]:
        return
    # 模拟推送：一次性 POST 全部 supplynos 到本机 /api/mock/push（对方接口完成后替换为真实推送）
    success_supplynos = []
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{THIS_BASE_URL}/api/mock/push",
                content=json.dumps({"supplynos": result["supplynos"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                timeout=30,
            )
        if resp.status_code == 200:
            success_supplynos = result["supplynos"]
        else:
            CLIENT_LOGGER.fail("模拟推送", "批量", f"HTTP {resp.status_code}")
    except Exception as e:
        CLIENT_LOGGER.fail("模拟推送", "批量", str(e))
    # 只推进推送成功的水位
    if success_supplynos:
        await ApsPayloadSponsor.advance_mo_lastpush(
            success_supplynos,
            db_name=MYAPS_MAIN_DB,
            max_sys_stamp=result["snapshot"],
        )


@cron_task(hour=0, minute=30, description="推送周要货计划到SRM", allow_manual_trigger=False)  # 日初00:05刷新库存(含投料)后执行
async def task_push_weekpr_to_srm():
    await push_weekpr_to_srm()


@cron_task(day=1, hour=1, minute=0, description="推送月度要货计划到SRM", allow_manual_trigger=False)  # 日初库存刷新后执行，错开周推送(00:30)
async def task_push_seasonpr_to_srm():
    await push_monthpr_to_srm()


#################################################################################
# ⬇️APS事件
#################################################################################
from .remind import ops_reminder, bus_reminder


@event_batch_handler(reminder=bus_reminder)
async def batch_handle_pl_status_a2e(event_data_list: List[Dict], _erp: EventResultPoster, description="PL 单据下达"):
    """
    Args:
        event_data_list: 事件数据，由数据库事件触发时注入
        _erp: EventResultPoster 实例，用于变更APS数据，由装饰器注入
        description: 事件描述，会被装饰器捕获，邮件头文字
    """

    @async_rate_limit()
    async def handle_pl_status_a2e(event_data: Dict, _aps: ApsPayloadSponsor):
        """
        处理单个PL状态变为A2E事件
        Args:
            event_data: 事件数据，由主函数注入
            _aps: ApsPayloadStorage 实例，用于获取APS数据或缓存，由主函数注入
        """

        if isinstance(event_data, str):
            supplyno = event_data
        else:
            supplyno = event_data['supplyno']

        data = None
        try:
            supplymo_detaildata = await _aps.get_supplymo_detaildata(supplyno=supplyno)

            dt_start = supplymo_detaildata.get('dt_ordstart')
            dt_end = supplymo_detaildata.get('dt_ordend')
            
            if not dt_start or not dt_end:
                CLIENT_LOGGER.fail("日期字段为空", supplyno, f"dt_ordstart={dt_start}, dt_ordend={dt_end}")
                await _erp.mo_release_failed(native_plno=supplyno, msg=f"日期字段为空: dt_ordstart={dt_start}, dt_ordend={dt_end}", push_data=data, msg_from='ERP')
                return
            
            start_datetime: str = dt_start.split(" ")[0]
            end_datetime: str = dt_end.split(" ")[0]
            orderwc: list = supplymo_detaildata.get(gc.StaticString.MO_OP_KEY.value, [])

            data = {
                "WERKS": werks,  # 工厂
                "MATNR": supplymo_detaildata['materialno'],
                "AUART": "ZP01",  # 订单类型
                "VERID": "SAP",    # 生产版本
                "GSTRP": start_datetime,  # 基本开始日期
                "GLTRP": end_datetime,  # 基本完成日期
                "GAMNG": supplymo_detaildata['avail_qty'],  # 总订单数量
                "WEMPF": "SAP",  # 产线代码
                "BACKUP1": ','.join([i['workcenter'] for i in orderwc]),
                "BACKUP2": supplyno,

            }

            try:
                sap_response = await sap_post(sap_url2, "ZPP_PLAN_ORD_CREATE", data, API_TIMEOUT)
            except httpx.TimeoutException:
                await _erp.mo_release_failed(native_plno=supplyno, msg=f"SAP API 调用超时（{API_TIMEOUT}秒）", push_data=data, msg_from='ERP')
                return
            except httpx.HTTPError as e:
                await _erp.mo_release_failed(native_plno=supplyno, msg=f"SAP API 调用失败: {str(e)}", push_data=data, msg_from='ERP')
                return
            sap_response_json = sap_response['response_json']
            
            try:
                if 'BODY' in sap_response_json and len(sap_response_json['BODY']) > 0:
                    sap_mo_data = sap_response_json['BODY'][0]
                    
                    if sap_mo_data.get('STATUS') == 'S':
                        # SAP已建单成功，本地回写失败绝不调用 mo_release_failed（避免两边数据分歧）
                        wb_error = None
                        for wb_attempt in range(1, MO_RELEASE_WRITEBACK_RETRIES + 1):
                            try:
                                await _erp.mo_release_success(native_plno=supplyno, mono=sap_mo_data.get('AUFNR'), msg=sap_mo_data.get('MESSAGE'), msg_from='ERP')
                                wb_error = None
                                break
                            except Exception as e:
                                wb_error = e
                                # 仅对瞬时锁错误重试（快速自愈，免等补偿扫描），其他异常重试无意义
                                if not any(code in str(e) for code in MO_RELEASE_WRITEBACK_TRANSIENT_CODES):
                                    break
                                if wb_attempt >= MO_RELEASE_WRITEBACK_RETRIES:
                                    break  # 末次失败不再退避等待
                                # 自愈过程的中间态归 INFO（与 db_manager 重试层降噪口径一致），
                                # WARNING+ 只留需要行动的结果：重试耗尽由下方 fail 兜底
                                CLIENT_LOGGER.info("MO成功回写", supplyno, f"第{wb_attempt}/{MO_RELEASE_WRITEBACK_RETRIES}次回写遇瞬时锁错误，退避重试: {e}")
                                await asyncio.sleep(wb_attempt)
                        if wb_error is not None:
                            # 重试耗尽或非瞬时错误：写补偿标记，由补偿定时任务扫描出站日志重放回写
                            CLIENT_LOGGER.fail("MO成功回写", supplyno, f"本地回写失败，留待补偿扫描重放: {wb_error}")
                            try:
                                await TSupply.filter(supplyno=supplyno).update(
                                    apiex_info=f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {MO_RELEASE_COMPENSATE_MARKER}: {str(wb_error)[:60]}"
                                )
                            except Exception as mark_e:
                                CLIENT_LOGGER.fail("MO成功回写", supplyno, f"补偿标记写入失败，需人工核对: {mark_e}")
                    else:
                        await _erp.mo_release_failed(native_plno=supplyno, msg=sap_mo_data.get('MESSAGE', '未知错误'), push_data=data, msg_from='ERP')
                else:
                    await _erp.mo_release_failed(native_plno=supplyno, msg=f"响应格式不正确: {sap_response['response_text']}", push_data=data, msg_from='ERP')
            except Exception as e:
                await _erp.mo_release_failed(native_plno=supplyno, msg=f"处理响应时出错: {str(e)}", push_data=data, msg_from='ERP')           
        except Exception as e:
            await _erp.mo_release_failed(native_plno=supplyno, msg=f"处理请求时出错: {str(e)}", push_data=data, msg_from='ERP')


    from apps.io_api.models import TSupply
    
    if not event_data_list:
        return
        
    supply_nos = [_['supplyno'] for _ in event_data_list]
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    supply_list = await TSupply.filter(supplyno__in=supply_nos).update(apiex_info=f" {now}{gc.StaticString.PUSHING_MEMO.value}")
    _aps = ApsPayloadSponsor(production_cache_items=[CacheItem.SUPPLY_MO, CacheItem.ORDER_WC])
    cache = await _aps.establish_production_cache(supplynos=supply_nos)
    tasks = [handle_pl_status_a2e(event_data=item, _aps=_aps) for item in event_data_list]
    await asyncio.gather(*tasks, return_exceptions=True)


#################################################################################
# ⬇️MO回写补偿（基于 ApsPayloadSponsor.compensate 通用补偿工具）
#################################################################################

MO_RELEASE_COMPENSATE_INTERVAL_MINUTES = 30         # MO回写补偿扫描的执行间隔（分钟）
MO_RELEASE_WRITEBACK_RETRIES = 3                    # 回写遇瞬时锁错误的内联重试次数（快速自愈，免等补偿扫描）
MO_RELEASE_WRITEBACK_TRANSIENT_CODES = ("(1213", "(1205")   # MySQL 瞬时锁错误码：死锁/锁等待超时
MO_RELEASE_COMPENSATE_LOOKBACK_DAYS = 3             # 扫描回看天数（覆盖跨午夜边界与短暂停机窗口）
MO_RELEASE_COMPENSATE_MARKER = "MO回写失败待补偿"    # 本地回写失败时写入 apiex_info 的补偿标记
MO_RELEASE_DEADLOCK_TEXT = "Deadlock found when trying to get lock"  # 历史死锁分歧数据的 apiex_info 特征文本


@cron_task(minute=f"*/{MO_RELEASE_COMPENSATE_INTERVAL_MINUTES}", description="补偿MO回写（死锁/回写失败数据专项扫描）", allow_manual_trigger=False)
async def task_compensate_mo_release_writeback():
    """扫描 apiex_info 含死锁特征文本或回写失败补偿标记、且推送时间在近 MO_RELEASE_COMPENSATE_LOOKBACK_DAYS 天内的PL，交给通用补偿工具重放回写。"""

    async def _mo_release_response_parser(dto, log_entry):
        """
        单条MO回写补偿回调：只解析SAP响应输出调度契约（回写函数调度与容错由 compensate 编排），
        只做本地回写，绝不向SAP重复建单（AUFNR在手，幂等）。
        返回 None = 跳过该条（需人工核对）。
        """
        resp_json = log_entry.response_body if isinstance(log_entry.response_body, dict) else json.loads(log_entry.response_body or "{}")
        body = resp_json.get('BODY') or []
        if body and body[0].get('STATUS') == 'S':
            # 值级守卫：STATUS=S 但缺 AUFNR 时若放行，回写函数会静默兜底 mono=native_plno，
            # 造成"SAP有单、本地无单号"的假成功分歧——此处补记失败并携带原始响应，交人工介入
            if not body[0].get('AUFNR'):
                return CompensationDispatch(outcome='failed', params={
                    'native_plno': dto.get('supplyno'),
                    'msg': f"SAP响应STATUS=S但缺AUFNR: {str(body[0])[:80]}",
                })
            return CompensationDispatch(params={
                'native_plno': dto.get('supplyno'),
                'mono': body[0].get('AUFNR'),
                'msg': body[0].get('MESSAGE'),
            })
        msg = body[0].get('MESSAGE', 'SAP响应失败') if body else f"响应无BODY: {str(log_entry.response_body)[:100]}"
        return CompensationDispatch(outcome='failed', params={'native_plno': dto.get('supplyno'), 'msg': msg})

    await ApsPayloadSponsor.compensate(
        response_parser=_mo_release_response_parser,
        info_terms=(MO_RELEASE_DEADLOCK_TEXT, MO_RELEASE_COMPENSATE_MARKER),
        doc_type='MO',
        db_name=MYAPS_MAIN_DB,
        url_contains='zrestful_plan',
        request_body_contains_all={'BACKUP2': '{supplyno}'},
        info_lookback_days=MO_RELEASE_COMPENSATE_LOOKBACK_DAYS,
    )


#################################################################################
# ⬇️一键通排批次日志
#################################################################################

# strategy -> handler function 映射表
_STRATEGY_HANDLERS: Dict[str, callable] = {
    '库存': StockManager.refresh,
    # 添加更多策略处理器...
    # '采购': refresh_purchase,
    # '生产': refresh_production,
}

async def batch_handle_new_batchlog(event_data_list: List[Dict]):

    await ApsPayloadSponsor.execute_batchlog(event_data_list[0], _STRATEGY_HANDLERS)