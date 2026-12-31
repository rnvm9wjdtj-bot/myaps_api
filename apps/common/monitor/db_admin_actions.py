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

import re
import time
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

router = APIRouter(prefix="/monitor/api/db-admin", tags=["db-admin"])


# ============================================================================
# 表管理基类
# ============================================================================
class TableBaseAdmin:
    """表管理基类，每张可管理的表继承一个子类。

    子类需要声明：
        orm_model   —— Tortoise ORM 模型（用于读列元信息）
        columns     —— 显示哪些列：{列名: {"width": 120}}，title 自动取 ORM description，未配置的列不显示
        actions     —— 该表的预设动作清单（含 build 构造器）
    """

    orm_model: Type[TortoiseBaseModel]
    # columns 配置说明：
    #   键 = 数据库列名（PascalCase，如 SupplyNo）
    #   值 = {"width": 140}，只配列宽；title 一律从 ORM 字段 description 取
    #   title 优先级：ORM 字段 description > source_field（英文列名），保证 ORM 改动后页面自动对齐
    columns: Dict[str, Dict[str, Any]] = {}
    actions: List[Dict[str, Any]] = []

    # ---- 由子类类属性派生，无需手写 ----
    @classmethod
    def table_name(cls) -> str:
        return cls.orm_model._meta.db_table

    @classmethod
    def ordered_columns(cls) -> List[str]:
        """按 columns 配置顺序返回列名（未配置的列不显示）"""
        return list(cls.columns.keys())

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
    def column_meta(cls) -> List[Dict[str, Any]]:
        """从 ORM 模型读列类型 + description 作为 title（无 description 回退 source_field 英文列名）"""
        field_map = cls._orm_field_by_db_col()
        result = []
        for col_name, conf in cls.columns.items():
            field = field_map.get(col_name)
            ftype = field.__class__.__name__ if field else "unknown"
            orm_desc = getattr(field, "description", None) if field else None
            result.append({
                "name": col_name,
                "type": ftype,
                "title": orm_desc or col_name,
                "width": conf.get("width"),
            })
        return result


# ============================================================================
# 各表的 Admin 子类
# ============================================================================

class SupplyAdmin(TableBaseAdmin):
    """t_supply 供应单"""
    orm_model = TSupply
    columns = {
        "SupplyNo":    {"width": 180},
        "MaterialNo":  {"width": 180},
        "ItemNo":      {"width": 80},
        "Status":     {"width": 80},
        "Avail_Qty":   {"width": 90},
        "Create_Date": {"width": 180},
        "ApiEx_Info":  {"width": 200},
    }
    actions = [
        {
            "id": "query_supply_push_failed",
            "label": "查询推送失败的记录",
            "kind": "query",
            "description": f"筛选 ApiEx_Info 含 [{StaticString.RELEASE_FAILED.value}] 的记录，按 ApiEx_Info 倒序",
            "params": [],
            "preview_limit": 500,
            "build": lambda p: (
                "SELECT SupplyNo, MaterialNo, ItemNo, Status, Avail_Qty, "
                "Create_Date, ApiEx_Info "
                "FROM t_supply "
                "WHERE ApiEx_Info LIKE %s "
                "ORDER BY ApiEx_Info DESC LIMIT 500",
                [f"%{StaticString.RELEASE_FAILED.value}%"],
            ),
        },
        {
            "id": "query_supply_today",
            "label": "今日推送",
            "kind": "query",
            "description": "筛选 ApiEx_Info 以今日日期(yyyy-mm-dd)开头的记录",
            "params": [],
            "preview_limit": 500,
            "build": lambda p: (
                "SELECT SupplyNo, MaterialNo, ItemNo, Status, Avail_Qty, "
                "Create_Date, ApiEx_Info "
                "FROM t_supply "
                "WHERE ApiEx_Info LIKE %s "
                "ORDER BY ApiEx_Info DESC LIMIT 500",
                [f"{date.today().isoformat()}%"],
            ),
        },
        {
            "id": "batch_reset_failed_supply",
            "label": "还原状态（推送失败→CRE）",
            "kind": "batch_update",
            "description": f"把 ApiEx_Info 含 [{StaticString.RELEASE_FAILED.value}] 的行的 Status 重置为 {OrderStatusEnum.CRE.value}",
            "params": [],
            "preview_limit": 500,
            "build": lambda p: (
                "SELECT SupplyNo, MaterialNo, ItemNo, Status, ApiEx_Info "
                "FROM t_supply "
                "WHERE ApiEx_Info LIKE %s "
                "ORDER BY ApiEx_Info DESC LIMIT 500",
                [f"%{StaticString.RELEASE_FAILED.value}%"],
            ),
            "apply_sql": (
                "UPDATE t_supply SET Status = %s, Sys_Date = NOW() "
                "WHERE ApiEx_Info LIKE %s"
            ),
            "apply_values": [OrderStatusEnum.CRE.value, f"%{StaticString.RELEASE_FAILED.value}%"],
        },
    ]


class DemandAdmin(TableBaseAdmin):
    """t_demand 需求单（暂无预设动作，仅浏览）"""
    orm_model = TDemand
    columns = {
        "DemandNo":   {"width": 140},
        "MaterialNo": {"width": 140},
        "Demand_Qty": {"width": 90},
        "Create_Date": {"width": 140},
    }
    actions = []


# ============================================================================
# 注册表：表名 -> Admin 类。新增可管理表只改这里
# ============================================================================
_TABLE_REGISTRY: Dict[str, Type[TableBaseAdmin]] = {
    SupplyAdmin.table_name(): SupplyAdmin,
    DemandAdmin.table_name(): DemandAdmin,
}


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

_MAX_APPLY_ROWS = 1000                      # 回传 pk 集合的写入上限（> 预览 LIMIT 500，防滥用）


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
    for spec in action["params"]:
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


# ============================================================================
# 表名白名单：仅允许字母、数字、下划线、点
# ============================================================================
_IDENT_RE = re.compile(r"^[A-Za-z0-9_.$]+$")


def _check_ident(name: str, field_label: str):
    if not name or not _IDENT_RE.match(name):
        raise HTTPException(status_code=400, detail=f"非法{field_label}：{name}")


# ============================================================================
# 接口
# ============================================================================

def _require_om_auth(request: Request):
    """OM session token 鉴权（X-Om-Token），与 monitor/routers.py 的 om 敏感端点对齐。

    - 未配置 ADMIN_PASSWORD：全局禁用（403 auth_not_enabled），不暴露任何数据
    - token 无效/缺失/过期：401，前端 om-auth.js 会清 token 并弹出登录遮罩
    延迟导入 monitor.routers，避免模块顶层拉起其庞大的导入链。
    """
    from apps.common.monitor.routers import _get_admin_password, _om_verify_token
    if not _get_admin_password():
        raise HTTPException(status_code=403, detail="auth_not_enabled：未配置 ADMIN_PASSWORD，主账套数据管理已禁用")
    if not _om_verify_token(request):
        raise HTTPException(status_code=401, detail="unauthorized")


@router.get("/actions")
async def list_actions(request: Request):
    """返回全部已注册动作清单（剥掉 SQL，前端按 table 字段归组渲染）"""
    _require_om_auth(request)
    result = []
    for table_name, admin_cls in _TABLE_REGISTRY.items():
        for a in admin_cls.actions:
            result.append({
                "id": a["id"],
                "label": a["label"],
                "kind": a["kind"],
                "table": table_name,
                "description": a.get("description", ""),
                "params": a["params"],
            })
    return {"main_db": MYAPS_MAIN_DB, "actions": result}


@router.get("/tables")
async def list_tables(request: Request):
    """返回左栏可见表（注册表派生）"""
    _require_om_auth(request)
    return {"tables": list(_TABLE_REGISTRY.keys())}


@router.get("/tables/{table_name}/rows")
async def get_table_rows(table_name: str, request: Request, page: int = 1, page_size: int = 1000):
    """表浏览：按 Admin 类配置的列返回分页行数据（只读，仅限注册表内的表）"""
    _require_om_auth(request)
    _check_ident(table_name, "表名")
    admin_cls = _get_admin(table_name)
    page_size = min(max(page_size, 1), 2000)
    page = max(page, 1)
    offset = (page - 1) * page_size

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

            total = await _get_table_count(cur, table_name)

            await cur.execute(
                f"SELECT {col_list_sql} FROM `{table_name}` LIMIT %s OFFSET %s",
                (page_size, offset),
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
        }
    finally:
        conn.close()


@router.post("/actions/{action_id}/run")
async def run_action(action_id: str, body: RunRequest, request: Request):
    _require_om_auth(request)
    # 在所有已注册 Admin 类中找这个动作
    target_action: Optional[Dict[str, Any]] = None
    target_admin: Optional[Type[TableBaseAdmin]] = None
    for _table_name, admin_cls in _TABLE_REGISTRY.items():
        for a in admin_cls.actions:
            if a["id"] == action_id:
                target_action = a
                target_admin = admin_cls
                break
        if target_action:
            break

    if not target_action or not target_admin:
        raise HTTPException(status_code=400, detail=f"未知动作：{action_id}")

    params = _validate_params(target_action, body.params)
    sql, args = target_action["build"](params)

    # 从 admin 类派生列元信息（title/width/type），动作结果也走同一套
    admin_col_meta = {c["name"]: c for c in target_admin.column_meta()}

    conn = await _get_conn()
    try:
        if target_action["kind"] == "query":
            async with conn.cursor() as cur:
                await cur.execute(sql, args)
                col_names = [d[0] for d in cur.description]
                rows = [dict(zip(col_names, row)) for row in await cur.fetchall()]
            await conn.rollback()
            # 把 cur.description 的纯列名，升级为 admin_col_meta 带 title/width 的结构
            columns = [admin_col_meta.get(c, {"name": c, "title": c, "type": "unknown"}) for c in col_names]
            return {"kind": "query", "columns": columns, "rows": rows, "total": len(rows)}

        # batch_update：联合键全用。键条件由框架统一追加到 apply_sql 末尾，动作配置
        # 只写 SET 部分 + 业务过滤条件，唯一性由完整业务键保证，动作作者不会漏列
        try:
            keys = list(target_admin.business_keys())
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"表 {target_admin.table_name()} 无法确定业务键：{e}")
        key_clause = " AND ".join(f"`{k}` = %s" for k in keys)
        base_sql = target_action["apply_sql"].rstrip().rstrip(";")
        sep = " AND " if " WHERE " in base_sql.upper() else " WHERE "
        apply_sql = f"{base_sql}{sep}{key_clause}"
        # apply_values 是动作配置里写死的固定值列表（如 ["CRE", "%🚫%"]），apply 时末尾按键顺序追加键值
        apply_values = list(target_action.get("apply_values", []))

        def _extract_keys(row: Dict[str, Any]) -> Dict[str, Any]:
            return {k: row[k] for k in keys}

        if body.confirm and body.keys:
            # 两段式写入：候选集直接采用前端回传的预览键值集合，不再重新执行 dry-run SELECT，
            # 保证「预览 = 写入」，避免确认期间数据变化导致写入范围漂移
            key_values = list(body.keys)[:_MAX_APPLY_ROWS]
            bad = [kv for kv in key_values if not isinstance(kv, dict) or any(k not in kv for k in keys)]
            if bad:
                raise HTTPException(
                    status_code=400,
                    detail=f"回传的 keys 格式非法：每项需为包含全部业务键 {keys} 的对象，非法示例：{bad[0]}",
                )
        else:
            async with conn.cursor() as cur:
                await cur.execute(sql, args)
                col_desc = [d[0] for d in cur.description]
                candidates = [dict(zip(col_desc, row)) for row in await cur.fetchall()]
                columns = [admin_col_meta.get(c, {"name": c, "title": c, "type": "unknown"}) for c in col_desc]

            missing = [k for k in keys if k not in col_desc]
            if missing:
                raise HTTPException(
                    status_code=400,
                    detail=f"动作 SELECT 未包含业务键列 {missing}，无法定位行；SELECT 需覆盖全部业务键 {keys}",
                )

            if not body.confirm:
                await conn.rollback()
                return {
                    "kind": "batch_update",
                    "confirmed": False,
                    "columns": columns,
                    "rows": candidates,
                    "will_affect": len(candidates),
                    "preview_limit": target_action.get("preview_limit"),
                    "candidate_keys": [_extract_keys(row) for row in candidates],
                    "message": f"将影响 {len(candidates)} 行，确认后才真正写库",
                }
            # confirm=true 且未回传键值集合：按原逻辑用本次 SELECT 的候选行
            key_values = [_extract_keys(row) for row in candidates]

        success = 0
        failed: List[Dict[str, Any]] = []
        async with conn.cursor() as cur:
            for kv in key_values:
                try:
                    await cur.execute(apply_sql, (*apply_values, *[kv[k] for k in keys]))
                    if cur.rowcount == 1:
                        success += 1
                    else:
                        failed.append({**kv, "reason": f"rowcount={cur.rowcount}（可能已被并发修改）"})
                except Exception as e:
                    failed.append({**kv, "reason": str(e)})
        await conn.commit()
        # 审计日志：用便捷方法拼完整上下文（统一日志不支持关键字参数，会静默丢弃）
        logger.success(
            "主账套批量动作",
            f"{action_id}@{target_admin.table_name()}",
            f"成功 {success} 行，失败 {len(failed)} 行，固定值 {apply_values}",
        )
        return {
            "kind": "batch_update",
            "confirmed": True,
            "success": success,
            "failed": failed,
            "message": f"成功 {success} 行，失败 {len(failed)} 行",
        }
    except HTTPException:
        await conn.rollback()
        raise
    except Exception as e:
        await conn.rollback()
        logger.exception("主账套动作执行失败 %s@%s：%s", action_id, target_admin.table_name(), e)
        raise HTTPException(status_code=500, detail=f"执行失败：{e}")
    finally:
        conn.close()
