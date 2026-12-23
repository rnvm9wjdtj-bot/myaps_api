"""
无锡西门子燃气轮机
"""

import asyncio
import pandas as pd
from datetime import datetime
from typing import Optional, Dict, Any, ClassVar

from core.settings import MYAPS_DB_SET, MYAPS_MAIN_DB, THIS_BASE_URL, SCHEDULER_HOUR, STAGING_DB_NAME

from globalobjects import globalconst as gc

from apps.data_opt.components.qingflow import (
    QingflowConnection, QingflowSource, model_validator,
    AcceptMaterial, AcceptMatWcBom, AcceptWorkcenter, AcceptMatWcMold, AcceptMold,
    Field, clean_value
)

from .._base import (
    get_scheduler_minute, async_rate_limit, CacheItem,
    ApsPayloadSponsor, EventResultPoster, CLIENT_LOGGER, standard_response, get_session, get_async_session, event_batch_handler,
    cron_task, add_basic_auth_requests, db_delete, db_bupsert, db_query, db_update_by_index, PROJECT_JSON_FILE, pdv,
    TSupply, batch_service_operation, async_service_operation
)


#################################################################################
# ⬇️轻流
#################################################################################
# 从配置文件读取各业务模块的appKey
_qingflow_config = PROJECT_JSON_FILE.get("qingflow", {})
_qingflow_app_keys = _qingflow_config.get("app_keys", {})


class MaterialPullModel(AcceptMaterial):
    """
    物料数据清洗模型（无锡西门子燃气轮机租户专属）

    直接接收轻流原始字段（queTitle为键），在 model_validator 中完成
    字段映射 + 清洗 + 默认值补充，无需独立 field_map。
    """

    size: Optional[str] = Field(None)
    candelay: Optional[str] = Field(None)
    lotsize: Optional[str] = Field(None)

    # 仅比对来源系统提供的字段（ClassVar 避免被 Pydantic 转为私有属性）
    _compare_fields: ClassVar[set] = {"materialno", "description", "size", "candelay", "lotsize", "unit", "price", "groupno"}

    class Config:
        extra = 'allow'

    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        cleaned_values['materialno'] = clean_value(values.get('materialno', ''))
        cleaned_values['description'] = clean_value(values.get('description', ''))
        cleaned_values['size'] = values.get('size')
        cleaned_values['plant'] = values.get('plant') or pdv.MAT_PLANT
        cleaned_values['planner'] = values.get('planner') or pdv.MAT_PLANNER
        cleaned_values['fifo'] = values.get('fifo') or pdv.MAT_FIFO
        cleaned_values['leadday'] = values.get('leadday') or pdv.MAT_LEADDAY_F
        cleaned_values['expday'] = values.get('expday') or 0
        cleaned_values['grday'] = values.get('grday') or 0
        cleaned_values['abc'] = values.get('abc') or gc.AbcEnum.B
        cleaned_values['candelay'] = values.get('candelay') or pdv.MAT_CANDELAY
        cleaned_values['lotsize'] = values.get('lotsize') or pdv.MAT_LOTSIZE
        cleaned_values['unit'] = values.get('unit', '')
        cleaned_values['price'] = values.get('price', 0)
        cleaned_values['groupno'] = values.get('groupno', '')
        cleaned_values['type'] = values.get('type') or gc.EfEnum.F
        cleaned_values['phantom'] = values.get('phantom') or gc.YesNoEnum.NO
        values = cleaned_values
        return values

# 通过工厂方法创建配置好的物料数据源（appKey从配置文件读取，configure内校验）
QingflowMaterial = QingflowSource.configure(
    pydantic_model=MaterialPullModel,
    app_key=_qingflow_app_keys.get("t_material"),
    class_name="QingflowMaterial",
)

smssgtc_qingflow_conn = QingflowConnection()
smssgtc_qingflow_conn.register_source(QingflowMaterial)


async def pull_all_material():
    """拉取所有物料数据"""
    materials = await QingflowMaterial.query_batch()
    return await materials.persist(to_dbtable='t_material', to_dbs=STAGING_DB_NAME, source_system='轻流', mark_missing_removing=True)
    # return await materials.persist(to_dbtable='t_material')



@cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute(0))
async def task_pull_all_material():
    materials = await pull_all_material()
    return materials


class WorkcenterPullModel(AcceptWorkcenter):
    """
    工作中心数据清洗模型（无锡西门子燃气轮机租户专属）
    """

    class Config:
        extra = 'allow'

    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        cleaned_values['workcenter'] = clean_value(values.get('workcenter', ''))
        cleaned_values['workcentername'] = clean_value(values.get('workcentername', ''))
        cleaned_values['pri_wc'] = values.get('pri_wc', pdv.WC_PRIORITY)
        cleaned_values['bottleneck'] = values.get('bottleneck')
        cleaned_values['sortno'] = values.get('sortno')
        cleaned_values['plant'] = values.get('plant', pdv.MAT_PLANT)
        cleaned_values['location'] = values.get('location')
        cleaned_values['finite'] = values.get('finite')
        cleaned_values['type'] = values.get('type')
        cleaned_values['capnum'] = values.get('capnum', pdv.WC_CAPNUM)
        cleaned_values['capmax'] = values.get('capmax', pdv.WC_CAPMAX)
        cleaned_values['worker'] = values.get('worker', pdv.WC_WORKER)
        cleaned_values['setupno'] = values.get('setupno')
        cleaned_values['grpno'] = values.get('grpno')
        cleaned_values['memo'] = values.get('memo')
        return cleaned_values


QingflowWorkcenter = QingflowSource.configure(
    pydantic_model=WorkcenterPullModel,
    app_key=_qingflow_app_keys.get("t_workcenter"),
    class_name="QingflowWorkcenter",
)

smssgtc_qingflow_conn.register_source(QingflowWorkcenter)


async def pull_all_workcenter():
    """拉取所有工作中心数据"""
    workcenters = await QingflowWorkcenter.query_batch()
    return await workcenters.persist(to_dbtable='t_workcenter', to_dbs=STAGING_DB_NAME, source_system='轻流', mark_missing_removing=True)
    # return await workcenters.persist(to_dbtable='t_workcenter')


@cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute(1))
async def task_pull_all_workcenter():
    workcenters = await pull_all_workcenter()
    return workcenters


class WorkcenterMoldPullModel(AcceptMatWcMold):
    """
    机台模具数据清洗模型（无锡西门子燃气轮机租户专属）
    """

    class Config:
        extra = 'allow'

    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        cleaned_values['materialno'] = clean_value(values.get('materialno', ''))
        cleaned_values['workcenter'] = clean_value(values.get('workcenter', ''))
        cleaned_values['itemno'] = clean_value(values.get('itemno'))
        cleaned_values['moldno'] = values.get('moldno', '')
        for _f, _d in (('basesec', 0), ('fixsec', 0), ('priority', 1), ('worker', 0)):
            _v = values.get(_f)
            if _v is None or _v == '' or _v == 'None':
                cleaned_values[_f] = _d
            else:
                try:
                    cleaned_values[_f] = float(_v)
                except (TypeError, ValueError):
                    cleaned_values[_f] = _d
        cleaned_values['memo'] = values.get('memo')
        return cleaned_values


QingflowWorkcenterMold = QingflowSource.configure(
    pydantic_model=WorkcenterMoldPullModel,
    app_key=_qingflow_app_keys.get("t_mat_wc_mold"),
    class_name="QingflowWorkcenterMold",
)

smssgtc_qingflow_conn.register_source(QingflowWorkcenterMold)


async def pull_all_wcmold():
    """拉取所有机台模具数据"""
    molds = await QingflowWorkcenterMold.query_batch()
    return await molds.persist(to_dbtable='t_mat_wc_mold', to_dbs=STAGING_DB_NAME, source_system='轻流', mark_missing_removing=True)
    # return await molds.persist(to_dbtable='t_mat_wc_mold')


@cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute(2))
async def task_pull_all_wcmold():
    molds = await pull_all_wcmold()
    return molds



class BomPullModel(AcceptMatWcBom):
    """
    BOM数据清洗模型（无锡西门子燃气轮机租户专属）

    直接接收轻流原始字段（queTitle为键），在 model_validator 中完成
    字段映射 + 清洗 + 默认值补充。
    """

    class Config:
        extra = 'allow'

    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        cleaned_values['productno'] = clean_value(values.get('productno', ''))
        cleaned_values['matver'] = clean_value(values.get('matver'))
        cleaned_values['itemno'] = clean_value(values.get('itemno'))
        cleaned_values['materialno'] = clean_value(values.get('materialno', ''))
        cleaned_values['qty'] = values.get('qty', 0)
        cleaned_values['scrap'] = values.get('scrap', 0)
        cleaned_values['denominator'] = values.get('denominator')
        return cleaned_values


QingflowBom = QingflowSource.configure(
    pydantic_model=BomPullModel,
    app_key=_qingflow_app_keys.get("t_mat_wc_bom"),
    class_name="QingflowBom",
)

smssgtc_qingflow_conn.register_source(QingflowBom)


async def pull_all_bom():
    """拉取所有BOM数据"""
    bom = await QingflowBom.query_batch()
    return await bom.persist(to_dbtable='t_mat_wc_bom', to_dbs=STAGING_DB_NAME, source_system='轻流', mark_missing_removing=True)
    # return await bom.persist(to_dbtable='t_mat_wc_bom')


@cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute(4))
async def task_pull_all_bom():
    bom = await pull_all_bom()
    return bom


class MoldPullModel(AcceptMold):
    """
    模具主数据清洗模型（无锡西门子燃气轮机租户专属）
    """

    class Config:
        extra = 'allow'

    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        cleaned_values['moldno'] = clean_value(values.get('moldno', ''))
        cleaned_values['moldname'] = clean_value(values.get('moldname', ''))
        cleaned_values['type'] = values.get('type', '')
        cleaned_values['status'] = values.get('status', '')
        cleaned_values['moldnum'] = values.get('moldnum', 1)
        cleaned_values['qty'] = values.get('qty', 1)
        cleaned_values['memo'] = values.get('memo')
        return cleaned_values


if _qingflow_app_keys.get("t_mold"):
    QingflowMold = QingflowSource.configure(
        pydantic_model=MoldPullModel,
        app_key=_qingflow_app_keys["t_mold"],
        class_name="QingflowMold",
    )
    smssgtc_qingflow_conn.register_source(QingflowMold)

    async def pull_all_mold():
        """拉取所有模具主数据"""
        molds = await QingflowMold.query_batch()
        return await molds.persist(to_dbtable='t_mold', to_dbs=STAGING_DB_NAME, source_system='轻流', mark_missing_removing=True)

    @cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute(5))
    async def task_pull_all_mold():
        molds = await pull_all_mold()
        return molds


@cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute())
@async_service_operation(module="定时任务")
async def task_confirm_workreport(description="确认报工"):
    await ApsPayloadSponsor.confirm_workreport()

#################################################################################
# ⬇️MDS额外校验规则
#################################################################################

async def _validate_mat_wc_itemno_length(cleaner, data, staging_id):
    """[SMSSGTC] 工艺路线工序号 itemno 长度必须等于 4 位"""
    # 延迟 import，避免 client.py 加载时触发 MDS 模块链
    from apps.data_opt.mds._base import ErrorType

    itemno = data.get('itemno')
    # itemno 在 schema 中声明为 Optional，允许为空时跳过长度校验
    if not itemno:
        return []
    length = len(str(itemno))
    if length != 4:
        return [cleaner._create_error(
            staging_id,
            ErrorType.BUSINESS_RULE,
            'itemno', itemno,
            f"工序号长度必须为 4 位，当前 {length} 位: {itemno}"
        )]
    return []


# 框架侧 ensure_config_initialized() 会自动读取这两个变量并合并到 STAGING_TABLE_CONFIG
MDS_BUSINESS_RULES_BY_TABLE = {
    "t_mat_wc": [
        {
            "name": "工序号长度校验",
            "description": "itemno 长度必须等于 4 位",
            "validator": _validate_mat_wc_itemno_length,
        },
    ],
}

# 暂未使用，预留批次级扩展点
MDS_CUSTOM_HOOKS_BY_TABLE = {}


#################################################################################
# ⬇️wms
#################################################################################
wms_config = PROJECT_JSON_FILE.get("wms", {})
wms_base_url = wms_config.get("base_url", "")
wms_stock_url = wms_base_url + "/api/erp/queryProductInventory"
wms_outplan_url = wms_base_url + "/api/erp/outPlan"

WMS_OUT_DOC_TYPE_OTHER = 1
WMS_OUT_DOC_TYPE_PPE = 2
WMS_OUT_DOC_TYPE_PUBLIC = 3
WMS_OUT_DOC_TYPE_PURCHASE_RETURN = 4
WMS_OUT_DOC_TYPE_WORK_ORDER_RETURN = 5

WMS_CONNECT_TIMEOUT = 15.0
WMS_READ_TIMEOUT = 60.0
WMS_TOTAL_TIMEOUT = WMS_CONNECT_TIMEOUT + WMS_READ_TIMEOUT

_wms_async_session = None
_wms_async_lock = asyncio.Lock()


async def _get_wms_async_session():
    """获取WMS异步会话单例（基于httpx.AsyncClient，原生异步）"""
    global _wms_async_session
    if _wms_async_session is not None:
        return _wms_async_session
    async with _wms_async_lock:
        if _wms_async_session is not None:
            return _wms_async_session
        _wms_async_session = await get_async_session(
            pool_connections=10, pool_maxsize=20,
            connect_timeout=WMS_CONNECT_TIMEOUT, read_timeout=WMS_READ_TIMEOUT,
        )
        return _wms_async_session


async def refresh_stock(dbs: str=MYAPS_DB_SET):

    """
    刷新库存，先清空supply中类型为ST的数据，再从WMS同步全部产品库存数据

    Args:
        dbs: 对哪些账套生效，多个账套用逗号分隔

    Note:
        原生异步实现，使用httpx.AsyncClient直接发起HTTP请求，无需线程池中转。
        超时保护设置为 WMS_TOTAL_TIMEOUT 秒。
    """
    CLIENT_LOGGER.start("刷新库存任务")

    try:
        session = await _get_wms_async_session()
        wms_response = await asyncio.wait_for(
            session.post(url=wms_stock_url, json={}, headers={"Content-Type": "application/json"}),
            timeout=WMS_TOTAL_TIMEOUT,
        )
        wms_data = wms_response.json()
    except asyncio.TimeoutError:
        CLIENT_LOGGER.fail("刷新库存任务", "获取WMS库存数据超时", f"超过{WMS_TOTAL_TIMEOUT}秒")
        return
    except Exception as e:
        CLIENT_LOGGER.fail("刷新库存任务", "获取WMS库存数据失败", str(e))
        return

    code = wms_data.get('CODE', 0)
    if code != 1:
        msg = wms_data.get('MSG', '未知错误')
        CLIENT_LOGGER.fail("刷新库存任务", "WMS接口返回失败", f"CODE={code}, MSG={msg}")
        return

    rows = wms_data.get('DATA', {}).get('ROWS', [])
    if not rows:
        CLIENT_LOGGER.warning_msg("刷新库存任务", "WMS返回库存数据为空")
        await ApsPayloadSponsor.refresh_supply([], dbs=dbs)
        return

    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    df_wms_st = pd.DataFrame(rows)
    df_wms_st = df_wms_st.astype({
        'PRODUCT_CODE': 'str',
        'PRODUCT_NAME': 'str',
        'PRODUCT_TYPE_CODE': 'str',
        'PRODUCT_TYPE_NAME': 'str',
        'TOTAL_QUANTITY': 'float',
        'PICK_QUANTITY': 'float',
        'AVAILABLE_QUANTITY': 'float',
    })

    df_wms_st['supplyno'] = df_wms_st['PRODUCT_CODE']
    df_wms_st['materialno'] = df_wms_st['PRODUCT_CODE']
    df_wms_st['avail_qty'] = df_wms_st['AVAILABLE_QUANTITY']
    df_wms_st['type'] = gc.SupplyTypeEnum.ST
    df_wms_st['priority'] = 0
    df_wms_st['avail_date'] = now
    df_wms_st['dt_req'] = now
    df_wms_st['status'] = gc.OrderStatusEnum.CRE
    df_wms_st['category'] = gc.ProductCategoryEnum.MTS
    df_wms_st['create_date'] = now
    df_wms_st['itemno'] = pdv.ITEMNO
    df_wms_st['batchno'] = ''
    df_wms_st['free1'] = df_wms_st['PRODUCT_TYPE_CODE']
    df_wms_st['free2'] = df_wms_st['PRODUCT_TYPE_NAME']
    df_wms_st['memo'] = df_wms_st['PRODUCT_NAME']

    df_wms_st = df_wms_st.groupby(['supplyno'], as_index=False).agg({
        'materialno': 'first',
        'avail_qty': 'sum',
        'type': 'first',
        'avail_date': 'first',
        'dt_req': 'first',
        'priority': 'first',
        'status': 'first',
        'category': 'first',
        'create_date': 'first',
        'itemno': 'first',
        'batchno': 'first',
        'free1': 'first',
        'free2': 'first',
        'memo': 'first',
    })

    df_wms_st.fillna('', inplace=True)
    await ApsPayloadSponsor.refresh_supply(df_wms_st.to_dict(orient='records'), dbs=dbs)



# @cron_task(hour=SCHEDULER_HOUR, minute=get_scheduler_minute())
# @async_service_operation(module="定时任务")
# async def task_refresh_stock(description="刷新库存数据"):
#     await refresh_stock()



def _build_outplan_payload(event_data: dict, _aps: ApsPayloadSponsor) -> dict:
    """
    将APS事件数据构建为WMS出库通知单接口格式

    单据头: t_supply中的MO记录（supplyno, materialno, avail_qty等）
    单据明细: 该MO的用料需求列表（t_demand中demandno=supplyno的记录）

    Args:
        event_data: 事件数据，t_supply行数据（小写键名）
        _aps: ApsPayloadSponsor 实例

    Returns:
        WMS出库通知单请求体字典
    """
    supplyno = event_data.get('supplyno', '')
    now = datetime.now()

    demand_list = _aps._production_cache.get_demand(supplyno) or []
    mo_data = _aps._production_cache.get_supply_mo(supplyno) or {}

    # bill_code = f"OUT{now.strftime('%Y%m%d%H%M%S')}{supplyno[-4:]}"
    bill_code = supplyno

    detail_list = []
    for idx, demand in enumerate(demand_list):
        line_code = f"{bill_code}{str(idx + 1).zfill(4)}"
        detail_list.append({
            "LINE_CODE": line_code,
            "SEQ_NO": str(idx + 1),
            "PRODUCT_CODE": demand.get('materialno', ''),
            "LOT": now.strftime('%Y%m%d'),
            "PLAN_QUANTITY": abs(demand.get('req_qty', 0)),
            "QUALITY_STATUS": 1,
        })

    if not detail_list:
        raise ValueError(f"工单 {supplyno} 无用料需求，无法生成出库通知单")

    return {
        "BILL_CODE": bill_code,
        "PLATFORM_CODE": "101",
        "OUT_DOC_TYPE": WMS_OUT_DOC_TYPE_OTHER,
        "DETAIL": detail_list,
    }


@async_rate_limit()
async def _push_outplan_single(event_data: dict, _aps: ApsPayloadSponsor, _erp: EventResultPoster):
    """
    推送单条出库通知单到WMS

    Args:
        event_data: 事件数据
        _aps: ApsPayloadSponsor 实例
        _erp: EventResultPoster 实例
    """
    supplyno = event_data.get('supplyno', '')

    try:
        payload = _build_outplan_payload(event_data, _aps)

        session = await _get_wms_async_session()
        wms_response = await asyncio.wait_for(
            session.post(
                url=wms_outplan_url,
                json=[payload],
                headers={"Content-Type": "application/json"},
            ),
            timeout=WMS_TOTAL_TIMEOUT,
        )
        wms_data = wms_response.json()

        outer_code = wms_data.get('CODE', 0)
        if outer_code != 1:
            msg = wms_data.get('MSG', '未知错误')
            await _erp.rs_release_failed(rsno=supplyno, msg=msg, push_data=payload, msg_from='WMS')
            CLIENT_LOGGER.fail("推送出库通知单", supplyno, f"外层CODE={outer_code}, MSG={msg}")
            return

        data_list = wms_data.get('DATA', [])
        bill_result = data_list[0] if data_list else {}
        inner_code = bill_result.get('CODE', -1)

        if inner_code == 1:
            await _erp.rs_release_success(
                rsno=supplyno,
                msg=bill_result.get('MSG', ''),
                msg_from='WMS',
                _code=payload['BILL_CODE'],
            )
            CLIENT_LOGGER.success("推送出库通知单", supplyno, f"单据编号{payload['BILL_CODE']}")
        else:
            msg = bill_result.get('MSG', '未知错误')
            await _erp.rs_release_failed(rsno=supplyno, msg=msg, push_data=payload, msg_from='WMS')
            CLIENT_LOGGER.fail("推送出库通知单", supplyno, f"内层CODE={inner_code}, MSG={msg}")

    except asyncio.TimeoutError:
        await _erp.rs_release_failed(rsno=supplyno, msg=f"WMS请求超时，超过{WMS_TOTAL_TIMEOUT}秒", msg_from='WMS')
        CLIENT_LOGGER.fail("推送出库通知单", supplyno, f"WMS请求超时，超过{WMS_TOTAL_TIMEOUT}秒")

    except Exception as e:
        await _erp.rs_release_failed(rsno=supplyno, msg=str(e)[:64], push_data=payload, msg_from='WMS')
        CLIENT_LOGGER.fail("推送出库通知单", supplyno, str(e))



@event_batch_handler(reminder=None, remind_start=False)
@batch_service_operation(module="事件处理")
async def batch_handle_mo_release_success(event_data_list: list[dict], _erp: EventResultPoster, description="推送出库通知单至WMS"):
    """
    数据库事件，批量推送出库通知单至WMS

    当MO首次对外推送成功时触发，将出库需求推送到WMS系统。

    Args:
        event_data_list: 事件数据列表，每条包含 supplyno
        _erp: EventResultPoster 实例
    """
    supply_nos = [s['supplyno'] for s in event_data_list]
    await TSupply.filter(supplyno__in=supply_nos).update(apiex_info="📤 正在推送出库通知单...")

    _aps = ApsPayloadSponsor(production_cache_items=[CacheItem.SUPPLY_MO, CacheItem.DEMAND])
    await _aps.establish_production_cache(supplynos=supply_nos)

    tasks = [
        _push_outplan_single(event_data=_, _aps=_aps, _erp=_erp)
        for _ in event_data_list
    ]
    await asyncio.gather(*tasks, return_exceptions=True)

    unknown_failed = await TSupply.filter(status=gc.OrderStatusEnum.A2E, supplyno__in=supply_nos).values('supplyno')
    if unknown_failed:
        fallback_tasks = []
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for item in unknown_failed:
            fallback_tasks.append(
                db_update_by_index(
                    db_names=MYAPS_MAIN_DB,
                    model_or_tablename="t_supply",
                    index_dict={"SupplyNo": item["supplyno"]},
                    new_values_dict={"Status": gc.OrderStatusEnum.CRE, "ApiEx_Info": f"{now} 推送失败，请重试"},
                    not_found_behavior="skip",
                )
            )
        await asyncio.gather(*fallback_tasks, return_exceptions=True)



#################################################################################
# ⬇️MES
#################################################################################
"""
APS工序t_mat_wc数据需从西门子MES中获取，初步计划的映射规则为
 SortNo → sortno
 No → itemno
 APS Name → itemname
 Work Center→ workcenter 
 S/F → sf
 → 
 → 
"""