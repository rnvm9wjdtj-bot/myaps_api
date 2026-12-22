"""
明珞 - 智造家 MES 连接器
"""
from typing import Dict, Any, Optional
from urllib.parse import urlencode

import json, time, inspect, asyncio, hashlib
from typing import Dict, Any, Literal, Optional, NamedTuple, Type, Callable
from datetime import datetime, timedelta, date
import pandas as pd
from pydantic.v1.errors import cls_kwargs

from core.settings import MYAPS_MAIN_DB

from . import ApsPayloadSponsor, EventResultPoster
from ._base import (
    PydanticModel, JSONManager, 
    logger,
    DataProcessor, gc, PROJECT_JSON_FILE, pdv,
    convert_timeunit, clean_value,
    model_validator, Field,
    AcceptMaterial, AcceptWorkcenter, AcceptMatVer, AcceptMatWc, AcceptMatWcBom,
    AcceptMold, AcceptMatWcMold, AcceptSupply, AcceptConfirm,
    db_query, TSupply, TDemand, ExternalBaseConnection, BaseSource, BaseVoucher, MoVoucher, RsVoucher, ExternalData, ExternalDataSet,
    async_rate_limit, async_service_operation, batch_service_operation
)



CACHE_IME = PROJECT_JSON_FILE.get("ime", {})


class ImeConfig:
    """
    明珞 MES 配置类
    
    配置示例（project_files/{PROJECT_DIR}/{PROJECT_JSON}.json）：
    {
        "ime": {
            "base_url": "https://betacore.imefuture.com",
            "access_key_secret": "your_secret_key",
            "max_qps": 50
        }
    }
    """
    def __init__(self, cache_file=PROJECT_JSON_FILE):
        if hasattr(cache_file, 'get'):
            self.cache_file = cache_file
        else:
            from globalobjects.json_manager import JSONManager
            self.cache_file = JSONManager(cache_file)
        
        cache_ime = self.cache_file.get("ime", {})
        self.base_url = cache_ime.get("base_url", "https://beta-tmgc2-gateway.imefuture.com")  # 默认测试地址，生产地址https://tmgc2-gateway.imefuture.com
        self.access_key_secret = cache_ime.get("access_key_secret", "")
        self.max_qps = cache_ime.get("max_qps", 50)
        
        if not self.access_key_secret:
            logger.warning("明珞 access_key_secret 未配置，请检查配置文件")


class ImeConnection(ExternalBaseConnection):
    """
    明珞 MES 连接类 - 继承自 ExternalBaseConnection
    
    实现智造家 的 MD5 签名鉴权机制：
    - sign = MD5(param + erptimestamp + accessKeySecret).toLowerCase()
    - GET 请求：param 为 URL 参数按字典排序
    - POST 请求：param 为完整 JSON body
    
    配置建议：
        - async_qps: 根据明珞服务器性能调整，建议不超过50
        - pool_maxsize: 建议与 async_qps 相等或更大
    """
    
    def __init__(self, config: ImeConfig = None):
        """
        初始化明珞 连接
        
        Args:
            config: ImeConfig 实例
            
        使用示例：
            config = ImeConfig()
            conn = ImeConnection(config)
        """
        if config is None:
            config = ImeConfig()
        
        super().__init__(
            async_qps=getattr(config, 'max_qps', None),
            pool_maxsize=getattr(config, 'max_qps', None)
        )
        
        self.config = config
        self.base_url = self.config.base_url
        self.access_key_secret = self.config.access_key_secret
    
    async def auth(self, method: str = "GET", params: Dict[str, Any] = None, body: Any = None) -> Dict[str, str]:
        """
        生成鉴权请求头
        
        Args:
            method: HTTP 方法（GET/POST/PUT/DELETE）
            params: URL 参数（GET 请求使用）
            body: 请求体（POST/PUT/DELETE 请求使用）
            
        Returns:
            包含 sign 和 erptimestamp 的请求头字典
            
        使用示例：
            # GET 请求
            headers = conn.auth("GET", params={"order_id": "123", "enterprise_no": "A00003061"})
            
            # POST 请求
            headers = conn.auth("POST", body={"order_id": "123", "confirm_result": "1"})
        """
        def _generate_sign(param: str, erptimestamp: str) -> str:
            """生成 MD5 签名（小写）"""
            sign_str = f"{param}{erptimestamp}{self.access_key_secret}"
            return hashlib.md5(sign_str.encode('utf-8')).hexdigest().lower()
        
        def _sort_params(params_dict: Dict[str, Any]) -> str:
            """将参数按 ASCII 字典序排序并拼接"""
            if not params_dict:
                return ""
            sorted_items = sorted(params_dict.items(), key=lambda x: x[0])
            return "&".join([f"{k}={v}" for k, v in sorted_items])
        
        erptimestamp = str(int(time.time() * 1000))
        
        if method.upper() == "GET":
            param = _sort_params(params or {})
        else:
            param = json.dumps(body, ensure_ascii=False, separators=(',', ':')) if body else ""
        
        sign = _generate_sign(param, erptimestamp)
        
        return {
            "sign": sign,
            "erptimestamp": erptimestamp,
            "Content-Type": "application/json"
        }
    
    async def _get(self, endpoint: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
        """
        异步发送 GET 请求到明珞 MES

        Args:
            endpoint: API 端点路径（如 "/erp/V1/getReceiveOrder"）
            params: URL 参数

        Returns:
            响应 JSON 数据
        """
        headers = await self.auth("GET", params=params)
        async_session = await self._get_async_session()

        url = f"{self.base_url}{endpoint}"
        response = await async_session.get(
            url,
            headers=headers,
            params=params,
            timeout=self._read_timeout
        )

        return await self._parse_response(response, url, "GET")
    
    async def _post(self, endpoint: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        异步发送 POST 请求到明珞 MES
        
        Args:
            endpoint: API 端点路径
            data: 请求体数据
            
        Returns:
            响应 JSON 数据
        """
        headers = await self.auth("POST", body=data)
        async_session = await self._get_async_session()
        
        url = f"{self.base_url}{endpoint}"
        response = await async_session.post(
            url,
            headers=headers,
            json=data,
            timeout=self._read_timeout
        )

        return await self._parse_response(response, url, "POST")
    
    async def _put(self, endpoint: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        异步发送 PUT 请求到明珞 MES
        
        Args:
            endpoint: API 端点路径
            data: 请求体数据
            
        Returns:
            响应 JSON 数据
        """
        headers = await self.auth("PUT", body=data)
        async_session = await self._get_async_session()
        
        url = f"{self.base_url}{endpoint}"
        response = await async_session.put(
            url,
            headers=headers,
            json=data,
            timeout=self._read_timeout
        )

        return await self._parse_response(response, url, "PUT")
    
    async def _delete(self, endpoint: str, data: Dict[str, Any] = None) -> Dict[str, Any]:
        """
        异步发送 DELETE 请求到明珞 MES
        
        Args:
            endpoint: API 端点路径
            data: 请求体数据（可选）
            
        Returns:
            响应 JSON 数据
        """
        headers = await self.auth("DELETE", body=data)
        async_session = await self._get_async_session()
        
        url = f"{self.base_url}{endpoint}"
        response = await async_session.delete(
            url,
            headers=headers,
            json=data,
            timeout=self._read_timeout
        )

        return await self._parse_response(response, url, "DELETE")



class ImeOperationPushModel(PydanticModel):
    """工序"""
    siteCode: str = Field()             # 企业编号
    operationCode: str = Field()        # 工序编码
    operationName: str = Field()        # 工序名称
    operationTypeCode: Literal["PRODUCTION", "OUTSOURCING", "BLANK", "QUALITY", "ENGINEERING"] = Field("PRODUCTION")    # 工序类型
    workUnitTypeCode: str = Field()     # 作业单元类型编号（系统中必须存在）
    standardTime: float = Field()       # 标准用时
    standardTimeUnit: Literal["SECOND", "MINUTE", "HOUR", "DAY"] = Field("SECOND")       # 标准用时单位
    standardCapacity: float = Field(1)  # 标准产能

    class Config:
        extra = 'allow'


    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        cleaned_values['siteCode'] = CACHE_IME.get("$siteCode", "")
        cleaned_values['operationCode'] = values['itemno']
        # cleaned_values['operationName'] = values.get('itemname') or values.get('workcenter', '')
        cleaned_values['operationName'] = values.get('itemname') or values.get('itemno', '')
        cleaned_values['operationTypeCode'] = "PRODUCTION"
        cleaned_values['workUnitTypeCode'] = values.get('workcenter', '')
        cleaned_values['standardTime'] = values['avg_basesec']
        cleaned_values['standardTimeUnit'] = "SECOND"
        cleaned_values['standardCapacity'] = 1
        return cleaned_values



class ImeOperation(BaseSource):
    """
    工序数据
    """
    _CREATE_ENDPOINT = "/tmgc2-api/api-proxy/erp/operation/addAndUpdateOperationBatchToExternal"    # 也可用于更新
    _DELETE_ENDPOINT = "/tmgc2-api/api-proxy/erp/operationInfo/deleteOperationInfoByCodes"
    _APPROVE_ENDPOINT = None
    _PUSH_PYDANTIC_MODEL = ImeOperationPushModel
    _DOCUMENTATION_URL = "https://www.yuque.com/vqp0d0/liv2wo/cvwb787373hq3cni"


    @classmethod
    async def create_or_update(cls, data: list[Dict[str, Any]], pydantic_model: Type[PydanticModel] = None) -> Dict[str, Any]:
        """
        创建或更新工序
        """
        pydantic_model = pydantic_model or cls._PUSH_PYDANTIC_MODEL
        dto = [pydantic_model.model_validate(item).model_dump(exclude_none=True) for item in data]
        payload = dto
        return await cls._CONNECTION._post(cls._CREATE_ENDPOINT, data=payload)



class ImeRoutePushModel(PydanticModel):
    """工艺路线"""

    siteCode: str = Field()                 # 企业编号
    processCode: str = Field()              # 工艺路线编码
    processName: str = Field()              # 工艺路线名称
    outDockProcessVersion: str = Field()    # 外部对接工艺版本（与processCode组合作为唯一性校验键，重复则拒绝创建）
    operationInfoVos: list[dict] = Field()  # 工序列表


    class Config:
        extra = 'allow'


    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        cleaned_values['siteCode'] = CACHE_IME.get("$siteCode", "")
        materialno, matver = values['key']
        route_detail = values['route']
        cleaned_values['processCode'] = f"{materialno}-{matver}"
        cleaned_values['processName'] = f"{materialno}-{matver}"
        cleaned_values['outDockProcessVersion'] = matver
        oiv = []
        for row in route_detail:
            oiv.append({
                "operationCode": row['itemno'],
                # "operationName": row.get('itemname') or row.get('workcenter', ''),
                "operationName": row.get('itemname') or row.get('itemno', ''),
                "operationTypeCode": "PRODUCTION",
                "workUnitTypeCode": row['workcenter'],
                "standardTime": row['basesec'] / 100,
                "standardTimeUnit": "SECOND",
            })
        cleaned_values['operationInfoVos'] = oiv
        return cleaned_values



class ImeRoute(BaseSource):
    """
    工艺路线数据
    """
    _CREATE_ENDPOINT = "/tmgc2-api/api-proxy/erp/process/addProcessBatchToExternal"
    _DELETE_ENDPOINT = "/tmgc2-api/api-proxy/erp/process/deleteProcessByCodeVersions"
    # _APPROVE_ENDPOINT = None
    _PUSH_PYDANTIC_MODEL = ImeRoutePushModel
    _DOCUMENTATION_URL = "https://www.yuque.com/vqp0d0/liv2wo/vfybddzwami5n64c"


    @classmethod
    async def create(cls, data: list[Dict[str, Any]], pydantic_model: Type[PydanticModel] = None) -> Dict[str, Any]:
        """
        创建工艺路线
        data: APS原生扁平工艺路线数据, 可直接传入事件数据列表
        """
        grouped_route_data: Dict[Tuple[str, str], list[dict]] = {}
        # 按物料和产线版本分组
        for row in data:
            key = (row['materialno'], row['matver'])
            grouped_route_data.setdefault(key, []).append(row)
        # 每组按 sortno 升序排序
        for route in grouped_route_data.values():
            route.sort(key=lambda r: r.get('sortno'))

        pydantic_model = pydantic_model or cls._PUSH_PYDANTIC_MODEL
        dto = [pydantic_model.model_validate({"key": key, "route": route}).model_dump(exclude_none=True) for key, route in grouped_route_data.items()]
        payload = dto
        return await cls._CONNECTION._post(cls._CREATE_ENDPOINT, data=payload)




class ImeWorkUnitTypePushModel(PydanticModel):
    """作业单元类型，对应APS的Workcenter"""
    workUnitTypeCode: str = Field()                                      # 作业单元类型编号，同时作作业单元编号，≤50
    workUnitTypeName: str = Field()                                      # 作业单元类型名称，同时作作业单元名称，≤100
    workshopCode: str = Field()                                          # 车间编号（作业单元所属车间）
    standardCapacity: float = Field()                                    # 标准产能（小数位数受系统配置约束）
    factoryId: Optional[int] = Field(None)                               # 工厂id；系统开启集团化管理时必填
    # standardHours: Optional[float] = Field(None)                         # 标准工时；有值时 timeUnit 必填
    # timeUnit: Optional[str] = Field(None, enum=["DAY", "HOUR", "MINUTE", "SECOND"])   # 时间单位
    # perHourPrice: Optional[float] = Field(None)                          # 单价/小时
    # remark: Optional[str] = Field(None)                                  # 备注（类型与作业单元共用），≤200

    class Config:
        extra = 'allow'


    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        cleaned_values['workUnitTypeCode'] = values.get('workcenter', '')
        cleaned_values['workUnitTypeName'] = values.get('workcentername', '')
        cleaned_values['workshopCode'] = values.get('location', '')
        cleaned_values['standardCapacity'] = values.get('worker', 0)
        factory_id = CACHE_IME.get("$factoryId")
        if factory_id not in ["", None]:
            cleaned_values['factoryId'] = int(factory_id)
        # if values.get('standardHours') is not None:
        #     cleaned_values['standardHours'] = values.get('standardHours')
        # if values.get('timeUnit') is not None:
        #     cleaned_values['timeUnit'] = values.get('timeUnit')
        # if values.get('perHourPrice') is not None:
        #     cleaned_values['perHourPrice'] = values.get('perHourPrice')
        # if values.get('remark') is not None:
        #     cleaned_values['remark'] = values.get('remark')
        return cleaned_values



class ImeWorkUnitType(BaseSource):
    """
    作业单元类型（外部对接）

    传入作业单元类型数据，系统自动创建同编号同名称的作业单元并建立 1:1 关联。
    整批事务：任一条校验失败则全批不入库；编号已存在则该条幂等跳过（reason 标注"编号已存在，跳过创建"）。
    """
    _CREATE_ENDPOINT = "/tmgc2-api/api-proxy/erp/workUnitType/addWorkUnitTypeAndWorkUnitBatchToExternal"
    _DELETE_ENDPOINT = None
    _APPROVE_ENDPOINT = None
    _PUSH_PYDANTIC_MODEL = ImeWorkUnitTypePushModel
    _DOCUMENTATION_URL = "https://www.yuque.com/vqp0d0/liv2wo/tet13guuc2c269gv"


    @classmethod
    async def create_batch(cls, data: list[Dict[str, Any]], pydantic_model: Type[PydanticModel] = None) -> Dict[str, Any]:
        """
        批量新增作业单元类型及作业单元

        Args:
            data: 作业单元类型数据列表，每个元素对应 addVos 一条
            pydantic_model: 可选的自定义 Pydantic 模型

        Returns:
            响应 JSON：
            - 成功：{success:true, data:{value:[{message,result,reason}, ...]}}，value 与 addVos 一一对应
            - 失败：{success:false, errorMessage:"第N条[编号]：..."}，整批不入库

        注意：
            - siteCode 由配置 CACHE_IME["$siteCode"] 自动注入，无需在 data 中传入

            - 鉴权（sign/erptimestamp）由 ImeConnection._post 内置处理
        """
        pydantic_model = pydantic_model or cls._PUSH_PYDANTIC_MODEL
        dto = [pydantic_model.model_validate(item).model_dump(exclude_none=True) for item in data]
        payload = {
            "siteCode": CACHE_IME.get("$siteCode", ""),
            "addVos": dto
        }
        return await cls._CONNECTION._post(cls._CREATE_ENDPOINT, data=payload)



class MoPushModel(PydanticModel):   # 对应 productionOrderVo
    plannedStartDateTime: str = Field()         # 计划开始时间
    plannedEndDateTime: str = Field()           # 计划结束时间
    departmentCode: str = Field()               # 部门编码
    sourceNo: str = Field()                     # 外部订单编号
    materialCode: str = Field()                 # 物料编码
    plannedQuantity: float = Field()            # 计划数量
    createUser: str = Field()                   # 创建人 员工工号
    createDateTime: str = Field()               # 创建时间
    priority: Literal["0", "1"] = Field()      # 优先 1：是 0：否
    operationTaskOrderVoList: list[dict] = Field()  # 工序任务单信息

    
    class Config:
        extra = 'allow'


    @model_validator(mode="before")
    @classmethod
    def model_valid(cls, values: Dict[str, Any]):
        cleaned_values = {}
        # now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

        cleaned_values['plannedStartDateTime'] = values['dt_ordstart']
        cleaned_values['plannedEndDateTime'] = values['dt_ordend']
        cleaned_values['departmentCode'] = CACHE_IME.get("$departmentCode", "")
        # cleaned_values['sourceNo'] = values.get('vendorno')
        cleaned_values['sourceNo'] = values.get('supplyno', "")
        cleaned_values['materialCode'] = values['materialno']
        cleaned_values['plannedQuantity'] = values['avail_qty']
        cleaned_values['createUser'] = CACHE_IME.get("$createUser", "")
        cleaned_values['createDateTime'] = values['create_date']
        cleaned_values['priority'] = '1'

        orderwc_list = values.get(gc.StaticString.MO_OP_KEY.value)
        otovl = []
        cleaned_values['operationTaskOrderVoList'] = otovl
        if orderwc_list:
            for orderwc in orderwc_list:
                bom_list = values[gc.StaticString.PRODUCTION_CACHE_KEY.value].get_bom(
                    productno=orderwc['materialno'],
                    matver=orderwc['matver'],
                    itemno=orderwc['itemno']
                )
                if bom_list:
                    obl = [{'materialCode': bom['materialno'], 'quantity': bom['qty']} for bom in bom_list]
                else:
                    obl = []
                otovl.append({
                    'equipmentFlag': '1',                           # 是否设备报工标志（0否 1是）
                    # 'reportType': '0',                            # 报工类型（0 - 人工报工）
                    'sourceNo': orderwc['orderno'],                 # 外部工序任务单编号
                    'operationCode': orderwc['itemno'],             # 工序编码
                    'workUnitCode': orderwc['workcenter'],          # 工作中心编码
                    'rowNumText': orderwc['sortno'],                # 工序顺序号
                    'plannedStartDateTime': orderwc['dt_start'],    # 计划开始时间
                    'plannedEndDateTime': orderwc['dt_end'],        # 计划结束时间
                    'plannedQuantity': orderwc['orderqty'],         # 计划数量
                    'createUser': CACHE_IME.get("$createUser", ""),
                    'createDateTime': orderwc['sys_stamp'],
                    'operationBomList': obl
                })

        return cleaned_values



class ImeMo(MoVoucher):
    """
    工序任务单
    """

    # _QUERY_ENDPOINT = ""
    _CREATE_ENDPOINT = "/tmgc2-api/api-proxy/erp/operationTaskOrder/api/create"
    # _APPROVE_ENDPOINT = ""
    _PUSH_PYDANTIC_MODEL = MoPushModel
    _DOCUMENTATION_URL = "https://www.yuque.com/vqp0d0/liv2wo/tl7dsa336bgn50bu"
    
    @classmethod
    @async_rate_limit()
    # @async_service_operation(module="ime接口", operation="创建工序任务单")
    async def create(
        cls,
        event_data: dict,
        _aps: ApsPayloadSponsor,
        _erp: EventResultPoster,
        pydantic_model: Type[PydanticModel] = None,
        remain_native_supplyno: bool = True,
        **kwargs
    ):

        try:
            endpoint = cls._CREATE_ENDPOINT
            supplyno = event_data.get('supplyno')
            task2 = _aps.get_supplymo_detaildata(supplyno=supplyno, get_next_mo=False, get_source_so=False)
            supplymo_detaildata = await asyncio.gather(task2, return_exceptions=True)
            supplymo_detaildata = supplymo_detaildata[0]
            if isinstance(supplymo_detaildata, Exception):
                raise supplymo_detaildata
            supplymo_detaildata[gc.StaticString.PRODUCTION_CACHE_KEY.value] = _aps._production_cache

            pydantic_model = pydantic_model or cls._PUSH_PYDANTIC_MODEL

            dto = pydantic_model(**supplymo_detaildata).model_dump(exclude_none=True)

            payload = [{
                "siteCode": CACHE_IME.get("$siteCode", ""),
                "productionOrderVo": dto
            }]
        
            mo_create_response_json = await cls._CONNECTION._post(endpoint=endpoint, data=payload)

            if mo_create_response_json.get("success"):
                ok_msg = mo_create_response_json.get("errorMessage") or mo_create_response_json.get("returnMsg")
                await _erp.mo_release_success(
                    native_plno=supplyno,
                    msg=ok_msg,
                    msg_from='MES',
                )
            else:
                err_msg = mo_create_response_json.get("errorMessage") or mo_create_response_json.get("returnMsg")
                await _erp.mo_release_failed(
                    native_plno=supplyno,
                    msg=err_msg,
                    msg_from='MES',
                )
        except Exception as e:
            logger.warning("创建工序任务单失败", str(e))
            await _erp.mo_release_failed(native_plno=supplyno, msg=str(e))


# class ImeMaterialPushModel(PydanticModel):
#     """物料主数据（不在双方对接合同范围内，仅用于辅助推送缺失物料）"""
#     siteCode: str = Field()                     # 企业编号
#     materialCode: str = Field()                 # 物料编码
#     materialText: str = Field()                 # 物料名称
#     materialUnitText: str = Field()   # 基本单位

#     class Config:
#         extra = 'allow'

#     @model_validator(mode="before")
#     @classmethod
#     def model_valid(cls, values: Dict[str, Any]):
#         cleaned_values = {}
#         cleaned_values['siteCode'] = CACHE_IME.get("$siteCode", "")
#         cleaned_values['materialCode'] = values.get('materialno', values.get('materialcode', ''))
#         cleaned_values['materialText'] = values.get('description', cleaned_values['materialCode'])
#         cleaned_values['materialUnitText'] = '件'
#         return cleaned_values


# class ImeMaterial(BaseSource):
#     """
#     物料主数据（外部对接）

#     注意：物料推送不在双方对接合同范围内，仅用于辅助推送工序任务单依赖的缺失物料。
#     不接入 binlog 事件流，需手动调用 create_or_update。
#     """
#     _CREATE_ENDPOINT = "/tmgc2-api/api-proxy/erp/material/saveAndUpdateMaterial"
#     _DELETE_ENDPOINT = None
#     _APPROVE_ENDPOINT = None
#     _PUSH_PYDANTIC_MODEL = ImeMaterialPushModel
#     _DOCUMENTATION_URL = "https://www.yuque.com/vqp0d0/liv2wo/saveAndUpdateMaterial"

#     @classmethod
#     async def create_or_update(cls, data: list[Dict[str, Any]], pydantic_model: Type[PydanticModel] = None) -> Dict[str, Any]:
#         """
#         批量新增或更新物料主数据

#         Args:
#             data: 物料数据列表，每个元素至少包含 materialno 和 materialname

#         Returns:
#             响应 JSON：
#             - 成功：{success:true, errorCode:"0", errorMessage:""}
#             - 失败：{success:false, errorMessage:"..."}

#         注意：
#             - siteCode 由配置 CACHE_IME["$siteCode"] 自动注入
#             - payload 格式为 {"entity": [{"zzjmaterial": {...}}]}，与其他接口不同
#             - 鉴权（sign/erptimestamp）由 ImeConnection._post 内置处理
#         """
#         pydantic_model = pydantic_model or cls._PUSH_PYDANTIC_MODEL
#         dto = [pydantic_model.model_validate(item).model_dump(exclude_none=True) for item in data]
#         payload = {"entity": [{"zzjmaterial": item} for item in dto]}
#         return await cls._CONNECTION._post(cls._CREATE_ENDPOINT, data=payload)



