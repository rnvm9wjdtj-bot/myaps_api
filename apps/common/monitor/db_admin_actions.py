"""
主账套数据管理（后端预设动作）— Class Based 重构版

设计要点：
- 每张表对应一个 *Admin 类（继承 TableBaseAdmin），左栏白名单、列显示、预设动作全部收敛到类里
- 前端没有自由查询 / 自由改值的口子，所有「查什么、批量改什么」都是类里写死的
- SQL 写死在类方法中；参数值走 aiomysql 参数化通道（%s 占位），不字符串拼值
- 批量动作两段式：confirm=false 只 dry-run 预览候选行；confirm=true 才真正写库
- apply 的 WHERE 键条件由框架统一按 business_keys() 联合键全量追加，动作配置不写键条件
- 所有写操作落统一日志，逐行返回成功/失败明细
- 新增一张可管理的表 = 在本文件定义一个 *Admin 子类 + 在 _TABLE_REGISTRY 注册一行
"""

import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Type

import aiomysql
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from tortoise.models import Model as TortoiseBaseModel

from core.settings import (
    MYAPS_DB_HOST,
    MYAPS_DB_PORT,
    MYAPS_DB_USER,
    MYAPS_DB_PASSWORD,
    MYAPS_MAIN_DB,
)
from globalobjects import logger as log_config
from globalobjects.globalconst import StaticString, OrderStatusEnum
from apps.io_api.models import TSupply, TDemand

logger = log_config.get_logger(__name__)

# ============================================================================
# 模块级常量
# ============================================================================
QUERY_LIMIT = 100          # query SQL 的 LIMIT 值（行数上限，后端自算 truncated），减轻数据库压力
QUERY_PAGE_SIZE_DEFAULT = 100  # query 前端每页行数（默认）

router = APIRouter(prefix="/monitor/api/db-admin", tags=["db-admin"])

# 配置 key 白名单（防拼错静默失效；出现白名单外的 key 启动直接报错）
_ALLOWED_QUERY_KEYS = {
    "id", "label", "description", "params", "page_size", "filterable",
    "build", "columns", "icon", "order_by",
}
_ALLOWED_ACTION_KEYS = {
    "id", "label", "description", "style", "icon", "params",
    "for_query", "set", "do", "before", "after", "row_only", "row_when",
}
# row_when 原子条件运算符白名单（与前端 matchRowWhen 的 switch 分支同口径，新增需两端同步）
_ALLOWED_ROW_OPS = {"=", "!=", ">", ">=", "<", "<=", "in", "like"}
# 审计列（sys_user/sys_date/sys_stamp 等）由业务链路/数据库自行维护，db-admin 的 set 不得包含也不自动追加


# ============================================================================
# action 钩子上下文
# ============================================================================
@dataclass
class ActionContext:
    """租户 action 的 before/after 钩子统一参数。

    conn 为同一数据库连接：
    - before 阶段：处于事务内（UPDATE 循环之前），租户可在其上 SELECT 预检或补写 SQL
    - after 阶段：已 commit，租户可自由用其做 SELECT/通知（副作用自行负责）
    """
    conn: Any
    action_id: str
    table_name: str
    keys: List[Dict[str, Any]]      # 勾选行的业务键列表
    apply_values: List[Any]         # set 字典的值清单（按 set 列序，供钩子日志/通知展示用）
    params: Dict[str, Any]          # action 入参（预留）
    admin_cls: Type                # 对应 Admin 类


# ============================================================================
# 表管理基类
# ============================================================================
class TableBaseAdmin:
    """表管理基类，每张可管理的表继承一个子类。

    子类需要声明：
        orm_model  —— Tortoise ORM 模型（用于读列元信息）
        columns    —— 显示哪些列：[列名1, 列名2, ...]，title 自动取 ORM description，未配置的列不显示
        query      —— 查询类动作清单（只读，自动生成独立页签）
        action     —— 批量写动作清单（两段式 dry-run/confirm，每项必填 for_query）

    query 项可选字段 columns：
        - List[str]，精确指定该 query 页签显示哪些列
        - 未指定时继承类级 columns
        - 例：columns=["SupplyNo", "Status"] 只显示这两列

    for_query 字段（action 每项必填）：
        - List[str]，值为 query 里的 action id 列表
        - 表示这个批量写动作只对哪些 query 页签生效
        - 特殊值 "ALL" 表示对「表数据」页签（全表浏览）生效
        - 例：["query_supply_push_failed"] 只在「查询推送失败」页签出现
        - 例：["ALL"] 只在「表数据」页签出现
        - 例：["ALL", "query_supply_push_failed"] 两个页签都出现
    """

    orm_model: Type[TortoiseBaseModel]
    # columns 配置说明：
    #   数据库列名列表（PascalCase，如 SupplyNo），决定显示哪些列 + 顺序
    #   title 一律从 ORM 字段 description 取；列宽前端弹性自适应，不在这里配
    columns: List[str] = []
    query: List[Dict[str, Any]] = []
    action: List[Dict[str, Any]] = []
    # 表数据页签可后端过滤的列（空 = 该表不加 filter-bar）。
    # 与 query 页签的前端本地过滤不同：表数据页签是全表（可能上万行），
    # filter 走后端参数化 WHERE，不依赖前端缓存
    filterable_columns: List[str] = []

    @classmethod
    def all_actions(cls) -> List[Dict[str, Any]]:
        """合并 query + action，自动补 kind 字段（内部用）"""
        result = []
        for a in cls.query:
            item = dict(a)
            item["kind"] = "query"
            result.append(item)
        for a in cls.action:
            item = dict(a)
            item["kind"] = "batch_update"
            result.append(item)
        return result

    # ---- 由子类类属性派生，无需手写 ----
    @classmethod
    def table_name(cls) -> str:
        return cls.orm_model._meta.db_table

    @classmethod
    def table_label(cls) -> str:
        """中文显示名：优先读 ORM Meta.table_label，没配则回退表名"""
        return getattr(cls.orm_model.Meta, "table_label", "") or cls.table_name()

    # 审计字段（自动派生时跳过，不暴露到前端）
    _AUDIT_COLS = {"sys_user", "sys_date", "sys_stamp", "vid", "treeno"}

    @classmethod
    def ordered_columns(cls) -> List[str]:
        """按 columns 配置顺序返回列名。

        若子类未声明 columns 或值为空，则从 ORM 自动派生全部字段列名（跳过审计字段）。
        """
        if cls.columns:
            return list(cls.columns)
        # 兜底：从 ORM 派生，按 fields_map 顺序，跳过审计字段
        result = []
        for f in cls.orm_model._meta.fields_map.values():
            src = getattr(f, "source_field", None)
            if not src:
                continue
            if src.lower() in cls._AUDIT_COLS:
                continue
            result.append(src)
        return result

    @classmethod
    def resolve_columns(cls, action: Optional[Dict[str, Any]] = None) -> List[str]:
        """解析某 query 动作该显示哪些列。

        action 有 columns 字段 → 用它；否则继承类级 columns。
        """
        if action and action.get("columns"):
            return list(action["columns"])
        return cls.ordered_columns()

    @classmethod
    def _orm_field_by_db_col(cls) -> Dict[str, Any]:
        """建立 数据库列名(source_field) -> ORM Field 的反查表"""
        result = {}
        for f in cls.orm_model._meta.fields_map.values():
            src = getattr(f, "source_field", None)
            if src:
                result[src] = f
        return result

    @classmethod
    def business_keys(cls) -> List[str]:
        """业务键（数据库列名 PascalCase），优先 unique_together，回退 ORM pk。

        复用 globalobjects.db_manager.DbManager._get_conflict_fields 的判定逻辑，
        再把返回的 ORM 属性名（小写）通过 source_field 反查为数据库列名。
        批量动作 apply 阶段由框架把全部业务键统一追加为 WHERE 条件（联合键全用），
        唯一性由完整业务键保证，不依赖「最后一列单独唯一」的假设。
        """
        from globalobjects.db_manager import DbManager
        attr_tuple = DbManager._get_conflict_fields(cls.orm_model)
        attr_to_field = {f.model_field_name: f for f in cls.orm_model._meta.fields_map.values()}
        keys = []
        for attr in attr_tuple:
            f = attr_to_field.get(attr)
            src = getattr(f, "source_field", None) if f else None
            keys.append(src or attr)
        return keys

    @classmethod
    def column_meta(cls, col_names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """从 ORM 模型读列类型 + description 作为 title（无 description 回退 source_field 英文列名）。

        col_names 缺省时用类级 columns；query 精确列时传入该 query 的 columns。
        """
        if col_names is None:
            col_names = cls.ordered_columns()
        field_map = cls._orm_field_by_db_col()
        result = []
        for col_name in col_names:
            field = field_map.get(col_name)
            ftype = field.__class__.__name__ if field else "unknown"
            orm_desc = getattr(field, "description", None) if field else None
            result.append({
                "name": col_name,
                "type": ftype,
                "title": orm_desc or col_name,
            })
        return result

    # ---- 租户运行时扩展（猴子补丁的安全封装） ----
    @classmethod
    def append_query(cls, query: Dict[str, Any]):
        """租户在 client.py 运行时给本 Admin 追加一个 query 页签。

        防呆：必填 id、id 不可与已有 query/action 冲突；追加后立即单表校验（fail-fast）。
        """
        if not query.get("id"):
            raise ValueError(f"[db-admin] {cls.table_name()} append_query 缺少 id")
        qid = query["id"]
        existing = {a["id"] for a in cls.all_actions()}
        if qid in existing:
            raise ValueError(f"[db-admin] {cls.table_name()} query id 冲突：{qid} 已存在")
        query.setdefault("params", [])   # 执行路径兼容：缺键不让 _validate_params 抛 KeyError
        cls.query.append(query)
        try:
            _validate_one_admin(cls)
        except Exception:
            cls.query.remove(query)  # 校验失败回滚，不在类列表里留脏条目（id 冲突前置检查保证 remove 不会误删同值旧项）
            raise

    @classmethod
    def append_action(cls, action: Dict[str, Any]):
        """租户在 client.py 运行时给本 Admin 追加一个批量 action。

        防呆：必填 id、id 不可冲突、for_query 必填且引用的 query 必须已存在；
        追加后立即单表校验（fail-fast），与启动校验同一套规则。
        """
        if not action.get("id"):
            raise ValueError(f"[db-admin] {cls.table_name()} append_action 缺少 id")
        aid = action["id"]
        existing = {a["id"] for a in cls.all_actions()}
        if aid in existing:
            raise ValueError(f"[db-admin] {cls.table_name()} action id 冲突：{aid} 已存在")
        fq = action.get("for_query")
        if not fq or not isinstance(fq, list):
            raise ValueError(f"[db-admin] {cls.table_name()} action {aid} 缺少必填的 for_query")
        # set/do/钩子的兜底校验已下沉 _validate_one_admin（启动与 append 同一套规则，不在这里重复）
        # 执行路径兼容：缺键不让 _validate_params 抛 KeyError
        action.setdefault("params", [])
        cls.action.append(action)
        try:
            _validate_one_admin(cls)
        except Exception:
            cls.action.remove(action)  # 校验失败回滚，不在类列表里留脏条目
            raise


# ============================================================================
# 各表的 Admin 子类
# ============================================================================

class SupplyAdmin(TableBaseAdmin):
    """t_supply 供应单"""
    orm_model = TSupply
    # 只配显示哪些列+顺序，width 不写（前端弹性自适应）
    # 表数据页签的后端可过滤列（全表上万行，filter 走后端 WHERE）
    filterable_columns = ["SupplyNo", "MaterialNo", "ItemNo", "Status", "Type"]
    query = [
        {
            "id": "query_supply_push_failed",
            "label": "推送失败",
            "description": f"筛选 ApiEx_Info 含 [{StaticString.RELEASE_FAILED.value}] 的记录，按 ApiEx_Info 倒序",
            "params": [],
            "page_size": QUERY_PAGE_SIZE_DEFAULT,
            # 前端 filter-bar 可过滤的字段（前端本地过滤，不重新查库）
            "filterable": ["SupplyNo", "MaterialNo", "Status"],
            "order_by": "ApiEx_Info DESC, SupplyNo ASC",
            "build": lambda p: (
                "ApiEx_Info LIKE %s",
                [f"%{StaticString.RELEASE_FAILED.value}%"],
            ),
            "columns": [
                "SupplyNo", "MaterialNo", "ItemNo", "Type", "Status",
                "Avail_Qty", "Create_Date", "ApiEx_Info",
            ],
        },
        {
            "id": "query_supply_stuck",
            "label": "疑似卡顿",
            "description": f"筛选 Status={OrderStatusEnum.A2E.value} 且 ApiEx_Info 为 NULL/空 的记录（未触发推送）",
            "params": [],
            "page_size": QUERY_PAGE_SIZE_DEFAULT,
            "filterable": ["SupplyNo", "MaterialNo", "ItemNo"],
            "order_by": "SupplyNo ASC",
            "build": lambda p: (
                "Status = %s AND (ApiEx_Info IS NULL OR ApiEx_Info = '')",
                [OrderStatusEnum.A2E.value],
            ),
            "columns": [
                "SupplyNo", "MaterialNo", "ItemNo", "Type", "Status",
                "Avail_Qty", "Create_Date", "ApiEx_Info",
            ],
        },
        {
            "id": "query_supply_today",
            "label": "今日推送成功",
            "description": f"筛选 ApiEx_Info 以今日日期(yyyy-mm-dd)开头且含 [{StaticString.RELEASE_SUCCESS.value}] 的记录",
            "params": [],
            "page_size": QUERY_PAGE_SIZE_DEFAULT,
            "filterable": ["SupplyNo", "MaterialNo", "Status"],
            "order_by": "Type ASC, ApiEx_Info ASC",
            "build": lambda p: (
                "ApiEx_Info LIKE %s AND ApiEx_Info LIKE %s",
                [f"{date.today().isoformat()}%", f"%{StaticString.RELEASE_SUCCESS.value}%"],
            ),
        }
    ]
    action = [
        {
            "id": "batch_reset_failed_supply",
            "label": "还原状态",
            "description": f"把推送失败/卡顿行的 Status 重置为 {OrderStatusEnum.CRE.value}",
            "style": "btn-danger",   # 批量写库动作：保持红色告警样式（前端默认 btn-primary 会弱化视觉语义）
            "params": [],
            # 这个写动作对「推送失败」和「疑似卡顿」两个页签生效
            "for_query": ["query_supply_push_failed", "query_supply_stuck"],
            "set": {
                "Status": OrderStatusEnum.CRE.value,
                # 审计列（Sys_Date 等）由业务链路/数据库自行维护，db-admin 不负责写入
            },
        },
    ]


class DemandAdmin(TableBaseAdmin):
    """t_demand 需求单（暂无预设动作，仅浏览）"""
    orm_model = TDemand
    # 只配显示哪些列+顺序，width 不写（前端弹性自适应）
    columns = ["DemandNo", "MaterialNo", "Demand_Qty", "Create_Date"]
    query = []
    action = []


# ============================================================================
# 注册表：表名 -> Admin 类。新增可管理表只改这里
# ============================================================================
_TABLE_REGISTRY: Dict[str, Type[TableBaseAdmin]] = {
    SupplyAdmin.table_name(): SupplyAdmin,
    DemandAdmin.table_name(): DemandAdmin,
}


_IDENT_RE = re.compile(r"^[A-Za-z0-9_.$]+$")


def _check_ident(name: str, field_label: str):
    if not name or not _IDENT_RE.match(name):
        raise HTTPException(status_code=400, detail=f"非法{field_label}：{name}")


def _validate_one_admin(cls: Type[TableBaseAdmin]):
    """校验单个 Admin 类的配置（启动校验与租户运行时 append 追加后共用）。

    校验项：
    1. batch action 必填 for_query，且引用的 query id 必须存在
    2. 每个 query 的显示列（显式配置或类级继承）必须覆盖该表全部业务键——
       候选行由前端回传给批量 action 定位，显示列缺键则该页签上的 action 必然无法发起
    """
    table_name = cls.table_name()
    try:
        keys = set(cls.business_keys())
    except ValueError as e:
        raise ValueError(f"[db-admin] 表 {table_name} 无法确定业务键：{e}") from e
    query_ids = {q["id"] for q in cls.query}
    for a in cls.action:
        fq = a.get("for_query")
        if not fq or not isinstance(fq, list):
            raise ValueError(f"[db-admin] 表 {table_name} 动作 {a['id']} 缺少必填的 for_query 配置")
        unknown = [q for q in fq if q not in query_ids]
        if unknown:
            raise ValueError(
                f"[db-admin] 表 {table_name} 动作 {a['id']} 的 for_query 引用了不存在的 query：{unknown}"
            )
        # 旧字段 apply_sql / apply_values 已废弃（迁移到 set 字典 / do: DELETE）
        if "apply_sql" in a or "apply_values" in a:
            raise ValueError(
                f"[db-admin] 表 {table_name} 动作 {a['id']} 仍使用旧字段 apply_sql/apply_values，"
                f"已废弃，请迁移到 set 字典（或 do: DELETE）"
            )
        # 未知 key 白名单校验（防拼错静默失效）
        stray = set(a.keys()) - _ALLOWED_ACTION_KEYS
        if stray:
            raise ValueError(
                f"[db-admin] 表 {table_name} 动作 {a['id']} 存在未知配置键 {sorted(stray)}，"
                f"允许的键：{sorted(_ALLOWED_ACTION_KEYS)}"
            )
        # do 只允许缺省(UPDATE)/UPDATE/DELETE，非法值防静默退化成纯钩子
        do_val = a.get("do", "UPDATE")
        if do_val not in ("UPDATE", "DELETE"):
            raise ValueError(
                f"[db-admin] 表 {table_name} 动作 {a['id']} 的 do 非法：{do_val}，允许 UPDATE/DELETE"
            )
        # DELETE 不携带 set（否则运行期参数数量不匹配）
        if do_val == "DELETE" and a.get("set"):
            raise ValueError(f"[db-admin] 表 {table_name} 动作 {a['id']} do=DELETE 不允许同时配置 set")
        # set 列名限定在该表 ORM 已知列内，且禁写审计列（审计列不由 db-admin 维护）
        field_map = cls._orm_field_by_db_col()
        for col in (a.get("set") or {}):
            if col.lower() in cls._AUDIT_COLS:
                raise ValueError(
                    f"[db-admin] 表 {table_name} 动作 {a['id']} 的 set 包含审计列 {col}，"
                    f"审计列由业务链路/数据库维护，不允许写入"
                )
            if col not in field_map:
                raise ValueError(
                    f"[db-admin] 表 {table_name} 动作 {a['id']} 的 set 列 {col} 不在该表 ORM 字段内，"
                    f"疑似拼错或越界配置"
                )
        # 兜底：既无 set/do 也无 before/after 钩子的 action 无意义（启动与 append 同规则）
        has_write = bool(a.get("set")) or do_val == "DELETE"
        if not has_write and not (a.get("before") or a.get("after")):
            raise ValueError(
                f"[db-admin] 表 {table_name} 动作 {a['id']} 既无 set/do 也无 before/after 钩子，"
                f"至少要提供其一"
            )
        # ---- row_only / row_when（行内 action）校验 ----
        if "row_only" in a and not isinstance(a["row_only"], bool):
            raise ValueError(f"[db-admin] 表 {table_name} 动作 {a['id']} 的 row_only 必须是 bool")
        # 行内执行路径没有参数表单，required 参数运行期必然 400，属配置错误，启动就拦
        if a.get("row_only"):
            for spec in a.get("params", []):
                if spec.get("required"):
                    raise ValueError(
                        f"[db-admin] 表 {table_name} 动作 {a['id']} 配了 row_only，"
                        f"行内执行无参数表单，不能有 required 参数：{spec.get('name')}"
                    )
        if a.get("row_when") is not None:
            rw = a["row_when"]
            if not isinstance(rw, (list, tuple)) or not rw:
                raise ValueError(
                    f"[db-admin] 表 {table_name} 动作 {a['id']} 的 row_when 必须是非空条件组列表（外层 OR）"
                )
            for group in rw:
                if not isinstance(group, (list, tuple)) or not group:
                    raise ValueError(
                        f"[db-admin] 表 {table_name} 动作 {a['id']} 的 row_when 每个条件组必须是非空列表（组内 AND）"
                    )
                for cond in group:
                    if not isinstance(cond, (list, tuple)) or len(cond) != 3:
                        raise ValueError(
                            f"[db-admin] 表 {table_name} 动作 {a['id']} 的 row_when 原子条件必须是 3 元组 (col, op, val)，当前：{cond!r}"
                        )
                    col, op = cond[0], cond[1]
                    if op not in _ALLOWED_ROW_OPS:
                        raise ValueError(
                            f"[db-admin] 表 {table_name} 动作 {a['id']} 的 row_when 非法运算符：{op!r}，"
                            f"允许 {sorted(_ALLOWED_ROW_OPS)}"
                        )
                    if not isinstance(col, str) or not _IDENT_RE.match(col):
                        raise ValueError(
                            f"[db-admin] 表 {table_name} 动作 {a['id']} 的 row_when 非法列名：{col!r}"
                        )
                    if col not in field_map:
                        raise ValueError(
                            f"[db-admin] 表 {table_name} 动作 {a['id']} 的 row_when 列 {col} 不在该表 ORM 字段内，疑似拼错"
                        )
                    # row_when 在前端对行数据求值，行里只有该 query 的显示列；列不在显示列内会静默拿空值误判
                    for qid in fq:
                        q_cfg = next(q for q in cls.query if q["id"] == qid)
                        if col not in cls.resolve_columns(q_cfg):
                            raise ValueError(
                                f"[db-admin] 表 {table_name} 动作 {a['id']} 的 row_when 列 {col} "
                                f"不在 query {qid} 的显示列内，前端求值恒空会误判按钮可用性"
                            )
    for q in cls.query:
        # 未知 key 白名单校验
        stray = set(q.keys()) - _ALLOWED_QUERY_KEYS
        if stray:
            raise ValueError(
                f"[db-admin] 表 {table_name} query {q['id']} 存在未知配置键 {sorted(stray)}，"
                f"允许的键：{sorted(_ALLOWED_QUERY_KEYS)}"
            )
        missing = keys - set(cls.resolve_columns(q))
        if missing:
            raise ValueError(
                f"[db-admin] 表 {table_name} query {q['id']} 的显示列缺少业务键 {sorted(missing)}，"
                f"候选行由前端回传，显示列必须覆盖全部业务键 {sorted(keys)}"
            )
        # build 片段化校验：必须返回二元组 (where_sql, where_params)
        # 旧签名 (full_sql, params) 直接拒启动，避免运行时解包错
        build_fn = q.get("build")
        if not callable(build_fn):
            raise ValueError(f"[db-admin] 表 {table_name} query {q['id']} 缺少 build 可调用对象")
        # 用声明的 params 默认值构造探针入参：依赖入参的 build 在空 dict 下会 KeyError 被误拒
        probe_params: Dict[str, Any] = {}
        for spec in q.get("params", []):
            probe_params[spec["name"]] = spec.get("default")
        try:
            probe = build_fn(probe_params)
        except Exception as e:
            raise ValueError(f"[db-admin] 表 {table_name} query {q['id']} 的 build 调用失败：{e}") from e
        if not isinstance(probe, (tuple, list)) or len(probe) != 2:
            raise ValueError(
                f"[db-admin] 表 {table_name} query {q['id']} 的 build 必须返回二元组 (where_sql, where_params)，"
                f"当前返回 {type(probe).__name__}（旧签名完整 SQL 已废弃）"
            )
        where_sql_probe, where_args_probe = probe
        if not isinstance(where_args_probe, (list, tuple)):
            raise ValueError(
                f"[db-admin] 表 {table_name} query {q['id']} 的 build 第二个返回值必须是 list/tuple（where 参数）"
            )
        # 拒绝旧「完整 SQL」：WHERE 片段不得以 SELECT/FROM/ORDER 等子句关键字开头
        # （旧格式也是 2 元组、第二元素也是 list，仅靠长度/类型探测漏判，运行期会拼成 WHERE (SELECT ...)）
        _where_probe_str = (where_sql_probe or "").strip()
        _head = re.split(r"\s+", _where_probe_str, maxsplit=1)[0].upper().strip("`(") if _where_probe_str else ""
        if _head in ("SELECT", "FROM", "WHERE", "ORDER", "GROUP", "HAVING", "LIMIT", "JOIN"):
            raise ValueError(
                f"[db-admin] 表 {table_name} query {q['id']} 的 build 首元素疑似旧完整 SQL（以 {_head} 开头），"
                f"应只返回 WHERE 片段（不含 SELECT/FROM/ORDER BY，排序改用 order_by 配置键）"
            )
        # order_by 列名+方向校验（防注入）：直接判 _IDENT_RE，不复用会抛 HTTPException 的 _check_ident，
        # 保证以 ValueError 走 fail-fast/回滚口径；方向词仅允许 ASC/DESC
        order_by = (q.get("order_by") or "").strip()
        if order_by:
            for part in order_by.split(","):
                tokens = part.strip().split()
                if not tokens:
                    continue
                col_name = tokens[0].strip("`")
                if not col_name or not _IDENT_RE.match(col_name):
                    raise ValueError(f"[db-admin] 表 {table_name} query {q['id']} order_by 列名非法：{col_name!r}")
                for tk in tokens[1:]:
                    if tk.upper() not in ("ASC", "DESC"):
                        raise ValueError(
                            f"[db-admin] 表 {table_name} query {q['id']} order_by 非法 token：{tk!r}"
                            f"（列 {col_name} 后只允许 ASC/DESC）"
                        )


def _validate_registry():
    """启动时校验注册表全部 Admin，配置错误直接抛异常拒绝启动（fail-fast）。"""
    for _table_name, cls in _TABLE_REGISTRY.items():
        _validate_one_admin(cls)


_validate_registry()


def _get_admin(table_name: str) -> Type[TableBaseAdmin]:
    admin_cls = _TABLE_REGISTRY.get(table_name)
    if not admin_cls:
        raise HTTPException(status_code=403, detail=f"表 {table_name} 不在管理白名单内")
    return admin_cls


# ============================================================================
# 数据库连接
# ============================================================================

async def _get_conn() -> aiomysql.Connection:
    """每次请求临时开一个连接（OM 页低频操作，简单可控）"""
    return await aiomysql.connect(
        host=MYAPS_DB_HOST,
        port=MYAPS_DB_PORT,
        user=MYAPS_DB_USER,
        password=MYAPS_DB_PASSWORD,
        db=MYAPS_MAIN_DB,
        autocommit=False,
    )


# ============================================================================
# 行数统计缓存（运维页低频翻页，避免每次翻页都全表 COUNT）
# ============================================================================
_TABLE_COUNT_CACHE: Dict[str, tuple] = {}   # table_name -> (total, monotonic_ts)
_TABLE_COUNT_TTL = 60                       # 缓存秒数

_MAX_APPLY_ROWS = 1000                      # 回传 pk 集合的写入上限（远大于 query 预览的 QUERY_LIMIT，防滥用）
_DRYRUN_BATCH_SIZE = 500                    # dry-run 反查的 OR 组合分批大小，控制单条 SQL 规模


async def _get_table_count(cur, table_name: str) -> int:
    """带 TTL 缓存的表行数统计，60 秒内的重复翻页不再全表 COUNT"""
    cached = _TABLE_COUNT_CACHE.get(table_name)
    now = time.monotonic()
    if cached and now - cached[1] < _TABLE_COUNT_TTL:
        return cached[0]
    await cur.execute(f"SELECT COUNT(*) FROM `{table_name}`")
    total = (await cur.fetchone())[0]
    _TABLE_COUNT_CACHE[table_name] = (total, now)
    return total


# ============================================================================
# 参数校验
# ============================================================================

def _validate_params(action: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """按动作 params schema 校验并补齐默认值；非法 -> 400"""
    cleaned: Dict[str, Any] = {}
    for spec in action.get("params", []):  # 租户 append 的配置可能漏 params，兼容为空清单
        name = spec["name"]
        value = params.get(name, spec.get("default"))
        if spec.get("required") and value in (None, ""):
            raise HTTPException(status_code=400, detail=f"参数 [{spec['label']}] 必填")
        if value in (None, ""):
            cleaned[name] = None
            continue
        if spec["type"] == "enum" and value not in spec["options"]:
            raise HTTPException(
                status_code=400,
                detail=f"参数 [{spec['label']}] 取值非法：{value}，可选 {spec['options']}",
            )
        cleaned[name] = value
    return cleaned


# ============================================================================
# 响应模型
# ============================================================================

class RunRequest(BaseModel):
    params: Dict[str, Any] = {}
    confirm: bool = False
    # 两段式写入时回传的预览键值集合（dry-run 响应里的 candidate_keys），
    # 每项为 {业务键列: 值} dict，非空时 apply 阶段直接按此集合逐行更新，保证「预览 = 写入」
    keys: List[Dict[str, Any]] = []
    # query 页签后端分页（page=页码，从 1 开始；每页行数由后端 query 配置 page_size 决定，不由前端传）
    page: int = 1
    # query 页签后端 filter（{字段名: 输入值}，列名必须在 filterable 白名单内）
    filters: Dict[str, str] = {}


# ============================================================================
# 独立鉴权（与 OM 运维页隔离）
# ============================================================================
# 账号源：peg_main.t_user（MyAPS 平台用户表，只读校验）
# 登录态：进程内存 session，token 存 localStorage，TTL 15 天（运维工具，同浏览器长效免登）
# 注意：_DBADMIN_SESSIONS 是单进程内存 dict，GUNICORN_WORKERS 必须保持 1（当前默认）；
# 如需多 worker 横向扩展，必须先把 session 迁到 Redis，否则 token 只在签发进程有效，
# 轮询到其它 worker 的请求会随机 401。
_DBADMIN_SESSIONS: Dict[str, Dict[str, Any]] = {}   # token -> {user, expires, last_check}
_DBADMIN_SESSION_TTL = 15 * 24 * 3600               # 15 天
_DBADMIN_RECHECK_INTERVAL = 3600                    # 每小时回查一次 t_user，账号删除/停用即吊销
_DBADMIN_FAIL: Dict[str, List[float]] = {}          # ip -> [失败时间戳]
_DBADMIN_FAIL_WINDOW = 600                          # 10 分钟窗口
_DBADMIN_FAIL_MAX = 5                               # 窗口内最多 5 次失败


def _dbadmin_cleanup_expired():
    now = time.time()
    for k in [t for t, v in _DBADMIN_SESSIONS.items() if v["expires"] < now]:
        del _DBADMIN_SESSIONS[k]


def _dbadmin_is_blocked(ip: str) -> bool:
    now = time.time()
    fails = [t for t in _DBADMIN_FAIL.get(ip, []) if now - t < _DBADMIN_FAIL_WINDOW]
    _DBADMIN_FAIL[ip] = fails
    return len(fails) >= _DBADMIN_FAIL_MAX


def _dbadmin_client_ip(request: Request) -> str:
    """客户端 IP：优先取 X-Forwarded-For 首段。

    反代（nginx 等）后 request.client 恒为代理 IP，只按直连 IP 限流会把全站
    用户共同计入失败阈值，登录失败锁定与审计也会失真。
    信任前提：本服务仅在内网/反代后暴露，不直接公网接待直连。
    """
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def _dbadmin_validate(token: str) -> Optional[str]:
    """token 有效性公共校验（路由内 _require 与 routers.py 全局依赖共用一把钥匙）。

    - 过期/不存在：返回 None
    - 吊销路径：距上次回查超过 _DBADMIN_RECHECK_INTERVAL 时查 t_user 确认账号仍
      存在且 Active='Y'，否则销毁 session（避免 15 天长效 token 在账号停用后仍可用）
    - 回查异常（DB 瞬断）：放行并推迟下次回查，不把数据库抖动放大成运维页全员踢线
    """
    _dbadmin_cleanup_expired()
    sess = _DBADMIN_SESSIONS.get(token)
    if not sess or sess["expires"] <= time.time():
        return None
    now = time.time()
    if now - sess.get("last_check", 0) >= _DBADMIN_RECHECK_INTERVAL:
        sess["last_check"] = now
        username = sess["user"]
        try:
            conn = await aiomysql.connect(
                host=MYAPS_DB_HOST, port=MYAPS_DB_PORT,
                user=MYAPS_DB_USER, password=MYAPS_DB_PASSWORD,
                db="peg_main", autocommit=True,
            )
            try:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT 1 FROM t_user WHERE User=%s AND Active='Y'",
                        (username,),
                    )
                    alive = await cur.fetchone()
            finally:
                conn.close()
            if not alive:
                _DBADMIN_SESSIONS.pop(token, None)
                logger.warning(f"db-admin session 已吊销: user={username} 账号已删除或停用")
                return None
        except Exception as e:
            logger.warning(f"db-admin 吊销回查失败（本次放行）: {e}")
    return sess["user"]


async def _require_dbadmin_auth(request: Request) -> str:
    """db-admin 独立 session token 鉴权（X-DbAdmin-Token）。

    - token 缺失/无效/过期/已吊销：401（并落审计，补齐 db-admin router 不经
      routers 全局依赖的 401 无痕面）
    - 返回用户名，供后续审计使用
    """
    token = request.headers.get("X-DbAdmin-Token", "")
    user = await _dbadmin_validate(token) if token else None
    if user is None:
        try:
            from apps.common.monitor.routers import audit_write
            await audit_write("invalid", request.method, request.url.path, 401,
                              _dbadmin_client_ip(request), "dbadmin_auth_failed")
        except Exception:
            pass
        raise HTTPException(status_code=401, detail="unauthorized")
    return user


async def _dbadmin_audit_login(username: str, ip: str, status: int, detail: str):
    """登录事件写审计表（成败/锁定都记，爆破痕迹可查）；失败静默。"""
    try:
        from apps.common.monitor.routers import audit_write
        await audit_write(username or "?", "POST", "/monitor/api/db-admin/auth/login", status, ip, detail)
    except Exception:
        pass


class DbAdminLoginRequest(BaseModel):
    username: str = ""
    password: str = ""


@router.post("/auth/login")
async def dbadmin_login(body: DbAdminLoginRequest, request: Request):
    """db-admin 独立登录：查 peg_main.t_user 校验用户名密码，签发长效 token。"""
    username = body.username.strip()
    password = body.password
    client_ip = _dbadmin_client_ip(request)

    if not username or not password:
        raise HTTPException(status_code=400, detail="请输入用户名和密码")

    if _dbadmin_is_blocked(client_ip):
        await _dbadmin_audit_login(username, client_ip, 429, "login_locked")
        raise HTTPException(status_code=429, detail="失败次数过多，请 10 分钟后再试")

    conn = await aiomysql.connect(
        host=MYAPS_DB_HOST,
        port=MYAPS_DB_PORT,
        user=MYAPS_DB_USER,
        password=MYAPS_DB_PASSWORD,
        db="peg_main",
        autocommit=True,
    )
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT User FROM t_user WHERE User=%s AND Password=%s AND Active='Y'",
                (username, password),
            )
            row = await cur.fetchone()
    finally:
        conn.close()

    if not row:
        _DBADMIN_FAIL.setdefault(client_ip, []).append(time.time())
        logger.warning(f"db-admin 登录失败: ip={client_ip} user={username}")
        await _dbadmin_audit_login(username, client_ip, 401, "login_wrong_password")
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    _DBADMIN_FAIL.pop(client_ip, None)
    token = secrets.token_hex(32)
    _DBADMIN_SESSIONS[token] = {
        "user": username,
        "expires": time.time() + _DBADMIN_SESSION_TTL,
        "last_check": time.time(),   # 登录已查过 t_user，推迟一小时才回查
    }
    logger.info(f"db-admin 登录成功: user={username} ip={client_ip}")
    await _dbadmin_audit_login(username, client_ip, 200, "login_ok")
    return {"success": True, "token": token, "user": username, "expires_at": _DBADMIN_SESSIONS[token]["expires"]}


# ============================================================================
# 接口
# ============================================================================


@router.post("/auth/logout")
async def db_admin_logout(request: Request):
    """登出：销毁当前 token 对应的服务端 session"""
    token = request.headers.get("X-DbAdmin-Token", "")
    if token:
        _DBADMIN_SESSIONS.pop(token, None)
    return {"success": True}


@router.get("/actions")
async def list_actions(request: Request):
    """返回全部已注册动作清单（剥掉 SQL，前端按 table 字段归组渲染）

    batch_update 类动作带 for_query 字段，标示该动作只对哪些 query 页签生效：
    - ["query_xxx"] 表示对对应 query 页签生效
    for_query 必填且引用的 query 必须存在（启动时 _validate_registry 已校验）
    """
    await _require_dbadmin_auth(request)
    result = []
    for table_name, admin_cls in _TABLE_REGISTRY.items():
        for a in admin_cls.all_actions():
            item = {
                "id": a["id"],
                "label": a["label"],
                "kind": a["kind"],
                "table": table_name,
                "description": a.get("description", ""),
                # action（批量写）本就无 params，租户 append 的 action 也常不带该键，统一兜底为空列表
                "params": a.get("params", []),
                # 按钮外观可配：icon（emoji/字符）、style（bootstrap 类名，如 btn-warning/btn-success）
                "icon": a.get("icon"),
                "style": a.get("style"),
            }
            # batch_update 类动作返回 for_query + do（UPDATE/DELETE），query 类不返回
            if a["kind"] == "batch_update":
                item["for_query"] = a["for_query"]
                item["do"] = a.get("do", "UPDATE")
                item["row_only"] = bool(a.get("row_only", False))
                if a.get("row_when"):
                    item["row_when"] = a["row_when"]
            # query 类动作下发可过滤字段清单（前端本地 filter-bar，不重新查库）
            if a["kind"] == "query":
                item["filterable"] = a.get("filterable", [])
            result.append(item)
    # 各表业务键列名，前端以此作为行勾选标识（rowKey），与 apply 阶段的键定位保持一致
    table_keys = {
        table_name: admin.business_keys()
        for table_name, admin in _TABLE_REGISTRY.items()
    }
    return {"main_db": MYAPS_MAIN_DB, "actions": result, "table_keys": table_keys}


@router.get("/tables")
async def list_tables(request: Request):
    """返回左栏可见表（注册表派生），每项含表名 + 中文显示名"""
    await _require_dbadmin_auth(request)
    tables = [
        {"name": name, "label": admin.table_label()}
        for name, admin in _TABLE_REGISTRY.items()
    ]
    return {"tables": tables}


@router.get("/tables/{table_name}/rows")
async def get_table_rows(table_name: str, request: Request, page: int = 1, page_size: int = 1000,
                         filters: str = ""):
    """表浏览：按 Admin 类配置的列返回分页行数据（只读，仅限注册表内的表）

    filters：可选 JSON 字符串，如 {"SupplyNo":"MO","Status":"A2E"}。
    只允许 Admin.filterable_columns 内的列，参数化 LIKE %s 全包含匹配。
    表数据页签是全表（可能上万行），filter 走后端 WHERE，不依赖前端缓存。
    """
    await _require_dbadmin_auth(request)
    _check_ident(table_name, "表名")
    admin_cls = _get_admin(table_name)
    page_size = min(max(page_size, 1), 2000)
    page = max(page, 1)
    offset = (page - 1) * page_size

    # 解析并校验 filters：列名必须在 filterable_columns 白名单内，值非空才生效
    where_clause = ""
    where_args: List[Any] = []
    allowed_filter_cols = set(admin_cls.filterable_columns)
    if filters:
        try:
            raw_filters = json.loads(filters)
            if not isinstance(raw_filters, dict):
                raise ValueError("filters 需为 JSON 对象")
        except (ValueError, json.JSONDecodeError) as e:
            raise HTTPException(status_code=400, detail=f"filters 参数非法：{e}")
        conds = []
        for col, val in raw_filters.items():
            if col not in allowed_filter_cols:
                raise HTTPException(status_code=400, detail=f"列 [{col}] 不允许在表数据页签过滤")
            _check_ident(col, "过滤列名")
            val = "" if val is None else str(val).strip()
            if not val:
                continue
            conds.append(f"`{col}` LIKE %s")
            # 转义 LIKE 元字符：用户输入的 % / _ / \ 按字面匹配，与前端本地过滤的子串语义一致
            escaped = val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where_args.append(f"%{escaped}%")
        if conds:
            where_clause = " WHERE " + " AND ".join(conds)

    col_names = admin_cls.ordered_columns()
    col_meta = admin_cls.column_meta()
    if not col_names:
        raise HTTPException(status_code=400, detail=f"表 {table_name} 未配置显示列")

    conn = await _get_conn()
    try:
        async with conn.cursor() as cur:
            # 1. 拿数据库真实列，标记配置里缺失的列（降级：不报错，前端整列 disable）
            await cur.execute(f"SHOW COLUMNS FROM `{table_name}`")
            real_cols = {r[0] for r in await cur.fetchall()}
            for cm in col_meta:
                cm["missing"] = cm["name"] not in real_cols

            # 2. SELECT 只取真实存在的配置列
            valid_cols = [c for c in col_names if c in real_cols]
            col_list_sql = ", ".join(f"`{c}`" for c in valid_cols) if valid_cols else "NULL"

            # total：带 filter 时按过滤后行数算（不能再用全表 COUNT 缓存）
            if where_clause:
                await cur.execute(f"SELECT COUNT(*) FROM `{table_name}`{where_clause}", where_args)
                total = (await cur.fetchone())[0]
            else:
                total = await _get_table_count(cur, table_name)

            await cur.execute(
                f"SELECT {col_list_sql} FROM `{table_name}`{where_clause} LIMIT %s OFFSET %s",
                (*where_args, page_size, offset),
            )
            # 3. 行数据补齐 missing 列为 None，保持列结构完整
            rows = []
            for row in await cur.fetchall():
                d = dict(zip(valid_cols, row))
                for c in col_names:
                    d.setdefault(c, None)
                rows.append(d)

        return {
            "table": table_name,
            "columns": col_meta,
            "rows": rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            # 按配置原顺序下发（前端用 join 签名对比决定是否重建 filter-bar，set 序不稳定会误重建）
            "filterable_columns": list(admin_cls.filterable_columns),
        }
    finally:
        await conn.ensure_closed()


@router.post("/actions/{action_id}/run")
async def run_action(action_id: str, body: RunRequest, request: Request):
    actor = await _require_dbadmin_auth(request)
    # 在所有已注册 Admin 类中找这个动作（合并 query + batch）
    target_action: Optional[Dict[str, Any]] = None
    target_admin: Optional[Type[TableBaseAdmin]] = None
    for _table_name, admin_cls in _TABLE_REGISTRY.items():
        for a in admin_cls.all_actions():
            if a["id"] == action_id:
                target_action = a
                target_admin = admin_cls
                break
        if target_action:
            break

    if not target_action or not target_admin:
        raise HTTPException(status_code=400, detail=f"未知动作：{action_id}")

    params = _validate_params(target_action, body.params)

    # 从 admin 类派生列元信息（title/type），动作结果也走同一套
    admin_col_meta = {c["name"]: c for c in target_admin.column_meta()}

    conn = await _get_conn()
    try:
        if target_action["kind"] == "query":
            # ---- build 片段化装配：SELECT(columns) + FROM(orm_model) + WHERE(build_where + 用户filter) + ORDER BY + LIMIT/OFFSET ----
            where_sql, where_args = target_action["build"](params)
            where_sql = (where_sql or "").strip()
            order_by = (target_action.get("order_by") or "").strip()
            page_size = max(1, min(int(target_action.get("page_size") or 100), 2000))
            page = max(1, int(body.page))
            offset = (page - 1) * page_size

            table_name = target_admin.table_name()
            display_cols = target_admin.resolve_columns(target_action)
            col_list_sql = ", ".join(f"`{c}`" for c in display_cols)

            # 装配 build 自身的 WHERE 片段
            build_where_sql = f"WHERE ({where_sql})" if where_sql else ""

            # ---- 装配用户 filter（列名白名单 = 该 query 的 filterable，参数化 LIKE）----
            filterable = set(target_action.get("filterable") or [])
            filter_conds: List[str] = []
            filter_args: List[Any] = []
            for col, val in (body.filters or {}).items():
                if col not in filterable:
                    raise HTTPException(status_code=400, detail=f"列 [{col}] 不在 query {action_id} 的可过滤白名单内")
                _check_ident(col, "过滤列名")
                val = "" if val is None else str(val).strip()
                if not val:
                    continue
                filter_conds.append(f"`{col}` LIKE %s")
                escaped = val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                filter_args.append(f"%{escaped}%")

            # 合并 build WHERE + filter WHERE
            all_where_parts = []
            if build_where_sql:
                all_where_parts.append(where_sql)
            if filter_conds:
                all_where_parts.append(" AND ".join(filter_conds))
            merged_where = " WHERE " + " AND ".join(f"({p})" for p in all_where_parts) if all_where_parts else ""

            all_args = list(where_args) + filter_args

            order_clause = f"ORDER BY {order_by}" if order_by else ""

            # ---- 实时 COUNT（带 filter 与 build WHERE 同口径）----
            count_sql = f"SELECT COUNT(*) FROM `{table_name}`{merged_where}"
            async with conn.cursor() as cur:
                await cur.execute(count_sql, all_args)
                total = (await cur.fetchone())[0]

            # 页码钳位：total 变小（写库后行退出结果集）或深翻页越界时钳到末页，避免渲染空页 + 大 OFFSET 无底洞扫描
            if offset >= total and page > 1:
                page = max(1, -(-total // page_size))   # ceil 除法
                offset = (page - 1) * page_size

            # ---- 分页查询 ----
            sql = (
                f"SELECT {col_list_sql} FROM `{table_name}` "
                f"{merged_where} {order_clause} LIMIT {page_size} OFFSET {offset}"
            )
            async with conn.cursor() as cur:
                await cur.execute(sql, all_args)
                db_col_names = [d[0] for d in cur.description]
                raw_rows = [dict(zip(db_col_names, row)) for row in await cur.fetchall()]
            await conn.rollback()

            columns = [admin_col_meta.get(c, {"name": c, "title": c, "type": "unknown"}) for c in display_cols]
            rows = [{c: row.get(c) for c in display_cols} for row in raw_rows]
            # 分页模式下 total 是精确 COUNT，翻页可看全，不存在截断；truncated 字段保留恒 False（兼容其他消费方）
            return {
                "kind": "query",
                "columns": columns,
                "rows": rows,
                "total": total,
                "page": page,
                "page_size": page_size,
                "truncated": False,
            }

        # batch_update：候选行由前端回传（来自对应 query 的展示结果），不再自己 SELECT
        # action 配置：set 字典（字段名→新值）或 do: "DELETE"，键条件由框架统一追加
        try:
            keys = list(target_admin.business_keys())
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"表 {target_admin.table_name()} 无法确定业务键：{e}")
        key_clause = " AND ".join(f"`{k}` = %s" for k in keys)

        # ---- 装配内置写库 SQL（set 字典 / do:DELETE）----
        do_type = target_action.get("do", "UPDATE")   # 缺省 UPDATE
        set_dict = target_action.get("set") or {}

        # 校验 set 字段名（防注入；列范围/审计列限制已在启动校验 _validate_one_admin 拦截，此处纵深防御）
        for col in set_dict:
            _check_ident(col, "set 字段名")

        # 装配 SET 子句（审计列不由本模块维护，set 为空则不生成内置 UPDATE）
        set_clause_parts: List[str] = []
        set_args: List[Any] = []
        for col, val in set_dict.items():
            set_clause_parts.append(f"`{col}` = %s")
            set_args.append(val)

        write_sql = None
        if do_type == "UPDATE" and set_clause_parts:
            write_sql = (
                f"UPDATE `{target_admin.table_name()}` "
                f"SET {', '.join(set_clause_parts)} WHERE {key_clause}"
            )
        elif do_type == "DELETE":
            write_sql = f"DELETE FROM `{target_admin.table_name()}` WHERE {key_clause}"

        # 校验前端回传的 keys
        if not body.keys:
            raise HTTPException(
                status_code=400,
                detail="批量动作必须由前端回传候选键值集合（keys），当前为空。请从 query 页签发起",
            )
        key_values = list(body.keys)[:_MAX_APPLY_ROWS]
        bad = [kv for kv in key_values if not isinstance(kv, dict) or any(k not in kv for k in keys)]
        if bad:
            raise HTTPException(
                status_code=400,
                detail=f"回传的 keys 格式非法：每项需为包含全部业务键 {keys} 的对象，非法示例：{bad[0]}",
            )

        if not body.confirm:
            # dry-run：用 keys 分批反查数据库返回完整行数据（让用户看到要改的行）。
            # 大 OR 组合无法有效走索引，按 _DRYRUN_BATCH_SIZE 分批控制单条 SQL 规模
            col_list = ", ".join(f"`{c}`" for c in target_admin.ordered_columns())
            candidates = []
            columns = []
            async with conn.cursor() as cur:
                for i in range(0, len(key_values), _DRYRUN_BATCH_SIZE):
                    chunk = key_values[i:i + _DRYRUN_BATCH_SIZE]
                    or_groups = []
                    or_args = []
                    for kv in chunk:
                        placeholders = " AND ".join(f"`{k}` = %s" for k in keys)
                        or_groups.append(f"({placeholders})")
                        or_args.extend([kv[k] for k in keys])
                    where_sql = " OR ".join(or_groups)
                    await cur.execute(
                        f"SELECT {col_list} FROM `{target_admin.table_name()}` WHERE {where_sql}",
                        or_args,
                    )
                    col_desc = [d[0] for d in cur.description]
                    if not columns:
                        columns = [admin_col_meta.get(c, {"name": c, "title": c, "type": "unknown"}) for c in col_desc]
                    candidates.extend(dict(zip(col_desc, row)) for row in await cur.fetchall())
            await conn.rollback()
            action_verb = "将删除" if do_type == "DELETE" else "将更新"
            return {
                "kind": "batch_update",
                "confirmed": False,
                "columns": columns,
                "rows": candidates,
                "will_affect": len(candidates),
                "candidate_keys": key_values,
                "do_type": do_type,
                "message": f"{action_verb} {len(candidates)} 行，确认后才真正写库",
            }

        # 统一钩子上下文（conn 入 ctx，before/after 共用同一签名 async def hook(ctx)）
        ctx = ActionContext(
            conn=conn,
            action_id=action_id,
            table_name=target_admin.table_name(),
            keys=key_values,
            apply_values=set_args,
            params=params,
            admin_cls=target_admin,
        )

        # before 钩子（事务内、内置写库循环之前）：租户预检/补写 SQL。
        # 抛异常 → rollback 中止，转 400 返回前端（前置校验不过，整个动作不执行）
        before_hook = target_action.get("before")
        if before_hook is not None:
            try:
                await before_hook(ctx)
            except HTTPException:
                raise
            except Exception as e:
                await conn.rollback()
                logger.warning("主账套动作 before 钩子中止 %s@%s：%s", action_id, target_admin.table_name(), e)
                raise HTTPException(status_code=400, detail=f"前置校验未通过：{e}")

        success = 0
        failed: List[Dict[str, Any]] = []
        # 有 write_sql 才跑内置写库循环；无则完全由钩子接管
        if write_sql:
            async with conn.cursor() as cur:
                for kv in key_values:
                    try:
                        await cur.execute(write_sql, (*set_args, *[kv[k] for k in keys]))
                        if cur.rowcount == 1:
                            success += 1
                        else:
                            failed.append({**kv, "reason": f"rowcount={cur.rowcount}（可能已被并发修改）"})
                    except Exception as e:
                        failed.append({**kv, "reason": str(e)})
        await conn.commit()

        action_verb = "删除" if do_type == "DELETE" else "更新"
        result = {
            "kind": "batch_update",
            "confirmed": True,
            "success": success,
            "failed": failed,
            "message": f"成功 {action_verb} {success} 行，失败 {len(failed)} 行",
        }

        # after 钩子（已 commit）：租户通知/补查。异常只记日志，不影响主流程返回
        after_hook = target_action.get("after")
        if after_hook is not None:
            try:
                await after_hook(ctx, result)
            except Exception as e:
                logger.warning("主账套动作 after 钩子失败 %s@%s：%s", action_id, target_admin.table_name(), e)

        # 操作审计（仅真正写库确认后记录；dry-run 预览不记）
        try:
            from apps.common.monitor.routers import audit_write
            client_ip = (
                request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (request.client.host if request.client else "")
            )
            actor = (actor or "dbadmin")
            label = f"db-admin {action_verb} {target_admin.table_name()}（{action_id}，成功{success}行/失败{len(failed)}行）"
            await audit_write(actor, "POST", f"/monitor/api/db-admin/actions/{action_id}/run",
                              200, client_ip, "confirmed", label=label)
        except Exception:
            pass

        # 审计日志：用便捷方法拼完整上下文（统一日志不支持关键字参数，会静默丢弃）
        logger.success(
            "主账套批量动作",
            f"{action_id}@{target_admin.table_name()}",
            f"成功 {success} 行，失败 {len(failed)} 行，set 值 {set_args}",
        )
        return result
    except HTTPException:
        await conn.rollback()
        raise
    except Exception as e:
        await conn.rollback()
        logger.exception("主账套动作执行失败 %s@%s：%s", action_id, target_admin.table_name(), e)
        raise HTTPException(status_code=500, detail=f"执行失败：{e}")
    finally:
        await conn.ensure_closed()
