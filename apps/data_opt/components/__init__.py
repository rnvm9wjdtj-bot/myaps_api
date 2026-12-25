import json
# 兼容旧版本 NumPy
import numpy as np
import math

from apps.data_opt.components._base import ExternalDataSet
istitle = np.char.istitle
import pandas as pd
import time
import threading
import asyncio
import inspect

from enum import Enum
from typing import List, Dict, Optional, Literal, Callable, Union, Any, Type
from collections import defaultdict
from contextlib import asynccontextmanager


from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pydantic import BaseModel as PydanticModel
import uuid
import re
import random


from globalobjects import logger as log_config, ProjectDefaultValues as pdv, StaticString as ce, globalconst as gc
from dataclasses import dataclass, field
from core.settings import THIS_BASE_URL, MYAPS_MAIN_DB, MYAPS_DB_SET, TIMEZONE_NAME, MONITOR_RETENTION_DAYS
from apps.io_api.utils.db_operation import db_exec_sql, db_query, db_query_cursor, db_update_by_index, db_delete, db_bupsert, call_dbprocdure, DbResult, MultiDbResult
from apps.io_api.models import TBatchLog
from globalobjects.db_manager import escape_sql_value, build_safe_condition



# 业务时区（来自系统配置 TIMEZONE，默认 Asia/Shanghai），用于本地时间 ↔ UTC 转换
_BUSINESS_TIMEZONE = ZoneInfo(TIMEZONE_NAME)

logger = log_config.get_logger(__name__)




class CacheItem(Enum):
    SUPPLY_MO = 'supply_mo'
    ORDER_WC = 'orderwc'
    DEMAND = 'demand'
    PEG = 'peg'
    MATERIAL = 'material'
    BOM = 'bom'
    MAT_WC = 'mat_wc'



MINI_PEG_SQL = """
    SELECT DISTINCT
        p.DemandNO AS DemandNo,
        s.SupplyNo AS S_SupplyNo
    FROM t_peg p
    LEFT JOIN t_demand d ON p.MaterialNo = d.MaterialNo 
        AND p.DemandNO = d.DemandNo 
        AND p.ItemNo = d.ItemNo
    LEFT JOIN t_supply s ON s.MaterialNo = p.MaterialNo 
        AND s.SupplyNo = p.S_SupplyNo 
        AND s.ItemNo = p.S_ItemNo
    INNER JOIN t_material m ON m.MaterialNo = p.MaterialNo
    -- 所有条件集中在这里
    WHERE {where_string}
    ORDER BY p.id, d.MaterialNo, d.Priority, s.Avail_Date, s.Avail_Qty;
"""



class _ProductionDataCache:
    """生产数据缓存管理器"""
    
    DEFAULT_WAIT_TIMEOUT: float = 30.0  # 等待队列超时时间（秒）
    DEFAULT_LOAD_TIMEOUT: float = 120.0  # 缓存加载超时时间（秒）
    SECONDS_PER_HOUR: int = 3600  # 每小时的秒数
    DEFAULT_CACHE_EXPIRY_HOURS: int = 24  # 缓存过期时间（小时）
    DEFAULT_PAGE_SIZE: int = 1000  # 数据库查询默认页大小
    DEFAULT_PAGE_INDEX: int = 0  # 数据库查询默认页索引
    FULL_LOAD_CONDITION: str = "1=1"  # 全量加载的 SQL 条件
    PEG_DEMAND_TO_SUPPLY_KEY: str = "demand_to_supply"  # PEG 缓存中需求到供应的映射键
    PEG_SUPPLY_TO_DEMAND_KEY: str = "supply_to_demand"  # PEG 缓存中供应到需求的映射键
    FILTER_SUPPLY_NO: str = "`SupplyNo`"  # 数据库查询中的 SupplyNo 字段过滤
    FILTER_DEMAND_NO: str = "`DemandNo`"  # 数据库查询中的 DemandNo 字段过滤
    
    def __init__(self):
        self._initialized = False
        self._is_loading = False
        self._load_lock = asyncio.Lock()
        
        self._wait_queue: List[asyncio.Future] = []
        self._wait_lock = asyncio.Lock()
        
        self._pending_supplynos: set = set()
        self._pending_lock = asyncio.Lock()
        
        self.WAIT_TIMEOUT = self.DEFAULT_WAIT_TIMEOUT
        self.LOAD_TIMEOUT = self.DEFAULT_LOAD_TIMEOUT
        
        # 加载完成信号（用于跨协程通知）
        self._loading_complete = asyncio.Event()
        self._loading_complete.set()
        
        # 缓存项配置，包含所有可能的缓存项，用于依赖关系解析，可由 _set_cache_items 方法覆盖
        self.CACHE_ITEMS = [
            CacheItem.SUPPLY_MO.value,
            CacheItem.ORDER_WC.value,
            CacheItem.DEMAND.value,
            CacheItem.PEG.value,
            CacheItem.MATERIAL.value,
            CacheItem.BOM.value,
            CacheItem.MAT_WC.value,
        ]
        
        # 缓存项依赖关系（声明式配置）
        # 格式：{ CacheItem: [依赖项列表] }
        # 如果声明加载某项，但其依赖基础未在 CACHE_ITEMS 中，则自动补充
        self.CACHE_ITEM_DEPS = {
            CacheItem.DEMAND: [CacheItem.PEG],
            CacheItem.ORDER_WC: [CacheItem.SUPPLY_MO],
            CacheItem.PEG: [CacheItem.SUPPLY_MO],
            CacheItem.MATERIAL: [CacheItem.SUPPLY_MO, CacheItem.DEMAND],
            CacheItem.BOM: [CacheItem.SUPPLY_MO],
            CacheItem.MAT_WC: [CacheItem.SUPPLY_MO],
        }
        
        # 强制加载的缓存项（即使未在 CACHE_ITEMS 中也会加载）
        self.CACHE_ITEMS_FORCE = [CacheItem.SUPPLY_MO.value]
        
        # 解析后的有效缓存项（运行时计算）
        self._effective_cache_items: List[str] = []
        
        # 缓存过期配置
        self.CACHE_EXPIRY_HOURS = self.DEFAULT_CACHE_EXPIRY_HOURS  # 缓存过期时间（小时）
        
        # 缓存数据
        self._cache: Dict[str, Dict[Any, Any]] = {
            CacheItem.SUPPLY_MO.value: {},
            CacheItem.ORDER_WC.value: {},
            CacheItem.DEMAND.value: {},
            CacheItem.PEG.value: {},
            CacheItem.MATERIAL.value: {},
            CacheItem.BOM.value: {},
            CacheItem.MAT_WC.value: {}
        }
        
        # 缓存时间戳（记录每个缓存项的加载时间）
        self._cache_timestamps: Dict[str, float] = {
            CacheItem.SUPPLY_MO.value: 0.0,
            CacheItem.ORDER_WC.value: 0.0,
            CacheItem.DEMAND.value: 0.0,
            CacheItem.PEG.value: 0.0,
            CacheItem.MATERIAL.value: 0.0,
            CacheItem.BOM.value: 0.0,
            CacheItem.MAT_WC.value: 0.0
        }
    
        # 统计信息
        self._stats = {
            'total_hits': 0,
            'total_misses': 0,
            'total_refreshes': 0,
            'cache_size': 0,
            'total_expired': 0
        }


    def _set_cache_items(self, cache_items: List[Union[str, 'CacheItem']]):
        """设置缓存项配置
        
        允许使用字符串或 CacheItem 枚举对象来指定缓存项。
        会自动处理依赖关系并更新有效缓存项列表。
        
        Args:
            cache_items: 缓存项列表，可以是字符串或 CacheItem 枚举对象
        """
        # 处理输入，确保所有项都是字符串
        processed_items = []
        for item in cache_items:
            if isinstance(item, CacheItem):
                processed_items.append(item.value)
            elif isinstance(item, str):
                # 验证字符串是否是有效的缓存项
                valid_values = [e.value for e in CacheItem]
                if item in valid_values:
                    processed_items.append(item)
                else:
                    logger.warning("生产数据缓存", "", f"忽略无效的缓存项: {item}")
        
        # 更新缓存项配置
        self.CACHE_ITEMS = processed_items
        
        # 重新解析依赖关系，更新有效缓存项
        self._resolve_cache_items()
        logger.info("生产数据缓存", "", f"已设置缓存项: {self.CACHE_ITEMS}")


    async def ensure_initialized(self):
        """异步方式确保缓存已初始化
        
        [注意] 全量加载已禁用，请使用 load_on_demand 方法按需加载数据
        
        Args:
            db_name: 数据库名称（此参数在当前实现中不再使用）
        """
        if self._initialized:
            return
        
        # [已修改] 全量加载已禁用，提示用户使用按需加载
        logger.warning(
            "生产数据缓存", 
            "", 
            "全量加载已禁用。请使用 cache.load_on_demand(db_name, supplynos=[...]) 按需加载指定工单数据"
        )
        # 不执行任何加载操作，等待用户显式调用 load_on_demand
        return
    
    def _resolve_cache_items(self) -> List[str]:
        """解析缓存项配置，处理依赖补充和强制加载项
        
        依赖补充规则：
        - 如果声明加载某项，但其依赖基础未在 CACHE_ITEMS 中，则自动补充
        - 强制加载项（supply_mo, orderwc, peg）始终加载
        - 支持多层依赖传递（如 demand -> peg -> supply_mo）
        
        Returns:
            解析后的有效缓存项列表
        """
        def resolve_deps(item: CacheItem, resolved: set):
            """递归解析依赖项"""
            for dep in self.CACHE_ITEM_DEPS.get(item, []):
                if dep not in resolved:
                    resolved.add(dep.value)
                    resolve_deps(dep, resolved)
        
        effective = set()
        
        for item in self.CACHE_ITEMS:
            effective.add(item if isinstance(item, str) else item.value)
        
        for item in self.CACHE_ITEMS_FORCE:
            effective.add(item if isinstance(item, str) else item.value)
        
        for item in list(effective):
            item_enum = CacheItem(item) if item in [e.value for e in CacheItem] else None
            if item_enum:
                resolve_deps(item_enum, effective)
        
        self._effective_cache_items = list(effective)
        return self._effective_cache_items
    
    async def _initialize_on_needed(self, db_name: str, supplynos: list):
        """按需加载缓存，只加载指定 supplyno 相关的数据
        
        加载顺序：
        1. supply_mo - 只加载指定的 supplyno 数据
        2. orderwc - 只加载与指定 supplyno 相关的工序数据
        3. peg - 只加载与指定 supplyno 相关的匹配关系，并收集 demandno
        4. demand - 只加载 peg 中收集到的 demandno 数据
        5. material - 收集 supply_mo 和 demand 中的 materialno 并集
        6. bom - 从 supply_mo 中提取 materialno 和 matver，去重后查询BOM
        7. mat_wc - 从 supply_mo 中提取 materialno 和 matver，去重后查询工艺路线
        
        Args:
            db_name: 数据库名称
            supplynos: supplyno 列表，指定需要加载的数据
        """
        if not supplynos:
            logger.warning("生产数据缓存", "", "传入的 supplyno 列表为空，跳过按需加载")
            return
        
        try:
            effective_items = self._resolve_cache_items()
            logger.info("生产数据缓存", "", f"开始按需加载，共 {len(supplynos)} 个 supplyno，缓存项: {effective_items}")
            
            # 1. 加载 supply_mo 缓存（核心数据）- 必须加载
            logger.info("生产数据缓存", "", "开始构建 supply_mo 缓存（按需）...")
            await self._build_supply_mo_cache(db_name, supplynos=supplynos)
            logger.success("生产数据缓存", "", f"{CacheItem.SUPPLY_MO.value} 缓存加载: {len(self._cache[CacheItem.SUPPLY_MO.value])} 条")
            
            # 2. 加载 orderwc 缓存（子表，通过 supplyno 关联）- 必须加载
            logger.info("生产数据缓存", "", "开始构建 orderwc 缓存（按需）...")
            await self._build_orderwc_cache(db_name, supplynos=supplynos)
            total_orderwc = sum(len(items) for items in self._cache[CacheItem.ORDER_WC.value].values())
            logger.success("生产数据缓存", "", f"{CacheItem.ORDER_WC.value} 缓存加载: {total_orderwc} 条")
            
            # 3. 加载 peg 缓存（多对多关系），并收集 demandno - 必须加载
            logger.info("生产数据缓存", "", "开始构建 peg 缓存（按需）...")
            demand_nos = await self._build_peg_cache(db_name, supplynos=supplynos)
            logger.success("生产数据缓存", "", f"{CacheItem.PEG.value} 缓存加载: {len(self._cache[CacheItem.PEG.value]['demand_to_supply'])} 条 DemandNo")
            
            # 4. 加载 demand 缓存（根据 peg 中收集的 demandno + 全部 supplyno）
            if CacheItem.DEMAND.value in effective_items:
                logger.info("生产数据缓存", "", "开始构建 demand 缓存（按需）...")
                extended_demandnos = list(set(demand_nos + supplynos))
                await self._build_demand_cache(db_name, demandnos=extended_demandnos)
                logger.success("生产数据缓存", "", f"{CacheItem.DEMAND.value} 缓存加载: {len(self._cache[CacheItem.DEMAND.value])} 条")
            else:
                logger.info("生产数据缓存", "", "跳过 demand 缓存（未启用）")
            
            # 5. 加载 material 缓存（收集 supply_mo 和 demand 中的 materialno 并集）
            if CacheItem.MATERIAL.value in effective_items:
                material_nos_from_supply = {item.get('materialno') for item in self._cache[CacheItem.SUPPLY_MO.value].values() if item.get('materialno')}
                material_nos_from_demand = {subitem.get('materialno') for items in self._cache[CacheItem.DEMAND.value].values() for subitem in items if subitem.get('materialno')}
                material_nos = list(material_nos_from_supply | material_nos_from_demand)
                logger.info("生产数据缓存", "", f"开始构建 material 缓存（按需），共 {len(material_nos)} 个物料号）...")
                await self._build_material_cache(db_name, material_nos=material_nos)
                logger.success("生产数据缓存", "", f"{CacheItem.MATERIAL.value} 缓存加载: {len(self._cache[CacheItem.MATERIAL.value])} 条")
            else:
                logger.info("生产数据缓存", "", "跳过 material 缓存（未启用）")
            
            # 6. 加载 bom 缓存（从 supply_mo 中提取 materialno 和 matver，去重后查询）
            if CacheItem.BOM.value in effective_items:
                logger.info("生产数据缓存", "", "开始构建 bom 缓存（按需）...")
                await self._build_bom_cache(db_name)
                total_bom = sum(len(items) for items in self._cache[CacheItem.BOM.value].values())
                logger.success("生产数据缓存", "", f"{CacheItem.BOM.value} 缓存加载: {total_bom} 条")
            else:
                logger.info("生产数据缓存", "", "跳过 bom 缓存（未启用）")
            
            # 7. 加载 mat_wc 缓存（从 supply_mo 中提取 materialno 和 matver，去重后查询）
            if CacheItem.MAT_WC.value in effective_items:
                logger.info("生产数据缓存", "", "开始构建 mat_wc 缓存（按需）...")
                await self._build_mat_wc_cache(db_name)
                total_mat_wc = sum(len(items) for items in self._cache[CacheItem.MAT_WC.value].values())
                logger.success("生产数据缓存", "", f"{CacheItem.MAT_WC.value} 缓存加载: {total_mat_wc} 条")
            else:
                logger.info("生产数据缓存", "", "跳过 mat_wc 缓存（未启用）")
            
            self._stats['total_refreshes'] += 1
            self._stats['cache_size'] = sum(
                len(v) for v in self._cache.values() if isinstance(v, dict)
            )
            logger.success("生产数据缓存", "", f"按需加载完成，共 {self._stats['cache_size']} 条数据")
                
        except Exception as e:
            logger.fail("生产数据缓存", "", f"按需加载失败: {e}")
            raise
    

    async def _build_cache(self, db_name: str, table_name: str, cache_name: str, cache_factory, process_item, filter_string: str = '', order_fields: list = None):
        """通用的缓存构建方法（游标分页，避免 LIMIT/OFFSET 幻读问题）"""
        cache = cache_factory()
        
        if not order_fields:
            raise ValueError(f"构建 {cache_name} 缓存时必须指定 order_fields，用于游标分页排序")

        try:
            all_data = []
            cursor_values = None
            page_size = self.DEFAULT_PAGE_SIZE
            max_rounds = 1000

            for round_idx in range(1, max_rounds + 1):
                result: DbResult = await db_query_cursor(
                    db_name=db_name,
                    model_or_tablename=table_name,
                    filter_string=filter_string,
                    order_fields=order_fields,
                    page_size=page_size,
                    cursor_values=cursor_values,
                )
                if not result.data:
                    break
                all_data.extend(result.data)
                cursor_values = result.meta.get("cursor_values")
                if not result.meta.get("has_more", False):
                    break
            else:
                logger.warning("生产数据缓存", cache_name, f"游标分页达到上限 {max_rounds} 轮，数据可能不完整")
            
            for item in all_data:
                process_item(item, cache)
            
            self._cache[cache_name] = cache
            self._update_cache_timestamp(cache_name)
            return all_data
        except Exception as e:
            logger.fail("生产数据缓存", f"构建 {cache_name} 缓存", f"{e}")
            raise e
    

    async def _build_supply_mo_cache(self, db_name: str, supplynos: list = None):
        """使用数据库查询方式构建 supply_mo 缓存
        
        Args:
            db_name: 数据库名称
            supplynos: 可选，supplyno 列表，如果提供则只加载这些 supplyno 的数据
        """
        def process_item(item, cache):
            supply_no = item.get('supplyno', '')
            if supply_no:
                cache[supply_no.lower()] = item
        
        # 构建过滤条件
        filter_string = ''
        if supplynos:
            formatted_nos = ','.join([f"'{s}'" for s in supplynos])
            filter_string = f"`SupplyNo` IN ({formatted_nos})"
        
        await self._build_cache(
            db_name=db_name,
            table_name="v_supply_mo",
            cache_name=CacheItem.SUPPLY_MO.value,
            cache_factory=dict,
            process_item=process_item,
            filter_string=filter_string,
            order_fields=[("MaterialNo", "ASC"), ("SupplyNo", "ASC")]
        )
    

    async def _build_orderwc_cache(self, db_name: str, supplynos: list = None):
        """使用数据库查询方式构建 orderwc 缓存（以 supplyno 为索引）
        
        Args:
            db_name: 数据库名称
            supplynos: 可选，supplyno 列表，如果提供则只加载这些 supplyno 的数据
        """
        def process_item(item, cache):
            supply_no = item.get('supplyno', '')
            if supply_no:
                cache[supply_no.lower()].append(item)
        
        # 构建过滤条件
        filter_string = ''
        if supplynos:
            formatted_nos = ','.join([f"'{s}'" for s in supplynos])
            filter_string = f"`SupplyNo` IN ({formatted_nos})"
        
        await self._build_cache(
            db_name=db_name,
            table_name="v_orderwc",
            cache_name=CacheItem.ORDER_WC.value,
            cache_factory=lambda: defaultdict(list),
            process_item=process_item,
            filter_string=filter_string,
            order_fields=[("SupplyNo", "ASC"), ("SortNo", "ASC"), ("OrderNo", "ASC")]
        )


    async def _build_demand_cache(self, db_name: str, demandnos: list = None):
        """使用数据库查询方式构建 demand 缓存
        
        Args:
            db_name: 数据库名称
            demandnos: 可选，demandno 列表，如果提供则只加载这些 demandno 的数据
        """
        def process_item(item, cache):
            demand_no = item.get('demandno', '')
            if demand_no:
                cache[demand_no.lower()].append(item)
        
        # 构建过滤条件
        filter_string = ''
        if demandnos:
            formatted_nos = ','.join([f"'{d}'" for d in demandnos])
            filter_string = f"`DemandNo` IN ({formatted_nos})"
        else:
            # 如果没有指定 demandnos，跳过查询，避免全量查询
            logger.info("生产数据缓存", "", "没有指定 demandnos，跳过 demand 缓存构建")
            self._cache[CacheItem.DEMAND.value] = defaultdict(list)
            return
        
        await self._build_cache(
            db_name=db_name,
            table_name="v_demand",
            cache_name=CacheItem.DEMAND.value,
            cache_factory=lambda: defaultdict(list),
            process_item=process_item,
            filter_string=filter_string,
            order_fields=[("DemandNo", "ASC"), ("MaterialNo", "ASC"), ("ItemNo", "ASC")]
        )


    async def _build_peg_cache(self, db_name: str, supplynos: list = None):
        """使用直接 SQL 方式构建 peg 缓存（双向索引），加快构建速度
        
        Args:
            db_name: 数据库名称
            supplynos: 可选，supplyno 列表，如果提供则只加载这些 supplyno 相关的 peg 数据
            
        Returns:
            list: 收集到的所有 demandno 列表
        """

        demand_nos = set()
        
        # 构建 peg 缓存结构
        peg_cache = {
            self.PEG_DEMAND_TO_SUPPLY_KEY: defaultdict(list),
            self.PEG_SUPPLY_TO_DEMAND_KEY: defaultdict(list)
        }
        
        # 构建 WHERE 子句
        if supplynos:
            formatted_nos = ','.join([f"'{s}'" for s in supplynos])
            where_string = f"s.SupplyNo IN ({formatted_nos})"
        else:
            where_string = "1=1"  # 全量获取
        
        # 填充 SQL 语句
        sql = MINI_PEG_SQL.format(where_string=where_string)
        
        # 执行 SQL 查询
        try:
            result: DbResult = await db_exec_sql(
                db_name=db_name,
                sql=sql,
                description="构建 PEG 缓存"
            )
            
            # 处理查询结果
            data_list = result.data
            
            # 处理查询结果
            for item in data_list:
                demand_no = item.get('demandno', '')
                s_supply_no = item.get('s_supplyno', '')
                
                if demand_no and s_supply_no:
                    # 收集 demandno
                    demand_nos.add(demand_no)
                    
                    # 构建双向索引
                    if s_supply_no not in peg_cache[self.PEG_DEMAND_TO_SUPPLY_KEY][demand_no.lower()]:
                        peg_cache[self.PEG_DEMAND_TO_SUPPLY_KEY][demand_no.lower()].append(s_supply_no)
                    if demand_no not in peg_cache[self.PEG_SUPPLY_TO_DEMAND_KEY][s_supply_no.lower()]:
                        peg_cache[self.PEG_SUPPLY_TO_DEMAND_KEY][s_supply_no.lower()].append(demand_no)
            
            # 更新缓存
            self._cache[CacheItem.PEG.value] = peg_cache
            self._update_cache_timestamp(CacheItem.PEG.value)  # 更新缓存时间戳
            
        except Exception as e:
            logger.fail("生产数据缓存", "", f"PEG 缓存构建失败: {e}")
            raise e
        
        return list(demand_nos)
    

    async def _build_material_cache(self, db_name: str, material_nos: list = None):
        """使用数据库查询方式构建 material 缓存
        
        Args:
            db_name: 数据库名称
            material_nos: 可选，materialno 列表，如果提供则只加载这些物料号的数据
        """
        def process_item(item, cache):
            material_no = item.get('materialno', '')
            if material_no:
                cache[material_no.lower()] = item
        
        filter_string = ''
        if material_nos:
            formatted_nos = ','.join([f"'{m}'" for m in material_nos])
            filter_string = f"`MaterialNo` IN ({formatted_nos})"
        else:
            # 如果没有指定 material_nos，跳过查询，避免全量查询
            logger.info("生产数据缓存", "", "没有指定 material_nos，跳过 material 缓存构建")
            self._cache[CacheItem.MATERIAL.value] = {}
            return
        
        await self._build_cache(
            db_name=db_name,
            table_name="t_material",
            cache_name=CacheItem.MATERIAL.value,
            cache_factory=dict,
            process_item=process_item,
            filter_string=filter_string,
            order_fields=[("MaterialNo", "ASC")]
        )


    async def _build_bom_cache(self, db_name: str):
        """构建BOM缓存（按需加载，自动去重，分批查询，两级索引）
        
        从 supply_mo 缓存中提取 (materialno, matver) 组合，去重后查询对应的BOM数据。
        构建两级索引：
        - 一级索引：(productno, matver) -> List[BOM记录]（所有工序）
        - 二级索引：(productno, matver, itemno) -> List[BOM记录]（特定工序）
        
        当 BOM 数量较多时分批查询，避免 SQL 过长。
        
        Args:
            db_name: 数据库名称
        """
        if not self._cache[CacheItem.SUPPLY_MO.value]:
            logger.warning("生产数据缓存", "", "supply_mo 缓存为空，跳过 BOM 缓存构建")
            self._cache[CacheItem.BOM.value] = {
                'by_product': defaultdict(list),
                'by_item': defaultdict(list)
            }
            return
        
        bom_keys = {
            ((item.get('materialno') or '').lower(), (item.get('matver') or '').lower())
            for item in self._cache[CacheItem.SUPPLY_MO.value].values()
            if item.get('materialno') and item.get('matver')
        }
        
        if not bom_keys:
            logger.info("生产数据缓存", "", "没有需要加载的 BOM 数据")
            self._cache[CacheItem.BOM.value] = {
                'by_product': defaultdict(list),
                'by_item': defaultdict(list)
            }
            return
        
        total_keys = len(bom_keys)
        logger.info("生产数据缓存", "", f"需要加载 {total_keys} 个 BOM（已去重）")
        
        bom_cache_by_product = defaultdict(list)
        bom_cache_by_item = defaultdict(list)
        
        def process_item(item):
            productno = item.get('productno', '')
            matver = item.get('matver', '')
            itemno = item.get('itemno', '')
            
            if productno and matver:
                key_product = (productno.lower(), matver.lower())
                bom_cache_by_product[key_product].append(item)
                
                if itemno:
                    key_item = (productno.lower(), matver.lower(), itemno.lower())
                    bom_cache_by_item[key_item].append(item)
        
        batch_size = 500
        bom_keys_list = list(bom_keys)
        
        for batch_start in range(0, len(bom_keys_list), batch_size):
            batch = bom_keys_list[batch_start:batch_start + batch_size]
            batch_no = batch_start // batch_size + 1
            total_batches = (len(bom_keys_list) + batch_size - 1) // batch_size
            
            conditions = [
                f"(`ProductNo`='{productno}' AND `MatVer`='{matver}')"
                for productno, matver in batch
            ]
            filter_string = " OR ".join(conditions)
            
            logger.info(
                "生产数据缓存", "",
                f"正在查询第 {batch_no}/{total_batches} 批 BOM（{len(batch)} 条）"
            )
            
            try:
                bom_all_data = []
                cursor_values = None
                max_rounds = 1000
                bom_order_fields = [("ProductNo", "ASC"), ("MatVer", "ASC"), ("ItemNo", "ASC"), ("MaterialNo", "ASC")]

                for round_idx in range(1, max_rounds + 1):
                    result: DbResult = await db_query_cursor(
                        db_name=db_name,
                        model_or_tablename="t_mat_wc_bom",
                        filter_string=filter_string,
                        order_fields=bom_order_fields,
                        page_size=self.DEFAULT_PAGE_SIZE,
                        cursor_values=cursor_values,
                    )
                    if not result.data:
                        break
                    bom_all_data.extend(result.data)
                    cursor_values = result.meta.get("cursor_values")
                    if not result.meta.get("has_more", False):
                        break
                else:
                    logger.warning("生产数据缓存", f"构建 BOM 缓存（第{batch_no}批）", f"游标分页达到上限 {max_rounds} 轮，数据可能不完整")

                for item in bom_all_data:
                    process_item(item)
                    
            except Exception as e:
                logger.fail("生产数据缓存", f"构建 BOM 缓存（第{batch_no}批）", f"{e}")
                raise e
        
        self._cache[CacheItem.BOM.value] = {
            'by_product': bom_cache_by_product,
            'by_item': bom_cache_by_item
        }
        self._update_cache_timestamp(CacheItem.BOM.value)


    async def _build_mat_wc_cache(self, db_name: str):
        """构建工艺路线缓存（按需加载，自动去重）
        
        从 supply_mo 缓存中提取 (materialno, matver) 组合，去重后查询对应的工艺路线数据。
        工艺路线数据按 (materialno, matver) 作为键进行索引，方便快速查询。
        
        Args:
            db_name: 数据库名称
        """
        if not self._cache[CacheItem.SUPPLY_MO.value]:
            logger.warning("生产数据缓存", "", "supply_mo 缓存为空，跳过 mat_wc 缓存构建")
            self._cache[CacheItem.MAT_WC.value] = defaultdict(list)
            return
        
        mat_wc_keys = {
            ((item.get('materialno') or '').lower(), (item.get('matver') or '').lower())
            for item in self._cache[CacheItem.SUPPLY_MO.value].values()
            if item.get('materialno') and item.get('matver')
        }
        
        if not mat_wc_keys:
            logger.info("生产数据缓存", "", "没有需要加载的 mat_wc 数据")
            self._cache[CacheItem.MAT_WC.value] = defaultdict(list)
            return
        
        logger.info("生产数据缓存", "", f"需要加载 {len(mat_wc_keys)} 个 mat_wc（已去重）")
        
        def process_item(item, cache):
            materialno = item.get('materialno', '')
            matver = item.get('matver', '')
            if materialno and matver:
                key = (materialno.lower(), matver.lower())
                cache[key].append(item)
        
        batch_size = 500
        mat_wc_keys_list = list(mat_wc_keys)
        mat_wc_cache = defaultdict(list)
        
        for batch_start in range(0, len(mat_wc_keys_list), batch_size):
            batch = mat_wc_keys_list[batch_start:batch_start + batch_size]
            batch_no = batch_start // batch_size + 1
            total_batches = (len(mat_wc_keys_list) + batch_size - 1) // batch_size
            
            conditions = [
                f"(`MaterialNo`='{materialno}' AND `MatVer`='{matver}')"
                for materialno, matver in batch
            ]
            filter_string = " OR ".join(conditions)
            
            logger.info(
                "生产数据缓存", "",
                f"正在查询第 {batch_no}/{total_batches} 批 mat_wc（{len(batch)} 条）"
            )
            
            try:
                mat_wc_all_data = []
                cursor_values = None
                max_rounds = 1000
                mat_wc_order_fields = [("MaterialNo", "ASC"), ("MatVer", "ASC"), ("ItemNo", "ASC")]

                for round_idx in range(1, max_rounds + 1):
                    result: DbResult = await db_query_cursor(
                        db_name=db_name,
                        model_or_tablename="t_mat_wc",
                        filter_string=filter_string,
                        order_fields=mat_wc_order_fields,
                        page_size=self.DEFAULT_PAGE_SIZE,
                        cursor_values=cursor_values,
                    )
                    if not result.data:
                        break
                    mat_wc_all_data.extend(result.data)
                    cursor_values = result.meta.get("cursor_values")
                    if not result.meta.get("has_more", False):
                        break
                else:
                    logger.warning("生产数据缓存", f"构建 mat_wc 缓存（第{batch_no}批）", f"游标分页达到上限 {max_rounds} 轮，数据可能不完整")

                for item in mat_wc_all_data:
                    process_item(item, mat_wc_cache)
                    
            except Exception as e:
                logger.fail("生产数据缓存", f"构建 mat_wc 缓存（第{batch_no}批）", f"{e}")
                raise e
        
        self._cache[CacheItem.MAT_WC.value] = mat_wc_cache
        self._update_cache_timestamp(CacheItem.MAT_WC.value)


    async def _wait_for_loading(self, timeout: float = None) -> bool:
        """等待缓存加载完成
        
        Args:
            timeout: 等待超时时间（秒），默认使用 self.WAIT_TIMEOUT
            
        Returns:
            bool: True 表示等待成功（加载完成），False 表示超时
        """
        if timeout is None:
            timeout = self.WAIT_TIMEOUT
        
        try:
            await asyncio.wait_for(self._loading_complete.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            logger.warning("生产数据缓存", "", f"等待缓存加载超时（{timeout}秒）")
            return False


    async def _merge_pending_supplynos(self, new_supplynos: list) -> list:
        """合并待加载的 supplynos
        
        Args:
            new_supplynos: 新的 supplyno 列表
            
        Returns:
            list: 合并后的完整 supplyno 列表
        """
        async with self._pending_lock:
            self._pending_supplynos.update(new_supplynos)
            return list(self._pending_supplynos.copy())


    def _clear_pending_supplynos(self):
        """清除待加载的 supplynos"""
        self._pending_supplynos.clear()
    
    def _is_cache_expired(self, cache_name: str) -> bool:
        """检查缓存是否过期
        
        Args:
            cache_name: 缓存项名称
            
        Returns:
            bool: True 表示缓存已过期，False 表示缓存有效
        """
        import time
        current_time = time.time()
        cache_time = self._cache_timestamps.get(cache_name, 0.0)
        expiry_seconds = self.CACHE_EXPIRY_HOURS * self.SECONDS_PER_HOUR
        
        if cache_time == 0:
            return True  # 未加载过，视为过期
        
        if current_time - cache_time > expiry_seconds:
            return True  # 已过期
        
        return False  # 未过期
    
    def _update_cache_timestamp(self, cache_name: str):
        """更新缓存时间戳
        
        Args:
            cache_name: 缓存项名称
        """
        import time
        self._cache_timestamps[cache_name] = time.time()
    
    def _clear_expired_cache(self):
        """清理过期的缓存
        
        Returns:
            int: 清理的缓存项数量
        """
        import time
        expired_count = 0
        current_time = time.time()
        expiry_seconds = self.CACHE_EXPIRY_HOURS * self.SECONDS_PER_HOUR
        
        for cache_name in self._cache:
            cache_time = self._cache_timestamps.get(cache_name, 0.0)
            if cache_time > 0 and current_time - cache_time > expiry_seconds:
                # 清理过期缓存
                self._cache[cache_name].clear()
                self._cache_timestamps[cache_name] = 0.0
                expired_count += 1
                self._stats['total_expired'] += 1
                logger.info("生产数据缓存", "", f"清理过期缓存: {cache_name}")
        
        return expired_count


    async def establish_production_cache(self, supplynos: list, db_name: str = MYAPS_MAIN_DB, cache_items: List[Union[str, CacheItem]] = None):
        """PL 状态变更事件处理
        
        重新构建缓存：丢弃旧缓存，按需加载全新缓存。
        支持多批次并发时的等待机制和增量合并。
        
        Args:
            db_name: 数据库名称
            supplynos: supplyno 列表，指定需要加载的数据
            cache_items: 可选，指定需要加载的缓存项，若为None则加载所有缓存项
        """
        if not supplynos:
            logger.warning("生产数据缓存", "", "传入的 supplyno 列表为空，跳过按需加载")
            return

        # 设置缓存项，根据传入的 cache_items 覆盖默认配置
        if cache_items:
            self._set_cache_items(cache_items)
        
        async with self._load_lock:
            if self._is_loading:
                logger.info("生产数据缓存", "", f"缓存正在加载中（{len(supplynos)}个supplyno等待中）...")
                wait_success = await self._wait_for_loading()
                
                if not wait_success:
                    logger.warning("生产数据缓存", "", "等待缓存加载超时")
                    # 超时后，检查是否真的初始化完成
                    if not self._initialized:
                        logger.warning("生产数据缓存", "", "缓存加载未完成，需要重新加载")
                    else:
                        logger.info("生产数据缓存", "", "缓存已就绪，无需重新加载")
                        return
                else:
                    logger.info("生产数据缓存", "", "等待的缓存加载已完成")
                
                if self._initialized:
                    logger.info("生产数据缓存", "", "缓存已就绪，无需重新加载")
                    return
            
            merged_supplynos = await self._merge_pending_supplynos(supplynos)
            all_supplynos = list(set(merged_supplynos) | set(supplynos))
            
            logger.info("生产数据缓存", "", f"开始按需加载 {len(all_supplynos)} 个 supplyno 的数据...")
            self._is_loading = True
            self._loading_complete.clear()
            
            try:
                await asyncio.wait_for(
                    self._initialize_on_needed(db_name, all_supplynos),
                    timeout=self.LOAD_TIMEOUT
                )
                self._initialized = True
                self._clear_pending_supplynos()
                logger.success("生产数据缓存", "", f"按需加载完成，共 {len(all_supplynos)} 个 supplyno")
                
            except asyncio.TimeoutError:
                logger.fail("生产数据缓存", "", f"按需加载超时（{self.LOAD_TIMEOUT}秒）")
                self._is_loading = False
                self._loading_complete.set()
                self._initialized = False
                raise
            except Exception as e:
                logger.fail("生产数据缓存", "", f"按需加载失败: {e}")
                self._loading_complete.set()
                raise
            finally:
                if self._is_loading:
                    self._is_loading = False
                    self._loading_complete.set()


    def get_supply_mo(self, supply_no: str) -> Dict:
        """获取工单数据（按供应号查找）"""
        # 检查缓存是否过期
        if self._is_cache_expired(CacheItem.SUPPLY_MO.value):
            self._stats['total_misses'] += 1
            return {}
        
        data = self._cache[CacheItem.SUPPLY_MO.value].get((supply_no or '').lower())
        if data:
            self._stats['total_hits'] += 1
            return data
        
        self._stats['total_misses'] += 1
        return {}
    

    def batch_get_supply_mo(self, supplynos: List[str]) -> List[Dict]:
        """批量获取工单数据"""
        # 检查缓存是否过期
        if self._is_cache_expired(CacheItem.SUPPLY_MO.value):
            for _ in supplynos:
                self._stats['total_misses'] += 1
            return []
        
        results = []
        for supply_no in supplynos:
            data = self._cache[CacheItem.SUPPLY_MO.value].get((supply_no or '').lower())
            if data:
                results.append(data)
                self._stats['total_hits'] += 1
            else:
                self._stats['total_misses'] += 1
        return results
    

    def get_orderwc(self, supply_no: str) -> List[Dict]:
        """获取工序数据（按供应号查找）"""
        # 检查缓存是否过期
        if self._is_cache_expired(CacheItem.ORDER_WC.value):
            self._stats['total_misses'] += 1
            return []
        
        data = self._cache[CacheItem.ORDER_WC.value].get((supply_no or '').lower(), [])
        if data:
            self._stats['total_hits'] += 1
        else:
            self._stats['total_misses'] += 1
        return data
    

    def batch_get_orderwc(self, supplynos: List[str]) -> List[Dict]:
        """批量获取工序数据（按供应号查找）"""
        # 检查缓存是否过期
        if self._is_cache_expired(CacheItem.ORDER_WC.value):
            for _ in supplynos:
                self._stats['total_misses'] += 1
            return []
        
        results = []
        for supply_no in supplynos:
            data_list = self._cache[CacheItem.ORDER_WC.value].get((supply_no or '').lower(), [])
            results.extend(data_list)
            if data_list:
                self._stats['total_hits'] += 1
            else:
                self._stats['total_misses'] += 1
        return results
    

    def get_demand(self, demand_no: str) -> List[Dict]:
        """获取需求数据"""
        # 检查缓存是否过期
        if self._is_cache_expired(CacheItem.DEMAND.value):
            self._stats['total_misses'] += 1
            return []
        
        data = self._cache[CacheItem.DEMAND.value].get((demand_no or '').lower(), [])
        if data:
            self._stats['total_hits'] += 1
        else:
            self._stats['total_misses'] += 1
        return data
    

    def batch_get_demand(self, demandnos: List[str]) -> List[Dict]:
        """批量获取需求数据"""
        # 检查缓存是否过期
        if self._is_cache_expired(CacheItem.DEMAND.value):
            for _ in demandnos:
                self._stats['total_misses'] += 1
            return []
        
        results = []
        for demand_no in demandnos:
            data_list = self._cache[CacheItem.DEMAND.value].get((demand_no or '').lower(), [])
            results.extend(data_list)
            if data_list:
                self._stats['total_hits'] += 1
            else:
                self._stats['total_misses'] += 1
        return results
    

    def get_peg_by_demand(self, demand_no: str) -> List[str]:
        """根据 DemandNo 获取对应的 S_SupplyNo 列表，也可用于获取前置工单号"""
        if self._is_cache_expired(CacheItem.PEG.value):
            self._stats['total_misses'] += 1
            return []
        
        cache = self._cache[CacheItem.PEG.value][self.PEG_DEMAND_TO_SUPPLY_KEY]
        data = cache.get((demand_no or '').lower(), [])
        if data:
            self._stats['total_hits'] += 1
        else:
            self._stats['total_misses'] += 1
        return data
    
    def get_peg_by_supply(self, supply_no: str) -> List[str]:
        """根据 S_SupplyNo 获取对应的 DemandNo 列表，也可用于获取后续工单号"""
        if self._is_cache_expired(CacheItem.PEG.value):
            self._stats['total_misses'] += 1
            return []
        
        cache = self._cache[CacheItem.PEG.value][self.PEG_SUPPLY_TO_DEMAND_KEY]
        data = cache.get((supply_no or '').lower(), [])
        if data:
            self._stats['total_hits'] += 1
        else:
            self._stats['total_misses'] += 1
        return data
    
    def batch_get_peg_by_demand(self, demandnos: List[str]) -> Dict[str, List[str]]:
        """批量根据 DemandNo 获取 S_SupplyNo 列表"""
        if self._is_cache_expired(CacheItem.PEG.value):
            results = {}
            for demand_no in demandnos:
                results[demand_no] = []
                self._stats['total_misses'] += 1
            return results
        
        cache = self._cache[CacheItem.PEG.value][self.PEG_DEMAND_TO_SUPPLY_KEY]
        results = {}
        for demand_no in demandnos:
            data = cache.get((demand_no or '').lower(), [])
            results[demand_no] = data
            if data:
                self._stats['total_hits'] += 1
            else:
                self._stats['total_misses'] += 1
        return results
    

    def batch_get_peg_by_supply(self, supplynos: List[str]) -> Dict[str, List[str]]:
        """批量根据 S_SupplyNo 获取 DemandNo 列表"""
        if self._is_cache_expired(CacheItem.PEG.value):
            results = {}
            for supply_no in supplynos:
                results[supply_no] = []
                self._stats['total_misses'] += 1
            return results
        
        cache = self._cache[CacheItem.PEG.value][self.PEG_SUPPLY_TO_DEMAND_KEY]
        results = {}
        for supply_no in supplynos:
            data = cache.get((supply_no or '').lower(), [])
            results[supply_no] = data
            if data:
                self._stats['total_hits'] += 1
            else:
                self._stats['total_misses'] += 1
        return results
    

    def get_material(self, material_no: str) -> List[Dict]:
        """获取物料数据"""
        # 检查缓存是否过期
        if self._is_cache_expired(CacheItem.MATERIAL.value):
            self._stats['total_misses'] += 1
            return []
        
        data = self._cache[CacheItem.MATERIAL.value].get((material_no or '').lower())
        if data:
            self._stats['total_hits'] += 1
            return [data]
        
        self._stats['total_misses'] += 1
        return []
    

    def batch_get_material(self, materialnos: List[str]) -> List[Dict]:
        """批量获取物料数据"""
        # 检查缓存是否过期
        if self._is_cache_expired(CacheItem.MATERIAL.value):
            for _ in materialnos:
                self._stats['total_misses'] += 1
            return []
        
        results = []
        for material_no in materialnos:
            data = self._cache[CacheItem.MATERIAL.value].get((material_no or '').lower())
            if data:
                results.append(data)
                self._stats['total_hits'] += 1
            else:
                self._stats['total_misses'] += 1
        return results


    def get_bom(self, productno: str, matver: str, itemno: Optional[str] = None) -> List[Dict]:
        """获取BOM数据（按父件号和版本号查找，支持按工序号过滤）
        
        Args:
            productno: 父件号（对应 supply_mo.materialno）
            matver: 版本号（对应 supply_mo.matver）
            itemno: 工序号（可选），如果提供则只返回该工序的BOM
            
        Returns:
            BOM记录列表，每个记录包含子件信息
        """
        if self._is_cache_expired(CacheItem.BOM.value):
            self._stats['total_misses'] += 1
            return []
        
        bom_cache = self._cache[CacheItem.BOM.value]
        
        if itemno:
            key = ((productno or '').lower(), (matver or '').lower(), (itemno or '').lower())
            data = bom_cache.get('by_item', {}).get(key, [])
        else:
            key = ((productno or '').lower(), (matver or '').lower())
            data = bom_cache.get('by_product', {}).get(key, [])
        
        if data:
            self._stats['total_hits'] += 1
        else:
            self._stats['total_misses'] += 1
        return data


    def batch_get_bom(self, bom_keys: List[tuple]) -> Dict[tuple, List[Dict]]:
        """批量获取BOM数据（支持两种键格式）
        
        Args:
            bom_keys: 键列表，支持两种格式：
                     - (productno, matver)：返回该物料所有工序的BOM
                     - (productno, matver, itemno)：返回特定工序的BOM
            
        Returns:
            字典，键为输入的键，值为BOM记录列表
        """
        if self._is_cache_expired(CacheItem.BOM.value):
            results = {}
            for key in bom_keys:
                results[key] = []
                self._stats['total_misses'] += 1
            return results
        
        bom_cache = self._cache[CacheItem.BOM.value]
        results = {}
        
        for key in bom_keys:
            norm_key = tuple((v or '').lower() if isinstance(v, str) else v for v in key)
            if len(norm_key) == 3:
                data = bom_cache.get('by_item', {}).get(norm_key, [])
            elif len(norm_key) == 2:
                data = bom_cache.get('by_product', {}).get(norm_key, [])
            else:
                data = []
            
            results[key] = data
            if data:
                self._stats['total_hits'] += 1
            else:
                self._stats['total_misses'] += 1
        
        return results



    def get_mat_wc(self, materialno: str, matver: str) -> List[Dict]:
        """获取工艺路线数据（按物料号和版本号查找）
        
        Args:
            materialno: 物料号（对应 supply_mo.materialno）
            matver: 版本号（对应 supply_mo.matver）
            
        Returns:
            工艺路线记录列表，每个记录包含工序信息
        """
        if self._is_cache_expired(CacheItem.MAT_WC.value):
            self._stats['total_misses'] += 1
            return []
        
        key = ((materialno or '').lower(), (matver or '').lower())
        data = self._cache[CacheItem.MAT_WC.value].get(key, [])
        if data:
            self._stats['total_hits'] += 1
        else:
            self._stats['total_misses'] += 1
        return data


    def batch_get_mat_wc(self, mat_wc_keys: List[tuple]) -> Dict[tuple, List[Dict]]:
        """批量获取工艺路线数据
        
        Args:
            mat_wc_keys: (materialno, matver) 元组列表
            
        Returns:
            字典，键为 (materialno, matver)，值为工艺路线记录列表
        """
        if self._is_cache_expired(CacheItem.MAT_WC.value):
            results = {}
            for key in mat_wc_keys:
                results[key] = []
                self._stats['total_misses'] += 1
            return results
        
        results = {}
        for key in mat_wc_keys:
            norm_key = tuple((v or '').lower() if isinstance(v, str) else v for v in key)
            data = self._cache[CacheItem.MAT_WC.value].get(norm_key, [])
            results[key] = data
            if data:
                self._stats['total_hits'] += 1
            else:
                self._stats['total_misses'] += 1
        return results
    

    def get_cache_stats(self) -> Dict[str, Any]:
        """获取缓存统计信息"""
        # 计算当前缓存大小
        self._stats['cache_size'] = sum(
            len(v) for v in self._cache.values() if isinstance(v, dict)
        )
        # 添加详细的缓存大小信息
        return {
            **self._stats,
            'cache_sizes': {
                CacheItem.SUPPLY_MO.value: len(self._cache[CacheItem.SUPPLY_MO.value]),
                CacheItem.ORDER_WC.value: len(self._cache[CacheItem.ORDER_WC.value]),
                CacheItem.DEMAND.value: len(self._cache[CacheItem.DEMAND.value]),
                CacheItem.PEG.value: len(self._cache[CacheItem.PEG.value].get(self.PEG_DEMAND_TO_SUPPLY_KEY, {})),
                CacheItem.MATERIAL.value: len(self._cache[CacheItem.MATERIAL.value])
            },
            'expiry_hours': self.CACHE_EXPIRY_HOURS,
            'cache_timestamps': self._cache_timestamps
        }



# 业务标识参数候选：调用方多以关键字传参（如 supplyno=），需从中提取用于失败日志定位
_APS_BUSINESS_KEY_CANDIDATES = (
    "supplyno", "demandno", "supplynos", "materialno", "materialnos", "vendorno", "db_name",
)


def async_aps_error_handler(operation_name: str):
    def decorator(func):
        async def wrapper(self, *args, **kwargs):
            # 尝试获取操作对象（优先位置参数，其次常见业务键关键字，最后兜底"未知"）
            if args:
                target_obj = args[0]
            else:
                target_obj = next(
                    (kwargs[k] for k in _APS_BUSINESS_KEY_CANDIDATES if k in kwargs),
                    "未知"
                )
            try:
                return await func(self, *args, **kwargs)
            except Exception as e:
                logger.fail(operation_name, target_obj, f"发生错误：{e}")
                raise
        return wrapper
    return decorator




class CompensationDispatch(PydanticModel):
    """
    补偿回调的返回契约（ApsPayloadSponsor.compensate 调度用）：
    outcome 决定调度 {doc_type}_release_{outcome} 回写函数（命名契约：success/failed），
    params 为该回写函数的调用参数（**params 展开，参数名按各回写函数签名传入）。
    框架注入 msg_from='ERP' 与 memo_time（出站日志时间戳换算的业务本地时间），回调无需传入，
    传入也会被框架值覆盖。
    """
    outcome: Literal['success', 'failed'] = 'success'
    params: Dict[str, Any] = {}

    model_config = {'extra': 'forbid'}


class ApsPayloadSponsor:
    def __init__(self, production_cache_items: List[CacheItem] = None):
        """
        初始化APS数据存储类
        
        Args:
            production_cache_items: 要缓存的生产数据项，默认所有项
        """
        self._is_closed = False

        self._production_cache = _ProductionDataCache()
        if production_cache_items:
            self._production_cache._set_cache_items(cache_items=production_cache_items)
        
        # 导入必要的模块
        from apps.data_opt.utils.common import get_session
        from concurrent.futures import ThreadPoolExecutor
        
        # 创建标准的 requests 会话（避免 httpx 可能的事件循环冲突）
        self._http_session_sync = get_session(
            retries=3,
            pool_connections=50,
            pool_maxsize=100,
            connect_timeout=5.0,
            read_timeout=15.0,
            enable_monitor=False  # 禁用监控包装器，避免可能的冲突
        )
        
        # 创建线程池
        import os
        cpu_count = os.cpu_count() or 4
        max_workers = min(cpu_count * 5, 50)  # 最多50个线程
        self._executor = ThreadPoolExecutor(max_workers=max_workers)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def close(self):
        """关闭并释放资源"""
        if self._is_closed:
            return
        
        self._is_closed = True
        
        if hasattr(self, '_http_session_sync') and self._http_session_sync:
            try:
                self._http_session_sync.close()
            except Exception:
                pass
        
        if hasattr(self, '_executor') and self._executor:
            try:
                self._executor.shutdown(wait=False)
            except Exception:
                pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False


    @async_aps_error_handler("建立生产缓存")
    async def establish_production_cache(self, supplynos: List[str]) -> _ProductionDataCache:
        """
        建立生产缓存
        
        Args:
            supplynos: S_SupplyNo 列表
        """
        await self._production_cache.establish_production_cache(supplynos=supplynos)
        return self._production_cache


    @async_aps_error_handler("建立物料缓存")
    async def establish_material_cache(
        self,
        material_nos: List[str],
        db_name: str = MYAPS_MAIN_DB,
    ) -> _ProductionDataCache:
        """
        按 materialno 直接建立物料主数据缓存（不依赖 supply_mo/demand）

        Args:
            material_nos: MaterialNo 列表
            db_name: 数据库名称，默认主账套
        """
        await self._production_cache._build_material_cache(
            db_name=db_name, material_nos=material_nos
        )
        return self._production_cache


    @classmethod
    async def _call_api(cls, method: str, url: str, **kwargs) -> Dict[str, Any]:
        """
        异步通用 API 调用方法，包含错误处理、超时设置和重试机制
        
        Args:
            method: HTTP 方法，如 'GET', 'POST', 'PATCH', 'PUT'
            url: API 地址
            **kwargs: 其他参数，如 json, timeout 等
        
        Returns:
            API 返回的 JSON 数据
        
        Raises:
            Exception: API 调用失败
        """
        from apps.data_opt.utils.common import get_async_session
        
        max_retries = 3
        retry_count = 0
        timeout = kwargs.pop('timeout', (30, 60))
        
        while retry_count < max_retries:
            # 每次重试都获取新的异步会话
            async_session = await get_async_session()
            
            try:
                # 直接使用原始的 httpx.AsyncClient 方法
                if hasattr(async_session, 'client') and hasattr(async_session.client, 'request'):
                    # 使用包装的客户端
                    response = await async_session.client.request(method, url, timeout=timeout, **kwargs)
                elif hasattr(async_session, 'request'):
                    # 使用直接的客户端
                    response = await async_session.request(method, url, timeout=timeout, **kwargs)
                else:
                    # 尝试使用 get_async 等方法
                    # 获取对应的异步方法
                    if method.upper() == 'GET':
                        method_func = getattr(async_session, 'get_async', None)
                    elif method.upper() == 'POST':
                        method_func = getattr(async_session, 'post_async', None)
                    elif method.upper() == 'PATCH':
                        method_func = getattr(async_session, 'patch_async', None)
                    elif method.upper() == 'PUT':
                        method_func = getattr(async_session, 'put_async', None)
                    elif method.upper() == 'DELETE':
                        method_func = getattr(async_session, 'delete_async', None)
                    else:
                        raise ValueError(f"不支持的 HTTP 方法: {method}")
                    
                    # 检查方法是否存在且可调用
                    if not method_func:
                        raise Exception(f"异步会话没有 {method.upper()}_async 方法")
                    if not callable(method_func):
                        raise Exception(f"{method.upper()}_async 不是可调用对象，类型: {type(method_func)}")
                    
                    # 调用方法获取响应
                    response = await method_func(url, timeout=timeout, **kwargs)
                
                # 检查 HTTP 状态码
                if hasattr(response, 'raise_for_status'):
                    response.raise_for_status()
                elif hasattr(response, 'status_code') and response.status_code >= 400:
                    raise Exception(f"HTTP 错误: {response.status_code}")
                
                # 获取响应数据
                # 检查 response 是否是字符串
                if isinstance(response, str):
                    # 如果是字符串，尝试解析为 JSON
                    try:
                        return json.loads(response)
                    except json.JSONDecodeError:
                        raise Exception(f"响应是字符串但不是有效的 JSON: {response}")
                
                # 检查 response 是否是 None
                if response is None:
                    raise Exception("响应对象为 None")
                
                # 检查 response 是否有 json 方法
                if hasattr(response, 'json'):
                    if callable(response.json):
                        if inspect.iscoroutinefunction(response.json):
                            return await response.json()
                        else:
                            return response.json()
                    else:
                        # 如果 json 不是可调用对象，尝试直接返回它
                        return response.json
                # 检查 response 是否有 text 方法
                elif hasattr(response, 'text'):
                    if callable(response.text):
                        text = await response.text() if inspect.iscoroutinefunction(response.text) else response.text()
                        try:
                            return json.loads(text)
                        except json.JSONDecodeError:
                            raise Exception(f"响应文本不是有效的 JSON: {text}")
                    else:
                        # 如果 text 不是可调用对象，尝试直接返回它
                        try:
                            return json.loads(response.text)
                        except json.JSONDecodeError:
                            raise Exception(f"响应文本不是有效的 JSON: {response.text}")
                # 检查 response 是否是字典
                elif isinstance(response, dict):
                    return response
                # 检查 response 是否是列表
                elif isinstance(response, list):
                    return response
                else:
                    raise Exception(f"无法获取响应数据，响应类型: {type(response)}")
                    
            except (Exception) as e:
                retry_count += 1
                logger.warning(f"API 调用失败，第{retry_count}次重试: {str(e)}")
                if retry_count >= max_retries:
                    logger.fail("API 调用", url, str(e))
                    raise
                await asyncio.sleep(1 * retry_count)  # 指数退避策略
            finally:
                # 关闭异步会话
                if hasattr(async_session, 'aclose'):
                    await async_session.aclose()
                elif hasattr(async_session, 'close'):
                    async_session.close()
        
        # 理论上不会走到这里
        raise Exception("API 调用失败：达到最大重试次数")


    # 补偿单据类型 → 数据表映射（与各回写函数的目标表一致：MO/PR 回写 t_supply，RS 回写 t_demand）
    _COMPENSATE_DOC_TABLES = {'MO': 't_supply', 'RS': 't_demand', 'PR': 't_supply'}

    # 配对取证模式的候选上限：按时间倒序取 N 条逐条做键值邻接校验，
    # 防止粗筛条件过宽时拉出大量日志行
    _COMPENSATE_PAIR_CANDIDATE_LIMIT = 10

    @classmethod
    async def compensate(cls, response_parser: Callable, info_terms: Union[str, List[str]], doc_type: Literal['MO', 'RS', 'PR'] = 'MO', db_name: str = MYAPS_MAIN_DB,
                         url_contains: str = None, request_body_contains_all: Union[str, List[str], Dict[str, str]] = None, log_lookback_seconds: int = 1800,
                         info_lookback_days: int = 3):
        """
        通用数据补偿工具：界定与补偿两头均由调用方提供，本方法只负责编排与取证。

        流程：按 info_terms 对 apiex_info 做 LIKE 子串匹配查出数据 → 提取 apiex_info 开头的
        推送时间（业务规则保证以 yyyy-MM-dd HH:mm:ss 开头）→ 取证：按 request_body_contains_all
        与 url_contains 索引时间窗（推送时间前 log_lookback_seconds 秒起）内最新一条
        OutboundAPIRequest（仅"拿到响应体"的日志可入选，见下方注）→ 回调解析响应输出调度
        契约 CompensationDispatch，由本方法统一调度 {doc_type}_release_{outcome} 回写函数。

        通用约定：模板串一律 format(**dto) 渲染；单条取证失败记 warning 跳过、回调异常或
        返回不符合契约计入异常数，均不中断整批。

        🅰 response_parser: async def response_parser(dto, log) -> CompensationDispatch | None，
          只做响应解析，不调用回写函数；返回 None = 跳过该条（需人工核对）；
          log 保证非 None，其 response_body 已尽力转为 dict（失败保留源字符串）
        🅰 doc_type: 单据类型，决定查询表与回写函数（MO/PR → t_supply，RS → t_demand）
        🅰 info_terms: apiex_info 子串匹配值，必传，str 或 list（条目间 OR，自动包裹 %）；
          需 AND 语义时在单个值内自行嵌入 %（如 "2026-12-05%Deadlock found"）
        🅰 db_name: 账套名称，默认 MYAPS_MAIN_DB
        🅰 url_contains: 出站日志 url 索引关键字，None 不设限
        🅰 request_body_contains_all: 出站日志 request_body 索引条件，None/空按 doc_type
          归一为默认模板（MO/PR: '{supplyno}'，RS: '{demandno}'），不提供"不设请求体限制"模式；
          ─ str/list[str]（子串模式）：须同时包含全部匹配串（AND）才入选；元素含 {} 按模板
            渲染、否则原样匹配；独立匹配兼容紧凑/带空格两种 JSON 序列化，但不约束键值邻接，
            防不住跨键碰撞（值挂在其他键下）；推荐字段锚定+值边界（如 ['"BACKUP2"', '"{supplyno}"']）
          ─ dict（配对模式）：{键名: 期望值}，要求全部键值对紧邻（"键"\\s*:\\s*"值"，
            同样兼容两种序列化），杜绝跨键碰撞；键/值写裸字符串（引号由框架添加）、
            值仅支持 JSON 字符串；候选按时间倒序逐条校验，取最新通过的一条
            （碰撞候选让位给下一条，全不通过按无日志跳过）
        🅰 info_lookback_days: 只补偿 apiex_info 含近 N 天日期的记录（框架级重试边界，
          超窗记录留存待人工，避免顽固错误无限重扫）；默认 3，0/None 不启用；
          生效窗口 = min(MONITOR_RETENTION_DAYS, 传入值)——取证日志按保留期清理，
          超窗取证等于让顽固数据在人工处理前失去本地证据
        🅰 log_lookback_seconds: 出站日志时间窗（秒），自推送时间前推，默认 1800

        注：取证仅选"拿到响应体"的日志（response_body 非 NULL，防网络错误/超时日志把空响应
          喂给回调）；HTTP 4xx/5xx 但带响应体的仍入选——失败响应同样是有效证据，
          业务层成败由 response_parser 判定，不在此过滤
        注：查询走 db_query 表名字符串通道（外部库表由模型 inspect 而来，合成主键 vid 实际
          不存在，ORM 通道不可用）；dto 键名统一小写；db_query 默认最多返回 1000 条
        """
        table = cls._COMPENSATE_DOC_TABLES.get(doc_type)
        if not table:
            raise ValueError(f"未知的补偿单据类型: {doc_type}，可选 {list(cls._COMPENSATE_DOC_TABLES)}")

        # ── 界定：apiex_info 含任一匹配值即需补偿，OR 连接；值自动包裹 % 通配符并转义防注入 ──
        from globalobjects.db_manager import escape_sql_value
        terms = [info_terms] if isinstance(info_terms, str) else info_terms
        if not terms or not all(t for t in terms):
            raise ValueError("info_terms 不能为空或含空值（空串成员会生成 LIKE '%%' 全表匹配）")
        where_terms = " OR ".join(
            f"`ApiEx_Info` LIKE {escape_sql_value(f'%{t}%')}" for t in terms
        )
        if info_lookback_days:
            # 生效窗口钳制到日志保留期内（理由见 docstring），日期串按业务时区取值
            effective_days = min(MONITOR_RETENTION_DAYS, info_lookback_days)
            date_terms = " OR ".join(
                "`ApiEx_Info` LIKE " + escape_sql_value(
                    f"%{(datetime.now(_BUSINESS_TIMEZONE) - timedelta(days=i)).strftime('%Y-%m-%d')}%"
                )
                for i in range(effective_days)
            )
            where_terms = f"({where_terms}) AND ({date_terms})"
        result: DbResult = await db_query(
            db_name=db_name,
            model_or_tablename=table,
            filter_string=where_terms,
        )
        rows = result.data or []

        # ── 解析 + 取证：提取推送时间，索引最新出站日志，构造 [(datetime, dto, log, memo_time), ...] ──
        from apps.common.monitor.models import OutboundAPIRequest
        # dict 配对模式：保留键值对模板供逐行精判，拆出的带引号子串走下方 SQL 粗筛通道
        pair_terms = None
        if isinstance(request_body_contains_all, dict) and request_body_contains_all:
            pair_terms = [(k, v) for k, v in request_body_contains_all.items() if k and v]
            if not pair_terms:
                raise ValueError("request_body_contains_all dict 的键与值不能全为空")
            request_body_contains_all = [f'"{t}"' for pair in pair_terms for t in pair]
        # None/空归一为默认取证模板，统一转为 list[str]（AND 语义）
        if not request_body_contains_all:
            request_body_contains_all = ['{demandno}' if doc_type == 'RS' else '{supplyno}']
        elif isinstance(request_body_contains_all, str):
            request_body_contains_all = [request_body_contains_all]
        request_body_contains_all = [t for t in request_body_contains_all if t]
        if not request_body_contains_all:  # 全空串兜底默认模板，保证"框架永不无请求体取证"
            request_body_contains_all = ['{demandno}' if doc_type == 'RS' else '{supplyno}']
        compensation_list = []
        forensic_skip_count = 0  # 取证阶段跳过行数（apiex_info 解析失败 / 未找到出站日志）
        for row in rows:
            dto = dict(row)
            m = re.match(r'\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', str(dto.get('apiex_info') or ''))
            if not m:
                # 业务规则保证 apiex_info 以 datetime 开头，此处仅防御性兜底
                logger.warning("通用补偿", "", f"apiex_info 解析不到推送时间，跳过该行: {dto}")
                forensic_skip_count += 1
                continue
            # 显式附业务时区，防 tortoise use_tz 模式下 naive 值被按 UTC 解释
            apiex_info_time = datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S').replace(tzinfo=_BUSINESS_TIMEZONE)

            # 取证：粗筛（请求体子串 AND + url + 时间窗）后，子串模式取最新，配对模式取最新通过精判的一条
            log_entry = None
            try:
                log_filter = {
                    # 日志 timestamp 以 aware UTC 写库（SQLite 按文本比较），阈值须换算到 UTC
                    'timestamp__gte': apiex_info_time.astimezone(timezone.utc) - timedelta(seconds=log_lookback_seconds),
                    # 有效性过滤，理由见 docstring 注
                    'response_body__not_isnull': True,
                }
                if url_contains:
                    log_filter['url__icontains'] = url_contains
                qs = OutboundAPIRequest.filter(**log_filter)
                for body_term in request_body_contains_all:
                    body_value = body_term.format(**dto) if '{' in body_term else body_term
                    qs = qs.filter(request_body__icontains=body_value)
                if pair_terms is None:
                    logs = await qs.order_by('-timestamp').limit(1)
                    if logs:
                        log_entry = logs[0]
                else:
                    # 键值邻接精判（先渲染后 escape，KeyError 由外层容错接住）：
                    # 倒序候选逐条校验，碰撞候选让位，全不过按无日志跳过
                    patterns = [
                        re.compile('"{}"\\s*:\\s*"{}"'.format(
                            re.escape(k.format(**dto) if '{' in k else k),
                            re.escape(v.format(**dto) if '{' in v else v)))
                        for k, v in pair_terms
                    ]
                    logs = await qs.order_by('-timestamp').limit(cls._COMPENSATE_PAIR_CANDIDATE_LIMIT)
                    for cand in logs:
                        body_text = cand.request_body or ''
                        if all(p.search(body_text) for p in patterns):
                            log_entry = cand
                            break
                if log_entry is not None:
                    # 返回体一般是 JSON 字符串，尽力转为 dict；转换失败保留源字符串
                    try:
                        log_entry.response_body = json.loads(log_entry.response_body)
                    except (ValueError, TypeError):
                        pass
            except KeyError as e:
                logger.warning("通用补偿", "", f"request_body_contains_all 模板引用了 dto 不存在的字段 {e}，该条按无日志处理: {dto}")
            except Exception as e:
                logger.warning("通用补偿", "", f"出站日志索引失败，该条按无日志处理: {e}")

            if log_entry is None:
                # 无解析依据即跳过（回调不接收 None），告警交人工核对
                logger.warning("通用补偿", "", f"未找到匹配的出站日志，跳过该条（需人工核对）: {str(dto)[:200]}")
                forensic_skip_count += 1
                continue
            # memo_time = 原推送时刻（日志时间戳换算业务本地时区），使回写 memo 保留首推语义
            _ts = log_entry.timestamp
            memo_time = _ts.astimezone(_BUSINESS_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S') if _ts else None
            compensation_list.append((apiex_info_time, dto, log_entry, memo_time))

        if not compensation_list:
            logger.info("通用补偿", "", f"没有可自动补偿的数据（扫描{len(rows)}条，取证跳过{forensic_skip_count}）")
            return

        # ── 补偿：回调只解析输出契约，回写函数调度与逐条容错由本方法统一编排 ──
        _erp = EventResultPoster(db_name=db_name)
        done_count, skip_count, error_count = 0, 0, 0
        for apiex_info_time, dto, log_entry, memo_time in compensation_list:
            try:
                dispatch = await response_parser(dto, log_entry)
                if dispatch is None:
                    skip_count += 1
                    logger.info("通用补偿", "", f"回调返回 None，跳过该条（需人工核对）: {str(dto)[:200]}")
                    continue
                if not isinstance(dispatch, CompensationDispatch):
                    raise TypeError(f"回调返回不符合契约 CompensationDispatch: {type(dispatch).__name__}")
                method = getattr(_erp, f"{doc_type.lower()}_release_{dispatch.outcome}", None)
                if method is None:
                    raise AttributeError(
                        f"EventResultPoster 不存在回写函数 {doc_type.lower()}_release_{dispatch.outcome}"
                        f"（命名契约：{{doc_type}}_release_success/failed）"
                    )
                # 框架注入 msg_from 与 memo_time，回调 params 中的同名键被覆盖
                payload = {**(dispatch.params or {}), 'msg_from': 'ERP', 'memo_time': memo_time}
                result = await method(**payload)
                done_count += 1
                logger.success("通用补偿", "", f"已调度 {doc_type}_release_{dispatch.outcome}: params={payload}, result={str(result)[:200]}")
            except Exception as e:
                logger.fail("通用补偿", "", f"单条补偿异常: {e}; dto: {str(dto)[:200]}")
                error_count += 1
        logger.success("通用补偿", "", f"补偿完成，扫描{len(rows)}条，取证跳过{forensic_skip_count}，可调度{len(compensation_list)}，回写成功{done_count}，需人工核对{skip_count}，异常{error_count}")
        # 方案A（已注释，备后续需要）：单条补偿异常计入 error_count 时抛异常，让调度器记红（否则批处理吞异常导致执行历史全绿）。
        # compensate_list 为空（L1729 提前 return）属正常无数据，不视为失败。
        # if error_count > 0:
        #     raise RuntimeError(f"补偿完成但存在 {error_count} 条回写失败，详见上方单条异常日志")


    @classmethod
    async def mto_workreport_to_virtual_stock(cls, db_name:str=MYAPS_MAIN_DB):
        """
        异步将报工数据 转化为 虚拟库存 数据，只处理MTO报工
        🅰 db: 账套名称，默认MYAPS_MAIN_DB
        """
        try:
            now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            mo_complete_data = []
            cursor_values = None
            page_size = 1000
            max_rounds = 1000
            order_fields = [("MaterialNo", "ASC"), ("SupplyNo", "ASC")]

            for round_idx in range(1, max_rounds + 1):
                result: DbResult = await db_query_cursor(
                    db_name=db_name,
                    model_or_tablename="v_supply_complete",
                    order_fields=order_fields,
                    page_size=page_size,
                    cursor_values=cursor_values,
                )
                if not result.data:
                    break
                mo_complete_data.extend(result.data)
                cursor_values = result.meta.get("cursor_values")
                if not result.meta.get("has_more", False):
                    break
            else:
                logger.warning("MTO报工转虚拟库存", "", f"游标分页达到上限 {max_rounds} 轮，数据可能不完整")
            df_mto_vir_st = None
            if mo_complete_data:
                df_mo_complete = pd.DataFrame(mo_complete_data)
                df_mto_vir_st = (df_mo_complete[df_mo_complete['category'] == gc.ProductCategoryEnum.MTO]
                        [['materialno', 'vendorno', 'finalopqty', 'category', 'avail_date']]
                        .groupby('vendorno', as_index=False)
                        .agg({
                            'finalopqty': 'sum',
                            'materialno': 'first',
                            'category': 'first',
                            'avail_date': 'first',
                        }))
                df_mto_vir_st['supplyno'] = df_mto_vir_st['materialno'] + '-' + df_mto_vir_st['vendorno']
                df_mto_vir_st['type'] = gc.SupplyTypeEnum.ST
                df_mto_vir_st['priority'] = 0
                df_mto_vir_st['status'] = gc.OrderStatusEnum.NEW
                df_mto_vir_st['dt_req'] = df_mto_vir_st['avail_date']
                df_mto_vir_st['create_date'] = now
                df_mto_vir_st['itemno'] = pdv.ITEMNO
                df_mto_vir_st.rename(columns={'finalopqty': 'avail_qty'}, inplace=True)
            return df_mto_vir_st
        except Exception as e:
            logger.fail("MTO报工转虚拟库存", "", f"{e}")
            raise e



    @classmethod
    async def refresh_stock(cls, stock_data:ExternalDataSet, group_by:list=['materialno'], dbs:str=MYAPS_DB_SET):
        stock_data = await stock_data.dumps()
        timestamp = datetime.now().strftime('%m%d-%H%M')
        df = pd.DataFrame(stock_data)
        # 按materialno分组，avail_qty求和，其他字段取first
        sum_cols = ['avail_qty']
        first_cols = [col for col in df.columns if col not in group_by + sum_cols]
        agg_dict = {col: 'first' for col in first_cols}
        agg_dict.update({col: 'sum' for col in sum_cols})
        aggregated_stock = df.groupby(group_by).agg(agg_dict).reset_index()
        # 替换缺失值为None
        aggregated_stock = aggregated_stock.replace({pd.NA: None, pd.NaT: None, float('nan'): None})
        # 生成supplyno字段为materialno@timestamp
        aggregated_stock['supplyno'] = aggregated_stock[group_by].apply(lambda x: '-'.join(x.astype(str)), axis=1) + '@' + timestamp
        await cls.refresh_supply(aggregated_stock.to_dict(orient='records'), type_=gc.SupplyTypeEnum.ST, dbs=dbs)



    @classmethod
    async def refresh_supply(cls, supply_data:Union[List[Dict[str, Any]], pd.DataFrame], type_:Literal['ST', 'PO']='ST', dbs:str=MYAPS_DB_SET):
        try:
            from apps.io_api.schemas import AcceptSupply

            if isinstance(supply_data, pd.DataFrame):
                supply_data = supply_data.to_dict('records')
            supply_data = [AcceptSupply(**item).model_dump(exclude_none=True) for item in supply_data]
            
            # 首先删除该类型的所有供应记录
            # type_ 可能是枚举成员（gc.SupplyTypeEnum.ST）或字符串字面量（'ST'），
            # 枚举成员 str() 得到 'SupplyTypeEnum.ST' 会导致 filter 不匹配，必须取 .value
            type_value = type_.value if hasattr(type_, 'value') else type_
            delete_result: MultiDbResult = await db_delete(db_names=dbs, model_or_tablename="t_supply", filter_string=f"`Type`='{type_value}'")
            
            # 然后新增这些供应记录
            if supply_data:
                create_result: MultiDbResult = await db_bupsert(db_names=dbs, model_or_tablename="t_supply", data_list=supply_data)
                if create_result.success:
                    logger.success("刷新供应数据", f"type_{type_value}", f"账套{dbs}")
                else:
                    logger.fail("刷新供应数据", f"type_{type_value}", create_result.message)
            else:
                if delete_result.success:
                    logger.success("刷新供应数据", f"type_{type_value}", f"账套{dbs}")
                else:
                    logger.fail("刷新供应数据", f"type_{type_value}", delete_result.message)
        except Exception as e:
            logger.fail("刷新供应数据", f"type_{type_value}", f"{e}")
            raise e


    _OVERLONG_PROCESS_HOUR_THRESHOLD = 838

    @classmethod
    async def _clamp_overlong_process_time(cls, db_name: str) -> list[dict]:
        """
        钳制 t_orderwc 中 DT_End-DT_Start 超过 MySQL TIME 上限(838:59:59)的记录。
        v_orderwc.ProcessTime = timediff(DT_End, DT_Start) 在物化到临时表时会触发 1292，
        故在调用 UpdateConfirmQtyToOrderWC 前临时把 DT_End 改成 DT_Start+838h。
        返回被钳制记录的原始快照，供 _restore_overlong_process_time 恢复。

        注意：
        - 快照通过游标分页取全量，避免 db_query 默认 1000 条上限漏取导致原值丢失。
        - 钳制 UPDATE 以快照内 OrderNo 列表限定，避免 SELECT/UPDATE 之间新出现的超长记录
          被误钳却不在快照中、恢复时漏回写而丢失原值。
        - 钳制失败抛异常，由上层 confirm_workreport 统一兜底，避免降级继续触发存储过程 1292。
        """
        threshold = cls._OVERLONG_PROCESS_HOUR_THRESHOLD
        overlong_filter = (
            f"`DT_Start` IS NOT NULL AND `DT_End` IS NOT NULL "
            f"AND TIMESTAMPDIFF(HOUR, `DT_Start`, `DT_End`) > {threshold}"
        )
        dirty_rows: list[dict] = []
        cursor_values = None
        while True:
            page = await db_query_cursor(
                db_name=db_name,
                model_or_tablename="t_orderwc",
                select="OrderNo, SupplyNo, ItemNo, DT_Start, DT_End",
                filter_string=overlong_filter,
                order_fields=[("OrderNo", "ASC")],
                page_size=1000,
                cursor_values=cursor_values,
            )
            dirty_rows.extend(page.data)
            if not page.meta.get("has_more"):
                break
            cursor_values = page.meta.get("cursor_values")
        if not dirty_rows:
            return []
        keys = ", ".join(f"{r.get('SupplyNo')}/{r.get('ItemNo')}" for r in dirty_rows)
        logger.warning(
            f"发现 {len(dirty_rows)} 条超长工序时长记录（DT_End-DT_Start>{threshold}h），"
            f"临时钳制 DT_End=DT_Start+{threshold}h：{keys}"
        )
        orderno_list = ", ".join(escape_sql_value(r.get("OrderNo")) for r in dirty_rows)
        await db_exec_sql(
            db_name=db_name,
            sql=(
                f"UPDATE `t_orderwc` SET `DT_End` = DATE_ADD(`DT_Start`, INTERVAL {threshold} HOUR) "
                f"WHERE `OrderNo` IN ({orderno_list})"
            ),
            description="钳制超长工序时长",
        )
        return dirty_rows

    @classmethod
    async def _restore_overlong_process_time(cls, db_name: str, dirty_rows: list[dict]):
        """
        恢复被钳制的 DT_End 原值（按预检快照逐条回写）。
        恢复失败抛异常，由上层 confirm_workreport 兜底，避免 DT_End 静默停留在钳制值。
        """
        for row in dirty_rows:
            await db_exec_sql(
                db_name=db_name,
                sql="UPDATE `t_orderwc` SET `DT_End` = %s WHERE `OrderNo` = %s",
                params=[row.get("DT_End"), row.get("OrderNo")],
                description="恢复超长工序时长",
            )
        logger.success("恢复超长工序时长", f"共{len(dirty_rows)}条")

    @classmethod
    async def confirm_workreport(cls, db_name:str=MYAPS_MAIN_DB):
        """
        异步确认 工作报工 数据
        🅰 workreport_data: 工作报工数据
        🅰 db_name: 账套名称，默认MYAPS_MAIN_DB
        """
        try:
            logger.start("确认报工记录任务")
            dirty_rows = await cls._clamp_overlong_process_time(db_name)
            proc_result: Optional[MultiDbResult] = None
            proc_error: Optional[Exception] = None
            try:
                # 事务B（报工存储过程批量更新t_OrderWC）与MO回写4表事务共用同一把锁，
                # 谁先拿到锁谁先执行，另一方排队等待，避免锁序冲突死锁(1213)。
                # 锁TTL取DISTRIBUTED_LOCK_TIMEOUT（默认200秒），需覆盖存储过程最坏耗时；
                # 若等待/持锁超时，本次任务失败并由下个调度周期重试，不影响回写补偿链路。
                # 注意残余缺口：本函数前后对 t_orderwc 的钳制/恢复 UPDATE 不在锁内——
                # 钳制在取锁前执行（多行 IN 更新可持A等B），恢复在放锁后的 finally 执行
                # （有意设计：取锁失败也必须恢复钳制值，避免 DT_End 静默停留）。
                # 这两处与持锁事务仍可能形成 1213，靠 InnoDB 检测回滚 + 重试兜底。
                from apps.common.utils.distributed_lock import DistributedLock, get_distributed_lock_config
                _lock_config = get_distributed_lock_config()
                async with DistributedLock(
                    f"{_MO_RELEASE_LOCK_KEY}:{db_name}", timeout=_lock_config["timeout"]
                ).lock(max_wait=_lock_config["wait_timeout"]) as _lock_acquired:
                    if not _lock_acquired:
                        raise Exception(
                            f"无法获取分布式锁 {_MO_RELEASE_LOCK_KEY}:{db_name}（回写事务占用中）"
                        )
                    proc_result = await call_dbprocdure(db_names=db_name, procedure_name="UpdateConfirmQtyToOrderWC")
            except Exception as e:
                proc_error = e
            finally:
                if dirty_rows:
                    try:
                        await cls._restore_overlong_process_time(db_name, dirty_rows)
                    except Exception as restore_err:
                        proc_status = "成功" if proc_error is None else f"失败({proc_error})"
                        raise Exception(
                            f"恢复超长工序时长DT_End失败，t_orderwc.DT_End可能停留在钳制值；"
                            f"存储过程UpdateConfirmQtyToOrderWC执行{proc_status}；"
                            f"恢复异常: {restore_err}"
                        ) from restore_err
                if proc_error is not None:
                    raise proc_error
            logger.success("确认报工记录任务")
            return proc_result
        except Exception as e:
            logger.fail("确认报工记录任务", "", f"{e}")
            raise e


    @classmethod
    async def get_new_pr_data(cls):
        try:
            all_data = []
            cursor_values = None
            page_size = 1000
            max_rounds = 1000
            order_fields = [("SupplyNo", "ASC")]

            for round_idx in range(1, max_rounds + 1):
                result: DbResult = await db_query_cursor(
                    db_name=MYAPS_MAIN_DB,
                    model_or_tablename="v_supply",
                    filter_string="`Type`='PR' AND `Status`='NEW'",
                    order_fields=order_fields,
                    page_size=page_size,
                    cursor_values=cursor_values,
                )
                if not result.data:
                    break
                all_data.extend(result.data)
                cursor_values = result.meta.get("cursor_values")
                if not result.meta.get("has_more", False):
                    break
            else:
                logger.warning(f"获取新PR数据：已达游标分页上限 {max_rounds} 轮，累计获取{len(all_data)}条，数据可能不完整")

            return all_data
        except Exception as e:
            logger.fail("获取新PR数据", "", f"{e}")
            return []


    @classmethod
    async def aggregate_pr_data(cls, pr_data_list: list[dict]=None, group_by: list=['materialno', 'avail_date', 'vendorno'], batch_size: int=100) -> list[tuple[list[dict], list[str]]]:
        """
        聚合 PR avail_qty 字段，按批次返回列表
        Args:
            pr_data_list: PR 数据列表，若为None则查询主账套中状态为 NEW 的 PR 数据
            group_by: 分组字段，默认['materialno', 'avail_date', 'vendorno']
            batch_size: 每批聚合数据的数量，默认100
        Returns:
            list[(batch_agg_data, batch_supplynos)]
            - batch_agg_data: 该批次的聚合数据列表
            - batch_supplynos: 该批次对应的原始 supplyno 列表
        """
        import pandas as pd

        if not pr_data_list:
            pr_data_list = await cls.get_new_pr_data()
            if not pr_data_list:
                return []

        pr_datetime_fields = ('avail_date', 'create_date', 'avail_end_date', 'sys_date', 'sys_stamp')

        df = pd.DataFrame(pr_data_list)
        
        keep_cols = ['materialno', 'category', 'avail_qty', 'create_date', 'avail_date', 'vendorno', 'supplyno']
        df = df[[col for col in keep_cols if col in df.columns]]
        
        for field in group_by:
            if field in pr_datetime_fields and field in df.columns:
                df[field] = pd.to_datetime(df[field], errors='coerce').dt.date
        
        # 聚合：avail_qty 求和，其他字段取 last，supplyno 聚合为列表
        agg_dict = {'avail_qty': 'sum', 'supplyno': list}
        other_cols = [col for col in df.columns if col not in group_by and col not in ['avail_qty', 'supplyno']]
        for col in other_cols:
            agg_dict[col] = 'last'
        
        result_df = df.groupby(group_by, dropna=False).agg(agg_dict).reset_index().sort_values(by='avail_date', ascending=True)
        
        result_df = result_df.replace({pd.NA: None, pd.NaT: None, float('nan'): None})
        
        agg_data_list = result_df.to_dict('records')
        
        # 按批次构建列表
        pr_batches = []
        total_batches = (len(agg_data_list) + batch_size - 1) // batch_size
        for batch_idx in range(total_batches):
            start_idx = batch_idx * batch_size
            end_idx = min((batch_idx + 1) * batch_size, len(agg_data_list))
            batch_agg_data = agg_data_list[start_idx:end_idx]
            
            # 收集该批次对应的所有 supplynos
            batch_supplynos = []
            for agg_item in batch_agg_data:
                supplynos = agg_item.get('supplyno', [])
                if supplynos:
                    batch_supplynos.extend(supplynos)
            
            # 移除 supplyno 字段，只保留推送需要的字段
            clean_agg_data = [{k: v for k, v in item.items() if k != 'supplyno'} 
                            for item in batch_agg_data]
            
            pr_batches.append((clean_agg_data, batch_supplynos))
        
        return pr_batches


    @classmethod
    async def get_dategrouped_pr(cls, db_name: str=None, period: int|str=30, groupdates: Optional[str]=None, field_map: dict=None):
        """
        从数据库获取按日期分组的计划任务数据
        🅰 db_name: 账套名称，默认MYAPS_MAIN_DB
        🅰 period: 时间周期，默认30天
        🅰 groupdates: 日期范围，默认None
        🅰 field_map: 字段映射，默认None
        """
        db_name = db_name or MYAPS_MAIN_DB
        url = f"{THIS_BASE_URL}/api/v_matdailyqtyreport?db_name={db_name}&period={period}&groupdates={groupdates}"
        response_json = await cls._call_api('GET', url)
        data = response_json.get('data', [])
        field_map = field_map or {
            'materialno': '料号',
            'datestr': '交期',
            'groupdate': '日期',
            'qty': '数量',
        }
        if not field_map:
            return data
        # 转换数据，确保所有日期对象都被转换为字符串
        result = []
        for item in data:
            mapped_item = {}
            for k, v in item.items():
                # 转换日期对象为字符串
                if isinstance(v, (date, datetime)):
                    v = str(v)
                mapped_item[field_map.get(k, k)] = v
            result.append(mapped_item)
        return result


    def _process_materialnos_and_get_cache(self, materialnos: str | list[str]) -> tuple[list, list, list]:
        """
        处理物料编号参数并从缓存获取数据
        Args:
            materialnos: 物料编号（多个用半角逗号分隔）或物料编号列表
        Returns:
            (material_list, cached_data, missing_materials)
        """
        if isinstance(materialnos, list):
            material_list = [m.strip() for m in materialnos if m.strip()]
        else:
            material_list = [m.strip() for m in materialnos.split(',') if m.strip()]
        
        if not material_list:
            return [], [], []

        # 批量从缓存获取
        cached_data = self._production_cache.batch_get_material(material_list)
        
        # 检查缓存命中情况
        cached_keys = {(item['materialno'] or '').lower() for item in cached_data}
        missing_materials = [m for m in material_list if m.lower() not in cached_keys]
        
        return material_list, cached_data, missing_materials

    @async_aps_error_handler("查询物料信息")
    async def query_material(self, materialnos: str | list[str]) -> list:
        """
        异步查询物料信息（优先从缓存获取，缓存未命中则访问数据库并加入缓存）
        Args:
            materialnos: 物料编号（多个用半角逗号分隔）或物料编号列表
        Returns:
            物料信息列表
        """
        material_list, cached_data, missing_materials = self._process_materialnos_and_get_cache(materialnos)
        
        if not material_list:
            return []
        
        if missing_materials:
            materialnos_str = ','.join([f"'{m}'" for m in missing_materials])
            filter_string = f"`MaterialNo` IN ({materialnos_str})"
            response_json: DbResult = await db_query(
                db_name=MYAPS_MAIN_DB,
                model_or_tablename="t_material",
                select="MaterialNo, Free1, Free2, Free3",
                filter_string=filter_string
            )
            api_data = response_json.data
            
            # 补充缓存
            for item in api_data:
                material_no = item.get('materialno', '')
                if material_no:
                    self._production_cache._cache[CacheItem.MATERIAL.value][material_no.lower()] = item
            
            # 合并结果
            cached_data.extend(api_data)
        
        return cached_data


    def _fetch_materials_http(self, missing_materials):
        """
        通过 HTTP API 获取物料信息
        Args:
            missing_materials: 缺失的物料编号列表
        Returns:
            物料信息列表
        """
        materialnos_str = ','.join(missing_materials)
        api_url = f"{THIS_BASE_URL}/api/t_material/{materialnos_str}?db_name={MYAPS_MAIN_DB}"

        try:
            response = self._http_session_sync.get(api_url, timeout=(5, 15))
            response.raise_for_status()
            response_json = response.json()
            return response_json.get('data', [])
        except Exception as e:
            error_msg = f"查询物料信息时发生HTTP请求错误：{str(e)}"
            logger.fail("查询物料信息", ','.join(missing_materials), error_msg)
            return []


    def query_material_sync(self, materialnos: str | list[str]) -> list:
        """
        同步查询物料信息（优先从缓存获取，缓存未命中则通过HTTP API获取并加入缓存）

        .. deprecated::
            已废弃，请使用 async 版本 :meth:`query_material` 替代。
            若需在同步上下文中调用，请通过 data_preprocessor 回调将异步查询结果注入数据字典。

        Args:
            materialnos: 物料编号（多个用半角逗号分隔）或物料编号列表
        Returns:
            物料信息列表
        """
        import warnings
        warnings.warn(
            "query_material_sync 已废弃，请使用 async 版本 query_material 替代",
            FutureWarning,
            stacklevel=2
        )
        material_list, cached_data, missing_materials = self._process_materialnos_and_get_cache(materialnos)

        if not material_list:
            return []

        if missing_materials:
            # 使用线程池执行 HTTP 请求
            # future = self._executor.submit(self._fetch_materials_http, missing_materials)
            # api_data = future.result()  # 获取结果
            api_data = self._fetch_materials_http(missing_materials)
            
            # 补充缓存
            for item in api_data:
                material_no = item.get('materialno', '')
                if material_no:
                    self._production_cache._cache[CacheItem.MATERIAL.value][material_no.lower()] = item

            # 合并结果
            cached_data.extend(api_data)

        return cached_data


    @async_aps_error_handler("获取工单计划单详情")
    async def get_supplymo_detaildata(
        self, supplyno: str,
        get_pred_mo:bool=False,
        get_next_mo:bool=False,
        get_source_so:bool=False
    ):
        """
        异步获取工单的工序详情、及MTO销售订单信息
        Args:
            supplyno: 工单号
            get_pred_mo: 是否查询前 前置 工单
            get_next_mo: 是否查询后 后置 工单
        Returns:
            工单计划单详情
        """
        mo_data = self._production_cache.get_supply_mo(supplyno)

        if mo_data:
            mo_data[ce.MO_OP_KEY.value] = self._production_cache.get_orderwc(supplyno)
            
            if get_source_so:
                vendorno = mo_data.get('vendorno', '')
                if vendorno:
                    mo_data[ce.SOURCE_SO_KEY.value] = await self.get_demand_datalist(vendorno)

            if get_pred_mo:
                related_demand = self._production_cache.get_demand(demand_no=supplyno)
                demands_data = [_ for _ in related_demand if _.get('type') != gc.DemandTypeEnum.SO]
                if demands_data:
                    demands_no = [_['demandno'] for _ in demands_data]
                    peg_query_result = self._production_cache.batch_get_peg_by_demand(demands_no)
                    mo_data[ce.PRED_MO_KEY.value] = self._production_cache.batch_get_supply_mo(peg_query_result)
                
            if get_next_mo:
                demands_no = self._production_cache.get_peg_by_supply(supplyno)
                mo_data[ce.NEXT_MO_KEY.value] = self._production_cache.batch_get_supply_mo(demands_no)
            return mo_data
        else:
            supply_response_json = await self.get_mo_by_supplyno(supplyno, db_name=MYAPS_MAIN_DB, pred_mo=get_pred_mo, next_mo=get_next_mo, source_so=get_source_so)
            if supply_response_json.success != 0 and supply_response_json.data:
                mo_data = supply_response_json.data[0]
                self._production_cache._cache[CacheItem.SUPPLY_MO.value][supplyno] = mo_data
                return mo_data
            else:
                # 失败由 @async_aps_error_handler 统一记录（含 supplyno 与 API 原因），此处不重复记录
                raise Exception(f"[{supplyno}] API返回错误: {supply_response_json.message}")


    @classmethod
    async def get_mo_by_supplyno(
        cls,
        supplyno: str,
        db_name: str=MYAPS_MAIN_DB,
        pred_mo:bool=False,
        next_mo:bool=False,
        source_so:bool=False,
        with_demand:bool=False
    ) -> DbResult:
        """
        异步获取工单的工序详情、及MTO销售订单信息
        Args:
            supplyno: 工单号
            db_name: 数据库名称
            pred_mo: 是否查询前 前置 工单
            next_mo: 是否查询后 后置 工单
            source_so: 是否查询原始销售订单信息
            with_demand: 是否查询关联需求 t_demand（DemandNo=SupplyNo）
        Returns:
            工单计划单详情
        """
        try:
            async def get_orderwc(mono: str):
                orderwc: DbResult = await db_query(
                    db_name=db_name,
                    model_or_tablename="v_orderwc",
                    filter_string=f"`SupplyNo`='{mono}'",
                    order_string="SupplyNo ASC, SortNo ASC, OrderNo ASC"
                )
                return orderwc.data

            async def get_pred_mo(mono: str):
                """
                通过工单 supplyno 号查询前 前置 工单
                """
                for_demands: DbResult = await db_query(
                    db_name=db_name,
                    model_or_tablename="v_demand",
                    filter_string=f"`DemandNo`='{mono}' AND `Type` IN ('DM', 'RS', 'PR', 'PO')",
                    order_string="DemandNo ASC, MaterialNo ASC, ItemNo ASC"
                )
                demands_data = for_demands.data
                pred_mo = []
                if demands_data:
                    demands_no = ','.join([f"'{i['demandno']}'" for i in demands_data])
                    peg_query_result: DbResult = await db_exec_sql(
                        db_name=db_name,
                        sql=MINI_PEG_SQL.format(where_string=f"p.DemandNO IN ({demands_no}) AND p.S_Type IN ('PL', 'MO')"),
                        description=f"查询{demands_no}匹配的PL和MO"
                    )
                    if peg_query_result.data:
                        supplies_no = ','.join([f"'{i['s_supplyno']}'" for i in peg_query_result.data])
                        # pred_mo_query_result = await db_exec_sql(db_name=db_name, sql=V_SUPPLY_MO_SQL.format(supplynos=supplies_no), description=f"查询{supplies_no}的前置工单信息")
                        pred_mo_query_result: DbResult = await db_query(
                            db_name=db_name,
                            model_or_tablename="v_supply_mo",
                            filter_string=f"`SupplyNo` IN ({supplies_no})"
                        )
                        pred_mo = pred_mo_query_result.data
                return pred_mo

            async def get_next_mo(mono: str): 
                """
                通过工单 supplyno 号查询后 后置 工单
                """
                in_pegs: DbResult = await db_exec_sql(db_name=db_name, sql=MINI_PEG_SQL.format(where_string=f"p.S_SupplyNo='{mono}' AND p.Type IN ('DM', 'RS')"), description=f"查询{mono}匹配的DM和RS")
                pegs_data = in_pegs.data
                next_mo = []
                if pegs_data:
                    demands_no = ','.join([f"'{i['demandno']}'" for i in pegs_data])
                    # next_mo_query_result = await db_exec_sql(db_name=db_name, sql=V_SUPPLY_MO_SQL.format(supplynos=demands_no), description=f"查询{mono}的后续置工单信息")
                    next_mo_query_result: DbResult = await db_query(
                        db_name=db_name,
                        model_or_tablename="v_supply_mo",
                        filter_string=f"`SupplyNo` IN ({demands_no})"
                    )
                    next_mo = next_mo_query_result.data
                return next_mo

            async def get_so(so_demandno: str):
                """
                通过工单 supplyno 号查询销售订单
                """
                so_query_result: DbResult = await db_query(
                    db_name=db_name,
                    model_or_tablename="v_demand",
                    filter_string=f"`DemandNo`='{so_demandno}' AND `Type`='SO'",
                    order_string="DemandNo ASC, MaterialNo ASC, ItemNo ASC"
                )
                so_data = so_query_result.data
                if so_data:
                    return so_data[0]

            db_name = db_name.replace(" ", "")

            result: DbResult = await db_query(
                db_name=db_name,
                model_or_tablename="v_supply_mo",
                filter_string=f"`SupplyNo`='{supplyno}'"
            )
            
            if result.success and result.meta.get('affected_rows') == 1:  # 筛选到唯一的工单，则补充工序信息（v_orderwc）
                result.data[0][ce.MO_OP_KEY.value] = await get_orderwc(mono=supplyno)

                vendorno = result.data[0].get('vendorno')
                if source_so and result.data[0].get('category') == gc.ProductCategoryEnum.MTO and vendorno:
                    result.data[0][ce.SOURCE_SO_KEY.value] = await get_so(vendorno)
                if pred_mo:
                    result.data[0][ce.PRED_MO_KEY.value] = await get_pred_mo(supplyno)
                if next_mo:
                    result.data[0][ce.NEXT_MO_KEY.value] = await get_next_mo(supplyno)
                if with_demand:
                    demand_res: DbResult = await db_query(
                        db_name=db_name,
                        model_or_tablename="t_demand",
                        filter_string=f"`DemandNo`='{supplyno}'",
                        order_string="DemandNo ASC, MaterialNo ASC, ItemNo ASC"
                    )
                    result.data[0][ce.DEMAND_LIST_KEY.value] = demand_res.data if (demand_res.success and demand_res.data) else []

            return result
        except Exception as e:
            logger.fail("获取工单详情", supplyno, f"{e}")
            raise


    @async_aps_error_handler("获取需求数据")
    async def get_demand_datalist(self, demandno: str) -> List[Dict]:
        """
        异步获取需求信息（优先从缓存获取，缓存未命中则访问API并加入缓存）
        Args:
            demandno: 需求编号，根据 APS pegging 算法，也即供应号
        Returns:
            工单原料需求详情
        """
        result_data = self._production_cache.get_demand(demandno)
        
        if result_data:
            return result_data
        
        filter_string = f"`DemandNo`='{demandno}'"
        demand_response_json: DbResult = await db_query(
            db_name=MYAPS_MAIN_DB,
            model_or_tablename="v_demand",
            filter_string=filter_string,
            order_string="DemandNo ASC, MaterialNo ASC, ItemNo ASC"
        )
        api_data = demand_response_json.data
        
        if api_data:
            self._production_cache._cache[CacheItem.DEMAND.value][demandno] = api_data
        
        return api_data


    @classmethod
    @async_aps_error_handler("获取按日期分组的库存动态报表")
    async def get_date_grouped_mat_daily_qty(
        cls,
        db_name: str,
        period: int | str = 30,
        groupdates: Optional[str] = None,
        materialno: Optional[str] = None
    ):
        """
        获取按日期分组的库存动态报表，用于指导采购决策。
        
        Args:
            db_name: 账套名称
            period: 查询时间范围（天）或截止日期字符串，默认30天
            groupdates: 分组日期，逗号分隔，默认空
            materialno: 料号，多个料号用逗号分隔，默认空
            
        Returns:
            处理后的库存动态报表数据
            
        Note:
            已改造为分页查询，确保获取全部数据，避免默认1000条限制。
        """
        start_date: datetime.date = datetime.now().date()

        try:
            period = int(period)
            end_date = start_date + timedelta(days=period)
        except ValueError:
            try:
                end_date = datetime.strptime(period, '%Y-%m-%d').date()
            except ValueError:
                raise ValueError("Invalid date format for period. Use YYYY-MM-DD.")

        db_name = db_name.replace(" ", "")
        request_result = []
        if groupdates and groupdates != 'None':
            dates = [_.strip() for _ in groupdates.split(',')]
        else:
            dates = [(start_date + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(period)]
        filter_string = f"`DateStr` >= '{start_date}' AND `DateStr` <= '{end_date}'"
        if materialno:
            matno_list = [matno.strip() for matno in materialno.split(',') if matno.strip()]
            if matno_list:
                filter_string += " AND " + build_safe_condition("MaterialNo", "IN", matno_list)
        
        # 游标分页查询，避免 LIMIT/OFFSET 幻读问题
        page_size = 1000
        total_fetched = 0
        cursor_values = None
        max_rounds = 1000  # 安全限制，防止无限循环
        order_fields = [("MaterialNo", "ASC"), ("DateStr", "ASC")]
        
        for round_idx in range(1, max_rounds + 1):
            query_result = await db_query_cursor(
                db_name=db_name,
                model_or_tablename="v_matdailyqtyreport",
                filter_string=filter_string,
                order_fields=order_fields,
                page_size=page_size,
                cursor_values=cursor_values,
            )
            
            if not query_result.data:
                logger.debug(f"游标分页查询结束：第{round_idx}轮无数据，累计获取{total_fetched}条")
                break
            
            request_result.extend(query_result.data)
            total_fetched += len(query_result.data)
            cursor_values = query_result.meta.get("cursor_values")
            has_more = query_result.meta.get("has_more", False)
            
            if not has_more:
                logger.debug(f"游标分页查询完成：共{round_idx}轮，累计获取{total_fetched}条原始数据")
                break
        else:
            logger.warning(f"游标分页查询达到最大轮次限制({max_rounds}轮)，累计获取{total_fetched}条，可能存在更多数据")

        if not request_result:
            return []

        logger.debug(f"开始处理数据：原始数据{len(request_result)}条")
        df = pd.DataFrame(request_result)
        df = df.sort_values(by=['materialno', 'datestr'], ascending=[True, True])

        df['original_datestr'] = df['datestr']
        if dates:
            sorted_dates = sorted([datetime.strptime(d, '%Y-%m-%d').date() for d in dates])
            def get_group_start_date(x):
                x_date = x
                for i in range(len(sorted_dates)):
                    if i == len(sorted_dates) - 1:
                        if x_date >= sorted_dates[i]:
                            return str(sorted_dates[i])
                    else:
                        if sorted_dates[i] <= x_date < sorted_dates[i+1]:
                            return str(sorted_dates[i])
                return str(sorted_dates[0])
            
            df['datestr'] = pd.to_datetime(df['datestr']).dt.date.apply(get_group_start_date)
        
        group_fields = ['materialno', 'datestr']
        sum_fields = ['totaldemand', 'totalsupply', 'dailybalance']

        agg_dict = {
            **{col: 'last' for col in df.columns if col not in group_fields + sum_fields + ['original_datestr']},
            **{f: 'sum' for f in sum_fields},
            'original_datestr': lambda x: ','.join(sorted(set(str(dt) for dt in x))),
        }
        
        df_grouped = (df.groupby(group_fields).agg(agg_dict).reset_index()
                        .rename(columns={
                                "original_datestr": "期间",
                                "totaldemand": "期间合计需求",
                                "totalsupply": "期间合计供应",
                                "dailybalance": "期间盈余",
                                "cumulativebalance": "累计盈余",
                                "stockqty": "首期库存",
                                "datestr": "要求交期",
                                "name": "物料来源"
                                })
        )
        
        logger.debug(f"分组聚合完成：{len(df_grouped)}条记录")
        
        result = []
        material_balances = {}
        
        for record in df_grouped.to_dict('records'):
            mat_no = record["materialno"]
            if mat_no not in material_balances:
                opening_balance = record["首期库存"]
                closing_balance = opening_balance + record["期间合计需求"]
                record["期间要货数"] = abs(min(0, record["期间合计供应"] + record["期间合计需求"]))
            else:
                opening_balance = material_balances[mat_no]
                closing_balance = opening_balance + record["期间合计需求"] + record["期间合计供应"]
                record["期间要货数"] = abs(min(max(0, opening_balance) + record["期间合计供应"] + record["期间合计需求"], 0))
            
            date_range = record["期间"].split(',')
            record.update({
                "期初盈余": opening_balance,
                "期末盈余": closing_balance,
                "期间": f"{date_range[0]},{date_range[-1]}",
            })
            material_balances[mat_no] = closing_balance
            result.append(record)
        
        logger.debug(f"数据处理完成：最终{len(result)}条记录")
        
        # Fix: Convert NaN values to None for JSON serialization
        for record in result:
            for key, value in list(record.items()):
                if isinstance(value, float) and math.isnan(value):
                    record[key] = None
        
        return result


    @classmethod
    async def execute_batchlog(cls, sent_batchlog: Dict[str, Any], handlers: Dict[str, callable] = None):
        """批次日志状态执行器

        用法:
            await ApsPayloadSponsor.execute_batchlog(sent_batchlog, STRATEGY_HANDLERS)

        状态流转: RECE -> SUCC (正常) / FAIL (异常)
        """
        handlers = handlers or {}
        
        async def add_batchlog(pidno: str, strategy: str, target: Literal['RECE', 'PROC', 'SUCC', 'FAIL'], memo: str=""):

            memo = {
                "RECE": "Received已接收",
                "PROC": "Processing处理中",
                "SUCC": "Success 成功",
                "FAIL": f"Failed {memo}"
            }.get(target, f"Unknown target: {target}")

            await TBatchLog.create(
                systime=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                pidno=pidno,
                task="API",
                strategy=strategy,
                target=target,
                memo=memo
            )
        
        pidno = sent_batchlog['pidno']
        strategy = sent_batchlog['strategy']
        
        await add_batchlog(pidno=pidno, strategy=strategy, target='RECE')
        try:
            handler = handlers.get(strategy)
            if handler:
                if inspect.iscoroutinefunction(handler):
                    await handler()
                else:
                    handler()
            await add_batchlog(pidno=pidno, strategy=strategy, target='SUCC')
        except Exception as e:
            await add_batchlog(pidno=pidno, strategy=strategy, target='FAIL', memo=str(e))
            raise


    @classmethod
    @async_aps_error_handler("提取去重工序列表")
    async def extract_unique_matwcitem(
        cls,
        db_name: str = MYAPS_MAIN_DB,
        field_map: Optional[Dict[str, str]] = None,
        itemnos: Optional[Union[List[str], str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        从工艺路线表(t_mat_wc)提取工序信息，按工序编号去重

        聚合规则：
            - itemno:  分组键
            - itemname: 取出现次数最多的值（众数）
            - workcenter: 取出现次数最多的值（众数）
            - basesec: 取平均值后除以100（数据库原始值为100次执行时间）

        数据库只做简单的 SELECT 四列，聚合去重由 pandas 完成，减轻数据库负载。

        Args:
            db_name: 账套名称，默认 MYAPS_MAIN_DB
            field_map: 字段名映射字典，用于重命名输出字段。
                       默认输出键为 itemno / itemname / workcenter / avg_basesec，
                       传入如 {"itemno": "工序号", "itemname": "工序名称"} 可将对应键重命名，
                       未映射的键保持原名。
            itemnos: 可选，仅提取指定工序编号。支持 itemno 列表，或以逗号分隔的
                     itemno 字符串（如 "P001,P002"），为 None 时提取全部工序。

        Returns:
            去重后的工序列表
        """
        # 归一化 itemnos 参数：支持列表或逗号分隔字符串，通过 WHERE 条件在数据库侧过滤
        filter_string = ""
        if itemnos is not None:
            itemno_list = []
            if isinstance(itemnos, str):
                itemno_list = [item.strip() for item in itemnos.split(",") if item.strip()]
            elif isinstance(itemnos, (list, tuple)):
                itemno_list = [str(item).strip() for item in itemnos if str(item).strip()]
            if itemno_list:
                # 转义反斜杠与单引号，防止 SQL 注入
                escaped = "','".join(
                    item.replace("\\", "\\\\").replace("'", "''") for item in itemno_list
                )
                filter_string = f"ItemNo IN ('{escaped}')"
            else:
                filter_string = "1=0"  # 参数无效或为空时查询不到任何数据

        # 游标分页查询，避免 LIMIT/OFFSET 幻读问题
        page_size = 1000
        all_data: List[Dict[str, Any]] = []
        cursor_values = None
        max_rounds = 1000  # 上限 100 万行，超出时告警
        order_fields = [("ItemNo", "ASC")]

        for round_idx in range(1, max_rounds + 1):
            result: DbResult = await db_query_cursor(
                db_name=db_name,
                model_or_tablename="t_mat_wc",
                select="ItemNo, ItemName, WorkCenter, BaseSec",
                filter_string=filter_string,
                order_fields=order_fields,
                page_size=page_size,
                cursor_values=cursor_values,
            )
            if not result.data:
                break
            all_data.extend(result.data)
            cursor_values = result.meta.get("cursor_values")
            has_more = result.meta.get("has_more", False)
            if not has_more:
                break
        else:
            logger.warning("提取去重工序列表", db_name, f"已达游标分页上限 {max_rounds} 轮（{max_rounds * page_size} 行），数据可能不完整")

        if not all_data:
            return []

        df = pd.DataFrame(all_data)

        def _mode(series: pd.Series) -> Any:
            """取众数，空序列返回 None"""
            modes = series.dropna().mode()
            return modes.iloc[0] if len(modes) > 0 else None

        agg_df = (
            df.groupby("itemno", sort=True)
            .agg(
                itemname=("itemname", _mode),
                workcenter=("workcenter", _mode),
                avg_basesec=("basesec", "mean"),
            )
            .reset_index()
        )

        agg_df["avg_basesec"] = (agg_df["avg_basesec"] / 100).round(2)
        agg_df = agg_df.replace({pd.NA: None, pd.NaT: None, float("nan"): None})

        if field_map:
            agg_df.rename(columns=field_map, inplace=True)

        return agg_df.to_dict(orient="records")


    @classmethod
    @async_aps_error_handler("筛选有过变更的MO工单")
    async def get_changed_mo(
        cls,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        db_name: str = MYAPS_MAIN_DB,
        with_detail: bool = False,
        log_preview_count: int = 50,
    ) -> Dict[str, Any]:
        """筛选出对外推送后有变更的MO工单（t_orderwc 排期变更 或 t_supply 主表 Type='MO' 变更）

        纯检测不写库，推进水位请调 advance_mo_lastpush。

        Args:
            start_time: 开始时间，筛选此时间之后的变更；为空且 end_time 也为空时
                        不限时间窗口，直接查所有未推送变更（Sys_Stamp > ApiEx_LastPush）
            end_time: 结束时间，筛选此时间之前的变更；为空且 start_time 也为空时
                      不限时间窗口；仅其中一个为空时默认当日边界
            db_name: 账套名称，默认 MYAPS_MAIN_DB
            with_detail: 是否返回工单详情；False 时 data 为 supplyno 列表，
                         True 时通过 get_mo_by_supplyno 并发查询，data 为工单详情列表
            log_preview_count: 日志中最多展示的变更单号数量，超出仅提示总数；默认 50

        Returns:
            dict: {
                "time_range": 实际筛选区间；无时间窗口时为 [None, snapshot]
                               （下界不限，上界为本次查询快照时刻 snapshot），
                               指定时间窗口时为 [start_time, end_time],
                "mo_qty": 去重后的 supplyno 数量,
                "supplynos": 去重后的 supplyno 列表（保持首次出现顺序）,
                "supplynos_str": 逗号分隔的 supplyno 字符串,
                "data": with_detail=False 时为 supplyno 列表（同 supplynos）,
                        with_detail=True 时为工单详情列表,
            }
        """
        # 变更判定核心：Sys_Stamp > ApiEx_LastPush（变更晚于上次推送），即存在未推送的变更。
        # Sys_Stamp / ApiEx_LastPush 均为 TIMESTAMP（会话 UTC），同行横向比对无时区偏差。
        if start_time is None and end_time is None:
            # 不限时间窗口：直接查所有存在未推送变更的行
            unbounded = True
            filter_string = "`Sys_Stamp` > `ApiEx_LastPush`"
        else:
            unbounded = False
            # 限定时间窗口：Sys_Stamp 落在 [start_time, end_time] 区间
            # 传入时间为业务本地时间（TIMEZONE 配置），Sys_Stamp 为 TIMESTAMP，
            # MySQL 按会话时区解释字符串，会话时区与 TIMEZONE 一致，直接拼 SQL 即可
            today = datetime.now().date()
            if start_time is None:
                start_time = datetime.combine(today, datetime.min.time())
            if end_time is None:
                end_time = datetime.combine(today, datetime.max.time())
            start_str = start_time.strftime("%Y-%m-%d %H:%M:%S")
            end_str = end_time.strftime("%Y-%m-%d %H:%M:%S")
            filter_string = (
                f"`Sys_Stamp` >= '{start_str}' AND `Sys_Stamp` <= '{end_str}' "
                f"AND `Sys_Stamp` > `ApiEx_LastPush`"
            )

        # 固定查询快照时刻作为 Sys_Stamp 上界，保证本轮检测范围稳定。
        # 快照之后的新变更留待下一轮处理，避免游标分页期间新数据混入导致结果不一致。
        snapshot_dt = datetime.now(_BUSINESS_TIMEZONE).replace(tzinfo=None)
        snapshot_str = snapshot_dt.strftime("%Y-%m-%d %H:%M:%S")
        filter_string += f" AND `Sys_Stamp` <= '{snapshot_str}'"

        # t_supply 主表变更检测：在基础 filter 上附加 Type='MO'，只筛 MO 工单主表变更
        filter_supply = filter_string + " AND `Type` = 'MO'"

        # 游标分页查询，避免 LIMIT/OFFSET 幻读问题
        page_size = 1000
        max_rounds = 1000
        order_fields = [("SupplyNo", "ASC")]

        async def _cursor_select_supplyno(tablename: str, flt: str) -> List[str]:
            """对指定表按 filter 游标分页查 SupplyNo，返回去空列表"""
            rows: List[Dict[str, Any]] = []
            cursor_values = None
            for _round in range(1, max_rounds + 1):
                result: DbResult = await db_query_cursor(
                    db_name=db_name,
                    model_or_tablename=tablename,
                    select="`SupplyNo`",
                    filter_string=flt,
                    order_fields=order_fields,
                    page_size=page_size,
                    cursor_values=cursor_values,
                )
                if not result.data:
                    break
                rows.extend(result.data)
                cursor_values = result.meta.get("cursor_values")
                if not result.meta.get("has_more", False):
                    break
            else:
                logger.warning(
                    "筛选有过变更的MO工单",
                    db_name,
                    f"{tablename} 已达游标分页上限 {max_rounds} 轮（{max_rounds * page_size} 行），数据可能不完整",
                )
            return [r.get("supplyno") for r in rows if r.get("supplyno")]

        # 两路检测：t_orderwc 排期变更 + t_supply 主表(Type='MO')变更
        orderwc_supplynos, supply_supplynos = await asyncio.gather(
            _cursor_select_supplyno("t_orderwc", filter_string),
            _cursor_select_supplyno("t_supply", filter_supply),
        )

        # 合并两路结果并去重，保持首次出现顺序
        seen = set()
        supplynos: List[str] = []
        for sno in orderwc_supplynos + supply_supplynos:
            if sno and sno not in seen:
                seen.add(sno)
                supplynos.append(sno)


        if with_detail:
            # 并发查询每个 supplyno 的工单详情，信号量控制并发避免压垮数据库
            semaphore = asyncio.Semaphore(10)

            async def fetch_detail(sno: str) -> Optional[Dict[str, Any]]:
                async with semaphore:
                    try:
                        mo_res = await cls.get_mo_by_supplyno(supplyno=sno, db_name=db_name, with_demand=True)
                        if mo_res.success and mo_res.data:
                            return mo_res.data[0]
                        return None
                    except Exception as e:
                        logger.fail("查询变更工单详情", sno, str(e))
                        return None

            detail_results = await asyncio.gather(*(fetch_detail(sno) for sno in supplynos))
            data = [r for r in detail_results if r is not None]
        else:
            data = supplynos

        mo_qty = len(supplynos)
        if mo_qty == 0:
            logger.info("筛选有过变更的MO工单", db_name, "无变更数据")
        else:
            preview = ",".join(supplynos[:log_preview_count])
            if mo_qty > log_preview_count:
                preview += f" 等共{mo_qty}条"
            logger.success("筛选有过变更的MO工单", db_name, f"共{mo_qty}条变更", preview)

        return {
            # 无时间窗口：下界不限、上界为本次快照时刻；指定窗口：实际生效边界
            "time_range": [None, snapshot_dt] if unbounded else [start_time, end_time],
            "snapshot": snapshot_dt,
            "mo_qty": mo_qty,
            "supplynos": supplynos,
            "supplynos_str": ",".join(supplynos),
            "data": data,
        }


    @classmethod
    @async_aps_error_handler("推进MO工单推送水位")
    async def advance_mo_lastpush(
        cls,
        supplynos: Union[List[str], str],
        db_name: str = MYAPS_MAIN_DB,
        max_sys_stamp: Optional[datetime] = None,
    ) -> int:
        """按 supplyno 列表推进 t_orderwc + t_supply(Type='MO') 的 ApiEx_LastPush 水位

        供各租户 client.py 在推送外部系统成功后调用，只推进指定工单的水位。
        推送失败的工单不传入，保留旧水位下一轮重检。

        get_changed_mo 负责纯检测，本方法负责按显式 supplyno 列表推进水位，
        使调用方能精确控制"只推进推送成功的行"。

        Args:
            supplynos: 推送成功的工单号，支持 List[str] 或逗号分隔字符串
            db_name: 账套名称，默认 MYAPS_MAIN_DB
            max_sys_stamp: 本轮检测的 Sys_Stamp 快照上界（取自 get_changed_mo 返回的 snapshot）；
                           传入时只推进 Sys_Stamp <= 该时刻的行，快照之后的新变更保留旧水位
                           留待下一轮重检，避免"检测后推进前产生的新变更被误标记为已推送"。

        Returns:
            去重后实际处理的 supplyno 数量
        """
        if not supplynos:
            return 0

        if isinstance(supplynos, str):
            supplynos = [s.strip() for s in supplynos.split(",") if s.strip()]

        seen = set()
        unique_supplynos: List[str] = []
        for sno in supplynos:
            if sno and sno not in seen:
                seen.add(sno)
                unique_supplynos.append(sno)
        if not unique_supplynos:
            return 0

        # Sys_Stamp 具有 ON UPDATE CURRENT_TIMESTAMP 属性，UPDATE 会自动将其对齐到当前时间，
        # 导致下一轮增量查询误命中。显式 SET Sys_Stamp = Sys_Stamp 保留原值可绕过该机制。
        # 用 MySQL NOW() 写入 ApiEx_LastPush，按会话时区取值，与 Sys_Stamp 的 CURRENT_TIMESTAMP
        # 完全一致，无需 Python 传时间字面值，杜绝连接池会话时区不一致导致的 8 小时偏差。
        stamp_bound = ""
        if max_sys_stamp is not None:
            stamp_bound = f" AND `Sys_Stamp` <= '{max_sys_stamp.strftime('%Y-%m-%d %H:%M:%S')}'"

        # 死锁/锁等待重试：仅对 1213(Deadlock) / 1205(Lock wait timeout) 这类可恢复瞬态错误退避重试。
        # 内层 db_manager.handle_db_errors 已有 5/10/20s×3 次，但撞上同一长事务时会整体耗尽；
        # 本层在"批次"维度再兜底，采用指数退避 + 完整抖动(full jitter)，避免与并发事务周期性共振。
        # 非瞬态错误（字段缺失、语法错、连接断开等）立即抛出，不重试、不吞异常。
        # 按错误消息短语识别（MySQL 1213 Deadlock / 1205 Lock wait timeout 的标准英文消息），
        # 不用裸 errno 数字子串匹配，避免 'WS-1205'、'x_1213' 等非死锁错误被误判重试
        DEADLOCK_RETRYABLE = ("deadlock found when trying to get lock", "lock wait timeout exceeded")
        DEADLOCK_MAX_ATTEMPTS = 4          # 首次 + 3 次重试
        DEADLOCK_BASE_DELAY = 1.0          # 首次退避基数(秒)，按 2^attempt 翻倍

        def _is_deadlock_like(exc: Exception) -> bool:
            msg = str(exc).lower()
            return any(keyword in msg for keyword in DEADLOCK_RETRYABLE)

        batch_size = 500
        for i in range(0, len(unique_supplynos), batch_size):
            batch = unique_supplynos[i:i + batch_size]
            in_list = ",".join(escape_sql_value(s) for s in batch)

            update_orderwc_sql = (
                f"UPDATE `t_orderwc` SET `ApiEx_LastPush` = NOW(), `Sys_Stamp` = `Sys_Stamp` "
                f"WHERE `SupplyNo` IN ({in_list}){stamp_bound}"
            )
            update_supply_sql = (
                f"UPDATE `t_supply` SET `ApiEx_LastPush` = NOW(), `Sys_Stamp` = `Sys_Stamp` "
                f"WHERE `SupplyNo` IN ({in_list}) AND `Type` = 'MO'{stamp_bound}"
            )

            last_exc: Optional[Exception] = None
            for attempt in range(DEADLOCK_MAX_ATTEMPTS):
                try:
                    # 同批内两条 UPDATE 顺序固定（先 t_orderwc 后 t_supply），
                    # 与其他并发写保持一致加锁顺序，从根源上减少交叉死锁概率。
                    await db_exec_sql(
                        db_name=db_name,
                        sql=update_orderwc_sql,
                        description="按列表推进t_orderwc的ApiEx_LastPush",
                    )
                    await db_exec_sql(
                        db_name=db_name,
                        sql=update_supply_sql,
                        description="按列表推进t_supply的ApiEx_LastPush",
                    )
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if not _is_deadlock_like(exc) or attempt == DEADLOCK_MAX_ATTEMPTS - 1:
                        # 非死锁错误，或重试耗尽：抛出让上层调度器兜底（保留水位供下轮重检）
                        break
                    # full jitter: sleep(0, base * 2^attempt)，打散多实例并发重试的同步点
                    delay = random.uniform(0, DEADLOCK_BASE_DELAY * (2 ** attempt))
                    logger.info(
                        f"推进MO工单推送水位 批次{i // batch_size + 1} 检测到数据库死锁，"
                        f"第{attempt + 1}次重试中，等待{delay:.2f}秒后重试"
                    )
                    await asyncio.sleep(delay)

            if last_exc is not None:
                # 重试耗尽仍失败：抛出明确异常，调度层 _job_error_listener 捕获并标记失败，
                # 水位未推进，下一轮轮询(get_changed_mo)会重新捞起这些 supplyno 自愈。
                raise Exception(
                    f"[{db_name}] 推进MO工单推送水位失败，批次{i // batch_size + 1} "
                    f"({len(batch)}条): {last_exc}"
                ) from last_exc

        logger.success("推进MO工单推送水位", db_name, f"共{len(unique_supplynos)}条")
        return len(unique_supplynos)




@dataclass
class BatchSummary:
    """批处理执行结果汇总"""
    batch_id: str
    total: int
    success: int
    failed: int
    total_time_sec: float
    avg_time_per_item_sec: float
    details: List[Dict[str, Any]]
    failed_details: List[Dict[str, Any]]
    failed_by_msg: Dict[str, int]
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            "batch_id": self.batch_id,
            "total": self.total,
            "success": self.success,
            "failed": self.failed,
            "total_time_sec": self.total_time_sec,
            "avg_time_per_item_sec": self.avg_time_per_item_sec,
            "details": self.details,
            "failed_details": self.failed_details,
            "failed_by_msg": self.failed_by_msg
        }



@dataclass
class ExecutionResult:
    """执行结果"""
    success: bool
    raw_data: Any = None
    msg: str = None
    mono: str = None
    push_data: Dict = None
    timestamp: datetime = field(default_factory=datetime.now)



class _ResultCollector:
    """结果收集器，用于收集异步函数执行结果"""

    def __init__(self):
        self.results: List[ExecutionResult] = []
        self._lock = asyncio.Lock()
        self.batch_id = str(uuid.uuid4())[:8]
        self.start_time = time.time()
    

    async def add_result(self, result: ExecutionResult):
        async with self._lock:
            self.results.append(result)
    

    def get_summary(self) -> BatchSummary:
        success_count = sum(1 for r in self.results if r.success)
        total_time = time.time() - self.start_time
        failed_results = [r for r in self.results if not r.success]
        failed_details = []
        for r in failed_results:
            detail = {}
            if r.raw_data is not None:
                detail["raw_data"] = r.raw_data
            if r.msg is not None:
                detail["msg"] = r.msg
            if r.push_data is not None:
                detail["push_data"] = r.push_data
            if r.timestamp is not None:
                detail["timestamp"] = r.timestamp.isoformat()
            failed_details.append(detail)
        
        # 转换 ExecutionResult 对象为字典
        details = []
        for r in self.results:
            detail = {
                "success": r.success,
                "raw_data": r.raw_data,
                "msg": r.msg,
                "mono": r.mono,
                "push_data": r.push_data,
                "timestamp": r.timestamp.isoformat() if r.timestamp else None
            }
            # 过滤掉 None 值
            detail = {k: v for k, v in detail.items() if v is not None}
            details.append(detail)
        
        # 按错误信息分类汇总失败记录
        failed_by_msg = {}
        for r in failed_results:
            error_msg = r.msg or "Unknown error"
            if error_msg not in failed_by_msg:
                failed_by_msg[error_msg] = 0
            failed_by_msg[error_msg] += 1
        
        # 按错误信息升序排序
        failed_by_msg = dict(sorted(failed_by_msg.items(), key=lambda x: x[0]))
        
        return BatchSummary(
            batch_id=self.batch_id,
            total=len(self.results),
            success=success_count,
            failed=len(self.results) - success_count,
            total_time_sec=round(total_time, 2),
            avg_time_per_item_sec=round(total_time / len(self.results), 2) if self.results else 0,
            details=details,
            failed_details=failed_details,
            failed_by_msg=failed_by_msg
        )
    
    def format_notification(self, description: str = "任务") -> str:
        summary = self.get_summary()
        
        # 转换总耗时为友好格式
        total_seconds = summary.total_time_sec
        if total_seconds < 60:
            time_str = f"{total_seconds:.1f} 秒"
        elif total_seconds < 3600:
            minutes = total_seconds / 60
            time_str = f"{minutes:.1f} 分钟"
        else:
            hours = total_seconds / 3600
            time_str = f"{hours:.1f} 小时"
        
        notification = (
            f"【{description}】执行完成！\n"
            f"批次ID: {summary.batch_id}\n"
            f"总计处理: {summary.total} 条\n"
            f"\t✅ 成功: {summary.success} 条\n"
            f"\t🚫 失败: {summary.failed} 条\n"
            f"总耗时: {time_str}\n"
            f"平均每条: {summary.avg_time_per_item_sec} 秒"
        )
        
        if summary.failed_by_msg:
            notification = f"⚠️ {notification}"
            notification += "\n\n📊失败原因汇总\n"
            for error_msg, count in summary.failed_by_msg.items():
                notification += f"🔴\t{error_msg}  {count}条\n"
        
        return notification



def async_error_handler(operation_name):
    def decorator(func):
        async def wrapper(self, *args, **kwargs):
            # 尝试获取操作对象（通常是第一个参数）
            target_obj = args[0] if args else kwargs.get(list(kwargs.keys())[0], "未知")
            try:
                return await func(self, *args, **kwargs)
            except Exception as e:
                logger.fail(operation_name, target_obj, f"{operation_name}时发生错误：{e}")
                raise
        return wrapper
    return decorator



# 进程内回写预排队信号量（按账套粒度，容量1）
# 背景：批量事件（如PL下达）并发回写时，同进程内多个任务会同时spin在Redis分布式锁上，
# 后到者会耗尽锁等待预算（wait_timeout）而超时失败。此信号量在锁获取之前增加一层
# 进程内排队，让同一账套同一时间只有一个任务真正去抢锁，其余任务在信号量上排队，
# 锁释放后立即补位，不再因竞争超时。
# 注意：信号量仅作用于进程内；跨进程（多worker）互斥仍由分布式锁 + 等待预算兜底，
# 与 db_manager 中存储过程执行队列（锁获取之后）职责互补：一个控"抢锁"，一个控"执行"。
# 排队等待正常耗时较短（前序任务锁释放后立即补位），此超时仅为兜底安全阀，
# 防止前序任务异常挂起（如 Redis/DB 卡死）时后续同账套任务无限阻塞。
_RELEASE_PRESEM_QUEUE_TIMEOUT = 300.0
_release_presems: Dict[str, asyncio.Semaphore] = {}


# MO下达回写共享的分布式锁键前缀：
# 成功回写（4表事务）、失败回写（t_supply更新）、报工存储过程（UpdateConfirmQtyToOrderWC
# 批量更新t_OrderWC）等触碰同一批表的写事务共用一把账套级锁。
# 作用：把跨进程的死锁（双方互等行锁，一方被InnoDB回滚报1213）降级为应用层锁排队
# （一方安静等待另一方提交后再执行）。注意仅覆盖持有此锁的参与方，
# 未接入的写路径（用户界面编辑、其他事件处理器）仍靠行锁 + 回写重试兜底。
_MO_RELEASE_LOCK_KEY = "mo_release_writeback"


def _get_release_presem(key: str) -> asyncio.Semaphore:
    """按账套获取回写预排队信号量（懒加载，跨实例共享）"""
    sem = _release_presems.get(key)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _release_presems[key] = sem
    return sem


@asynccontextmanager
async def _acquire_release_presem(key: str, timeout: float = _RELEASE_PRESEM_QUEUE_TIMEOUT):
    """带排队超时兜底地获取回写预排队信号量，排队超时抛出 TimeoutError，避免无限阻塞"""
    sem = _get_release_presem(key)
    try:
        await asyncio.wait_for(sem.acquire(), timeout=timeout)
    except asyncio.TimeoutError:
        raise TimeoutError(
            f"等待回写预排队信号量超时（{timeout:.0f}秒），键：{key}，"
            "请检查是否有任务异常挂起或回写链路阻塞"
        ) from None
    try:
        yield
    finally:
        sem.release()


# 应用层实现原存储过程 ApiEx__MoReleaseSuccess 的等价逻辑。
# 背景：目标数据库归属于外部系统，存储过程由本项目维护存在职责混乱；
# 改为应用层承载 4 表更新逻辑，纳入版本控制，新账套零 DDL 成本。
# 与原 SP 语义保持一致：单事务内完成 t_supply/t_OrderWC/t_demand/t_peg 更新，
# v_firstpush 取数据库 NOW() 保证 4 表时间完全一致，t_supply 未更新任何行则回滚 + 抛异常。
async def _apiex_mo_release_success_in_db(
    db_name: str,
    native_plno: str,
    mono: str,
    to_status: Optional[str],
    apiex_id: str,
    apiex_entryid: str,
    memo: str,
) -> Dict[str, Any]:
    """
    MO 下达成功回写：在单事务内完成 4 表更新（应用层等价存储过程 ApiEx__MoReleaseSuccess）。

    Args:
        db_name: 账套名
        native_plno: 原生供应单号（PL 或 MO）
        mono: MO 单号，空值则沿用 native_plno
        to_status: 目标状态，None 则保持原 Status
        apiex_id: 外部系统返回的 MO ID
        apiex_entryid: 外部系统返回的 MO 详情 ID
        memo: 备注（已截断 255）

    Returns:
        各表更新行数统计与结果文案

    Raises:
        ValueError: native_plno 为空
        Exception: 供应单不存在或类型不支持；t_supply 未更新任何行

    与新版 SP ApiEx__MoReleaseSuccess 的有意偏离：
        1. ApiEx_FirstPush 用 IFNULL(`ApiEx_FirstPush`, @v_firstpush) 而非直接赋值——
           保留首次推送时间，重复下达不覆盖；LastPush 才更新。
           原因：SP 注释声明"已经是 MO 也允许重复下达"，但 SQL 里 ApiEx_FirstPush = v_firstpush
           仍会覆盖首次值，与"首次推送"语义矛盾。此处修正为只首次设置（NULL→非NULL），
           重复下达保持原值。对 binlog MO_RELEASE_SUCCESS 事件触发无影响（falsy guard
           `if not firstpush_before and firstpush_now` 在两种方式下行为一致）。
        2. ApiEx_ID/ApiEx_EntryID 用 IFNULL(NULLIF(%s, ''), col) 而非 IFNULL(%s, col)——
           调用方传 str(_id or "")，空串经 NULLIF 转 NULL 后才保留原列值，
           避免 "" 误覆盖已有外部 ID。
        3. 首次推送时间用 MySQL 会话变量 @v_firstpush := NOW() 在事务内一次求值，
           4 个 UPDATE 引用 @v_firstpush，不再经 Python naive datetime 往返。
           原因：连接池中各连接 session.time_zone 不一致（+00:00 vs SYSTEM/+08），
           若 SELECT NOW() 在事务外、UPDATE 在事务内，两者可能用不同 session.tz 的连接，
           timestamp 列按 UPDATE 时 session.tz 解释传入 datetime，导致存储 UTC 偏移 8h。
           会话变量由 MySQL 服务器端在同一连接内求值并解释，消除跨连接时区偏差。
    """
    from tortoise.transactions import in_transaction

    if not native_plno:
        raise ValueError("参数 native_plno 不能为空")

    mono = mono or native_plno

    # 主事务：校验 + 4 表更新，全部走 in_transaction 返回的事务连接。
    #    ⚠️ 不能用事务外 Tortoise.get_connection 拿到的池客户端执行：
    #    tortoise 事务通过 contextvar 把别名指向持有专用连接的 TransactionWrapper，
    #    而池客户端 execute_query 会从池中取任意连接（autocommit=True），
    #    导致语句不在事务内（非原子、异常不回滚）且 @v_firstpush 跨连接为 NULL。
    #    首次推送时间用 MySQL 会话变量 @v_firstpush := NOW() 在同一连接内一次求值，
    #    4 个 UPDATE 引用 @v_firstpush，保证 4 表时间完全一致；
    #    会话变量由 MySQL 服务器端求值，避免 Python naive datetime 往返导致
    #    跨连接 session.time_zone 不一致时的 8h 偏差。
    async with in_transaction(db_name) as conn:
        # 1. 校验供应单存在且类型支持（PL / MO）
        _, count_rows = await conn.execute_query(
            "SELECT COUNT(1) AS c FROM t_supply WHERE `SupplyNo` = %s AND `Type` IN ('PL', 'MO')",
            [native_plno],
        )
        if not count_rows or int(count_rows[0].get("c", 0)) == 0:
            raise Exception(
                f"供应单号 {native_plno} 不存在或类型不支持（仅支持 PL / MO）"
            )

        await conn.execute_query("SET @v_firstpush := NOW()")

        # 2.1 t_supply：PL → MO（已经是 MO 也允许重复下达）
        supply_sql = (
            "UPDATE t_supply SET "
            "`Type` = 'MO', "
            "`ApiEx_Info` = %s, "
            "`Status` = IFNULL(%s, `Status`), "
            "`ApiEx_SN` = %s, "
            "`ApiEx_ID` = IFNULL(NULLIF(%s, ''), `ApiEx_ID`), "
            "`ApiEx_EntryID` = IFNULL(NULLIF(%s, ''), `ApiEx_EntryID`), "
            "`SupplyNo` = %s, "
            "`ApiEx_FirstPush` = IFNULL(`ApiEx_FirstPush`, @v_firstpush), "
            "`ApiEx_LastPush` = @v_firstpush "
            "WHERE `SupplyNo` = %s AND `Type` IN ('PL', 'MO')"
        )
        supply_affected, _ = await conn.execute_query(supply_sql, [
            memo, to_status, native_plno, apiex_id, apiex_entryid,
            mono, native_plno,
        ])

        if supply_affected == 0:
            raise Exception("未找到符合条件的供应单或类型不匹配")

        # 2.2 t_OrderWC：OrderNo 拼接新单号前缀
        orderwc_sql = (
            "UPDATE t_OrderWC SET "
            "`SupplyNo` = %s, "
            "`OrderNo` = CONCAT(IFNULL(%s, ''), `ItemNo`), "
            "`ApiEx_FirstPush` = IFNULL(`ApiEx_FirstPush`, @v_firstpush), "
            "`ApiEx_LastPush` = @v_firstpush "
            "WHERE `SupplyNo` = %s"
        )
        orderwc_affected, _ = await conn.execute_query(orderwc_sql, [
            mono, mono, native_plno,
        ])

        # 2.3 t_demand
        demand_sql = (
            "UPDATE t_demand SET "
            "`Type` = 'RS', "
            "`DemandNo` = %s, "
            "`ApiEx_SN` = %s "
            "WHERE `DemandNo` = %s"
        )
        demand_affected, _ = await conn.execute_query(demand_sql, [
            mono, native_plno, native_plno,
        ])

        # 2.4 t_peg：更新领料需求（Type='DM'）+ 更新匹配的原工单号
        peg1_sql = (
            "UPDATE t_peg SET `Type` = 'RS', `DemandNo` = %s "
            "WHERE `DemandNo` = %s AND `Type` = 'DM'"
        )
        peg1_affected, _ = await conn.execute_query(peg1_sql, [mono, native_plno])

        # S_SupplyNo 改名：mono == native_plno 时值不变，跳过无意义 UPDATE
        if mono != native_plno:
            peg2_sql = "UPDATE t_peg SET `S_SupplyNo` = %s WHERE `S_SupplyNo` = %s"
            peg2_affected, _ = await conn.execute_query(peg2_sql, [mono, native_plno])
        else:
            peg2_affected = 0

    result_text = "已下达（新单号）" if mono != native_plno else "已下达（原单号）"
    return {
        "t_supply_updated": int(supply_affected),
        "t_orderwc_updated": int(orderwc_affected),
        "t_demand_updated": int(demand_affected),
        "t_peg_updated": int(peg1_affected) + int(peg2_affected),
        "Result": result_text,
    }


class EventResultPoster:

    def __init__(self, db_name: str=MYAPS_MAIN_DB):
        self.db_name = db_name
        self._collector = _ResultCollector()
        self._results = self._collector.results


    def get_summary(self) -> Dict[str, Any]:
        return self._collector.get_summary()


    def format_notification(self, description: str = "任务") -> str:
        return self._collector.format_notification(description)


    # @async_error_handler("MO发布成功")
    async def mo_release_success(
        self,
        native_plno: str,
        mono: str = None,
        to_status: Literal['E2A', 'REL'] = 'E2A',
        msg: str = None,
        msg_from: str = 'SYSTEM',
        _id: str = None,
        _entryid: str = None,
        memo_time: str = None
    ):
        """
        修改PL的Status、SupplyNo、ApiEx_Info等字段
        🅰 native_plno: 原生PL计划单编号
        🅰 mono: MO号，可选，若传值则更改PL的原生SupplyNo
        🅰 to_status: 转化成MO后，Status设为哪个状态，默认'REL'
        🅰 msg: 外部系统返回信息
        🅰 msg_from: 外部系统名称
        🅰 _id: 外部系统返回的 MO ID
        🅰 _entryid: 外部系统返回的 MO 详情 ID（对于某些有表头的ERP，具体的 MO 是存在于子表中的，有单独的行记录id
        🅰 memo_time: memo时间覆盖值（补偿重放时传入原推送时刻=出站日志时间戳），传入时 apiex_info 结尾备注"补偿回写"及补偿时间点
        """
        mono = mono or native_plno
        # 业务本地时间（TIMEZONE 配置），TIMESTAMP 列由 MySQL 按会话时区统一处理，
        # 与 Sys_Stamp 的 CURRENT_TIMESTAMP 一致；memo 也用此时间便于阅读
        now_local = datetime.now(_BUSINESS_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
        # 补偿重放时 memo 时间采用原推送时刻，避免首推时间被补偿时刻顶替；结尾备注补偿痕迹
        memo = f"{memo_time or now_local} {ce.RELEASE_SUCCESS.value} {msg_from}: '{msg}' @ {native_plno}"
        if memo_time:
            memo = f"{memo}（补偿回写 {now_local}）"
        
        logger.update("PL状态", f"目标状态{to_status}，MO单号{native_plno} -> {mono}", 1)
        
        async with _get_release_presem(f"release:{self.db_name}"):
            from apps.common.utils.distributed_lock import DistributedLock, get_distributed_lock_config
            _lock_max_wait = get_distributed_lock_config()["wait_timeout"]
            async with DistributedLock(f"{_MO_RELEASE_LOCK_KEY}:{self.db_name}").lock(max_wait=_lock_max_wait) as acquired:
                if not acquired:
                    raise Exception(f"无法获取分布式锁 {_MO_RELEASE_LOCK_KEY}:{self.db_name}")
                release_result = await _apiex_mo_release_success_in_db(
                    db_name=self.db_name,
                    native_plno=native_plno,
                    mono=mono,
                    to_status=to_status,
                    apiex_id=str(_id or ""),
                    apiex_entryid=str(_entryid or ""),
                    memo=memo[:255],
                )
            _total_affected = (
                release_result["t_supply_updated"]
                + release_result["t_orderwc_updated"]
                + release_result["t_demand_updated"]
                + release_result["t_peg_updated"]
            )
            response_json = MultiDbResult(
                success=1,
                data=[release_result],
                message=f"MO发布成功：{release_result['Result']}",
                meta={
                    "db_names": [self.db_name],
                    "success_db": [self.db_name],
                    "has_errors": False,
                    "affected_rows": _total_affected,
                },
            )
        
        logger.info(f"更新PL状态响应：成功")

        await self._collector.add_result(ExecutionResult(
            success=True,
            raw_data=native_plno,
            msg=f"{msg_from}: {msg}" if msg else None,
            mono=mono
        ))
        
        return response_json


    # @async_error_handler("MO发布失败")
    async def mo_release_failed(
        self,
        native_plno: str,
        to_status: Literal['NEW', 'CRE'] = 'CRE',
        msg: str = None,
        push_data: dict = None,
        msg_from: str = 'SYSTEM',
        memo_time: str = None
    ):
        # memo_time：补偿重放时传入的原推送时刻（出站日志时间戳），传入时结尾备注补偿痕迹
        logger.warning_msg("推送 MO", msg, to_file=True)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if msg:
            try:
                msg = str(msg)[:64]
            except Exception as e:
                pass

        memo = f"{memo_time or now} {ce.RELEASE_FAILED.value} {msg_from}: '{msg}'"
        if memo_time:
            memo = f"{memo}（补偿回写 {now}）"
        
        patch_data = {
            'Status': to_status,
            'ApiEx_Info': memo[:255],
        }
        
        async with _acquire_release_presem(f"release:{self.db_name}"):
            # 与 mo_release_success 共用同一把账套级锁：失败回写同样按 SupplyNo
            # 全表扫描加锁（t_supply 无 SupplyNo 单列索引），不共享锁键时
            # 会与成功回写/其他进程的写事务互等行锁形成死锁
            from apps.common.utils.distributed_lock import DistributedLock, get_distributed_lock_config
            _lock_max_wait = get_distributed_lock_config()["wait_timeout"]
            async with DistributedLock(f"{_MO_RELEASE_LOCK_KEY}:{self.db_name}").lock(max_wait=_lock_max_wait) as acquired:
                if not acquired:
                    raise Exception(f"无法获取分布式锁 {_MO_RELEASE_LOCK_KEY}:{self.db_name}")
                response_json: MultiDbResult = await db_update_by_index(
                    db_names=self.db_name,
                    model_or_tablename="t_supply",
                    index_dict={"SupplyNo": native_plno},
                    new_values_dict=patch_data,
                    not_found_behavior="skip",
                    use_distributed_lock=True
                )
        
        await self._collector.add_result(ExecutionResult(
            success=False,
            raw_data=native_plno,
            msg=f"{msg_from}: {msg}" if msg else None,
            push_data=push_data
        ))
        
        return response_json


    # @async_error_handler("RS发布成功")
    async def rs_release_success(
        self,
        rsno: str,
        to_status: Literal['E2A', 'REL'] = 'E2A',
        msg: str = None,
        msg_from: str = 'SYSTEM',
        _code: str = None,
        _id: str = None,
        _entryid: str = None,
        memo_time: str = None
    ):
        # memo_time：补偿重放时传入的原推送时刻（出站日志时间戳），传入时结尾备注补偿痕迹
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        memo = f"{memo_time or now} {ce.RELEASE_SUCCESS.value} {msg_from}: '{msg}' @ {rsno}"
        if memo_time:
            memo = f"{memo}（补偿回写 {now}）"
        
        logger.update("RS状态", rsno, f"目标状态{to_status}")
        
        patch_data = {
            'Status': to_status,
            'ApiEx_Info': memo[:255],
            'ApiEx_SN': _code or "",
            'ApiEx_ID': _id or "",
            'ApiEx_EntryID': _entryid or "",
        }
        
        response_json: MultiDbResult = await db_update_by_index(
            db_names=self.db_name,
            model_or_tablename="t_demand",
            index_dict={"DemandNo": rsno},
            new_values_dict=patch_data,
            not_found_behavior="skip"
        )
        
        logger.info(f"更新RS状态响应：成功")
        
        await self._collector.add_result(ExecutionResult(
            success=True,
            raw_data=rsno,
            msg=f"{msg_from}: {msg}" if msg else None,
            mono=_code
        ))
        
        return response_json


    # @async_error_handler("RS发布失败")
    async def rs_release_failed(
        self,
        rsno: str,
        to_status: Literal['NEW', 'CRE'] = 'CRE',
        msg: str = None,
        msg_from: str = 'SYSTEM',
        push_data: dict | list = None,
        memo_time: str = None
    ):
        # memo_time：补偿重放时传入的原推送时刻（出站日志时间戳），传入时结尾备注补偿痕迹
        logger.warning_msg("推送 RS", msg, to_file=True)
        if msg:
            try:
                msg = str(msg)[:64]
            except Exception as e:
                pass
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        memo = f"{memo_time or now} {ce.RELEASE_FAILED.value} {msg_from}: '{msg}'"
        if memo_time:
            memo = f"{memo}（补偿回写 {now}）"

        patch_data = {
            'Status': to_status,
            'ApiEx_Info': memo[:255],
        }
        
        response_json: MultiDbResult = await db_update_by_index(
            db_names=self.db_name,
            model_or_tablename="t_demand",
            index_dict={"DemandNo": rsno},
            new_values_dict=patch_data,
            not_found_behavior="skip"
        )
        
        await self._collector.add_result(ExecutionResult(
            success=False,
            raw_data=rsno,
            msg=f"{msg_from}: {msg}" if msg else None,
            push_data=push_data
        ))
        
        return response_json


    # @async_error_handler("PR发布成功")
    async def pr_release_success(
        self,
        prno: Union[str, List[str]],
        to_status: Literal['E2A', 'REL'] = 'E2A',
        msg: str = None,
        msg_from: str = 'SYSTEM',
        _code: str = None,
        _id: str = None,
        _entryid: str = None,
        memo_time: str = None
    ):
        # 处理 prno 参数，支持列表和逗号分隔的字符串
        prno_list = []
        if isinstance(prno, str):
            # 处理逗号分隔的字符串
            prno_list = [p.strip() for p in prno.split(',') if p.strip()]
        elif isinstance(prno, list):
            # 处理列表
            prno_list = [p.strip() for p in prno if isinstance(p, str) and p.strip()]
        
        if not prno_list:
            logger.warning("PR发布成功：未提供有效的PR编号")
            return MultiDbResult(success=True, data={}, message="未提供有效的PR编号")
        
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        results = {}
        
        # memo_time：补偿重放时传入的原推送时刻（出站日志时间戳），传入时结尾备注补偿痕迹
        memo = f"{memo_time or now} {ce.RELEASE_SUCCESS.value} {msg_from}: '{msg}'"
        if memo_time:
            memo = f"{memo}（补偿回写 {now}）"
        
        # 使用原生SQL批量更新，提高性能（每批200条）
        if prno_list:
            batch_size = 200
            total_batches = (len(prno_list) + batch_size - 1) // batch_size
            
            for batch_idx in range(total_batches):
                start_idx = batch_idx * batch_size
                end_idx = min((batch_idx + 1) * batch_size, len(prno_list))
                batch_prnos = prno_list[start_idx:end_idx]
                
                # 构建 CASE WHEN 语句实现批量更新
                status_case = "CASE SupplyNo " + " ".join([f"WHEN %s THEN %s" for _ in batch_prnos]) + " END"
                memo_case = "CASE SupplyNo " + " ".join([f"WHEN %s THEN %s" for _ in batch_prnos]) + " END"
                sn_case = "CASE SupplyNo " + " ".join([f"WHEN %s THEN %s" for _ in batch_prnos]) + " END"
                id_case = "CASE SupplyNo " + " ".join([f"WHEN %s THEN %s" for _ in batch_prnos]) + " END"
                entryid_case = "CASE SupplyNo " + " ".join([f"WHEN %s THEN %s" for _ in batch_prnos]) + " END"
                
                # 构建参数列表：每个CASE WHEN需要 (prno, value) 对，最后加上IN子句的prno列表
                params = []
                # Status CASE WHEN 参数
                for p in batch_prnos:
                    params.extend([p, to_status])
                # ApiEx_Info CASE WHEN 参数
                for p in batch_prnos:
                    params.extend([p, memo[:255]])
                # ApiEx_SN CASE WHEN 参数
                for p in batch_prnos:
                    params.extend([p, _code or ""])
                # ApiEx_ID CASE WHEN 参数
                for p in batch_prnos:
                    params.extend([p, _id or ""])
                # ApiEx_EntryID CASE WHEN 参数
                for p in batch_prnos:
                    params.extend([p, _entryid or ""])
                # WHERE IN 子句参数
                params.extend(batch_prnos)
                
                sql = f"UPDATE t_supply SET Status = {status_case}, ApiEx_Info = {memo_case}, ApiEx_SN = {sn_case}, ApiEx_ID = {id_case}, ApiEx_EntryID = {entryid_case} WHERE SupplyNo IN ({','.join(['%s'] * len(batch_prnos))})"
                
                try:
                    response_json: MultiDbResult = await db_exec_sql(
                        db_name=self.db_name,
                        sql=sql,
                        params=params,
                        description=f"批量更新PR状态(批次{batch_idx+1}/{total_batches})"
                    )
                    
                    for p in batch_prnos:
                        results[p] = response_json
                        await self._collector.add_result(ExecutionResult(
                            success=True,
                            raw_data=p,
                            msg=f"{msg_from}: {msg}" if msg else None,
                            mono=_code
                        ))
                    
                    logger.update("PR状态批量更新", f"批次{batch_idx+1}/{total_batches}", f"成功{len(batch_prnos)}个")
                except Exception as e:
                    logger.fail("PR状态批量更新失败", f"批次{batch_idx+1}/{total_batches}", str(e))
                    # 失败时回退到逐条更新
                    for p in batch_prnos:
                        logger.update("PR状态", p, "逐条更新（批量失败）")
                        patch_data = {
                            'Status': to_status,
                            'ApiEx_Info': memo[:255],
                            'ApiEx_SN': _code or "",
                            'ApiEx_ID': _id or "",
                            'ApiEx_EntryID': _entryid or "",
                        }
                        response_json: MultiDbResult = await db_update_by_index(
                            db_names=self.db_name,
                            model_or_tablename="t_supply",
                            index_dict={"SupplyNo": p},
                            new_values_dict=patch_data,
                            not_found_behavior="skip"
                        )
                        results[p] = response_json
                        await self._collector.add_result(ExecutionResult(
                            success=True,
                            raw_data=p,
                            msg=f"{msg_from}: {msg}" if msg else None,
                            mono=_code
                        ))
        
        logger.info(f"更新PR状态响应：成功，共处理 {len(prno_list)} 个PR")
        
        # 合并结果
        merged_result = MultiDbResult(
            success=all(r.success for r in results.values()),
            data=results,
            message=f"成功处理 {len(prno_list)} 个PR"
        )
        
        return merged_result


    # @async_error_handler("PR发布失败")
    async def pr_release_failed(
        self,
        prno: str | list[str],
        to_status: Literal['E2A', 'REL'] = 'NEW',
        msg: str = None,
        msg_from: str = 'SYSTEM',
        push_data: dict | list = None,
        memo_time: str = None
    ):
        # memo_time：补偿重放时传入的原推送时刻（出站日志时间戳），传入时结尾备注补偿痕迹
        if msg:
            try:
                msg = str(msg)[:64]
            except Exception as e:
                pass
        logger.warning_msg("推送 PR", msg, to_file=True)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        
        # 处理 prno 参数，支持列表和逗号分隔的字符串
        prno_list = []
        if isinstance(prno, str):
            prno_list = [p.strip() for p in prno.split(',') if p.strip()]
        elif isinstance(prno, list):
            prno_list = [p.strip() for p in prno if isinstance(p, str) and p.strip()]
        
        if not prno_list:
            logger.warning("PR发布失败：未提供有效的PR编号")
            return MultiDbResult(success=True, data={}, message="未提供有效的PR编号")
        
        results = {}
        memo = f"{memo_time or now} {ce.RELEASE_FAILED.value} {msg_from}: '{msg}'"
        if memo_time:
            memo = f"{memo}（补偿回写 {now}）"
        
        # 使用原生SQL批量更新，提高性能（每批200条）
        batch_size = 200
        total_batches = (len(prno_list) + batch_size - 1) // batch_size
        
        for batch_idx in range(total_batches):
            start_idx = batch_idx * batch_size
            end_idx = min((batch_idx + 1) * batch_size, len(prno_list))
            batch_prnos = prno_list[start_idx:end_idx]
            
            # 构建 CASE WHEN 语句实现批量更新
            status_case = "CASE SupplyNo " + " ".join([f"WHEN %s THEN %s" for _ in batch_prnos]) + " END"
            memo_case = "CASE SupplyNo " + " ".join([f"WHEN %s THEN %s" for _ in batch_prnos]) + " END"
            
            # 构建参数列表：每个CASE WHEN需要 (prno, value) 对，最后加上IN子句的prno列表
            params = []
            # Status CASE WHEN 参数
            for p in batch_prnos:
                params.extend([p, to_status])
            # ApiEx_Info CASE WHEN 参数
            for p in batch_prnos:
                params.extend([p, memo[:255]])
            # WHERE IN 子句参数
            params.extend(batch_prnos)
            
            sql = f"UPDATE t_supply SET Status = {status_case}, ApiEx_Info = {memo_case} WHERE SupplyNo IN ({','.join(['%s'] * len(batch_prnos))})"
            
            try:
                response_json: MultiDbResult = await db_exec_sql(
                    db_name=self.db_name,
                    sql=sql,
                    params=params,
                    description=f"批量更新PR状态-失败(批次{batch_idx+1}/{total_batches})"
                )
                
                for p in batch_prnos:
                    results[p] = response_json
                    await self._collector.add_result(ExecutionResult(
                        success=False,
                        raw_data=p,
                        msg=f"{msg_from}: {msg}" if msg else None,
                        push_data=push_data
                    ))
                
                logger.update("PR发布失败批量更新", f"批次{batch_idx+1}/{total_batches}", f"成功{len(batch_prnos)}个")
            except Exception as e:
                logger.fail("PR发布失败批量更新失败", f"批次{batch_idx+1}/{total_batches}", str(e))
                # 失败时回退到逐条更新
                for p in batch_prnos:
                    logger.update("PR发布失败", p, "逐条更新（批量失败）")
                    patch_data = {
                        'Status': to_status,
                        'ApiEx_Info': memo[:255],
                    }
                    response_json: MultiDbResult = await db_update_by_index(
                        db_names=self.db_name,
                        model_or_tablename="t_supply",
                        index_dict={"SupplyNo": p},
                        new_values_dict=patch_data,
                        not_found_behavior="skip"
                    )
                    results[p] = response_json
                    await self._collector.add_result(ExecutionResult(
                        success=False,
                        raw_data=p,
                        msg=f"{msg_from}: {msg}" if msg else None,
                        push_data=push_data
                    ))
        
        logger.info(f"PR发布失败响应：成功，共处理 {len(prno_list)} 个PR")
        
        # 合并结果
        merged_result = MultiDbResult(
            success=all(r.success for r in results.values()),
            data=results,
            message=f"成功处理 {len(prno_list)} 个PR"
        )
        
        return merged_result

