"""
依赖失效传播引擎

下游缓冲表中 relation_pass / synced / sync_error 记录引用的上游键"消失"（物理删除或
被标 removing）时，降级为 pending 重新校验，把跨表依赖断裂显性化。

判定采用反连接（anti-join）：不依赖任何"删除动作"的痕迹，天然覆盖先删后插的覆盖导入
（键不变不触发、键消失/键变更触发）、手工/批量删除、clear、mark_missing（removing）、
编辑改业务键、sync 物理删等全部写路径，且幂等（重复触发 UPDATE 0 行）。
调用点：/validate、/validate_all、/sync、/sync_all 路由入口。

两类依赖边：
- fk 边：自动从各表 foreign_keys 反向构建（无需新配置），含单约束与复合 conditions
- 结构边：声明式 removal_dependents（E 类物料 ← t_mat_wc.materialno / t_mat_wc_bom.productno）
"""

from typing import Dict, List, Optional, Set

from apps.data_opt.mds._base import get_field_map, StagingStatus
from globalobjects import logger as log_config, globalconst as gc

logger = log_config.get_logger(__name__)

# 降级 UPDATE 分批大小，避免单条语句参数超过 asyncpg 32767 上限
_PROPAGATE_UPDATE_BATCH_SIZE = 1000

# 参与降级判定的下游状态：曾经有效或已推送的记录才可能因依赖失效而失效；
# compliance_error/relation_error/pending 不动（错误态与依赖失效无关，pending 本就会重校）
_DEGRADABLE_STATUSES = (
    StagingStatus.RELATION_PASS.value,
    StagingStatus.SYNCED.value,
    StagingStatus.SYNC_ERROR.value,
)


def _build_dependency_edges() -> List[dict]:
    """构建依赖边列表

    边结构：
        down_key:    下游表键（引用方）
        up_key:      上游表键（被引用方）
        pairs:       [(下游字段名, 上游字段名)]，复合边多条
        down_filter: 下游额外过滤条件（如 E 类物料的 {"type": gc.EfEnum.E.value}）

    fk 边：遍历各表 foreign_keys 反向构建（下游表 = 声明处，上游表 = fk.model）。
    结构边：读取各表 removal_dependents 声明（上游表 = 声明处，下游表 = table 指向）。
    """
    from apps.data_opt.mds.staging_cleaner import STAGING_TABLE_CONFIG, ensure_config_initialized

    ensure_config_initialized()
    edges: List[dict] = []

    # fk 边：下游表声明的 foreign_keys 反向指向被依赖表
    for down_key, cfg in STAGING_TABLE_CONFIG.items():
        down_model = cfg.get("model")
        if not down_model:
            continue
        for fk in cfg.get("foreign_keys") or []:
            up_model = fk.get("model")
            if not up_model:
                continue
            conditions = fk.get("conditions")
            if conditions:
                pairs = [(cond["local"], cond["foreign"]) for cond in conditions]
            else:
                value_field = fk.get("value_field") or fk.get("field")
                pairs = [(fk["field"], value_field)]
            edges.append({
                "down_key": down_key,
                "up_key": up_model._meta.db_table.replace("_staging", ""),
                "down_model": down_model,
                "up_model": up_model,
                "pairs": pairs,
                "down_filter": None,
            })

    # 结构边：上游表声明的 removal_dependents（如 E 类物料 ← 工艺路线/BOM）
    # field=上游表判定字段（被删后判定消失），downstream_field=下游匹配字段（可与 field 不同名，
    # 如 t_mat_wc_bom.productno 对应 t_material.materialno）
    for up_key, cfg in STAGING_TABLE_CONFIG.items():
        for dep in cfg.get("removal_dependents") or []:
            down_key = dep.get("table")
            down_cfg = STAGING_TABLE_CONFIG.get(down_key) or {}
            down_model = down_cfg.get("model")
            if not down_model or down_key == up_key:
                continue
            down_field = dep.get("downstream_field") or dep["field"]
            edges.append({
                "down_key": down_key,
                "up_key": up_key,
                "down_model": down_model,
                "up_model": cfg.get("model"),
                "pairs": [(down_field, dep["field"])],
                "down_filter": dep.get("filter"),
            })

    return edges


async def propagate_dependency_removal(table_keys: Optional[Set[str]] = None) -> Dict[str, int]:
    """检查依赖失效并降级（幂等）

    对每条依赖边执行反连接：下游表中 relation_pass/synced/sync_error 且引用字段全部
    非 NULL 的记录，若其引用的上游键在上游表中已不存在（排除 removing），降级为
    pending 并清空 _error_msg（错误明细由 process_staging 批处理前的兜底逻辑统一清理）。

    Args:
        table_keys: 只处理与这些表相关的边（作为上游或下游）；None = 全部边

    Returns:
        {下游表键: 降级记录数}，仅含实际降级的表
    """
    from core.settings import THIS_DB_NAME
    from core.database import get_db_connection_safely

    edges = _build_dependency_edges()
    if table_keys is not None:
        edges = [e for e in edges if e["down_key"] in table_keys or e["up_key"] in table_keys]
    if not edges:
        return {}

    conn = await get_db_connection_safely(THIS_DB_NAME)
    degraded: Dict[str, int] = {}

    for edge in edges:
        down_map = get_field_map(edge["down_model"])
        up_map = get_field_map(edge["up_model"])
        down_table = edge["down_model"]._meta.db_table
        up_table = edge["up_model"]._meta.db_table

        # 引用字段全部非 NULL 才参与判定（NULL 不构成引用，防 NOT EXISTS 误降级）
        not_null = " AND ".join(
            f'd."{down_map.get(local, local)}" IS NOT NULL' for local, _ in edge["pairs"]
        )
        join_cond = " AND ".join(
            f'u."{up_map.get(foreign, foreign)}" = d."{down_map.get(local, local)}"'
            for local, foreign in edge["pairs"]
        )

        # 反连接：$1 可降级状态列表，$2 removing；down_filter 参数从 $3 起
        params: List = [list(_DEGRADABLE_STATUSES), StagingStatus.REMOVING.value]
        filter_clauses = []
        for field_name, expected in (edge.get("down_filter") or {}).items():
            params.append(expected)
            filter_clauses.append(f'd."{down_map.get(field_name, field_name)}" = ${len(params)}')
        extra_sql = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""

        select_query = (
            f'SELECT d."_staging_id" FROM "{down_table}" d '
            f'WHERE d."_status" = ANY($1::text[]) {extra_sql} '
            f'AND {not_null} AND NOT EXISTS ('
            f'SELECT 1 FROM "{up_table}" u '
            f'WHERE {join_cond} AND u."_status" <> $2)'
        )
        result = await conn.execute_query(select_query, params)
        candidate_ids = [row["_staging_id"] for row in (result[1] or [])]
        if not candidate_ids:
            continue

        total = 0
        for start in range(0, len(candidate_ids), _PROPAGATE_UPDATE_BATCH_SIZE):
            chunk = candidate_ids[start:start + _PROPAGATE_UPDATE_BATCH_SIZE]
            update_query = (
                f'UPDATE "{down_table}" SET "_status" = $1, "_error_msg" = NULL '
                f'WHERE "_staging_id" = ANY($2::int[]) AND "_status" = ANY($3::text[])'
            )
            upd = await conn.execute_query(
                update_query,
                (StagingStatus.PENDING.value, chunk, list(_DEGRADABLE_STATUSES)),
            )
            total += upd[0] or 0

        degraded[edge["down_key"]] = degraded.get(edge["down_key"], 0) + total
        logger.info(
            f"[依赖失效传播] {edge['down_key']} <- {edge['up_key']}: "
            f"{len(candidate_ids)} 条候选，降级 {total} 条为 pending"
        )

    return degraded
