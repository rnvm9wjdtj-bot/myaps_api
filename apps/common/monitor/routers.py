"""
监控模块路由

提供监控相关的 API 端点
"""

import time
import hmac
import json
import re
import asyncio
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, WebSocket, Request, Query, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from typing import Dict, Any, List, Optional
from tortoise import Tortoise
from .service import monitor_service
from .log_stream_service import log_stream_service
from .storage import (
    request_storage,
    outbound_request_storage,
    system_log_storage,
    exclude_hidden_inbound_paths,
)
from .models import APIRequest, OutboundAPIRequest, SystemLog
from .collectors.db_server_metrics_collector import (
    get_latest_status,
    list_latest_digests,
    list_latest_bruteforce,
    get_status_history,
    status_to_dict,
    filter_recent_slow,
)
from core.settings import TIMEZONE_OFFSET, SQLITE_FILE, SQLITE_DB_PATH
from apps.common.utils.redis_pool_manager import get_redis_client
from globalobjects import logger as log_config

logger = log_config.get_logger(__name__)


# ========== 操作审计 ==========

# 入库前清洗 HTML 危险字符的字符集（路由无 summary 时 label 回退裸 path，
# path 含路径参数可被调用者注入，如 actions/{action_id}/run）
_AUDIT_SANITIZE_RE = re.compile(r'[<>"\'`]')


def _audit_write_sync(actor: str, method: str, path: str, status: int, ip: str, detail: str, label: str):
    import sqlite3
    # datetime/timezone/timedelta 已在模块顶部导入
    # 对合并结果统一清洗：label 多由调用方拼入用户可控的路径参数/表单值（如
    # db-admin run_action 的 action_id、config-files 的 filename），与 fallback path 同等对待
    display = _AUDIT_SANITIZE_RE.sub("", label or path)[:512]
    # actor 来自 t_user 用户名/请求体，同样按可注入数据对待（与 display 同口径清洗）
    actor = _AUDIT_SANITIZE_RE.sub("", actor)[:100]
    # 按 TIMEZONE_OFFSET 存本地时间（与面板展示对齐，避免 SQLite CURRENT_TIMESTAMP 存 UTC）
    ts_local = (datetime.now(timezone.utc) + timedelta(minutes=TIMEZONE_OFFSET)).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(str(SQLITE_DB_PATH), timeout=1.0)
    try:
        conn.execute(
            "INSERT INTO monitor_audit_log (ts, actor, method, path, status, ip, detail) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts_local, actor, method, display, status, ip[:64], detail[:1000]),
        )
        conn.commit()
    finally:
        conn.close()


async def audit_write(actor: str, method: str, path: str, status: int, ip: str = "", detail: str = "", label: str = ""):
    """写操作审计：落 SQLite monitor_audit_log 表。失败静默（审计不能影响业务）。
    label 由调用方从路由 summary 传入；为空则回退到清洗后的裸路径。
    sqlite 写走线程池：同一库文件还有 logger handler/快照采集并发写，
    直接同步调用在锁竞争时会阻塞事件循环最长一个 busy-timeout。
    """
    try:
        await asyncio.to_thread(_audit_write_sync, actor, method, path, status, ip, detail, label)
    except Exception as e:
        try:
            logger.warning(f"审计写入失败: {e}")
        except Exception:
            pass

# 导入定时任务模块，确保它们被注册
from . import tasks
from .schemas import (
    ResourceMetrics,
    DBMetrics,
    SchedulerMetrics,
    HealthStatus,
    MonitorOverview,
    EventMetrics,
)

# ============================================================
# db-admin 体系全局鉴权（X-DbAdmin-Token）
# ============================================================
# 放行清单：这些路径不需要 db-admin token（OM 登录入口、健康探针、日常低危写操作）
_DBADMIN_AUTH_EXEMPT_PATHS = {
    "/monitor/api/om/auth/status",
    "/monitor/api/om/auth/challenge",
    "/monitor/api/om/auth/login",
    "/monitor/api/db-admin/auth/login",   # db-admin 登录入口本身
    "/monitor/api/health",                # 运维探针 / LB 健康检查
    # 日常低危写操作：监控面板常用，匿名放行（不涉及业务数据/部署/配置）
    "/monitor/api/alerts/clear",          # 清除告警铃铛
    "/monitor/api/events/flush",          # 清空 Redis 事件队列
    "/monitor/api/events/reset-stats",    # 重置事件统计
    "/monitor/api/http/reset",            # 清除 HTTP 监控数据
    "/monitor/api/outbound-http/reset",   # 清除对外 HTTP 监控数据
    "/monitor/api/dead-letter/clear",     # 清空死信队列
}

# 前缀放行（路径参数场景，如 /health/database/demo16）
_DBADMIN_AUTH_EXEMPT_PREFIXES = {
    "/monitor/api/health/database",
}

# OM 高危写操作路径（只认 X-Om-Token，拒绝 X-DbAdmin-Token，隔离 t_user 账号）
# 涉及部署/重启/改 .env 等高危操作，与 OM 运维页的 ADMIN_PASSWORD 绑定
_OM_HIGH_RISK_PREFIXES = (
    "/monitor/api/deploy/",       # /deploy/bundle /deploy/docker /deploy/docker/tar
    "/monitor/api/restart",       # 服务重启
    "/monitor/api/config-files",  # 保存 .env / project.json / client.py
)


async def _dbadmin_auth_dependency(request: Request):
    """全局依赖：/monitor/api/* 写操作（POST/PUT/DELETE）双钥匙分区鉴权：
    - X-Om-Token（ADMIN_PASSWORD 体系）：全部写路径有效（om.html 运维入口）
    - X-DbAdmin-Token（peg_main.t_user 体系）：仅非高危写路径有效；
      deploy/restart/config-files 只认 OM，隔离 t_user 账号（_OM_HIGH_RISK_PREFIXES）
    只读 GET 放行匿名（监控面板常开展示），高危 GET 路由内另有 _om_verify_token 兜底。
    登录入口与运维探针见 _DBADMIN_AUTH_EXEMPT_PATHS / PREFIXES。

    WebSocket（/ws）与 SSE（/live-logs/stream）是只读推送通道，匿名可达：
    - websocket 路由不经过 HTTP 全局依赖（FastAPI 机制如此），且推送内容仅为日志/指标；
    - SSE 是 GET，按上面只读放行口径同样匿名。
    这是已知决策，不是遗漏；若后续要收紧，token 需走 query 参数（WS/SSE 无法设自定义头）。

    审计：写操作（POST/PUT/DELETE）无论放行/拒绝/401，全部落 monitor_audit_log。
    注意作用范围是本 router（routers.py）的路由；db-admin router 独立挂载不经本依赖，
    由其路由内 _require_dbadmin_auth（401 审计）+ run_action 确认写审计自行覆盖。
    """
    path = request.url.path

    # 只读 GET 放行匿名（监控面板常开展示；deploy/current、config-files 等敏感 GET 路由内另有 _om_verify_token 兜底）
    if request.method == "GET":
        return

    # ---- 以下为写操作（POST/PUT/DELETE），进入审计流程 ----
    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "")
    )
    # 从 FastAPI 路由对象取 summary（单一数据源，避免硬编码映射表）
    route = request.scope.get("route")
    route_label = getattr(route, "summary", "") or ""

    # 豁免清单（登录入口/健康探针/低危写操作）：低危写也记一笔匿名放行审计；
    # 登录类接口由登录逻辑自行记（带用户名/成败，见 dbadmin_login/om_auth_login），此处不重复
    if path in _DBADMIN_AUTH_EXEMPT_PATHS or any(path.startswith(p) for p in _DBADMIN_AUTH_EXEMPT_PREFIXES):
        if "/auth/" not in path:
            await audit_write("anonymous", request.method, path, 200, client_ip, "exempt", label=route_label)
        return

    is_om_high_risk = any(path.startswith(p) for p in _OM_HIGH_RISK_PREFIXES)

    # 1) OM token（ADMIN_PASSWORD HMAC 体系）— 任意写路径都有效
    om_token = request.headers.get("X-Om-Token", "")
    if om_token and _om_verify_token(request):
        await audit_write("om", request.method, path, 200, client_ip, "om_token", label=route_label)
        return   # OM token 有效，放行（含高危路径）

    # 2) db-admin token（peg_main.t_user 账号体系）— 高危路径拒绝
    if not is_om_high_risk:
        dbadmin_token = request.headers.get("X-DbAdmin-Token", "")
        if dbadmin_token:
            try:
                from apps.common.monitor.db_admin_actions import _dbadmin_validate
                actor = await _dbadmin_validate(dbadmin_token)
                if actor is not None:
                    await audit_write(actor, request.method, path, 200, client_ip, "dbadmin_token", label=route_label)
                    return   # db-admin token 有效，放行（仅限非高危路径）
            except Exception:
                pass

    # 拒绝：401 也记一笔（便于追踪未授权尝试）
    await audit_write("anonymous", request.method, path, 401, client_ip, "unauthorized", label=route_label)
    raise HTTPException(status_code=401, detail="unauthorized")


router = APIRouter(prefix="/monitor/api", tags=["monitor"], dependencies=[Depends(_dbadmin_auth_dependency)])


@router.get("/audit/logs",
    tags=["监控 - 审计"],
    summary="操作审计日志查询")
async def get_audit_logs(
    request: Request,
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(100, ge=1, le=500, description="每页条数"),
    actor: str = Query("", description="按用户名过滤（模糊）"),
    status: int = Query(0, description="按状态码过滤（0=全部）"),
):
    """操作审计日志查询：按时间倒序，分页返回。
    审计含用户名/IP/操作轨迹（敏感信息），不走 GET 匿名放行口径，路由内要求
    有效 db-admin 或 OM token（防侦察）。
    """
    # 路由级收紧：两种 token 任一有效即可读
    ok = False
    dbadmin_token = request.headers.get("X-DbAdmin-Token", "")
    if dbadmin_token:
        try:
            from apps.common.monitor.db_admin_actions import _dbadmin_validate
            ok = await _dbadmin_validate(dbadmin_token) is not None
        except Exception:
            ok = False
    if not ok and not _om_verify_token(request):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        import sqlite3
        conn = sqlite3.connect(str(SQLITE_DB_PATH), timeout=5.0)
        conn.row_factory = sqlite3.Row
        where, params = "WHERE 1=1", []
        if actor:
            # 转义 LIKE 通配符，避免用户输入的 %/_ 扩大匹配面（配合 ESCAPE \）
            safe = actor.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where += " AND actor LIKE ? ESCAPE '\\'"
            params.append(f"%{safe}%")
        if status:
            where += " AND status = ?"
            params.append(status)

        total = conn.execute(f"SELECT COUNT(*) FROM monitor_audit_log {where}", params).fetchone()[0]
        offset = (page - 1) * page_size
        rows = conn.execute(
            f"SELECT ts, actor, method, path, status, ip, detail FROM monitor_audit_log {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall()
        conn.close()
        return {"success": True, "total": total, "page": page, "page_size": page_size,
                "rows": [dict(r) for r in rows]}
    except Exception as e:
        return {"success": False, "error": str(e), "rows": [], "total": 0}


@router.get("/health", response_model=HealthStatus,
    tags=["监控 - 健康"],
    summary="系统健康检查")
async def health_check():
    """
    健康检查端点

    返回系统整体健康状态和各组件检查详情
    """
    return await monitor_service.get_health_status()


@router.get("/health/database",
    tags=["监控 - 健康"],
    summary="数据库连接健康检查")
async def check_database_health() -> Dict[str, Any]:
    """
    检查所有数据库连接状态
    
    Returns:
        {
            "status": "healthy" | "degraded" | "unhealthy",
            "connections": {...},
            "tortoise_initialized": bool
        }
    """
    result = {
        "status": "healthy",
        "connections": {},
        "tortoise_initialized": Tortoise._inited
    }
    
    if not Tortoise._inited:
        result["status"] = "unhealthy"
        result["error"] = "Tortoise ORM 未初始化"
        return result
    
    unhealthy_count = 0
    for db_name in Tortoise._connections.keys():
        try:
            conn = Tortoise.get_connection(db_name)
            start_time = time.time()
            
            await conn.execute_query("SELECT 1")
            
            response_time_ms = (time.time() - start_time) * 1000
            
            result["connections"][db_name] = {
                "status": "healthy",
                "response_time_ms": round(response_time_ms, 2),
                "error": None
            }
            
        except Exception as e:
            unhealthy_count += 1
            result["connections"][db_name] = {
                "status": "unhealthy",
                "response_time_ms": None,
                "error": str(e)
            }
    
    total = len(result["connections"])
    if total == 0:
        result["status"] = "unhealthy"
        result["error"] = "无可用连接"
    elif unhealthy_count == total:
        result["status"] = "unhealthy"
    elif unhealthy_count > 0:
        result["status"] = "degraded"
    
    return result


@router.get("/health/database/{db_name}",
    tags=["监控 - 健康"],
    summary="指定账套数据库健康检查")
async def check_specific_database(db_name: str) -> Dict[str, Any]:
    """检查指定数据库连接状态"""
    if not Tortoise._inited:
        raise HTTPException(status_code=503, detail="数据库服务初始化中")
    
    try:
        conn = Tortoise.get_connection(db_name)
        start_time = time.time()
        
        await conn.execute_query("SELECT 1")
        
        response_time_ms = (time.time() - start_time) * 1000
        
        return {
            "db_name": db_name,
            "status": "healthy",
            "response_time_ms": round(response_time_ms, 2)
        }
        
    except KeyError:
        raise HTTPException(status_code=404, detail=f"连接 '{db_name}' 不存在")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"数据库连接失败: {e}")


@router.get("/resource", response_model=ResourceMetrics,
    tags=["监控 - 资源"],
    summary="资源使用指标（CPU/内存/磁盘）")
async def get_resource_metrics():
    """
    获取资源使用指标

    返回 CPU、内存、线程等系统资源使用情况
    """
    return monitor_service.get_resource_metrics()


@router.get("/database",
    tags=["监控 - 数据库"],
    summary="数据库概览")
async def get_database_metrics():
    """
    获取数据库监控指标

    返回数据库连接状态和连接池信息
    """
    return await monitor_service.get_database_metrics()


@router.get("/scheduler", response_model=SchedulerMetrics,
    tags=["监控 - 定时任务"],
    summary="定时任务指标")
async def get_scheduler_metrics():
    """
    获取定时任务监控指标

    返回调度器状态和任务列表
    """
    return monitor_service.get_scheduler_metrics()


@router.post("/scheduler/jobs/{job_id}/trigger",
    tags=["监控 - 定时任务"],
    summary="手动触发定时任务")
async def trigger_scheduler_job(job_id: str, request: Request):
    """
    手动立即触发指定定时任务（仅把任务插入执行队列，接口立即返回 202，不等任务真正执行完）。

    守卫顺序：
    1. job_id 路径参数白名单校验（防注入）
    2. job 存在
    3. 该任务注册时 allow_manual_trigger=True
    4. 鉴权：由全局依赖 _dbadmin_auth_dependency 保证（POST 无有效 X-DbAdmin-Token
       到不了路由）；早期路由内的 OM 明文密码/X-Om-Token 兜底在全局依赖下已是
       死代码，已移除
    5. 防重复排队：任务已到点但尚未被调度器取走（next_run_time <= now）返回 409 ；
       真正的重入保护由 job 的 max_instances=1 兜底
    """
    # 1) 路径参数白名单（job_id 形如 apps_common_monitor_tasks_xxx / project_files.WXZJJX.client_xxx，含模块路径点号）
    if not re.match(r"^[A-Za-z0-9_.\-]+$", job_id):
        return JSONResponse(status_code=400, content={"success": False, "error": "invalid_job_id"})

    from apps.data_opt.utils.scheduler import scheduler_manager

    # 2) job 存在
    if not scheduler_manager.scheduler:
        return JSONResponse(status_code=503, content={"success": False, "error": "scheduler_not_running"})
    job = scheduler_manager.scheduler.get_job(job_id)
    if job is None:
        return JSONResponse(status_code=404, content={"success": False, "error": "job_not_found"})

    # 3) 允许手动触发
    if not scheduler_manager._job_allow_manual.get(job_id, True):
        return JSONResponse(status_code=403, content={"success": False, "error": "manual_trigger_not_allowed"})

    # 4) 鉴权已由全局依赖完成（含每小时吊销回查），审计用用户名从 session 反查
    dbadmin_user = "?"
    try:
        from apps.common.monitor.db_admin_actions import _DBADMIN_SESSIONS
        sess = _DBADMIN_SESSIONS.get(request.headers.get("X-DbAdmin-Token", ""))
        if sess:
            dbadmin_user = sess["user"]
    except Exception:
        pass

    # 5) 防重复排队：next_run_time <= now 说明任务已到点（或被上次手动触发置为当前时刻），
    #    但尚未被调度器取走；此窗口内连续点击/并发请求一律拒绝，避免同一 job 重复入队。
    #    注意：任务执行期间 cron 会把 next_run_time 推进到下一个计划点（未来），
    #    故本判断无法识别"正在执行"；真正防重入依赖 job 的 max_instances=1（重复触发会被 APScheduler 跳过）。
    now_dt = datetime.now(timezone.utc)
    if job.next_run_time is not None and job.next_run_time <= now_dt:
        return JSONResponse(status_code=409, content={"success": False, "error": "job_already_queued"})

    # 触发：把 next_run_time 提前到当前时刻，APScheduler 下一个周期立即执行
    job.modify(next_run_time=now_dt)
    logger.warning("定时任务手动触发", job_id, f"db-admin 用户 {dbadmin_user} 触发，已加入执行队列")

    return JSONResponse(
        status_code=202,
        content={"success": True, "error": None, "message": "job_triggered", "job_id": job_id}
    )


@router.get("/overview",
    tags=["监控 - 概览"],
    summary="监控总览数据")
async def get_monitor_overview():
    """
    获取监控总览

    返回所有监控指标的汇总信息
    """
    return await monitor_service.get_overview()


@router.get("/alerts",
    tags=["监控 - 告警"],
    summary="告警铃铛列表")
async def get_alerts(limit: int = 10):
    """
    获取最近告警

    Args:
        limit: 返回告警数量限制

    Returns:
        告警列表
    """
    return {"alerts": monitor_service.get_recent_alerts(limit)}


@router.post("/alerts/clear",
    tags=["监控 - 告警"],
    summary="清除告警铃铛")
async def clear_alerts():
    """
    清空告警列表

    Returns:
        操作结果
    """
    monitor_service.clear_alerts()
    return {"message": "告警已清空"}


@router.get("/system-info",
    tags=["监控 - 系统"],
    summary="系统信息")
async def get_system_info():
    """
    获取系统信息

    返回操作系统、CPU、内存等基本信息
    """
    from .collectors import ResourceCollector
    collector = ResourceCollector()
    return collector.get_system_info()


@router.get("/network",
    tags=["监控 - 网络"],
    summary="网络接口状态")
async def get_network_metrics():
    """
    获取网络 I/O 指标

    返回各网络接口的发送/接收字节数、数据包数等累计指标
    """
    from .collectors import ResourceCollector
    collector = ResourceCollector()
    return collector.get_network_metrics()


@router.get("/network/bandwidth",
    tags=["监控 - 网络"],
    summary="网络带宽监控")
async def get_network_bandwidth():
    """
    获取实时网络带宽

    返回各网络接口的上传/下载带宽（字节/秒、数据包/秒）
    注：首次调用会返回"首次采样，等待下一次"，需要连续调用才能获取实际带宽值
    """
    from .collectors import ResourceCollector
    collector = ResourceCollector()
    return collector.get_network_bandwidth()


@router.get("/http",
    tags=["监控 - HTTP"],
    summary="入站 HTTP 请求概览")
async def get_http_metrics():
    """
    获取 接收请求指标

    返回 HTTP 请求统计、状态码分布、路径统计等信息
    """
    return await monitor_service.get_http_metrics()


@router.get("/http/slow",
    tags=["监控 - HTTP"],
    summary="慢查询列表")
async def get_slow_requests(limit: int = 10):
    """
    获取慢请求列表

    Args:
        limit: 返回数量限制

    Returns:
        慢请求列表
    """
    return {"slow_requests": await monitor_service.http_collector.get_slow_requests(limit)}


@router.get("/http/errors",
    tags=["监控 - HTTP"],
    summary="错误请求列表")
async def get_error_requests(limit: int = 10):
    """
    获取错误请求列表

    Args:
        limit: 返回数量限制

    Returns:
        错误请求列表
    """
    return {"error_requests": await monitor_service.http_collector.get_error_requests(limit)}


@router.post("/http/reset",
    tags=["监控 - HTTP"],
    summary="清除 HTTP 监控数据")
async def reset_http_stats():
    """
    重置 HTTP 统计

    Returns:
        操作结果
    """
    monitor_service.http_collector.reset_stats()
    return {"message": "HTTP 统计已重置"}


@router.get("/http/requests",
    tags=["监控 - HTTP"],
    summary="入站请求分页列表")
async def get_requests_by_date(date: str, limit: int = 1000):
    """
    按日期获取请求记录

    Args:
        date: 查询日期，格式：YYYY-MM-DD
        limit: 返回数量限制

    Returns:
        请求记录列表
    """
    requests = await monitor_service.http_collector.get_requests_by_date(date, limit)
    return {"requests": requests, "count": len(requests), "date": date}


@router.get("/http/requests/recent",
    tags=["监控 - HTTP"],
    summary="最近入站请求")
async def get_recent_http_requests(hours: int = 24, limit: int = 100, offset: int = 0, include_internal: bool = False):
    """接收请求：最近 N 小时明细（DB 分页；include_internal 控制是否包含内部请求；首屏短缓存）"""
    # 参数边界校验（路由层信任边界）：hours 最多 30 天、limit 最多 500，防止超大查询
    hours = max(1, min(hours, 720))
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    return await monitor_service.http_collector.get_recent_requests(hours, limit, offset, include_internal)


@router.get("/http/requests/{request_id}",
    tags=["监控 - HTTP"],
    summary="入站请求详情")
async def get_http_request_detail(request_id: int):
    """接收请求单条详情（懒加载：返回完整大字段 request_body / response_body / user_agent）"""
    from .models import APIRequest
    req = await APIRequest.filter(id=request_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")
    return {
        "id": req.id,
        "timestamp": req.timestamp.timestamp(),
        "method": req.method,
        "path": req.path,
        "query_params": req.query_params,
        "status_code": req.status_code,
        "duration": (req.response_time or 0) / 1000.0,
        "client_ip": req.client_ip,
        "user_agent": req.user_agent,
        "payload_size": req.payload_size,
        "response_size": req.response_size,
        "request_body": req.request_body,
        "response_body": req.response_body,
        "is_slow": req.is_slow,
        "is_error": req.is_error,
        "error_message": req.error_message,
        "is_internal": req.is_internal,
    }


@router.get("/http/slow/date",
    tags=["监控 - HTTP"],
    summary="按日期范围慢查询")
async def get_slow_requests_by_date(date: str, limit: int = 100):
    """
    按日期获取慢请求记录

    Args:
        date: 查询日期，格式：YYYY-MM-DD
        limit: 返回数量限制

    Returns:
        慢请求记录列表
    """
    slow_requests = await monitor_service.http_collector.get_slow_requests_by_date(date, limit)
    return {"slow_requests": slow_requests, "count": len(slow_requests), "date": date}


@router.get("/http/errors/date",
    tags=["监控 - HTTP"],
    summary="按日期范围错误请求")
async def get_error_requests_by_date(date: str, limit: int = 100):
    """
    按日期获取错误请求记录

    Args:
        date: 查询日期，格式：YYYY-MM-DD
        limit: 返回数量限制

    Returns:
        错误请求记录列表
    """
    error_requests = await monitor_service.http_collector.get_error_requests_by_date(date, limit)
    return {"error_requests": error_requests, "count": len(error_requests), "date": date}


# 对外 HTTP 请求端点
@router.get("/outbound-http",
    tags=["监控 - 出站 HTTP"],
    summary="出站 HTTP 概览")
async def get_outbound_http_metrics():
    """
    获取对外请求指标

    返回对外 HTTP 请求统计、状态码分布、URL 统计等信息
    """
    return await monitor_service.get_outbound_http_metrics()


@router.get("/outbound-http/requests",
    tags=["监控 - 出站 HTTP"],
    summary="出站请求分页列表")
async def get_outbound_requests_by_date(date: str, limit: int = 1000):
    """
    按日期获取对外请求记录

    Args:
        date: 查询日期，格式：YYYY-MM-DD
        limit: 返回数量限制

    Returns:
        对外请求记录列表
    """
    requests = await monitor_service.outbound_http_collector.get_requests_by_date(date, limit)
    return {"requests": requests, "count": len(requests), "date": date}


@router.get("/outbound-http/requests/recent",
    tags=["监控 - 出站 HTTP"],
    summary="最近出站请求")
async def get_recent_outbound_requests(hours: int = 24, limit: int = 100, offset: int = 0, include_internal: bool = False):
    """发送请求：最近 N 小时明细（DB 分页；include_internal 控制是否包含内部请求；首屏短缓存）"""
    # 参数边界校验（路由层信任边界）：hours 最多 30 天、limit 最多 500，防止超大查询
    hours = max(1, min(hours, 720))
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    return await monitor_service.outbound_http_collector.get_recent_requests(hours, limit, offset, include_internal)


@router.get("/outbound-http/requests/{request_id}",
    tags=["监控 - 出站 HTTP"],
    summary="出站请求详情")
async def get_outbound_http_request_detail(request_id: int):
    """发送请求单条详情（懒加载：返回完整大字段 headers / request_body / response_body）"""
    from .models import OutboundAPIRequest
    req = await OutboundAPIRequest.filter(id=request_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="Outbound request not found")
    return {
        "id": req.id,
        "timestamp": req.timestamp.timestamp(),
        "request_timestamp": req.request_timestamp.timestamp() if req.request_timestamp else None,
        "method": req.method,
        "url": req.url,
        "status_code": req.status_code,
        "duration": req.duration,
        "payload_size": req.payload_size,
        "response_size": req.response_size,
        "request_headers": req.request_headers,
        "request_body": req.request_body,
        "response_headers": req.response_headers,
        "response_body": req.response_body,
        "error_message": req.error_message,
        "module": req.module,
        "is_error": req.is_error,
        "is_slow": req.is_slow,
        "is_internal": req.is_internal,
    }


@router.get("/outbound-http/slow/date",
    tags=["监控 - 出站 HTTP"],
    summary="按日期范围出站慢查询")
async def get_outbound_slow_requests_by_date(date: str, limit: int = 100):
    """
    按日期获取对外慢请求记录

    Args:
        date: 查询日期，格式：YYYY-MM-DD
        limit: 返回数量限制

    Returns:
        对外慢请求记录列表
    """
    slow_requests = await monitor_service.outbound_http_collector.get_slow_requests_by_date(date, limit)
    return {"slow_requests": slow_requests, "count": len(slow_requests), "date": date}


@router.get("/outbound-http/errors/date",
    tags=["监控 - 出站 HTTP"],
    summary="按日期范围出站错误")
async def get_outbound_error_requests_by_date(date: str, limit: int = 100):
    """
    按日期获取对外错误请求记录

    Args:
        date: 查询日期，格式：YYYY-MM-DD
        limit: 返回数量限制

    Returns:
        对外错误请求记录列表
    """
    error_requests = await monitor_service.outbound_http_collector.get_error_requests_by_date(date, limit)
    return {"error_requests": error_requests, "count": len(error_requests), "date": date}


@router.get("/logs",
    tags=["监控 - 日志"],
    summary="系统日志列表")
async def get_recent_logs(limit: int = 50, level: str = None):
    """
    获取最近的日志

    Args:
        limit: 返回日志数量限制
        level: 日志级别过滤 (warning, error)

    Returns:
        日志列表
    """
    return {"logs": monitor_service.get_recent_logs(limit, level)}


# ========== 实时日志流端点 ==========


@router.get("/live-logs/stream",
    tags=["监控 - 日志"],
    summary="实时日志 SSE 推送")
async def live_logs_stream(level: Optional[str] = None):
    """
    SSE 实时日志流端点（独立于现有日志功能）

    Args:
        level: 日志级别过滤（DEBUG/INFO/WARNING/ERROR/CRITICAL）

    Returns:
        StreamingResponse: SSE 流
    """
    async def event_generator():
        queue = await log_stream_service.subscribe()
        try:
            while True:
                try:
                    # 使用超时等待，定期发送心跳
                    log_data = await asyncio.wait_for(queue.get(), timeout=30.0)
                    if log_data is None:
                        break

                    # 级别过滤（前端请求级别的过滤）
                    if level and log_data["level"] != level:
                        continue

                    # 格式化 SSE 消息
                    yield f'data: {json.dumps(log_data)}\n\n'
                except asyncio.TimeoutError:
                    # 发送心跳消息，保持连接活跃
                    yield 'data: heartbeat\n\n'
        finally:
            await log_stream_service.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream"
    )


@router.get("/live-logs/recent",
    tags=["监控 - 日志"],
    summary="最近实时日志")
async def get_live_logs_recent(limit: int = 50, level: Optional[str] = None):
    """
    获取最近的实时日志（用于初始加载）

    Args:
        limit: 返回数量限制
        level: 日志级别过滤

    Returns:
        日志列表
    """
    logs = log_stream_service.get_recent_logs(limit)
    if level:
        logs = [log for log in logs if log["level"] == level]
    return {"logs": logs, "count": len(logs)}


@router.get("/live-logs/status",
    tags=["监控 - 日志"],
    summary="实时日志流状态")
async def get_live_logs_status():
    """
    获取日志流服务状态（调试用）
    """
    from globalobjects.logger.handlers import _log_stream_manager
    return {
        "is_running": log_stream_service._is_running,
        "queue_size": len(log_stream_service._log_queue),
        "handler_count": len(_log_stream_manager.get_handlers()),
        "active_connections": len(log_stream_service._active_connections),
        "handler": log_stream_service._handler is not None,
    }


@router.get("/live-logs/test",
    tags=["监控 - 日志"],
    summary="实时日志测试")
async def test_live_logs():
    """
    测试日志流（调试用）
    """
    from globalobjects.logger import debug, info, warning, error, critical
    debug("测试 DEBUG 日志")
    info("测试 INFO 日志")
    warning("测试 WARNING 日志")
    error("测试 ERROR 日志")
    critical("测试 CRITICAL 日志")

    await asyncio.sleep(0.1)

    return {
        "message": "所有级别日志已触发",
        "queue_size": len(log_stream_service._log_queue),
    }


@router.get("/database/pool-leak-detection",
    tags=["监控 - 数据库"],
    summary="连接池泄漏检测")
async def get_pool_leak_detection():
    """
    获取数据库连接池泄漏检测信息

    返回连接池使用情况和泄漏检测结果
    """
    from core.database import smart_pool_manager
    
    try:
        leak_stats = smart_pool_manager._leak_detector.get_all_stats()
        pool_stats = smart_pool_manager.get_pool_stats()
        
        return {
            "timestamp": time.time(),
            "leak_detection": leak_stats,
            "pool_stats": pool_stats,
            "summary": {
                "total_databases": len(leak_stats),
                "leaks_detected": sum(1 for stats in leak_stats.values() if stats.get('leak_detected', False)),
                "warning_threshold": smart_pool_manager._leak_detector._warning_threshold,
                "critical_threshold": smart_pool_manager._leak_detector._critical_threshold,
            }
        }
    except Exception as e:
        return {
            "error": str(e),
            "message": "获取连接池泄漏检测信息失败"
        }


@router.get("/database/query/stats",
    tags=["监控 - 数据库查询"],
    summary="SQL 查询监测聚合统计",
)
async def get_db_query_stats(
    since_ts: Optional[float] = Query(None, description="可选，Unix 秒级时间戳；只返回 timestamp >= since_ts 的记录聚合。不传则返回进程启动以来累计。"),
):
    """获取 SQL 查询监测聚合统计（按 operation/connection 分组的次数/平均/最大耗时/慢查询数/错误数）"""
    try:
        return await monitor_service.db_collector.get_query_metrics(since_ts=since_ts)
    except Exception as e:
        return {"error": str(e), "stats": [], "history_size": 0}


@router.get("/database/query/recent",
    tags=["监控 - 数据库查询"],
    summary="最近 SQL 列表",
)
async def get_db_query_recent(
    operation: Optional[str] = None,
    connection: Optional[str] = None,
    slow: bool = False,
    error: bool = False,
    limit: int = 100,
):
    """获取最近 SQL 列表，可按 operation/connection/slow/error 过滤，limit 上限 1000"""
    safe_limit = max(1, min(1000, limit))
    try:
        return await monitor_service.db_collector.get_recent_queries(
            operation, connection, slow, error, safe_limit
        )
    except Exception as e:
        return [{"error": str(e)}]


@router.get("/database/query/slow",
    tags=["监控 - 数据库查询"],
    summary="慢查询列表",
)
async def get_db_query_slow(limit: int = 20):
    """获取慢查询列表（含调用栈）"""
    safe_limit = max(1, min(1000, limit))
    try:
        return await monitor_service.db_collector.get_slow_queries(safe_limit)
    except Exception as e:
        return [{"error": str(e)}]


@router.get("/database/server-metrics/latest",
    tags=["监控 - 数据库服务端指标"],
    summary="MySQL 实例级服务端指标最新快照（窗口差分 + digest 榜单）",
)
async def get_db_server_metrics_latest(
    digest_limit: int = 50,
    active_hours: float = 24.0,
):
    """返回最近一轮实例状态快照、最近一轮 digest Top-N 榜单与近因慢模板。

    - status 内的 *_delta / *_ratio 为两次采样窗口差分，累计值仅作审计，禁止直接告警；
    - recent_slow 已按“近 active_hours 内 LAST_SEEN + avg≥1s + calls≥5”过滤；
    - digest 来自 MySQL 服务端全来源（含事件调度器/DBA/外部客户端），managed 标记是否纳管账套。
    """
    safe_digest_limit = max(1, min(200, digest_limit))
    safe_active_hours = max(0.1, min(24 * 30, active_hours))
    try:
        status_obj = await get_latest_status()
        snapshot_id, digests = await list_latest_digests(safe_digest_limit)
        recent_slow = filter_recent_slow(digests, active_hours=safe_active_hours)
        # 撞库扫描源 IP 榜（host_cache 按来源 IP 聚合认证失败，低频采集）
        try:
            bruteforce_updated_at, bruteforce_sources = await list_latest_bruteforce(limit=20)
        except Exception as bf_exc:
            logger.warning(f"撞库源 IP 榜读取失败（不影响主指标）: {bf_exc}")
            bruteforce_updated_at, bruteforce_sources = None, []
        # 宿主机编译目标 OS/架构（静态元数据，不落库）：从采集器内存缓存附带，供前端徽章渲染
        host_meta = {}
        try:
            from .background_checker import db_health_checker
            collector = getattr(db_health_checker, "_server_metrics_collector", None)
            if collector is not None:
                host_meta = dict(collector._host_meta)
        except Exception:
            host_meta = {}
        return {
            "timestamp": time.time(),
            "active_hours": safe_active_hours,
            "status": status_to_dict(status_obj),
            "host_meta": host_meta,
            "digest_snapshot_id": snapshot_id,
            "digests": digests,
            "recent_slow": recent_slow,
            "recent_slow_count": len(recent_slow),
            "bruteforce_updated_at": bruteforce_updated_at,
            "bruteforce_sources": bruteforce_sources,
        }
    except Exception as e:
        logger.error(f"获取 MySQL 服务端指标最新快照失败: {e}", exc_info=True)
        return {
            "timestamp": time.time(),
            "status": None,
            "digest_snapshot_id": None,
            "digests": [],
            "recent_slow": [],
            "recent_slow_count": 0,
            "bruteforce_updated_at": None,
            "bruteforce_sources": [],
            "error": str(e),
        }


@router.get("/database/server-metrics/history",
    tags=["监控 - 数据库服务端指标"],
    summary="MySQL 实例级状态快照历史序列（供趋势图）",
)
async def get_db_server_metrics_history(
    hours: float = 1.0,
    limit: int = 2000,
):
    """返回最近 hours 小时的状态快照差分序列，按时间升序。"""
    try:
        history = await get_status_history(hours=hours, limit=limit)
        return {
            "timestamp": time.time(),
            "hours": max(0.1, min(24 * 30, float(hours))),
            "count": len(history),
            "history": history,
        }
    except Exception as e:
        logger.error(f"获取 MySQL 服务端指标历史失败: {e}", exc_info=True)
        return {"timestamp": time.time(), "hours": hours, "count": 0, "history": [], "error": str(e)}


@router.get("/env",
    tags=["监控 - 环境"],
    summary="环境变量配置")
async def get_environment():
    """
    获取环境变量信息

    返回当前系统的环境变量配置
    """
    import os
    from core.settings import PROJECT_DIR, PROJECT_JSON
    
    return {
        "project_dir": PROJECT_DIR,
        "project_json": PROJECT_JSON
    }


# ---------------------------------------------------------------------------
# 配置文件只读查看（config.html 使用）
# 当前只做只读展示；后期扩展修改/上传/启停等运维功能时在此端点族下扩展
# ---------------------------------------------------------------------------


@router.get("/runtime-mode", tags=["om"])
async def get_runtime_mode():
    """
    检测当前服务运行方式（docker / linux-script / windows-script）。
    供 om.html 导航栏展示。
    """
    import os
    import sys
    import platform
    from pathlib import Path

    # 1) Docker 环境：容器内 /.dockerenv 文件存在，或 cgroup 含 docker
    in_docker = Path("/.dockerenv").exists()
    if not in_docker:
        try:
            cgroup = Path("/proc/1/cgroup").read_text(errors="ignore")
            if "docker" in cgroup or "containerd" in cgroup:
                in_docker = True
        except Exception:
            pass

    # 2) Windows 环境（bat 脚本 dev_run.bat / simple_deploy.bat）
    is_windows = sys.platform.startswith("win") or platform.system() == "Windows"

    # 3) Linux 脚本（dev_server.sh）：端口 8001 + venv 内 gunicorn/uvicorn
    #    与 docker 的区分：docker 已在 1) 命中；这里兜底 linux 直跑
    is_linux_native = (not in_docker) and (not is_windows)

    # 运行进程信息
    pid = os.getpid()
    process_name = "unknown"
    try:
        from globalobjects.logger import logger
        process_name = "gunicorn" if "gunicorn" in " ".join(open(f"/proc/{pid}/cmdline", errors="ignore").read().split("\x00")) else "uvicorn"
    except Exception:
        process_name = "uvicorn/gunicorn"

    if in_docker:
        mode = "docker"
        mode_label = "🐳 Docker"
        hint = "docker-compose 容器化部署"
    elif is_windows:
        mode = "windows"
        mode_label = "🪟 Windows"
        hint = "dev_run.bat / simple_deploy.bat 脚本启动"
    else:
        mode = "linux"
        mode_label = "🐧 Linux"
        hint = "dev_server.sh 脚本启动"

    return {
        "success": True,
        "data": {
            "mode": mode,
            "mode_label": mode_label,
            "hint": hint,
            "os": platform.system(),
            "pid": pid,
            "process": process_name,
        },
    }


# 允许的文件种类白名单：kind -> 相对项目根的路径模板
_CONFIG_FILE_KINDS = {
    "env": {
        "rel_path": ".env",
        "lang": "bash",
        "label": "环境变量 (.env)",
    },
    "project_json": {
        # 路径在运行时按 PROJECT_DIR / PROJECT_JSON 拼接
        "lang": "json",
        "label": "项目 JSON",
    },
    "client_py": {
        # 路径在运行时按 PROJECT_DIR 拼接
        "lang": "python",
        "label": "项目 client.py",
    },
}


def _resolve_config_file_path(kind: str) -> "Path":
    """把 kind 解析成绝对路径；越界或文件不存在时抛 HTTPException(404/400)。"""
    from core.settings import BASE_DIR, PROJECT_DIR, PROJECT_JSON

    spec = _CONFIG_FILE_KINDS.get(kind)
    if spec is None:
        raise HTTPException(status_code=400, detail=f"未知的文件种类: {kind}，可选: {list(_CONFIG_FILE_KINDS)}")

    if kind == "env":
        path = (BASE_DIR / ".env").resolve()
    elif kind == "project_json":
        if not PROJECT_DIR or not PROJECT_JSON:
            raise HTTPException(status_code=500, detail="PROJECT_DIR / PROJECT_JSON 未配置，无法定位项目 JSON 文件")
        # PROJECT_JSON 在 settings.py 已含 .json 后缀（如 "dev.json"），直接拼接即可
        path = (BASE_DIR / "project_files" / PROJECT_DIR / PROJECT_JSON).resolve()
    elif kind == "client_py":
        if not PROJECT_DIR:
            raise HTTPException(status_code=500, detail="PROJECT_DIR 未配置，无法定位 client.py")
        path = (BASE_DIR / "project_files" / PROJECT_DIR / "client.py").resolve()
    else:  # pragma: no cover
        raise HTTPException(status_code=400, detail=f"未知的文件种类: {kind}")

    # 越界校验：解析后路径必须仍在 BASE_DIR 之内，防穿越
    try:
        path.relative_to(BASE_DIR)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"非法路径: {path}")

    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {path}")

    return path


@router.get("/config-files/{kind}",
    tags=["OM - 配置"],
    summary="读取配置文件")
async def get_config_file(kind: str, request: Request):
    """
    读取配置文件内容（只读）。

    kind:
      - env           项目根 .env
      - project_json  project_files/<PROJECT_DIR>/<PROJECT_JSON>.json （当前环境）
      - client_py     project_files/<PROJECT_DIR>/client.py

    返回: { kind, label, path, lang, size, mtime, content }
    """
    if not _om_verify_token(request):
        return JSONResponse(status_code=401, content={"success": False, "error": "unauthorized"})

    import os
    from core.settings import BASE_DIR, PROJECT_DIR, PROJECT_JSON

    spec = _CONFIG_FILE_KINDS.get(kind, {})
    path = _resolve_config_file_path(kind)

    stat = path.stat()
    # 防止误读超大文件（>5MB），给前端明确错误
    if stat.st_size > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"文件过大 ({stat.st_size} 字节)，超过 5MB 只读阈值")

    content = path.read_text(encoding="utf-8", errors="replace")

    return {
        "kind": kind,
        "label": spec.get("label", kind),
        "path": str(path.relative_to(BASE_DIR)),
        "abs_path": str(path),
        "lang": spec.get("lang", "plain"),
        "size": stat.st_size,
        "mtime": int(stat.st_mtime),
        "project_dir": PROJECT_DIR,
        "project_json": PROJECT_JSON,
        "content": content,
    }


# ---------------------------------------------------------------------------
# 配置文件编辑保存（按运行环境区分权限）
# ---------------------------------------------------------------------------

def _detect_docker() -> bool:
    """检测当前是否运行在 Docker 容器内。"""
    from pathlib import Path as _P
    if _P("/.dockerenv").exists():
        return True
    try:
        cgroup = _P("/proc/1/cgroup").read_text(errors="ignore")
        return "docker" in cgroup or "containerd" in cgroup
    except Exception:
        return False


# 各 kind 允许编辑的环境：
#   docker 下允许全部（env / project_json / client_py）
#   非 docker 下仅允许 env 和 project_json
_EDITABLE_BY_ENV = {
    "docker": {"env", "project_json", "client_py"},
    "native": {"env", "project_json"},
}


@router.get("/config-editable/{kind}",
    tags=["OM - 配置"],
    summary="检查配置文件可编辑性")
async def get_config_editable(kind: str, request: Request):
    """返回当前环境下某 kind 是否允许编辑（供前端 disable 按钮 + tooltip）。"""
    if not _om_verify_token(request):
        return JSONResponse(status_code=401, content={"success": False, "error": "unauthorized"})

    spec = _CONFIG_FILE_KINDS.get(kind)
    if spec is None:
        raise HTTPException(status_code=400, detail=f"未知的文件种类: {kind}")

    in_docker = _detect_docker()
    env_key = "docker" if in_docker else "native"
    editable_kinds = _EDITABLE_BY_ENV.get(env_key, set())
    editable = kind in editable_kinds

    if not editable:
        reason = ("当前非 Docker 环境，client.py 为 Git 托管代码，"
                  "禁止通过运维页修改（请走 Git 提交流程）")
    else:
        reason = ""

    return {
        "kind": kind,
        "editable": editable,
        "in_docker": in_docker,
        "reason": reason,
    }


@router.post("/config-files/{kind}",
    tags=["OM - 配置"],
    summary="保存配置文件")
async def save_config_file(kind: str, request: Request):
    """
    保存配置文件内容（覆盖写）。
    权限：docker 环境允许全部 kind；非 docker 仅允许 env / project_json。
    请求体: { "content": "..." }
    """
    if not _om_verify_token(request):
        return JSONResponse(status_code=401, content={"success": False, "error": "unauthorized"})

    import os as _os
    from core.settings import BASE_DIR, PROJECT_DIR, PROJECT_JSON

    spec = _CONFIG_FILE_KINDS.get(kind)
    if spec is None:
        raise HTTPException(status_code=400, detail=f"未知的文件种类: {kind}")

    # 权限校验
    in_docker = _detect_docker()
    env_key = "docker" if in_docker else "native"
    editable_kinds = _EDITABLE_BY_ENV.get(env_key, set())
    if kind not in editable_kinds:
        raise HTTPException(
            status_code=403,
            detail=f"当前环境({'docker' if in_docker else 'native'})下不允许编辑 {kind}；"
                   f"仅 {'/'.join(sorted(editable_kinds))} 可编辑"
        )

    # 解析请求体
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON")
    content = body.get("content")
    if content is None:
        raise HTTPException(status_code=400, detail="缺少 content 字段")
    if not isinstance(content, str):
        raise HTTPException(status_code=400, detail="content 必须是字符串")

    # 大小限制（写入不超过 2MB）
    if len(content.encode("utf-8")) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="内容超过 2MB，拒绝写入")

    path = _resolve_config_file_path(kind)

    # 过程告警：写盘过程中的降级/异常事件，随响应反显到 om 页面
    warnings = []

    # 原子写：先写临时文件再 rename，避免半写状态
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        # tmp 写失败（磁盘满/目录权限）直接报错，不回退：此时目标文件仍完好，
        # 若继续原地覆盖写，'w' 模式打开即 truncate，ENOSPC 下会留下空/半写文件
        tmp_path.write_text(content, encoding="utf-8")
        try:
            _os.replace(str(tmp_path), str(path))
        except OSError as e:
            # Docker 场景：.env 以单文件 bind mount 挂载（./.env:/app/.env）时，
            # replace 的目标是挂载点，内核返回 EBUSY（Device or resource busy）。
            # 回退为原地覆盖写：bind mount 单文件的内容本身可写
            # （佐证：_set_env_docker_image 用直接 write_text 在 Docker 下改写成功）。
            try:
                tmp_path.unlink()
            except OSError:
                pass
            warn_msg = (f"配置写入成功（非原子写）：原子 rename 因 {e} 回退为原地覆盖写，"
                        f"原 {path.name} 已被新内容覆盖")
            logger.warning("配置写入降级", path.name, warn_msg)
            warnings.append(warn_msg)
            path.write_text(content, encoding="utf-8")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"写入失败: {e}")

    # 回读校验：Docker 单文件 bind mount 错位时（容器内文件被 docker cp 污染，
    # 看到的是覆盖层副本而非宿主机真实文件），write_text 会静默写到覆盖层，
    # 宿主机文件不变。回读对比可自动发现此类错位。
    try:
        written_back = path.read_text(encoding="utf-8")
        if written_back != content:
            warn_msg = ("回读校验失败：容器内读取到的文件与预期写入不一致，"
                        "bind mount 可能错位。请在宿主机执行 "
                        "`docker compose up -d --no-deps --force-recreate app` 重建容器")
            logger.warning("配置写入错位", path.name, warn_msg)
            warnings.append(warn_msg)
    except Exception as e:
        warnings.append(f"回读校验异常（不影响本次写入）: {e}")

    stat = path.stat()
    return {
        "success": True,
        "kind": kind,
        "path": str(path.relative_to(BASE_DIR)),
        "size": stat.st_size,
        "mtime": int(stat.st_mtime),
        "warnings": warnings,
    }





@router.get("/outbound-http/all", response_model=List[Dict[str, Any]])
def get_all_outbound_http_requests():
    """获取所有对外 HTTP 请求"""
    from .collectors import outbound_http_collector
    return outbound_http_collector.get_all_requests()


@router.get("/outbound-http/slow", response_model=List[Dict[str, Any]])
def get_outbound_http_slow_requests(limit: int = 10):
    """获取对外 HTTP 慢请求"""
    from .collectors import outbound_http_collector
    return outbound_http_collector.get_slow_requests(limit)


@router.get("/outbound-http/error", response_model=List[Dict[str, Any]])
def get_outbound_http_error_requests(limit: int = 10):
    """获取对外 HTTP 错误请求"""
    from .collectors import outbound_http_collector
    return outbound_http_collector.get_error_requests(limit)


@router.post("/outbound-http/reset",
    tags=["监控 - 出站 HTTP"],
    summary="清除出站 HTTP 监控数据")
def reset_outbound_http_stats():
    """重置对外 HTTP 请求统计"""
    from .collectors import outbound_http_collector
    outbound_http_collector.reset_stats()
    return {"message": "对外 HTTP 请求统计已重置"}


@router.get("/events", response_model=EventMetrics,
    tags=["监控 - 事件"],
    summary="事件指标")
def get_event_metrics():
    """
    获取事件监控指标

    返回各事件类型的统计信息、汇总信息
    """
    return monitor_service.get_event_metrics()


@router.post("/events/flush",
    tags=["监控 - 事件"],
    summary="清空 Redis 事件队列")
def flush_events_now(event_type: str = None):
    """
    立即刷新事件聚合器

    Args:
        event_type: 指定事件类型，不传则刷新所有

    Returns:
        操作结果
    """
    monitor_service.flush_events_now(event_type)
    return {"message": "事件聚合器已刷新"}


@router.post("/events/reset-stats",
    tags=["监控 - 事件"],
    summary="重置事件统计")
@router.get("/events/reset-stats",
    tags=["监控 - 事件"],
    summary="查询事件统计")
def reset_event_stats(event_type: str = None):
    """
    重置事件统计数据

    Args:
        event_type: 指定事件类型，不传则重置所有

    Returns:
        操作结果
    """
    monitor_service.reset_event_stats(event_type)
    return {"message": "事件统计已重置"}


@router.get("/event-helpers",
    tags=["监控 - 事件"],
    summary="事件处理助手")
async def get_event_helpers_metrics():
    """
    获取事件辅助模块监控指标

    返回回调跟踪器、DeadLetter队列和事件去重器的监控数据
    """
    return monitor_service.get_event_helpers_metrics()


@router.get("/binlog-listener",
    tags=["监控 - Binlog"],
    summary="Binlog 监听状态")
async def get_binlog_listener_status():
    """
    获取binlog listener状态

    返回binlog listener的运行状态、健康状态、待处理事件数、背压状态等信息
    """
    return monitor_service.get_binlog_listener_status()


@router.get("/dead-letter",
    tags=["监控 - 死信"],
    summary="死信队列列表")
async def get_dead_letter_events(limit: int = 50):
    """
    获取DeadLetter队列事件

    Args:
        limit: 返回事件数量限制

    Returns:
        DeadLetter事件列表和统计信息
    """
    return monitor_service.get_dead_letter_events(limit)


@router.post("/dead-letter/clear",
    tags=["监控 - 死信"],
    summary="清空死信队列")
async def clear_dead_letters():
    """
    清空DeadLetter队列

    Returns:
        操作结果
    """
    return monitor_service.clear_dead_letters()


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """
    WebSocket 端点，用于实时推送监控数据

    客户端可以通过此端点建立 WebSocket 连接，接收实时监控数据
    """
    await monitor_service.register_websocket(websocket)
    try:
        while True:
            # 接收客户端消息（如果有）
            await websocket.receive_text()
    except Exception as e:
        logger.error(f"WebSocket 连接异常: {e}")
    finally:
        monitor_service.unregister_websocket(websocket)


# ========== 时间范围查询端点（用于日志联动功能）==========

def local_to_utc(local_time_str: str, timezone_offset_minutes: int) -> datetime:
    """
    将本地时间转换为UTC时间
    
    Args:
        local_time_str: 本地时间字符串（ISO格式，如 "2024-01-15T18:30:00"）
        timezone_offset_minutes: 时区偏移分钟数（UTC+8 = 480分钟）
    
    Returns:
        UTC时间对象
    """
    try:
        # 解析本地时间
        if 'Z' in local_time_str:
            # ISO 8601 格式带 Z
            local_time = datetime.fromisoformat(local_time_str.replace('Z', '+00:00'))
        elif '+' in local_time_str or '-' in local_time_str[-6:]:
            # ISO 8601 格式带时区偏移
            local_time = datetime.fromisoformat(local_time_str)
        else:
            # 不带时区的本地时间
            local_time = datetime.fromisoformat(local_time_str)
            local_time = local_time.replace(tzinfo=None)
        
        # 计算UTC时间：本地时间 - 时区偏移
        utc_time = local_time - timedelta(minutes=timezone_offset_minutes)
        
        # 设置UTC时区
        return utc_time.replace(tzinfo=timezone.utc)
    except Exception as e:
        logger.error(f"时间转换失败: {e}")
        raise HTTPException(status_code=400, detail=f"无效的时间格式: {local_time_str}")


@router.get("/http/by-time-range",
    tags=["监控 - HTTP"],
    summary="按时间范围查询入站请求")
async def get_http_requests_by_time_range(
    start_time: str,
    end_time: str,
    timezone_offset: int = None,
    limit: int = 1000
):
    """
    按时间范围查询接收请求记录（用于联动查询）
    
    Args:
        start_time: 开始时间（本地时间，ISO格式，如 "2024-01-15T18:30:00"）
        end_time: 结束时间（本地时间，ISO格式，如 "2024-01-15T18:35:00"）
        timezone_offset: 时区偏移分钟数（默认从配置读取，UTC+8 = 480）
        limit: 返回数量限制
    
    Returns:
        请求记录列表
    """
    # 获取时区偏移（优先使用参数，否则使用配置）
    if timezone_offset is None:
        timezone_offset = TIMEZONE_OFFSET
    
    # 转换为UTC时间
    utc_start = local_to_utc(start_time, timezone_offset)
    utc_end = local_to_utc(end_time, timezone_offset)
    
    # 查询数据库
    requests = await request_storage.get_requests_by_time_range(utc_start, utc_end, limit)
    
    # 转换为响应格式
    result = [{
        "id": req.id,
        "timestamp": req.timestamp.isoformat(),
        "method": req.method,
        "path": req.path,
        "query_params": req.query_params,
        "status_code": req.status_code,
        "response_time": req.response_time,
        "client_ip": req.client_ip,
        "user_agent": req.user_agent,
        "is_slow": req.is_slow,
        "is_error": req.is_error,
        "error_message": req.error_message
    } for req in requests]
    
    return {
        "requests": result,
        "count": len(result),
        "time_range": {
            "original": {"start": start_time, "end": end_time},
            "converted": {"start": utc_start.isoformat(), "end": utc_end.isoformat()}
        }
    }


@router.get("/outbound-http/by-time-range",
    tags=["监控 - 出站 HTTP"],
    summary="按时间范围查询出站请求")
async def get_outbound_http_requests_by_time_range(
    start_time: str,
    end_time: str,
    timezone_offset: int = None,
    limit: int = 1000
):
    """
    按时间范围查询发送请求记录（用于联动查询）
    
    Args:
        start_time: 开始时间（本地时间，ISO格式）
        end_time: 结束时间（本地时间，ISO格式）
        timezone_offset: 时区偏移分钟数（默认从配置读取）
        limit: 返回数量限制
    
    Returns:
        发送请求记录列表
    """
    # 获取时区偏移
    if timezone_offset is None:
        timezone_offset = TIMEZONE_OFFSET
    
    # 转换为UTC时间
    utc_start = local_to_utc(start_time, timezone_offset)
    utc_end = local_to_utc(end_time, timezone_offset)
    
    # 查询数据库
    requests = await outbound_request_storage.get_requests_by_time_range(utc_start, utc_end, limit)
    
    # 转换为响应格式
    result = [{
        "id": req.id,
        "timestamp": req.timestamp.isoformat(),
        "method": req.method,
        "url": req.url,
        "status_code": req.status_code,
        "duration": req.duration * 1000,  # 转换为毫秒
        "module": req.module,
        "is_slow": req.is_slow,
        "is_error": req.is_error,
        "error_message": req.error_message
    } for req in requests]
    
    return {
        "requests": result,
        "count": len(result),
        "time_range": {
            "original": {"start": start_time, "end": end_time},
            "converted": {"start": utc_start.isoformat(), "end": utc_end.isoformat()}
        }
    }


@router.get("/logs/by-time-range",
    tags=["监控 - 日志"],
    summary="按时间范围查询日志")
async def get_logs_by_time_range(
    start_time: str,
    end_time: str,
    timezone_offset: int = None,
    level: str = None,
    limit: int = 1000
):
    """
    按时间范围查询系统日志（用于联动查询）
    
    Args:
        start_time: 开始时间（本地时间，ISO格式）
        end_time: 结束时间（本地时间，ISO格式）
        timezone_offset: 时区偏移分钟数（默认从配置读取）
        level: 日志级别过滤（DEBUG/INFO/WARNING/ERROR/CRITICAL）
        limit: 返回数量限制
    
    Returns:
        日志记录列表
    """
    # 获取时区偏移
    if timezone_offset is None:
        timezone_offset = TIMEZONE_OFFSET
    
    # 转换为UTC时间
    utc_start = local_to_utc(start_time, timezone_offset)
    utc_end = local_to_utc(end_time, timezone_offset)
    
    # 查询数据库
    logs = await system_log_storage.get_logs_by_time_range(utc_start, utc_end, level, limit)
    
    # 转换为响应格式
    result = [{
        "id": log.id,
        "timestamp": log.timestamp.isoformat(),
        "level": log.level,
        "module": log.module,
        "function": log.function,
        "line_number": log.line_number,
        "message": log.message
    } for log in logs]
    
    return {
        "logs": result,
        "count": len(result),
        "time_range": {
            "original": {"start": start_time, "end": end_time},
            "converted": {"start": utc_start.isoformat(), "end": utc_end.isoformat()}
        }
    }


@router.get("/history/query",
    tags=["监控 - 历史"],
    summary="历史查询")
async def get_history_by_time_range(
    start_time: str = None,
    end_time: str = None,
    timezone_offset: int = None,
    level: str = None,
    type: str = None,
    limit: int = 1000,
    module: str = None,
    keyword: str = None,
    status_code_min: int = None,
    status_code_max: int = None,
    duration_min: float = None,
    duration_max: float = None,
    client_ip: str = None,
    method: str = None,
    page: int = 1,
    page_size: int = 50,
    sort_by: str = None,
    sort_order: str = "asc"
):
    """
    统一的历史查询端点（用于日志联动功能）
    
    按时间范围查询接收请求、发送请求和系统日志，并支持数据类型过滤和高级过滤条件
    
    Args:
        start_time: 开始时间（本地时间，ISO格式，如 "2024-01-15T18:30:00"），不传则查询全部
        end_time: 结束时间（本地时间，ISO格式，如 "2024-01-15T18:35:00"），不传则查询全部
        timezone_offset: 时区偏移分钟数（默认从配置读取，UTC+8 = 480）
        level: 日志级别过滤（DEBUG/INFO/WARNING/ERROR/CRITICAL）
        type: 数据类型过滤（http/outbound/logs，不传则返回全部）
        limit: 每种数据类型返回数量限制（用于无分页场景）
        module: 模块名过滤（支持多选，逗号分隔，如 "order_service,payment"）
        keyword: 关键词全文搜索（匹配message、path、url等文本字段）
        status_code_min: 状态码范围下限
        status_code_max: 状态码范围上限
        duration_min: 响应时间范围下限（毫秒）
        duration_max: 响应时间范围上限（毫秒）
        client_ip: 客户端IP过滤
        method: HTTP请求方法过滤（GET/POST/PUT/DELETE等）
        page: 页码（从1开始）
        page_size: 每页条数（50/100/200/500）
        sort_by: 排序字段（timestamp/duration/status_code）
        sort_order: 排序方向（asc/desc）
    
    Returns:
        包含接收请求、发送请求和系统日志的查询结果
    """
    # 获取时区偏移 - 添加防御性检查
    if timezone_offset is None:
        timezone_offset = TIMEZONE_OFFSET
    
    # 转换为UTC时间（如果提供了时间范围）
    utc_start = local_to_utc(start_time, timezone_offset) if start_time else None
    utc_end = local_to_utc(end_time, timezone_offset) if end_time else None
    
    # 参数验证
    if status_code_min is not None and status_code_max is not None and status_code_min > status_code_max:
        raise HTTPException(status_code=400, detail="status_code_min 不能大于 status_code_max")
    
    if duration_min is not None and duration_max is not None and duration_min > duration_max:
        raise HTTPException(status_code=400, detail="duration_min 不能大于 duration_max")
    
    if status_code_min is not None and (status_code_min < 100 or status_code_min > 599):
        raise HTTPException(status_code=400, detail="status_code_min 必须在 100-599 范围内")
    
    if status_code_max is not None and (status_code_max < 100 or status_code_max > 599):
        raise HTTPException(status_code=400, detail="status_code_max 必须在 100-599 范围内")
    
    if duration_min is not None and duration_min < 0:
        raise HTTPException(status_code=400, detail="duration_min 不能为负数")
    
    if duration_max is not None and duration_max < 0:
        raise HTTPException(status_code=400, detail="duration_max 不能为负数")
    
    # 分页参数验证
    if page < 1:
        raise HTTPException(status_code=400, detail="page 必须 >= 1")
    
    valid_page_sizes = [50, 100, 200, 500]
    if page_size not in valid_page_sizes:
        raise HTTPException(status_code=400, detail=f"page_size 必须是 {valid_page_sizes} 之一")
    
    if sort_order not in ["asc", "desc"]:
        raise HTTPException(status_code=400, detail="sort_order 必须是 asc 或 desc")
    
    if sort_by and sort_by not in ["timestamp", "duration", "status_code"]:
        raise HTTPException(status_code=400, detail="sort_by 必须是 timestamp/duration/status_code 之一")
    
    # 构建过滤条件字典（传递给storage层）
    filter_params = {
        "module": module.split(',') if module else None,
        "keyword": keyword,
        "status_code_min": status_code_min,
        "status_code_max": status_code_max,
        "duration_min": duration_min,
        "duration_max": duration_max,
        "client_ip": client_ip,
        "method": method,
        "page": page,
        "page_size": page_size,
        "sort_by": sort_by,
        "sort_order": sort_order
    }
    
    result = {
        "http_requests": [],
        "outbound_requests": [],
        "logs": [],
        "time_range": {
            "original": {"start": start_time, "end": end_time},
            "converted": {"start": utc_start.isoformat() if utc_start else None, "end": utc_end.isoformat() if utc_end else None}
        },
        "filter_params": {k: v for k, v in filter_params.items() if v is not None}
    }
    
    # 根据类型参数决定查询哪些数据
    should_query_http = type is None or type == 'http' or type == 'all'
    should_query_outbound = type is None or type == 'outbound' or type == 'all'
    should_query_logs = type is None or type == 'logs' or type == 'all'
    
    # 查询接收请求
    if should_query_http:
        http_requests = await request_storage.get_requests_with_filters(
            utc_start, utc_end, limit, filter_params
        )

        # 列表查询只返回基本字段，不返回request_body/response_body大字段（详情时懒加载）
        result["http_requests"] = [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "method": req.method,
            "path": req.path,
            "query_params": req.query_params,
            "status_code": req.status_code,
            "duration": req.response_time,
            "client_ip": req.client_ip,
            "user_agent": req.user_agent,
            "is_slow": req.is_slow,
            "is_error": req.is_error,
            "error_message": req.error_message,
            "trace_id": req.trace_id
            # 不返回: request_body, response_body, request_headers, response_headers
        } for req in http_requests]
    
    # 查询发送请求
    if should_query_outbound:
        outbound_requests = await outbound_request_storage.get_requests_with_filters(
            utc_start, utc_end, limit, filter_params
        )

        # 列表查询只返回基本字段，不返回request_body/response_body大字段
        result["outbound_requests"] = [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "request_timestamp": req.request_timestamp.isoformat() if req.request_timestamp else None,
            "method": req.method,
            "url": req.url,
            "status_code": req.status_code,
            "duration": req.duration * 1000,  # 转换为毫秒
            "module": req.module,
            "is_slow": req.is_slow,
            "is_error": req.is_error,
            "error_message": req.error_message,
            "trace_id": req.trace_id
            # 不返回: request_body, response_body, request_headers, response_headers
        } for req in outbound_requests]
    
    # 查询系统日志
    if should_query_logs:
        logs = await system_log_storage.get_logs_with_filters(
            utc_start, utc_end, level, limit, filter_params
        )

        # 列表查询不返回stack_trace大字段（详情时懒加载）
        result["logs"] = [{
            "id": log.id,
            "timestamp": log.timestamp.isoformat(),
            "level": log.level,
            "module": log.module,
            "function": log.function,
            "line_number": log.line_number,
            "message": log.message[:500] if log.message else None,  # 截断message，避免超长日志
            "trace_id": log.trace_id
            # 不返回: stack_trace
        } for log in logs]
    
    # 统计总数（用于结果摘要显示）- 只执行一次count
    result["stats"] = {
        "http_count": await request_storage.count_requests_with_filters(utc_start, utc_end, filter_params) if should_query_http else 0,
        "outbound_count": await outbound_request_storage.count_requests_with_filters(utc_start, utc_end, filter_params) if should_query_outbound else 0,
        "logs_count": await system_log_storage.count_logs_with_filters(utc_start, utc_end, level, filter_params) if should_query_logs else 0
    }
    
    # 计算分页元数据（为每种数据类型独立计算）
    result["pagination"] = {}

    if should_query_http:
        http_count = result["stats"]["http_count"]
        if http_count > 0:
            http_pages = (http_count + page_size - 1) // page_size
            result["pagination"]["http"] = {
                "page": page,
                "page_size": page_size,
                "total_count": http_count,
                "total_pages": http_pages,
                "has_next": page < http_pages,
                "has_prev": page > 1,
                "start_index": (page - 1) * page_size + 1,
                "end_index": min(page * page_size, http_count)
            }

    if should_query_outbound:
        outbound_count = result["stats"]["outbound_count"]
        if outbound_count > 0:
            outbound_pages = (outbound_count + page_size - 1) // page_size
            result["pagination"]["outbound"] = {
                "page": page,
                "page_size": page_size,
                "total_count": outbound_count,
                "total_pages": outbound_pages,
                "has_next": page < outbound_pages,
                "has_prev": page > 1,
                "start_index": (page - 1) * page_size + 1,
                "end_index": min(page * page_size, outbound_count)
            }

    if should_query_logs:
        logs_count = result["stats"]["logs_count"]
        if logs_count > 0:
            logs_pages = (logs_count + page_size - 1) // page_size
            result["pagination"]["logs"] = {
                "page": page,
                "page_size": page_size,
                "total_count": logs_count,
                "total_pages": logs_pages,
                "has_next": page < logs_pages,
                "has_prev": page > 1,
                "start_index": (page - 1) * page_size + 1,
                "end_index": min(page * page_size, logs_count)
            }
    
    # 统计日志级别分布（仅查询系统日志时）- 优化：使用GROUP BY聚合，避免查询所有记录
    if should_query_logs and result["stats"]["logs_count"] > 0:
        try:
            # 使用原生SQL的GROUP BY聚合，性能最优
            from .models import SystemLog
            from tortoise import connections
            
            conn = connections.get(SQLITE_FILE)
            
            # 构建SQL查询
            sql = "SELECT level, COUNT(*) as count FROM system_logs WHERE 1=1"
            params = []
            
            if utc_start and utc_end:
                sql += " AND timestamp >= ? AND timestamp <= ?"
                params.extend([utc_start, utc_end])
            
            if filter_params and filter_params.get('module'):
                sql += f" AND module IN ({','.join(['?' for _ in filter_params['module']])})"
                params.extend(filter_params['module'])
            
            sql += " GROUP BY level"
            
            # 执行查询
            rows = await conn.execute_query(sql, params)
            level_stats = {}
            if rows and len(rows) > 1 and rows[1]:
                for row in rows[1]:
                    # SQLite返回sqlite3.Row对象，支持索引访问
                    if isinstance(row, (tuple, list)) and len(row) >= 2:
                        level_stats[row[0]] = row[1]
                    elif hasattr(row, '__getitem__'):
                        try:
                            level_stats[row['level']] = row['count']
                        except (KeyError, TypeError):
                            pass
            result["stats"]["level_distribution"] = level_stats
        except Exception as e:
            print(f"统计级别分布失败: {e}")
            result["stats"]["level_distribution"] = {}
    
    return result


# ========== 全链路追踪（Trace）端点 ==========

# 同一时刻事件的破平优先级：根行(api_requests) 0 < 出站外呼 1 < 业务日志 2
_TRACE_SOURCE_RANK = {"inbound": 0, "outbound": 1, "log": 2}

# trace_id 合法字符集（与全局业务键白名单一致：字母/数字/下划线/点/连字符）
_VALID_TRACE_KEY = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _reject_bad_trace_key(trace_id: str):
    """trace_id 路径参数白名单校验，非法返回 400 响应，合法返回 None。"""
    if not _VALID_TRACE_KEY.match(trace_id):
        logger.warning(f"非法链路ID请求: {trace_id}")
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": {"code": "VALIDATION_ERROR", "message": f"非法链路ID(含非法字符): {trace_id}"}},
        )
    return None


# SQLite 存储的常见时间格式（空格分隔为主，兼容 ISO 的 T 分隔与纯日期）
_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
)


def _to_datetime(value) -> datetime:
    """把 SQLite 存储的时间统一解析为 datetime，避免跨表字符串比较错位。

    宽容兜底：解析失败返回 datetime.min（仅限内部数据投影，外部查询参数请用 _parse_query_datetime）。
    """
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    # SQLite DatetimeField 存空格分隔格式（'YYYY-MM-DD HH:MM:SS'），不是 ISO 的 T 分隔
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(str(value), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return datetime.min.replace(tzinfo=timezone.utc)


def _parse_query_datetime(value: str, field: str) -> datetime:
    """严格解析外部查询参数中的时间串，解析失败抛 ValueError（路由层转 400）。

    与 _to_datetime 的区别：不静默兜底——静默归到 datetime.min 会让非法参数
    伪装成「空结果」，调用方无法区分参数错误与真实无数据。
    """
    v = str(value).strip()
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"参数 {field} 时间格式无法解析: {value!r}（期望 YYYY-MM-DD[ HH:MM:SS]）")


async def _collect_trace_events(trace_id: str) -> List[Dict[str, Any]]:
    """按 trace_id 合并三表事件，统一投影 event_time 并升序排列（同分按 source_rank 破平）。"""
    events: List[Dict[str, Any]] = []

    # 1) 入站根行（HTTP 链路才有）
    async for r in APIRequest.filter(trace_id=trace_id):
        events.append({
            "source": "inbound",
            "id": r.id,
            "event_time": _to_datetime(r.timestamp),
            "timestamp": r.timestamp,
            "request_id": r.request_id,
            "method": r.method,
            "path": r.path,
            "status_code": r.status_code,
            "duration": getattr(r, "response_time", None),
            "client_ip": r.client_ip,
        })

    # 2) 出站外呼（按发出时刻 request_timestamp 定位，缺省回退 timestamp）
    async for r in OutboundAPIRequest.filter(trace_id=trace_id):
        event_time = _to_datetime(r.request_timestamp or r.timestamp)
        events.append({
            "source": "outbound",
            "id": r.id,
            "event_time": event_time,
            "timestamp": event_time,
            "method": r.method,
            "url": r.url,
            "status_code": r.status_code,
            "duration": r.duration,
            "module": r.module,
            "error_message": r.error_message,
        })

    # 3) 业务日志
    async for r in SystemLog.filter(trace_id=trace_id):
        events.append({
            "source": "log",
            "id": r.id,
            "event_time": _to_datetime(r.timestamp),
            "timestamp": r.timestamp,
            "level": r.level,
            "module": r.module,
            "function": r.function,
            "line_number": r.line_number,
            "message": r.message,
            "stack_trace": r.stack_trace,
        })

    # 升序回放；同分按 source_rank 破平（根行 < 外呼 < 日志）
    events.sort(key=lambda e: (e["event_time"], _TRACE_SOURCE_RANK[e["source"]]))
    for e in events:
        e["event_time"] = e["event_time"].isoformat()
        e["source_rank"] = _TRACE_SOURCE_RANK[e["source"]]
    return events


@router.get("/history/trace/{trace_id}",
    tags=["监控 - 历史"],
    summary="按 trace_id 查询链路")
async def get_trace_timeline(trace_id: str):
    """
    按链路 trace_id 审计查询：返回该链路全部事件（入站根行 + 出站外呼 + 业务日志），
    按发生时刻升序排列，用于回放整条链路的完整生命周期。

    Args:
        trace_id: 17 位短 ID（yyyymmdd-xxxxxxxx）；HTTP 链路也可用其 request_id 查询（若根行 trace_id 为空）
    """
    bad = _reject_bad_trace_key(trace_id)
    if bad:
        return bad

    events = await _collect_trace_events(trace_id)

    # 兜底：若按 trace_id 没查到（HTTP 老数据 trace_id 为空但 request_id 有值），
    # 尝试用 trace_id 当作 request_id 匹配根行，再用根行的 trace_id 重查
    if not events:
        async for r in APIRequest.filter(request_id=trace_id):
            if r.trace_id and r.trace_id != trace_id:
                events = await _collect_trace_events(r.trace_id)
                break

    return {
        "success": True,
        "trace_id": trace_id,
        "event_count": len(events),
        "events": events,
    }


@router.get("/history/orphans",
    tags=["监控 - 历史"],
    summary="孤立请求查询")
async def get_orphan_links(
    start_time: str = Query(..., description="开始时间（YYYY-MM-DD[ HH:MM:SS]），必填"),
    end_time: str = Query(..., description="结束时间（YYYY-MM-DD[ HH:MM:SS]），必填"),
    limit: int = Query(50, le=500, description="每表返回条数上限，最大 500"),
):
    """
    孤儿链路观测：查询指定时间窗内 trace_id 为 NULL 的散数据（未被串起来的链路），
    用于观察打戳覆盖率。强制时间窗，防全表扫描。

    Args:
        start_time: 开始时间（YYYY-MM-DD[ HH:MM:SS]）
        end_time: 结束时间（YYYY-MM-DD[ HH:MM:SS]）
        limit: 每表返回条数上限（≤500，防超大值拉爆内存）
    """
    # 严格解析：非法时间直接 400，不静默兜底（静默会让参数错误伪装成空结果）
    try:
        st = _parse_query_datetime(start_time, "start_time")
        et = _parse_query_datetime(end_time, "end_time")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if st > et:
        raise HTTPException(status_code=400, detail="start_time 不能晚于 end_time")

    orphans: Dict[str, Any] = {"inbound": [], "outbound": [], "logs": []}

    async for r in APIRequest.filter(trace_id__isnull=True, timestamp__gte=st, timestamp__lte=et).limit(limit):
        orphans["inbound"].append({
            "timestamp": r.timestamp, "method": r.method, "path": r.path,
            "status_code": r.status_code, "request_id": r.request_id,
        })

    async for r in OutboundAPIRequest.filter(trace_id__isnull=True, timestamp__gte=st, timestamp__lte=et).limit(limit):
        orphans["outbound"].append({
            "timestamp": r.timestamp, "method": r.method, "url": r.url,
            "status_code": r.status_code, "module": r.module,
        })

    async for r in SystemLog.filter(trace_id__isnull=True, timestamp__gte=st, timestamp__lte=et).limit(limit):
        orphans["logs"].append({
            "timestamp": r.timestamp, "level": r.level, "module": r.module,
            "function": r.function, "message": r.message,
        })

    return {"success": True, "time_range": {"start": start_time, "end": end_time}, "orphans": orphans}


# ========== 统计数据端点 ==========

@router.get("/history/stats",
    tags=["监控 - 历史"],
    summary="历史统计")
async def get_history_stats(
    start_time: str,
    end_time: str,
    timezone_offset: int = None
):
    """
    统计数据端点 - 用于图表分析
    
    Returns:
        - 时序趋势数据
        - 日志级别分布
        - 状态码分布
        - 慢请求TOP10
    """
    if timezone_offset is None:
        timezone_offset = TIMEZONE_OFFSET

    utc_start = local_to_utc(start_time, timezone_offset)
    utc_end = local_to_utc(end_time, timezone_offset)
    
    # 统计日志级别分布
    logs = await system_log_storage.get_logs_by_time_range(utc_start, utc_end, None, 10000)
    level_dist = {}
    for log in logs:
        level = log.level or "INFO"
        level_dist[level] = level_dist.get(level, 0) + 1
    
    # 统计HTTP状态码分布
    http_requests = await request_storage.get_requests_by_time_range(utc_start, utc_end, 10000)
    status_dist = {}
    slow_requests = []
    for req in http_requests:
        code_range = f"{req.status_code // 100}xx"
        status_dist[code_range] = status_dist.get(code_range, 0) + 1
        if req.is_slow:
            slow_requests.append({
                "path": req.path,
                "method": req.method,
                "duration": req.response_time
            })
    
    slow_requests.sort(key=lambda x: x["duration"], reverse=True)
    slow_top10 = slow_requests[:10]
    
    from collections import defaultdict
    hourly_counts = defaultdict(lambda: {"requests": 0, "errors": 0})
    
    for req in http_requests:
        hour = req.timestamp.strftime("%Y-%m-%d %H:00")
        hourly_counts[hour]["requests"] += 1
        if req.is_error:
            hourly_counts[hour]["errors"] += 1
    
    trend_data = [
        {"time": k, "requests": v["requests"], "errors": v["errors"]}
        for k, v in sorted(hourly_counts.items())
    ]
    
    return {
        "trend": trend_data,
        "level_distribution": level_dist,
        "status_distribution": status_dist,
        "slow_requests": slow_top10,
        "summary": {
            "total_logs": len(logs),
            "total_requests": len(http_requests),
            "error_count": sum(1 for r in http_requests if r.is_error),
            "slow_count": len(slow_requests)
        }
    }


# ========== 时间线端点 ==========

@router.get("/history/timeline",
    tags=["监控 - 历史"],
    summary="历史时间线")
async def get_history_timeline(
    start_time: str,
    end_time: str,
    timezone_offset: int = None,
    level: str = None,
    limit: int = 500,
    module: str = None,
    keyword: str = None,
    status_code_min: int = None,
    status_code_max: int = None,
    duration_min: float = None,
    duration_max: float = None,
    client_ip: str = None,
    method: str = None
):
    """
    时间线查询端点 - 合并三源数据并按时间排序
    
    Args:
        start_time: 开始时间（本地时间）
        end_time: 结束时间（本地时间）
        timezone_offset: 时区偏移分钟数
        level: 日志级别过滤
        limit: 返回数量限制
        其他过滤参数同history/query
    
    Returns:
        按时间排序的混合事件列表
    """
    # 时区处理
    if timezone_offset is None:
        timezone_offset = TIMEZONE_OFFSET
    
    utc_start = local_to_utc(start_time, timezone_offset)
    utc_end = local_to_utc(end_time, timezone_offset)
    
    filter_params = {
        "module": module.split(',') if module else None,
        "keyword": keyword,
        "status_code_min": status_code_min,
        "status_code_max": status_code_max,
        "duration_min": duration_min,
        "duration_max": duration_max,
        "client_ip": client_ip,
        "method": method
    }
    
    # 并发查询三源数据
    http_task = request_storage.get_requests_with_filters(utc_start, utc_end, limit, filter_params)
    outbound_task = outbound_request_storage.get_requests_with_filters(utc_start, utc_end, limit, filter_params)
    logs_task = system_log_storage.get_logs_with_filters(utc_start, utc_end, level, limit, filter_params)
    
    http_requests, outbound_requests, logs = await asyncio.gather(
        http_task, outbound_task, logs_task
    )
    
    # 转换为统一事件格式
    events = []
    
    # HTTP请求事件
    for req in http_requests:
        events.append({
            "id": f"http_{req.id}",
            "timestamp": req.timestamp.isoformat(),
            "type": "http",
            "icon": "📥",
            "level": "INFO" if req.status_code < 400 else "ERROR",
            "summary": f"{req.method} {req.path}",
            "detail": {
                "method": req.method,
                "path": req.path,
                "status_code": req.status_code,
                "duration": req.response_time,
                "client_ip": req.client_ip,
                "is_error": req.is_error,
                "is_slow": req.is_slow
            }
        })
    
    # 发送请求事件
    for req in outbound_requests:
        events.append({
            "id": f"outbound_{req.id}",
            "timestamp": req.timestamp.isoformat(),
            "type": "outbound",
            "icon": "📤",
            "level": "INFO" if req.status_code < 400 else "ERROR",
            "summary": f"{req.method} {req.url[:80]}",
            "detail": {
                "method": req.method,
                "url": req.url,
                "status_code": req.status_code,
                "duration": req.duration * 1000,
                "module": req.module,
                "is_error": req.is_error,
                "is_slow": req.is_slow
            }
        })
    
    # 系统日志事件
    for log in logs:
        icon_map = {
            "DEBUG": "🔍",
            "INFO": "📝",
            "WARNING": "⚠️",
            "ERROR": "❌",
            "CRITICAL": "🔥"
        }
        events.append({
            "id": f"log_{log.id}",
            "timestamp": log.timestamp.isoformat(),
            "type": "log",
            "icon": icon_map.get(log.level, "📝"),
            "level": log.level,
            "summary": log.message[:100] if log.message else "",
            "detail": {
                "level": log.level,
                "module": log.module,
                "function": log.function,
                "line_number": log.line_number,
                "message": log.message,
                "stack_trace": log.stack_trace
            }
        })
    
    # 按时间戳排序（降序）
    events.sort(key=lambda x: x["timestamp"], reverse=True)
    
    # 应用限制
    if len(events) > limit:
        events = events[:limit]
    
    return {
        "events": events,
        "count": len(events),
        "time_range": {
            "original": {"start": start_time, "end": end_time},
            "converted": {"start": utc_start.isoformat(), "end": utc_end.isoformat()}
        }
    }


# ========== 增量拉取端点 ==========

@router.get("/history/recent",
    tags=["监控 - 历史"],
    summary="最近历史请求")
async def get_recent_data(
    since_timestamp: str = None,
    data_type: str = "logs",
    limit: int = 100
):
    """
    增量拉取端点 - 用于实时追踪
    
    Args:
        since_timestamp: 上次拉取的时间戳（ISO格式），拉取此时间之后的数据
        data_type: 数据类型（http/outbound/logs）
        limit: 返回数量限制
    
    Returns:
        新增数据和最新时间戳
    """
    if not since_timestamp:
        # 无时间戳时返回最近数据
        since = datetime.now(timezone.utc) - timedelta(minutes=5)
    else:
        since = datetime.fromisoformat(since_timestamp.replace('Z', '+00:00'))
    
    latest_timestamp = since.isoformat()
    
    result = {"events": [], "latest_timestamp": latest_timestamp}
    
    if data_type == "logs":
        logs = await SystemLog.filter(timestamp__gt=since).limit(limit).order_by('-timestamp').all()
        if logs:
            latest_timestamp = logs[0].timestamp.isoformat()
        result["events"] = [{
            "id": log.id,
            "timestamp": log.timestamp.isoformat(),
            "level": log.level,
            "module": log.module,
            "message": log.message
        } for log in logs]
    
    elif data_type == "http":
        requests = await exclude_hidden_inbound_paths(
            APIRequest.filter(timestamp__gt=since)
        ).limit(limit).order_by('-timestamp').all()
        if requests:
            latest_timestamp = requests[0].timestamp.isoformat()
        result["events"] = [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "method": req.method,
            "path": req.path,
            "status_code": req.status_code,
            "duration": req.response_time
        } for req in requests]
    
    elif data_type == "outbound":
        requests = await OutboundAPIRequest.filter(timestamp__gt=since).limit(limit).order_by('-timestamp').all()
        if requests:
            latest_timestamp = requests[0].timestamp.isoformat()
        result["events"] = [{
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "method": req.method,
            "url": req.url,
            "status_code": req.status_code,
            "duration": req.duration * 1000
        } for req in requests]
    
    result["latest_timestamp"] = latest_timestamp
    result["count"] = len(result["events"])
    
    return result


# ========== 导出端点 ==========

import csv
import io


@router.get("/history/export",
    tags=["监控 - 历史"],
    summary="导出历史数据")
async def export_history_data(
    start_time: str,
    end_time: str,
    timezone_offset: int = None,
    level: str = None,
    type: str = "logs",
    format: str = "csv",
    module: str = None,
    keyword: str = None,
    status_code_min: int = None,
    status_code_max: int = None,
    duration_min: float = None,
    duration_max: float = None,
    client_ip: str = None,
    method: str = None
):
    """
    导出历史查询数据（CSV或JSON格式）
    
    Args:
        start_time: 开始时间
        end_time: 结束时间
        timezone_offset: 时区偏移
        level: 日志级别
        type: 数据类型（http/outbound/logs）
        format: 导出格式（csv/json）
        其他过滤参数同查询接口
    
    Returns:
        StreamingResponse: 文件流
    """
    # 时区处理
    if timezone_offset is None:
        timezone_offset = TIMEZONE_OFFSET
    
    utc_start = local_to_utc(start_time, timezone_offset)
    utc_end = local_to_utc(end_time, timezone_offset)
    
    filter_params = {
        "module": module.split(',') if module else None,
        "keyword": keyword,
        "status_code_min": status_code_min,
        "status_code_max": status_code_max,
        "duration_min": duration_min,
        "duration_max": duration_max,
        "client_ip": client_ip,
        "method": method
    }
    
    limit = 10000  # 导出最大条数
    
    # 查询数据
    if type == "http":
        data = await request_storage.get_requests_with_filters(utc_start, utc_end, limit, filter_params)
        records = [{
            "时间": req.timestamp.isoformat(),
            "方法": req.method,
            "路径": req.path,
            "状态码": req.status_code,
            "响应时间(ms)": req.response_time,
            "客户端IP": req.client_ip or "",
            "是否慢请求": "是" if req.is_slow else "否",
            "是否错误": "是" if req.is_error else "否",
            "错误信息": req.error_message or ""
        } for req in data]
        filename_prefix = "http_requests"
        
    elif type == "outbound":
        data = await outbound_request_storage.get_requests_with_filters(utc_start, utc_end, limit, filter_params)
        records = [{
            "时间": req.timestamp.isoformat(),
            "发送时间": req.request_timestamp.isoformat() if req.request_timestamp else "",
            "方法": req.method,
            "URL": req.url,
            "状态码": req.status_code,
            "响应时间(ms)": req.duration * 1000,
            "模块": req.module or "",
            "是否慢请求": "是" if req.is_slow else "否",
            "是否错误": "是" if req.is_error else "否",
            "错误信息": req.error_message or ""
        } for req in data]
        filename_prefix = "outbound_requests"
        
    else:  # logs
        data = await system_log_storage.get_logs_with_filters(utc_start, utc_end, level, limit, filter_params)
        records = [{
            "时间": log.timestamp.isoformat(),
            "级别": log.level,
            "模块": log.module,
            "函数": log.function,
            "行号": log.line_number,
            "消息": log.message
        } for log in data]
        filename_prefix = "system_logs"
    
    if not records:
        raise HTTPException(status_code=404, detail="无数据可导出")
    
    # 生成文件名
    time_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{filename_prefix}_{time_str}.{format}"
    
    # 流式生成响应
    if format == "csv":
        async def generate_csv():
            output = io.StringIO()
            if records:
                writer = csv.DictWriter(output, fieldnames=records[0].keys())
                writer.writeheader()
                for record in records:
                    writer.writerow(record)
            yield output.getvalue()
        
        return StreamingResponse(
            generate_csv(),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )
    
    else:  # json
        async def generate_json():
            yield json.dumps(records, ensure_ascii=False, indent=2)
        
        return StreamingResponse(
            generate_json(),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )


# ========== 详情懒加载端点 ==========

@router.get("/history/outbound/{request_id}",
    tags=["监控 - 历史"],
    summary="出站请求历史详情")
async def get_outbound_request_detail(request_id: int):
    """
    获取发送请求详情（懒加载，包含request_body、response_body等大字段）
    """
    try:
        req = await OutboundAPIRequest.get_or_none(id=request_id)
        if not req:
            raise HTTPException(status_code=404, detail="请求不存在")
        
        return {
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "request_timestamp": req.request_timestamp.isoformat() if req.request_timestamp else None,
            "method": req.method,
            "url": req.url,
            "status_code": req.status_code,
            "duration": req.duration * 1000,
            "module": req.module,
            "is_slow": req.is_slow,
            "is_error": req.is_error,
            "error_message": req.error_message,
            "request_body": req.request_body,
            "response_body": req.response_body,
            "request_headers": req.request_headers,
            "response_headers": req.response_headers
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询详情失败: {str(e)}")


@router.get("/history/http/{request_id}",
    tags=["监控 - 历史"],
    summary="入站请求历史详情")
async def get_http_request_detail(request_id: int):
    """
    获取HTTP请求详情（懒加载，包含request_body、response_body等大字段）
    """
    try:
        req = await APIRequest.get_or_none(id=request_id)
        if not req:
            raise HTTPException(status_code=404, detail="请求不存在")
        
        return {
            "id": req.id,
            "timestamp": req.timestamp.isoformat(),
            "method": req.method,
            "path": req.path,
            "query_params": req.query_params,
            "status_code": req.status_code,
            "duration": req.response_time,
            "client_ip": req.client_ip,
            "user_agent": req.user_agent,
            "is_slow": req.is_slow,
            "is_error": req.is_error,
            "error_message": req.error_message,
            "request_body": req.request_body,
            "response_body": req.response_body,
            "request_headers": getattr(req, 'request_headers', None),
            "response_headers": getattr(req, 'response_headers', None)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询详情失败: {str(e)}")


@router.get("/history/http/by-request-id/{request_id}",
    tags=["监控 - 历史"],
    summary="按 request_id 查 HTTP 历史")
async def get_http_request_by_request_id(request_id: str):
    """
    根据request_id（UUID）获取HTTP请求详情（包含完整的request_body、response_body）
    用于前端复制功能获取完整数据
    """
    try:
        req = await APIRequest.get_or_none(request_id=request_id)
        if not req:
            raise HTTPException(status_code=404, detail="请求不存在")
        
        return {
            "id": req.id,
            "request_id": req.request_id,
            "timestamp": req.timestamp.isoformat(),
            "method": req.method,
            "path": req.path,
            "query_params": req.query_params,
            "status_code": req.status_code,
            "duration": req.response_time,
            "client_ip": req.client_ip,
            "user_agent": req.user_agent,
            "is_slow": req.is_slow,
            "is_error": req.is_error,
            "error_message": req.error_message,
            "request_body": req.request_body,
            "response_body": req.response_body,
            "request_headers": getattr(req, 'request_headers', None),
            "response_headers": getattr(req, 'response_headers', None)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询详情失败: {str(e)}")


@router.get("/history/log/{log_id}",
    tags=["监控 - 历史"],
    summary="日志历史详情")
async def get_log_detail(log_id: int):
    """
    获取系统日志详情（懒加载，包含stack_trace等大字段）
    """
    try:
        log = await SystemLog.get_or_none(id=log_id)
        if not log:
            raise HTTPException(status_code=404, detail="日志不存在")
        
        return {
            "id": log.id,
            "timestamp": log.timestamp.isoformat(),
            "level": log.level,
            "module": log.module,
            "function": log.function,
            "line_number": log.line_number,
            "message": log.message,
            "stack_trace": log.stack_trace
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询详情失败: {str(e)}")


@router.get("/deadlock/stats",
    tags=["监控 - 死锁"],
    summary="死锁统计")
async def get_deadlock_stats():
    """
    获取死锁监控统计信息
    
    Returns:
        {
            "timestamp": "2026-07-20T12:00:00",
            "databases": {
                "haida1": {
                    "state": "closed",
                    "deadlock_count": 3,
                    "is_circuit_open": false,
                    "alert_level": "normal"
                }
            },
            "summary": {
                "total_deadlocks": 5,
                "circuit_open_count": 0,
                "high_risk_databases": []
            },
            "alerts": []
        }
    """
    from apps.common.utils.redis_pool_manager import get_redis_client
    from core.settings import MYAPS_DBSET_LIST
    
    stats = {}
    redis_client = get_redis_client()
    
    if redis_client:
        try:
            for db_name in MYAPS_DBSET_LIST:
                prefix = f"myaps:circuitbreaker:{db_name}"
                
                state = redis_client.get(f"{prefix}:state")
                deadlock_count = redis_client.get(f"{prefix}:deadlock_count")
                window_start = redis_client.get(f"{prefix}:window_start")
                open_time = redis_client.get(f"{prefix}:open_time")
                half_open_success = redis_client.get(f"{prefix}:half_open_success")
                half_open_failure = redis_client.get(f"{prefix}:half_open_failure")
                
                state_str = state.decode('utf-8') if state else 'closed'
                deadlock_count_int = int(deadlock_count) if deadlock_count else 0
                
                stats[db_name] = {
                    'state': state_str,
                    'deadlock_count': deadlock_count_int,
                    'window_start': float(window_start) if window_start else time.time(),
                    'open_time': float(open_time) if open_time else None,
                    'is_circuit_open': state_str == 'open',
                    'half_open_success': int(half_open_success) if half_open_success else 0,
                    'half_open_failure': int(half_open_failure) if half_open_failure else 0,
                    'alert_level': 'normal'
                }
        except Exception as e:
            logger.error(f"获取熔断器统计信息失败: {e}")
    else:
        for db_name in MYAPS_DBSET_LIST:
            stats[db_name] = {
                'state': 'unknown',
                'deadlock_count': 0,
                'is_circuit_open': False,
                'alert_level': 'normal'
            }
    
    report = {
        'timestamp': datetime.now().isoformat(),
        'databases': {},
        'alerts': [],
        'summary': {
            'total_deadlocks': 0,
            'circuit_open_count': 0,
            'high_risk_databases': []
        }
    }
    
    alert_threshold = 5
    
    for db_name, db_stats in stats.items():
        deadlock_count = db_stats['deadlock_count']
        is_circuit_open = db_stats['is_circuit_open']
        
        report['databases'][db_name] = {
            'deadlock_count': deadlock_count,
            'state': db_stats['state'],
            'is_circuit_open': is_circuit_open,
            'alert_level': 'normal',
            'half_open_success': db_stats.get('half_open_success', 0),
            'half_open_failure': db_stats.get('half_open_failure', 0)
        }
        
        report['summary']['total_deadlocks'] += deadlock_count
        
        if is_circuit_open:
            report['summary']['circuit_open_count'] += 1
            report['databases'][db_name]['alert_level'] = 'critical'
            report['alerts'].append({
                'database': db_name,
                'level': 'critical',
                'message': f"数据库 {db_name} 熔断器已触发，死锁次数: {deadlock_count}"
            })
        elif deadlock_count >= alert_threshold:
            report['summary']['high_risk_databases'].append(db_name)
            report['databases'][db_name]['alert_level'] = 'warning'
            report['alerts'].append({
                'database': db_name,
                'level': 'warning',
                'message': f"数据库 {db_name} 死锁次数较高: {deadlock_count}（阈值: {alert_threshold}）"
            })
    
    return report


@router.get("/deadlock/history",
    tags=["监控 - 死锁"],
    summary="死锁历史")
async def get_deadlock_history(hours: int = 24):
    """
    获取死锁历史趋势数据（用于图表展示）
    
    Args:
        hours: 查询最近多少小时的数据，默认24小时
    
    Returns:
        {
            "timeline": [...],
            "deadlocks": [...],
            "circuit_opens": [...]
        }
    """
    from apps.common.utils.redis_pool_manager import get_redis_client
    
    redis_client = get_redis_client()
    
    if not redis_client:
        return {
            "timeline": [],
            "deadlocks": [],
            "circuit_opens": []
        }
    
    try:
        history_key = "myaps:deadlock:history"
        history_data = redis_client.lrange(history_key, 0, -1)
        
        if not history_data:
            return {
                "timeline": [],
                "deadlocks": [],
                "circuit_opens": []
            }
        
        timeline = []
        deadlocks = []
        circuit_opens = []
        
        cutoff_time = datetime.now() - timedelta(hours=hours)
        
        for item in history_data:
            try:
                data = json.loads(item.decode('utf-8'))
                timestamp = datetime.fromisoformat(data['timestamp'])
                
                if timestamp >= cutoff_time:
                    timeline.append(data['timestamp'])
                    deadlocks.append(data.get('total_deadlocks', 0))
                    circuit_opens.append(data.get('circuit_open_count', 0))
            except Exception as e:
                logger.debug(f"解析死锁历史数据失败: {e}")
                continue
        
        return {
            "timeline": timeline,
            "deadlocks": deadlocks,
            "circuit_opens": circuit_opens
        }
    except Exception as e:
        logger.error(f"获取死锁历史数据失败: {e}")
        return {
            "timeline": [],
            "deadlocks": [],
            "circuit_opens": []
        }


# ========== 服务管理端点 ==========

_RESTART_COOLDOWN = 43200
_RESTART_COOLDOWN_KEY = "myaps:restart:cooldown"
_RESTART_FAIL_PREFIX = "myaps:restart:fail:"
_RESTART_FAIL_LIMIT = 10
_RESTART_FAIL_WINDOW = 300

_last_restart_time = 0.0  # Redis 不可用时的内存降级
_last_fail_count = 0
_last_fail_window_start = 0.0


def _get_cooldown_remaining(now: float) -> int:
    """获取重启冷却剩余秒数，优先 Redis，不可用时回退内存"""
    try:
        client = get_redis_client()
        if client is not None:
            ttl = client.ttl(_RESTART_COOLDOWN_KEY)
            if ttl is not None and ttl > 0:
                return int(ttl)
    except Exception:
        pass
    return max(0, int(_RESTART_COOLDOWN - (now - _last_restart_time)))


def _set_cooldown(now: float) -> None:
    """记录重启时间，写入 Redis 并设置 TTL，同时更新内存降级值"""
    global _last_restart_time
    _last_restart_time = now
    try:
        client = get_redis_client()
        if client is not None:
            client.setex(_RESTART_COOLDOWN_KEY, _RESTART_COOLDOWN, int(now))
    except Exception:
        pass


def _restart_fail_key(ip: str) -> str:
    """失败计数 Redis 键名（按客户端 IP 隔离）"""
    return f"{_RESTART_FAIL_PREFIX}{ip}"


def _is_fail_blocked(ip: str) -> bool:
    """判断是否已触发失败锁定"""
    try:
        client = get_redis_client()
        if client is not None:
            count = client.get(_restart_fail_key(ip))
            return count is not None and int(count) > _RESTART_FAIL_LIMIT
    except Exception:
        pass
    return _last_fail_count > _RESTART_FAIL_LIMIT


def _record_fail(ip: str, now: float) -> None:
    """记录一次密码校验失败（窗口内计数，超时自动清零）"""
    global _last_fail_count, _last_fail_window_start
    try:
        client = get_redis_client()
        if client is not None:
            key = _restart_fail_key(ip)
            count = client.incr(key)
            if count == 1:
                client.expire(key, _RESTART_FAIL_WINDOW)
            return
    except Exception:
        pass
    if now - _last_fail_window_start > _RESTART_FAIL_WINDOW:
        _last_fail_count = 0
        _last_fail_window_start = now
    _last_fail_count += 1


def _reset_fail(ip: str) -> None:
    """校验成功后清零失败计数"""
    global _last_fail_count
    _last_fail_count = 0
    try:
        client = get_redis_client()
        if client is not None:
            client.delete(_restart_fail_key(ip))
    except Exception:
        pass


@router.post("/restart",
    tags=["OM"],
    summary="重启服务")
async def restart_service(request: Request):
    """
    重启服务

    鉴权二选一：
    1. 请求体带 ADMIN_PASSWORD 明文（监控面板传统路径）
    2. 请求头携带有效 om session token（X-Om-Token，om 页桥接路径）——
       om login 已完成 HMAC(password, nonce) 校验，持有效 token 视同已知管理员密码
    进程退出后由 Docker restart: unless-stopped / gunicorn master / NSSM / dev_bat 自动拉起
    """
    import os as _os

    client_ip = request.client.host if request.client else "unknown"
    now = time.time()

    # 失败次数锁定：超过阈值直接拒绝，防止暴力破解
    if _is_fail_blocked(client_ip):
        return JSONResponse(
            status_code=429,
            content={"success": False, "error": "too_many_attempts"}
        )

    # token 鉴权桥接：无效 token 或未携带 token 时走明文密码路径
    if not _om_verify_token(request):
        from core.settings import ADMIN_PASSWORD

        try:
            body = await request.json()
            password = body.get("password", "")
        except Exception:
            password = ""

        if not ADMIN_PASSWORD:
            return JSONResponse(
                status_code=403,
                content={"success": False, "error": "restart_not_enabled"}
            )

        if not hmac.compare_digest(password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")):
            _record_fail(client_ip, now)
            return JSONResponse(
                status_code=401,
                content={"success": False, "error": "wrong_password"}
            )

    _reset_fail(client_ip)

    remaining = _get_cooldown_remaining(now)
    if remaining > 0:
        return JSONResponse(
            status_code=429,
            content={"success": False, "error": "cooldown", "remaining_seconds": remaining}
        )

    _set_cooldown(now)

    logger.warning("服务重启", "管理员触发", "正在执行优雅关闭...")

    try:
        from apps.common.utils.event_helpers import shutdown_event_helpers
        shutdown_event_helpers()
    except Exception as e:
        logger.fail("重启清理", "event_helpers", str(e))

    try:
        from apps.common.utils.thread_pool_manager import global_pool_manager
        global_pool_manager.shutdown_all(wait=False, cancel_futures=True)
    except Exception as e:
        logger.fail("重启清理", "thread_pool", str(e))

    try:
        from apps.common.utils.resource_monitor import resource_monitor
        resource_monitor.stop_monitoring()
    except Exception as e:
        logger.fail("重启清理", "resource_monitor", str(e))

    logger.warning("服务重启", "优雅关闭完成", "进程即将退出")

    # 先返回响应，再由后台任务触发进程退出，避免 HTTP 响应未发送即被终止
    async def _trigger_exit():
        await asyncio.sleep(0.5)
        _os._exit(0)

    # Docker 场景：走旁路容器销毁重建（而非单纯进程退出）。
    # 原因：原地重启（docker restart）是重启同一容器，Docker 不会重新执行
    # env_file 注入，且 load_dotenv(override=False) 阻止 .env 新值覆盖已注入环境
    # 变量，导致 .env 修改不生效。销毁重建让 Docker 重新注入 env_file，新配置
    # 才能生效。旁路容器模式（见 _rebuild_container_via_sibling docstring）
    # 解决「容器内 compose up 会 stop 自身容器连带杀死 compose 客户端」问题。
    # 非 Docker 场景（Windows nssm / Linux dev_server.sh）保持进程退出 + 守护
    # 拉起的现有逻辑——这些环境没有 docker.sock，.env 由 shell 环境变量直读。
    _self_ref = _resolve_self_container_ref()
    if _self_ref:
        _self_info = _docker_inspect(_self_ref)
        _running_id = (_self_info or {}).get("Image", "")
        if _running_id:
            # compose 重建用的镜像引用必须取 Config.Image（创建容器时的 tag
            # 引用，如 gitea.chaoge.xyz/...:master）而非 Image（sha256 镜像
            # ID）——compose 会把 sha256:<64hex> 归一化为 docker.io/library/
            # sha256:<64hex> 并尝试 pull，导致重建失败、重启目标落空
            _image_ref = ((_self_info or {}).get("Config", {}) or {}).get(
                "Image", "") or _running_id
            logger.warning("服务重启", "Docker 场景",
                           "走旁路容器销毁重建，使 .env 新配置生效")

            async def _docker_restart_bg():
                # 先让 200 响应发出（与 _trigger_exit 同模式）：后续
                # _rebuild_container_via_sibling 内含同步 docker 子进程调用
                # （rm 15s / run 60s 超时上限），不得在响应发出前阻塞事件循环
                await asyncio.sleep(0.5)
                try:
                    # 成功路径：旁路容器的 compose up 会 stop 旧容器 → 本进程
                    # 连带杀死，观察窗口自然中断，下面的 _os._exit 不会执行
                    await _rebuild_container_via_sibling(
                        _running_id, _image_ref, force_recreate=True)
                except Exception as e:
                    # 失败路径：旁路容器启动失败或 compose up 秒级报错。
                    # 旧容器保持运行（fail-safe），杀进程让 Docker restart 拉起
                    # 同一个旧容器（等价原地重启，.env 未生效但服务不中断）
                    logger.fail("旁路重建", "失败", str(e))
                    await asyncio.sleep(0.5)
                    _os._exit(0)

            asyncio.create_task(_docker_restart_bg())
        else:
            # 容器定位成功但 inspect 失败（极端情况），回退进程退出
            asyncio.create_task(_trigger_exit())
    else:
        # 非 Docker 场景：纯进程退出，由 NSSM / dev_server.sh / docker restart 拉起
        asyncio.create_task(_trigger_exit())

    return JSONResponse(
        status_code=200,
        content={"success": True, "cooldown_seconds": _RESTART_COOLDOWN}
    )


# ============================================================
# 轻量运维（om.html）：鉴权模块（challenge-response + session token）
# ============================================================

import hmac as _hmac
import hashlib as _hashlib
import secrets as _secrets

# Session 配置
_OM_SESSION_TTL = 1200          # 20 分钟
_OM_CHALLENGE_TTL = 300         # nonce 5 分钟过期
_OM_SESSIONS = {}               # token -> {expires: float}
# 进程启动时间戳（Unix 秒）。部署链路用：前端 pollHealth 探到 /health 200 后，
# 调 /deploy/current 读此值，对比 bundle 上传前的时间戳，判断 nssm restart 是否真的执行了。
_PROCESS_STARTED_AT = time.time()
_OM_CHALLENGES = {}             # nonce -> {expires: float}

# 失败锁定（复用 /restart 的失败记录函数）
_OM_FAIL_PREFIX = "om_auth_fail:"
_OM_FAIL_WINDOW = 600          # 10 分钟窗口
_OM_FAIL_MAX = 5                # 最多 5 次失败


def _om_fail_key(ip: str) -> str:
    return f"{_OM_FAIL_PREFIX}{ip}"


def _om_is_fail_blocked(ip: str) -> bool:
    """10 分钟内失败 >= 5 次则锁定。"""
    try:
        client = get_redis_client()
        if client is not None:
            count = client.get(_om_fail_key(ip))
            return count is not None and int(count) >= _OM_FAIL_MAX
    except Exception:
        pass
    return False


def _om_record_fail(ip: str) -> None:
    try:
        client = get_redis_client()
        if client is not None:
            key = _om_fail_key(ip)
            count = client.incr(key)
            if count == 1:
                client.expire(key, _OM_FAIL_WINDOW)
            return
    except Exception:
        pass


def _om_reset_fail(ip: str) -> None:
    try:
        client = get_redis_client()
        if client is not None:
            client.delete(_om_fail_key(ip))
    except Exception:
        pass


def _om_cleanup_expired() -> None:
    """清理过期的 challenges 和 sessions（惰性，每次请求时顺带执行）。"""
    now = time.time()
    expired_nonces = [k for k, v in _OM_CHALLENGES.items() if v["expires"] < now]
    for k in expired_nonces:
        del _OM_CHALLENGES[k]
    expired_tokens = [k for k, v in _OM_SESSIONS.items() if v["expires"] < now]
    for k in expired_tokens:
        del _OM_SESSIONS[k]


def _get_admin_password() -> str:
    """动态读取 ADMIN_PASSWORD，优先用环境变量，缺失时从 .env 文件补读（兼容 NSSM 等服务场景）。"""
    import os
    pwd = os.getenv("ADMIN_PASSWORD", "").strip()
    if pwd:
        return pwd
    # 兜底：从 .env 文件直接解析（NSSM 启动时可能未加载 .env）
    try:
        from core.settings import BASE_DIR
        env_path = BASE_DIR / ".env"
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("ADMIN_PASSWORD="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


@router.get("/om/auth/status", tags=["om-auth"])
async def om_auth_status():
    """返回运维页鉴权状态（是否启用）。"""
    return {"success": True, "enabled": bool(_get_admin_password())}


@router.get("/om/auth/challenge", tags=["om-auth"])
async def om_auth_challenge(request: Request):
    """生成一次性 nonce（challenge），5 分钟过期。"""
    pwd = _get_admin_password()
    if not pwd:
        return JSONResponse(status_code=403, content={"success": False, "error": "auth_not_enabled"})

    _om_cleanup_expired()
    nonce = _secrets.token_hex(16)
    _OM_CHALLENGES[nonce] = {"expires": time.time() + _OM_CHALLENGE_TTL}
    return {"success": True, "nonce": nonce, "expires_in": _OM_CHALLENGE_TTL}


@router.post("/om/auth/login", tags=["om-auth"])
async def om_auth_login(request: Request):
    """验证 HMAC(nonce, password)，成功签发 session token。"""
    ADMIN_PASSWORD = _get_admin_password()
    if not ADMIN_PASSWORD:
        return JSONResponse(status_code=403, content={"success": False, "error": "auth_not_enabled"})

    client_ip = request.client.host if request.client else "unknown"
    if _om_is_fail_blocked(client_ip):
        await audit_write("om", "POST", "/monitor/api/om/auth/login", 429, client_ip, "login_locked")
        return JSONResponse(status_code=429, content={"success": False, "error": "too_many_attempts"})

    try:
        body = await request.json()
        nonce = body.get("nonce", "")
        hmac_result = body.get("hmac", "")
    except Exception:
        nonce, hmac_result = "", ""

    _om_cleanup_expired()
    if nonce not in _OM_CHALLENGES:
        _om_record_fail(client_ip)
        return JSONResponse(status_code=400, content={"success": False, "error": "invalid_or_expired_nonce"})

    # 计算正确 HMAC 并对比（key=ADMIN_PASSWORD, msg=nonce，与前端 hmacSha256Hex(password, nonce) 一致）
    expected = _hmac.new(ADMIN_PASSWORD.encode(), nonce.encode(), _hashlib.sha256).hexdigest()
    del _OM_CHALLENGES[nonce]  # nonce 一次性用掉

    if not _hmac.compare_digest(expected, hmac_result):
        _om_record_fail(client_ip)
        await audit_write("om", "POST", "/monitor/api/om/auth/login", 401, client_ip, "login_wrong_password")
        return JSONResponse(status_code=401, content={"success": False, "error": "wrong_password"})

    _om_reset_fail(client_ip)

    token = _secrets.token_hex(32)
    expires = time.time() + _OM_SESSION_TTL
    _OM_SESSIONS[token] = {"expires": expires}

    await audit_write("om", "POST", "/monitor/api/om/auth/login", 200, client_ip, "login_ok")
    return {
        "success": True,
        "token": token,
        "expires_at": int(expires),
        "ttl": _OM_SESSION_TTL,
    }


def _om_verify_token(request: Request) -> bool:
    """校验请求头中的 X-Om-Token 是否有效。"""
    token = request.headers.get("X-Om-Token", "")
    if not token:
        return False
    _om_cleanup_expired()
    session = _OM_SESSIONS.get(token)
    if not session:
        return False
    return session["expires"] > time.time()


# ============================================================
# 轻量运维（om.html）：部署更新
# ============================================================

# 部署进度全局状态（供前端轮询）
_deploy_progress = {
    "active": False,        # 是否有部署进行中
    "step": "idle",         # 当前步骤
    "step_label": "",       # 当前步骤中文描述
    "percent": 0,           # 完成百分比 0-100
    "message": "",          # 附加信息
    "done": False,          # 是否已结束
    "success": None,        # 结束结果 True/False
    "error": "",            # 错误信息
    "warnings": [],         # 非致命告警（如 .env 回读校验失败）
    "flow": "",             # 部署流程标识（bundle/docker/tar），前端据此启用步骤缓动
    "restarted": True,      # 本次部署是否会重启进程（同版本短路时为 False，前端据此跳过「重新登录」过渡）
}

# .env 写入回读校验失败的统一告警文案（bind mount 错位时宿主机侧修复指引）
_ENV_MISALIGN_WARN = (".env 回读校验失败（bind mount 可能错位），请在宿主机执行 "
                      "`docker compose up -d --no-deps --force-recreate app` 重建容器")


def _load_deploy_warnings() -> list:
    """读取落盘的部署告警（跨进程重启持久，供 /deploy/status 合并返回）。

    旁路重建会 stop 当前容器，进程重启后 _deploy_progress 重新初始化，
    主升级路径产生的告警必须落盘才能在重启后仍被轮询到。
    """
    from core.settings import BASE_DIR
    try:
        data = json.loads((BASE_DIR / "storage" / "deploy_warnings.json")
                          .read_text(encoding="utf-8"))
        return list(data) if isinstance(data, list) else []
    except Exception:
        return []


def _append_deploy_warning(msg: str):
    """追加一条部署告警到落盘文件（去重，进程重启后仍可见）。"""
    from core.settings import BASE_DIR
    try:
        f = BASE_DIR / "storage" / "deploy_warnings.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        warns = _load_deploy_warnings()
        if msg not in warns:
            warns.append(msg)
        f.write_text(json.dumps(warns, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        logger.warning("部署告警落盘失败", str(e))


def _clear_deploy_warnings():
    """清空落盘的部署告警（新部署开始时调用）。"""
    from core.settings import BASE_DIR
    try:
        (BASE_DIR / "storage" / "deploy_warnings.json").write_text(
            "[]", encoding="utf-8")
    except Exception:
        pass

# 部署步骤定义（百分比分配）
_BUNDLE_STEPS = [
    ("verify", "校验 bundle 完整性", 10),
    ("fetch", "拉取代码到本地", 40),
    ("conflict_check", "检测合并冲突", 60),
    ("reset", "对齐到 bundle 版本", 80),
    ("restart", "重启服务", 95),
    ("finished", "完成", 100),
]
_DOCKER_STEPS = [
    ("pull", "拉取镜像", 40),
    ("update_env", "更新 .env 配置", 60),
    ("recreate", "重建容器", 95),
    ("finished", "完成", 100),
]
_DOCKER_TAR_STEPS = [
    # percent 语义 = 步骤起点值：步骤执行期间前端按时间从该值缓动爬向区间上限
    # （区间终点见 om.html _DEPLOY_STEPS_PROFILE），完成 100% 由 _finish_deploy 统一置位。
    # 注意不要新增前端未维护的步骤名；wait_health 不设（recreate 后本进程随旧容器
    # 停止而终止，「等待服务恢复」由前端 pollHealth 兜底展示）。
    ("upload", "接收上传数据", 0),
    ("load", "加载镜像到本地", 5),
    ("verify_image", "校验加载出的镜像", 35),
    ("update_env", "更新 .env 配置", 50),
    ("recreate", "重建容器", 65),
    ("finished", "完成", 100),
]


def _set_deploy_step(step_key: str, steps: list, message: str = ""):
    """更新部署进度状态。"""
    for i, (key, label, percent) in enumerate(steps):
        if key == step_key:
            _deploy_progress["active"] = True
            _deploy_progress["step"] = step_key
            _deploy_progress["step_label"] = label
            _deploy_progress["percent"] = percent
            _deploy_progress["message"] = message
            break


def _finish_deploy(success: bool, error: str = ""):
    """标记部署结束。"""
    _deploy_progress["active"] = False
    _deploy_progress["done"] = True
    _deploy_progress["success"] = success
    _deploy_progress["error"] = error
    if success:
        _deploy_progress["percent"] = 100


def _detect_runtime_env() -> dict:
    """检测运行环境（docker / linux / windows），供部署端点复用。"""
    import os
    import sys
    import platform
    from pathlib import Path

    in_docker = Path("/.dockerenv").exists()
    if not in_docker:
        try:
            cgroup = Path("/proc/1/cgroup").read_text(errors="ignore")
            if "docker" in cgroup or "containerd" in cgroup:
                in_docker = True
        except Exception:
            pass

    is_windows = sys.platform.startswith("win") or platform.system() == "Windows"

    # Windows 下进一步区分 NSSM 服务（simple_deploy.bat）还是 bat 前台（dev_run.bat）
    windows_variant = None
    if is_windows:
        # 服务名从 .env 的 SERVICE_NAME 读取（非必要不改），默认 MyAPS_API
        svc_name = os.getenv("SERVICE_NAME", "MyAPS_API")
        try:
            import subprocess
            r = subprocess.run(
                ["sc", "query", svc_name],
                capture_output=True, text=True, timeout=5,
            )
            windows_variant = "nssm" if r.returncode == 0 else "dev_bat"
        except Exception:
            windows_variant = "dev_bat"

    if in_docker:
        mode = "docker"
    elif is_windows:
        mode = "windows"
    else:
        mode = "linux"

    return {
        "mode": mode,
        "windows_variant": windows_variant,
        "pid": os.getpid(),
        "is_windows": is_windows,
    }


@router.get("/deploy/current", tags=["om"])
async def deploy_current(request: Request):
    """
    返回当前部署状态：运行环境 + git 版本（非 docker）/ 当前镜像 tag（docker）。
    供 om.html「🚀 部署更新」页签展示。
    """
    if not _om_verify_token(request):
        return JSONResponse(status_code=401, content={"success": False, "error": "unauthorized"})

    from core.settings import BASE_DIR

    env = _detect_runtime_env()
    data = {
        "mode": env["mode"],
        "windows_variant": env["windows_variant"],
    }

    # 镜像名：docker 模式取环境变量（由 docker-compose.yml 注入），
    # 其他模式从 .env 解析，仍无则取 docker-compose.yml 的默认值，供 om 页打包命令展示
    import os
    docker_image = os.environ.get("DOCKER_IMAGE", "")
    if not docker_image:
        try:
            for line in (BASE_DIR / ".env").read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("DOCKER_IMAGE="):
                    docker_image = line.split("=", 1)[1].strip()
                    break
        except Exception:
            pass
    if not docker_image:
        try:
            m = re.search(
                r"image:\s*\$\{DOCKER_IMAGE:-([^}]+)\}",
                (BASE_DIR / "docker-compose.yml").read_text(encoding="utf-8"),
            )
            if m:
                docker_image = m.group(1).strip()
        except Exception:
            pass
    data["docker_image"] = docker_image
    # 进程启动时间戳：前端部署链路用它判断 nssm restart 是否真的执行了
    data["process_started_at"] = _PROCESS_STARTED_AT

    # 部署权限预检：供前端置灰禁用远程升级入口
    perm = _check_deploy_permissions("docker" if env["mode"] == "docker" else "bundle")
    data["permission_ok"] = perm["ok"]
    data["permission_errors"] = perm["errors"]

    if env["mode"] == "docker":
        # 检测镜像仓库连通性（不可达时前端禁用在线拉取，仅保留 tar 上传）
        data["registry_reachable"] = _check_registry_reachable(docker_image)
        # 检测容器内是否有 docker CLI + sock（决定能否全自动）
        import shutil
        data["docker_cli_available"] = bool(shutil.which("docker"))
        data["docker_sock_available"] = __import__("pathlib").Path("/var/run/docker.sock").exists()
    else:
        # Linux/Windows 场景：读取 git 版本
        import subprocess
        try:
            r = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, cwd=str(BASE_DIR), timeout=5,
            )
            data["git_version"] = r.stdout.strip() if r.returncode == 0 else "unknown"
        except Exception:
            data["git_version"] = "unknown"

    return {"success": True, "data": data}


@router.get("/deploy/status", tags=["om"])
async def deploy_status(request: Request):
    """返回部署进度状态，供前端轮询。"""
    if not _om_verify_token(request):
        return JSONResponse(status_code=401, content={"success": False, "error": "unauthorized"})
    data = dict(_deploy_progress)
    # 合并落盘告警：旁路重建重启进程后内存字典已重置，落盘文件保证主路径
    # 的 .env 错位告警在重启后仍能被轮询展示
    disk_warns = _load_deploy_warnings()
    if disk_warns:
        merged = list(data.get("warnings") or [])
        merged += [w for w in disk_warns if w not in merged]
        data["warnings"] = merged
    return {"success": True, "data": data}


@router.post("/deploy/bundle", tags=["om"])
async def deploy_bundle(request: Request):
    """
    接收 git bundle 文件，执行：verify → fetch → 检测冲突 → reset --hard 对齐到 bundle 版本 → 重启。
    冲突时返回 409 + 冲突文件列表，前端弹窗询问是否强制对齐。
    仅 Linux / Windows 场景可用（Docker 无 .git 目录）。
    """
    if not _om_verify_token(request):
        return JSONResponse(status_code=401, content={"success": False, "error": "unauthorized"})

    import os
    import shutil
    import subprocess
    from pathlib import Path
    from core.settings import BASE_DIR

    env = _detect_runtime_env()
    if env["mode"] == "docker":
        raise HTTPException(status_code=400, detail="Docker 场景不支持 bundle 更新，请使用镜像拉取")

    # 权限预检：不足直接拒绝远程升级
    perm = _check_deploy_permissions("bundle")
    if not perm["ok"]:
        raise HTTPException(status_code=403, detail="当前用户权限不足，禁止远程升级: " + "; ".join(perm["errors"]))

    # 读取上传文件
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="未收到文件内容")
    if len(body) > 50 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="bundle 文件超过 50MB 限制")

    # 解析查询参数：force=true 时跳过冲突检测直接 reset --hard
    force = request.query_params.get("force", "").lower() in ("true", "1", "yes")

    # 写入临时文件
    tmp_bundle = BASE_DIR / "storage" / "tmp_deploy.bundle"
    tmp_bundle.parent.mkdir(parents=True, exist_ok=True)
    try:
        tmp_bundle.write_bytes(body)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"写入临时文件失败: {e}")

    # 注入临时 git identity（通过环境变量，不写 config 文件），避免 commit/merge 时报 identity unknown
    _git_env = os.environ.copy()
    _git_env["GIT_AUTHOR_NAME"] = "om-deploy"
    _git_env["GIT_AUTHOR_EMAIL"] = "om-deploy@localhost"
    _git_env["GIT_COMMITTER_NAME"] = "om-deploy"
    _git_env["GIT_COMMITTER_EMAIL"] = "om-deploy@localhost"

    def _git(args: list, timeout: int = 30):
        """执行 git 命令，返回 (returncode, stdout, stderr)。"""
        return subprocess.run(
            ["git"] + args,
            capture_output=True, text=True, cwd=str(BASE_DIR), timeout=timeout,
            env=_git_env,
        )

    # 重置进度状态
    _deploy_progress["done"] = False
    _deploy_progress["success"] = None
    _deploy_progress["error"] = ""
    _deploy_progress["warnings"] = []
    _clear_deploy_warnings()
    _deploy_progress["flow"] = "bundle"

    try:
        # 1) 完整性校验
        _set_deploy_step("verify", _BUNDLE_STEPS)
        r = _git(["bundle", "verify", str(tmp_bundle)])
        if r.returncode != 0:
            _finish_deploy(False, f"bundle 校验失败: {r.stderr.strip()}")
            raise HTTPException(status_code=400, detail=f"bundle 校验失败: {r.stderr.strip()}")

        # 2) fetch 到 FETCH_HEAD（不动工作区）
        _set_deploy_step("fetch", _BUNDLE_STEPS)
        r = _git(["fetch", str(tmp_bundle), "master"], timeout=120)
        if r.returncode != 0:
            _finish_deploy(False, f"git fetch 失败: {r.stderr.strip()}")
            raise HTTPException(status_code=400, detail=f"git fetch 失败: {r.stderr.strip()}")

        # 2.5) 同版本短路：bundle 与本地 HEAD 一致且非 force 时跳过 reset 与重启
        # （force 语义是「丢弃本地未提交改动并强制对齐」，即使版本一致也需执行 reset）
        fetch_head = _git(["rev-parse", "FETCH_HEAD"]).stdout.strip()
        current_head = _git(["rev-parse", "HEAD"]).stdout.strip()
        if not force and fetch_head and fetch_head == current_head:
            _deploy_progress["restarted"] = False  # 进程不重启，session token 仍有效，前端跳过重新登录过渡
            _finish_deploy(True)
            _deploy_progress["message"] = f"bundle 版本 {current_head[:7]} 与本地一致，跳过重启"
            return {
                "success": True,
                "message": f"版本一致（{current_head[:7]}），无需更新，已跳过重启",
                "data": {"new_version": current_head, "skipped": True, "restarted": False},
            }

        # 3) 检测冲突（非 force 模式）
        if not force:
            _set_deploy_step("conflict_check", _BUNDLE_STEPS)
            head = _git(["rev-parse", "HEAD"]).stdout.strip()
            merge_result = _git(["merge-tree", head, "FETCH_HEAD"])
            if "<<<<<<<" in merge_result.stdout:
                # 提取冲突文件列表
                conflict_files = [
                    line.strip() for line in merge_result.stdout.splitlines()
                    if line.startswith("<<<<<<<") or line.startswith("changed in both")
                ]
                _finish_deploy(False, "检测到合并冲突")
                raise HTTPException(
                    status_code=409,
                    detail=f"检测到合并冲突，本地代码将被覆盖。冲突文件：{', '.join(conflict_files[:10]) if conflict_files else '未知'}"
                )

        # 4) reset --hard 对齐到 bundle 版本（不产生 merge commit，直接对齐）
        _set_deploy_step("reset", _BUNDLE_STEPS)
        r = _git(["reset", "--hard", "FETCH_HEAD"])
        if r.returncode != 0:
            _finish_deploy(False, f"git reset 失败: {r.stderr.strip()}")
            raise HTTPException(status_code=400, detail=f"git reset 失败: {r.stderr.strip()}")

        new_version = _git(["rev-parse", "--short", "HEAD"]).stdout.strip()
        _set_deploy_step("restart", _BUNDLE_STEPS, f"新版本 {new_version}")
        # 标记部署完成：前端轮询到 done=True 后才推到 100% 并切到 pollHealth。
        # 漏调会导致前端永远卡在 restart 步（95%），直到 nssm restart 杀进程
        # 轮询中断，走网络中断探活逻辑，此时服务还没起来 → 误报失败
        _finish_deploy(True)
    finally:
        # 清理临时文件
        try:
            tmp_bundle.unlink()
        except Exception:
            pass

    # 5) 触发重启（延迟 0.5s，先返回响应）
    async def _restart_after_deploy():
        await asyncio.sleep(0.5)
        try:
            if env["mode"] == "linux":
                # Linux sh：调用 dev_server.sh restart
                subprocess.Popen(
                    ["bash", str(BASE_DIR / "scripts" / "dev_server.sh"), "restart"],
                    cwd=str(BASE_DIR),
                )
            elif env["mode"] == "windows":
                if env["windows_variant"] == "nssm":
                    # NSSM 服务：nssm.exe 不在系统 PATH，需用项目内完整路径调用。
                    # 关键：必须用 DETACHED_PROCESS 让 nssm.exe 脱离当前 uvicorn 进程树，
                    # 否则 nssm restart STOP 阶段会连带杀掉自己（它是服务进程的孙子进程），
                    # 导致 START 阶段没执行到，服务停了起不来。
                    nssm_exe = str(BASE_DIR / "scripts" / "nssm.exe")
                    svc_name = os.getenv("SERVICE_NAME", "MyAPS_API")
                    subprocess.Popen(
                        [nssm_exe, "restart", svc_name],
                        creationflags=subprocess.DETACHED_PROCESS,
                        close_fds=True,
                    )
                else:
                    # dev_run.bat：进程以非 0 退出码退出，由 bat 循环拉起（退出码 0 会被 bat 视为正常退出而终止循环）
                    os._exit(1)
        except Exception as e:
            logger.fail("部署重启", "restart", str(e))

    asyncio.create_task(_restart_after_deploy())

    return {
        "success": True,
        "message": f"代码已更新到 {new_version}，正在重启服务...",
        "data": {
            "new_version": new_version,
            "restarted": True,
            # bundle 处理时的进程启动时间戳。前端 pollHealth 探到 /health 200 后，
            # 调 /deploy/current 读新的 process_started_at 对比：
            #   新值 > 旧值 = 进程真重启了（nssm restart 成功）
            #   新值 == 旧值 = 进程没重启（nssm restart 失败，旧进程还活着）
            "process_started_at_before": _PROCESS_STARTED_AT,
        },
    }


def _docker_image_id(ref: str) -> str:
    """查询本地镜像 ID（docker inspect），失败返回空串。"""
    import subprocess
    try:
        r = subprocess.run(
            ["docker", "inspect", "--format", "{{.Id}}", ref],
            capture_output=True, text=True, timeout=10,
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _docker_inspect(ref: str):
    """docker inspect 封装，成功返回容器/镜像信息 dict，失败返回 None。"""
    import json as _json
    import subprocess as _sp
    try:
        r = _sp.run(["docker", "inspect", ref],
                    capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return _json.loads(r.stdout)[0]
    except Exception:
        pass
    return None


def _resolve_self_container_ref() -> str:
    """定位自身容器的 docker 引用（容器 ID 或名称），失败返回空串。

    单一信号均不可靠，按序尝试多策略，任一成功即返回：
    1. hostname 为 12~64 位纯十六进制 → 默认网络模式下的容器 ID
       （host 网络模式下 hostname 继承宿主机名，不满足十六进制特征）
    2. /proc/self/cgroup 解析 64 位容器 ID（cgroup v1 及部分 v2 场景；
       cgroup v2 隐私命名空间下可能为 '0::/'，解析不到则跳过）
    3. compose 固定容器名（APP_CONTAINER_NAME 配置项，默认 myaps_api）
    4. compose 服务标签过滤（docker ps -q --filter label=...service=app），
       恰好一个结果且其项目标签与 COMPOSE_PROJECT_NAME（默认 myaps_api）一致时采用；
       多个结果或项目不匹配说明存在多套容器并存/无关项目，放弃以免误定位
    """
    import re as _re
    import socket as _socket
    import subprocess as _sp

    # 容器名/项目名统一从 settings 读（与 docker-compose.yml 的插值同一来源）
    from core.settings import APP_CONTAINER_NAME, COMPOSE_PROJECT_NAME
    container_name = APP_CONTAINER_NAME
    project_name = COMPOSE_PROJECT_NAME

    # 1) hostname 特征
    hostname = _socket.gethostname()
    if _re.fullmatch(r"[0-9a-f]{12,64}", hostname) and _docker_inspect(hostname):
        return hostname
    # 2) cgroup 解析
    try:
        from pathlib import Path as _P
        cgroup = _P("/proc/self/cgroup").read_text(errors="ignore")
        m = _re.search(r"[0-9a-f]{64}", cgroup)
        if m and _docker_inspect(m.group(0)):
            return m.group(0)
    except Exception:
        pass
    # 3) compose 固定容器名
    if _docker_inspect(container_name):
        return container_name
    # 4) compose 服务标签过滤（唯一结果才采用）
    #    仅按 service=app 过滤可能命中同宿主机上其他 compose 项目的 app 容器
    #    （自身非 compose 部署时无标签不进结果集），故命中后校验项目标签与
    #    compose 文件 name 一致，不匹配则放弃以免误定位
    try:
        r = _sp.run(
            ["docker", "ps", "-q", "--filter", "label=com.docker.compose.service=app"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0:
            ids = r.stdout.split()
            if len(ids) == 1:
                info = _docker_inspect(ids[0])
                labels = (info or {}).get("Config", {}).get("Labels") or {}
                if info and labels.get("com.docker.compose.project") == project_name:
                    return ids[0]
    except Exception:
        pass
    return ""


def _running_container_image_id() -> str:
    """查询当前进程所在容器实际运行的镜像 ID（docker inspect .Image），失败返回空串。

    同版本短路的判断基线必须用它，而非 .env 的 DOCKER_IMAGE：两者可能因手动
    改过 .env 或上次重建被中断而不一致，以 .env 为基线会误判「一致」→ 跳过
    重建 → 前端假成功但容器仍跑旧镜像。
    失败（容器定位失败/inspect 异常等）返回空串，短路条件不成立 → 走正常
    重建，fail-safe。
    """
    ref = _resolve_self_container_ref()
    info = _docker_inspect(ref) if ref else None
    return (info or {}).get("Image", "")


async def _rebuild_container_via_sibling(cli_image: str, new_image: str, force_recreate: bool = False) -> None:
    """通过旁路容器执行 compose up 重建 app 容器（Docker 链路专用）。

    为什么不能用 Popen(compose up)：compose up 的第一步是 stop 旧容器，而旧容器
    正是当前进程所在容器——容器停止时其 PID namespace 内的所有进程（包括
    start_new_session/setsid 分离出去的 compose 客户端）都会被内核连带杀死，
    重建流程必然中断（Docker 环境已 3 次复现：Conflict / 容器未重建 / 遗弃在
    Created）。setsid 只能脱离进程组与会话，无法逃离 PID namespace，因此
    Linux 原生（dev_server.sh）与 Windows（NSSM）可用，容器内不可用。

    解决方案（Watchtower 自更新同款模式）：借助 docker.sock 启动一个与 app
    容器平级的旁路容器，由它在容器外执行 compose up，生命周期不受旧容器停止
    影响。执行顺序天然安全：旁路容器先创建并运行 → 它的 compose up 才会 stop
    旧容器 → 本进程与 docker run 客户端随后被杀时，重建已由旁路容器接管。
    若旁路容器启动失败或其内部 compose 报错，旧容器保持运行，服务不中断
    （fail-safe）。

    注意：docker run -d 的返回码只覆盖容器创建/启动，不反映容器内 compose 的
    执行结果。因此启动后设有观察窗口轮询旁路容器退出码：compose 在窗口内
    失败（缺 compose 文件、插值报错、插件缺失等，均秒级失败）时，取其日志
    尾部抛出 RuntimeError，由调用方 _finish_deploy(False) 反显到前端；compose
    成功路径下本进程会随旧容器被 stop 而终止，无需（也无法）报告成功。

    参数:
        cli_image: 旁路容器使用的镜像（取当前运行镜像——部署链路所在镜像必定
                   含 docker CLI 与 compose 插件，Dockerfile 已于 build 阶段安装）
        new_image: 本次要部署的镜像（透传给 compose 进程环境，优先于 .env 插值）
        force_recreate: 是否强制重建容器（docker compose up --force-recreate）。
                        原地重启场景需要 True——仅靠 compose up 幂等检测不会
                        重建已存在容器，导致 Docker 不重新执行 env_file 注入，
                        .env 修改不生效。
    """
    import subprocess as _sp

    # 1) 定位自身容器，读取 compose 项目名与挂载表（旁路容器需 1:1 复刻挂载，
    #    才能以相同的项目目录与卷源执行 compose）
    #    注意不能用 socket.gethostname() 直接当容器 ID：host 网络模式下
    #    hostname 继承自宿主机，须走多策略解析链
    self_ref = _resolve_self_container_ref()
    if not self_ref:
        raise RuntimeError(
            "无法定位自身容器（host 网络 + cgroup v2 场景下 hostname/cgroup "
            "均不可用，且 compose 容器名/服务标签未命中），重建中止（旧容器保持运行）")
    info = _docker_inspect(self_ref)
    if info is None:
        raise RuntimeError(f"inspect 自身容器失败: {self_ref}")
    project = (info.get("Config", {}).get("Labels") or {}).get(
        "com.docker.compose.project", "")
    if not project:
        raise RuntimeError(
            "自身容器缺少 com.docker.compose.project 标签，无法确定重建项目名")
    workdir = info.get("Config", {}).get("WorkingDir") or "/app"
    mounts = [m for m in (info.get("Mounts") or [])
              if m.get("Source") and m.get("Destination")
              and str(m["Source"]).startswith("/")]  # 命名卷（Source 非路径）不复制

    # 2) 组装旁路容器：sock + 自身全部 bind mount + compose 项目名/镜像环境。
    #    不用 --rm：compose 失败时需保留容器取日志定位原因；残留由下次部署
    #    前的预清理（docker rm -f）兜底。
    sib_name = "myaps-rebuild"
    _sp.run(["docker", "rm", "-f", sib_name],
            capture_output=True, text=True, timeout=15)
    cmd = ["docker", "run", "-d", "--name", sib_name,
           "-v", "/var/run/docker.sock:/var/run/docker.sock"]
    seen = {"/var/run/docker.sock:/var/run/docker.sock"}
    for m in mounts:
        spec = f"{m['Source']}:{m['Destination']}"
        if m.get("RW") is False:
            spec += ":ro"
        if spec not in seen:
            seen.add(spec)
            cmd += ["-v", spec]
    if project:
        cmd += ["-e", f"COMPOSE_PROJECT_NAME={project}"]
    cmd += ["-e", f"DOCKER_IMAGE={new_image}",
            "-w", workdir, "--entrypoint", "/usr/bin/docker", cli_image,
            "compose", "-f", f"{workdir}/docker-compose.yml",
            "up", "-d", "--no-deps"]
    if force_recreate:
        cmd.append("--force-recreate")
    cmd.append("app")

    # 3) 启动旁路容器（-d 立即返回；重建由旁路容器异步执行）
    r = _sp.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"启动旁路重建容器失败: {r.stderr.strip()[:200]}")
    logger.info("容器重建", "旁路容器已接管",
                f"compose 将在旁路容器中重建 app（{new_image}）")
    _deploy_progress["message"] = "旁路容器已接管，等待重建结果…"

    # 4) 观察窗口：轮询旁路容器退出码，把秒级失败（compose 文件缺失、插值
    #    报错、插件缺失等）在返回前捕获并反显到前端；compose 成功路径下本
    #    进程会随旧容器被 stop 而终止，观察窗口自然结束，由前端 pollHealth
    #    推进模态框终态。窗口超时视为重建仍在进行，照常返回。
    deadline = time.time() + 20
    while time.time() < deadline:
        await asyncio.sleep(2)
        s = _sp.run(
            ["docker", "inspect", "-f", "{{.State.Status}}|{{.State.ExitCode}}",
             sib_name],
            capture_output=True, text=True, timeout=15,
        )
        if s.returncode != 0:
            break  # 容器不存在（被外部清理）→ 无法判定，交给部署链路后续状态
        status, _, code = s.stdout.strip().partition("|")
        if status != "running":
            if code == "0":
                break  # compose 已正常退出（旧容器大概率已被替换）
            logs = _sp.run(["docker", "logs", "--tail", "20", sib_name],
                           capture_output=True, text=True, timeout=15)
            tail = " / ".join((logs.stdout + logs.stderr).strip().splitlines()[-5:])
            raise RuntimeError(
                f"旁路容器内重建失败（exit {code}）: {tail[:300]}")


def _check_deploy_permissions(mode: str) -> dict:
    """部署前权限预检：当前进程用户对更新链路所需资源是否具备足够权限。

    mode: "bundle"（Linux/Windows 代码包更新）| "docker"（镜像拉取/tar 更新）
    返回 {"ok": bool, "errors": [失败原因...]}
    """
    import os
    import shutil
    import subprocess
    from core.settings import BASE_DIR

    errors = []

    # 公共：storage 目录可写（临时 bundle/tar 落盘）
    storage = BASE_DIR / "storage"
    try:
        storage.mkdir(parents=True, exist_ok=True)
    except Exception:
        errors.append(f"storage 目录不可创建: {storage}")
    if storage.is_dir() and not os.access(storage, os.W_OK):
        errors.append(f"storage 目录无写权限: {storage}（当前用户 uid={os.geteuid()}）")

    if mode == "bundle":
        git_dir = BASE_DIR / ".git"
        if not git_dir.is_dir():
            errors.append(".git 目录不存在（bundle 更新依赖 git 仓库）")
        elif not os.access(git_dir, os.W_OK):
            errors.append(f".git 目录无写权限（fetch/reset 需要写入）: {git_dir}")
        if not os.access(BASE_DIR, os.W_OK):
            errors.append(f"项目目录无写权限（reset --hard 需覆盖文件）: {BASE_DIR}")
        if not shutil.which("git"):
            errors.append("git 命令不可用")
        sh = BASE_DIR / "scripts" / "dev_server.sh"
        if not sh.is_file():
            errors.append(f"重启脚本不存在: {sh}")
        elif not os.access(sh, os.R_OK):
            errors.append(f"重启脚本不可读（经 bash 执行需读取权限）: {sh}")
    elif mode == "docker":
        # docker sock 实际可用性（含权限校验）：docker info 必须成功
        if not shutil.which("docker"):
            errors.append("容器内无 docker CLI")
        else:
            try:
                r = subprocess.run(
                    ["docker", "info", "--format", "ok"],
                    capture_output=True, text=True, timeout=5,
                )
                if r.returncode != 0:
                    errors.append(
                        "docker 守护进程不可访问（权限不足或 sock 不通）: "
                        + (r.stderr.strip()[:120] or f"exit={r.returncode}")
                    )
            except Exception as e:
                errors.append(f"docker 命令执行异常: {e}")
        if shutil.which("docker-compose"):
            pass  # v1 独立二进制可用
        else:
            # v2 插件回退：docker compose 必须可用（旁路容器内的重建命令依赖镜像内的 compose 插件）
            try:
                r = subprocess.run(
                    ["docker", "compose", "version"],
                    capture_output=True, text=True, timeout=5,
                )
                if r.returncode != 0:
                    errors.append(
                        "docker compose 插件不可用（无独立 docker-compose 二进制且插件异常）: "
                        + (r.stderr.strip()[:120] or f"exit={r.returncode}")
                    )
            except Exception as e:
                errors.append(f"docker compose 插件探测异常: {e}")
        env_path = BASE_DIR / ".env"
        if env_path.is_file() and not os.access(env_path, os.W_OK):
            errors.append(f".env 无写权限（需更新 DOCKER_IMAGE）: {env_path}")

    return {"ok": not errors, "errors": errors}


def _check_registry_reachable(image: str, timeout: float = 3.0) -> bool:
    """从镜像名解析 registry 地址并做 TCP 连通性探测。

    无 registry 前缀（首段不含 . 或 :）视为 Docker Hub，探测 registry-1.docker.io。
    """
    import socket
    if not image:
        return False
    first = image.split("/", 1)[0]
    if "/" not in image or ("." not in first and ":" not in first):
        host, port = "registry-1.docker.io", 443
    else:
        host, _, port_s = first.partition(":")
        try:
            port = int(port_s) if port_s else 443
        except ValueError:
            port = 443
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _set_env_docker_image(env_path, new_image: str) -> bool:
    """更新 .env 中的 DOCKER_IMAGE 配置项（不存在则追加）。

    返回回读校验是否通过：False 表示容器内写入后回读不到目标值，
    说明 bind mount 错位（容器内文件被 docker cp 污染为覆盖层副本）。
    """
    if not env_path.is_file():
        return True
    env_content = env_path.read_text()
    if "DOCKER_IMAGE=" in env_content:
        env_content = re.sub(r"^DOCKER_IMAGE=.*$", f"DOCKER_IMAGE={new_image}",
                             env_content, flags=re.MULTILINE)
    else:
        env_content += f"\nDOCKER_IMAGE={new_image}\n"
    env_path.write_text(env_content)

    # 回读校验：与 save_config_file 同一逻辑——容器内写入若落到覆盖层副本，
    # 回读时 DOCKER_IMAGE 仍是旧值。
    try:
        written_back = env_path.read_text()
        if f"DOCKER_IMAGE={new_image}" in written_back:
            return True
        logger.warning(
            ".env 写入后回读未找到 DOCKER_IMAGE 新值",
            f"预期 DOCKER_IMAGE={new_image}",
            "bind mount 可能错位，请在宿主机执行 "
            "`docker compose up -d --no-deps --force-recreate app` 重建容器",
        )
        return False
    except Exception as e:
        logger.warning(".env 回读校验异常", str(e))
        return True


@router.post("/deploy/docker", tags=["om"])
async def deploy_docker(request: Request):
    """
    Docker 场景：输入镜像 tag → 拉取 → 改 .env DOCKER_IMAGE → docker-compose up -d --no-deps app。
    容器内无 docker CLI / sock 时降级为指引文本。
    """
    if not _om_verify_token(request):
        return JSONResponse(status_code=401, content={"success": False, "error": "unauthorized"})

    import os
    import re
    import shutil
    import subprocess
    from pathlib import Path
    from core.settings import BASE_DIR

    env = _detect_runtime_env()
    if env["mode"] != "docker":
        raise HTTPException(status_code=400, detail="当前环境非 Docker，请勿使用此端点")

    # 权限预检：不足直接拒绝远程升级
    perm = _check_deploy_permissions("docker")
    if not perm["ok"]:
        raise HTTPException(status_code=403, detail="当前用户权限不足，禁止远程升级: " + "; ".join(perm["errors"]))

    # 解析请求体
    try:
        body = await request.json()
        tag = body.get("tag", "").strip()
    except Exception:
        tag = ""

    if not tag:
        raise HTTPException(status_code=400, detail="请提供镜像 tag")

    # tag 白名单校验（防注入）
    if not re.match(r"^[A-Za-z0-9._\-:/]+$", tag):
        raise HTTPException(status_code=400, detail="tag 包含非法字符")

    # 检测 docker CLI + sock
    if not shutil.which("docker") or not Path("/var/run/docker.sock").exists():
        # 降级：返回手动指引
        current_image = os.environ.get("DOCKER_IMAGE", "")
        if not current_image:
            raise HTTPException(status_code=500, detail="未配置 DOCKER_IMAGE 环境变量，无法生成手动指引")
        return {
            "success": True,
            "auto_available": False,
            "manual_command": (
                f"docker pull {current_image.split(':')[0]}:{tag} && "
                f"DOCKER_IMAGE={current_image.split(':')[0]}:{tag} docker-compose up -d --no-deps app"
            ),
        }

    # 全自动流程
    # 重置进度状态
    _deploy_progress["done"] = False
    _deploy_progress["success"] = None
    _deploy_progress["error"] = ""
    _deploy_progress["warnings"] = []
    _clear_deploy_warnings()
    _deploy_progress["flow"] = "docker"

    try:
        # 1) 拉取镜像
        _set_deploy_step("pull", _DOCKER_STEPS)
        current_image = os.environ.get("DOCKER_IMAGE", "")
        if not current_image:
            _finish_deploy(False, "未配置 DOCKER_IMAGE 环境变量")
            raise HTTPException(status_code=500, detail="未配置 DOCKER_IMAGE 环境变量，请检查 docker-compose.yml")
        registry = current_image.rsplit(":", 1)[0]  # 去掉旧 tag
        new_image = f"{registry}:{tag}"

        # 同版本短路基线：必须在 docker pull 之前采样。
        # 1) 基线取「实际运行容器的镜像 ID」而非 .env 的 DOCKER_IMAGE——两者可能
        #    因手动改 .env 或上次重建中断而不一致，以 .env 为基线会误判一致、
        #    跳过重建、前端假成功（bug 已复现）。
        # 2) 必须在 pull 之前采样：new tag 与当前 tag 相同时，pull 会覆盖同一
        #    引用，pull 之后按引用名查到的已是新 ID。
        running_id = _running_container_image_id()

        r = subprocess.run(
            ["docker", "pull", new_image],
            capture_output=True, text=True, timeout=300,
        )
        if r.returncode != 0:
            _finish_deploy(False, f"镜像拉取失败: {r.stderr.strip()}")
            raise HTTPException(status_code=500, detail=f"镜像拉取失败: {r.stderr.strip()}")

        # 1.5) 同版本短路：拉取的镜像 ID 与运行容器镜像 ID 一致时跳过 .env 改写与重建
        new_id = _docker_image_id(new_image)
        if new_id and new_id == running_id:
            _deploy_progress["restarted"] = False  # 进程不重启，session token 仍有效，前端跳过重新登录过渡
            _finish_deploy(True)
            _deploy_progress["message"] = "镜像与当前运行版本一致，跳过重建"
            # 顺带对齐 .env，避免其长期偏离实际运行版本
            env_ok = _set_env_docker_image(BASE_DIR / ".env", new_image)
            if not env_ok:
                _append_deploy_warning(_ENV_MISALIGN_WARN)
            return {
                "success": True,
                "message": f"镜像 {new_image} 与当前运行版本一致，无需更新，已跳过重建",
                "data": {"new_image": new_image, "skipped": True},
            }

        # 2) 修改 .env 中的 DOCKER_IMAGE
        _set_deploy_step("update_env", _DOCKER_STEPS)
        env_ok = _set_env_docker_image(BASE_DIR / ".env", new_image)
        if not env_ok:
            # .env 写入错位不阻断升级（旁路重建仍会执行）；告警落盘，进程随
            # 旧容器停止而重启后仍可经 /deploy/status 轮询到
            _append_deploy_warning(_ENV_MISALIGN_WARN)

        # 3) 重建容器：必须由旁路容器执行（见 _rebuild_container_via_sibling docstring——
        #    compose up 会 stop 当前所在容器，PID namespace 整体销毁，容器内任何客户端都无法存活）
        #    旁路镜像优先用运行容器镜像 ID（本地必存在且含 docker CLI），
        #    查询失败时回退 .env 引用
        _set_deploy_step("recreate", _DOCKER_STEPS, new_image)
        try:
            await _rebuild_container_via_sibling(running_id or current_image, new_image)
        except Exception as e:
            # fail-safe：旁路容器启动失败时旧容器仍在运行，服务不中断，明确报错
            _finish_deploy(False, f"重建失败: {e}")
            raise HTTPException(status_code=500, detail=f"重建失败: {e}")
        _finish_deploy(True)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"部署失败: {e}")

    return {
        "success": True,
        "auto_available": True,
        "message": f"镜像已拉取 ({new_image})，容器正在重建...",
        "data": {"new_image": new_image},
    }


@router.post("/deploy/docker/tar", tags=["om"])
async def deploy_docker_tar(request: Request):
    """
    Docker 场景：上传 docker save 导出的镜像 tar 文件 → docker load → 改 .env DOCKER_IMAGE
    → docker-compose up -d --no-deps app。适用于无外网 Registry 访问能力的离线环境。
    可选查询参数 tag：指定后将加载出的镜像重打 tag 到当前 registry 地址下。
    """
    if not _om_verify_token(request):
        return JSONResponse(status_code=401, content={"success": False, "error": "unauthorized"})

    import os
    import subprocess
    from pathlib import Path
    from core.settings import BASE_DIR

    env = _detect_runtime_env()
    if env["mode"] != "docker":
        raise HTTPException(status_code=400, detail="当前环境非 Docker，请使用 Bundle 更新")

    # 权限预检：不足直接拒绝远程升级
    perm = _check_deploy_permissions("docker")
    if not perm["ok"]:
        raise HTTPException(status_code=403, detail="当前用户权限不足，禁止远程升级: " + "; ".join(perm["errors"]))

    # 读取上传文件（docker save 镜像包通常数百 MB～数 GB，放宽到 3GB）
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="未收到文件内容")
    if len(body) > 3 * 1024 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="镜像 tar 文件超过 3GB 限制")

    # 可选 tag 重打（防注入校验，与 deploy/docker 保持一致）
    tag = request.query_params.get("tag", "").strip()
    if tag and not re.match(r"^[A-Za-z0-9._\-:/]+$", tag):
        raise HTTPException(status_code=400, detail="tag 包含非法字符")

    # 检测 docker CLI + sock
    import shutil
    if not shutil.which("docker") or not Path("/var/run/docker.sock").exists():
        return {
            "success": True,
            "auto_available": False,
            "manual_command": (
                "容器内无 docker 操作权限，请在宿主机手动执行：\n"
                "1) 将镜像 tar 拷贝到宿主机任意目录\n"
                "2) docker load -i <镜像包>.tar\n"
                "3) docker images 查看加载出的镜像名\n"
                f"4) DOCKER_IMAGE=<镜像名> docker-compose up -d --no-deps app"
            ),
        }

    # 重置进度状态
    _deploy_progress["done"] = False
    _deploy_progress["success"] = None
    _deploy_progress["error"] = ""
    _deploy_progress["warnings"] = []
    _clear_deploy_warnings()
    _deploy_progress["flow"] = "tar"
    _set_deploy_step("upload", _DOCKER_TAR_STEPS)

    tmp_tar = BASE_DIR / "storage" / "tmp_deploy_image.tar"
    tmp_tar.parent.mkdir(parents=True, exist_ok=True)
    try:
        try:
            tmp_tar.write_bytes(body)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"写入临时文件失败: {e}")

        # 同版本短路基线：必须在 docker load 之前采样，且基线取「实际运行容器的
        # 镜像 ID」而非 .env 的 DOCKER_IMAGE——两者可能因手动改 .env 或上次重建
        # 中断而不一致，以 .env 为基线会误判一致、跳过重建、前端假成功（已复现）。
        # docker load 还会把同名 repo:tag 引用覆盖指向新镜像，load 之后按引用名
        # 查到的已是新 ID，无法再代表「当前运行版本」。
        running_id = _running_container_image_id()

        # 1) docker load 加载镜像（把实际包大小写进 message，让用户对耗时有预期）
        size_mb = len(body) / (1024 * 1024)
        _set_deploy_step("load", _DOCKER_TAR_STEPS, f"包大小 {size_mb:.1f}MB，加载中…")
        r = subprocess.run(
            ["docker", "load", "-i", str(tmp_tar)],
            capture_output=True, text=True, timeout=600,
        )
        if r.returncode != 0:
            _finish_deploy(False, f"镜像加载失败: {r.stderr.strip()}")
            raise HTTPException(status_code=500, detail=f"镜像加载失败: {r.stderr.strip()}")

        # 1.5) 解析加载出的镜像名
        _set_deploy_step("verify_image", _DOCKER_TAR_STEPS)
        loaded = re.findall(r"Loaded image:\s*(\S+)", r.stdout)
        if not loaded:
            _finish_deploy(False, "无法从 docker load 输出解析镜像名")
            raise HTTPException(status_code=500, detail="无法从 docker load 输出解析镜像名，请确认 tar 为 docker save 导出")
        image = loaded[-1]

        # 2) 可选：重打 tag 到当前 registry 地址下
        current_image = os.environ.get("DOCKER_IMAGE", "")
        if tag and current_image:
            registry = current_image.rsplit(":", 1)[0]
            retagged = f"{registry}:{tag}"
            r = subprocess.run(
                ["docker", "tag", image, retagged],
                capture_output=True, text=True, timeout=30,
            )
            if r.returncode == 0:
                image = retagged

        # 2.5) 同版本短路：加载出的镜像 ID 与运行容器镜像 ID 一致时跳过 .env 改写与重建
        loaded_id = _docker_image_id(image)
        if loaded_id and loaded_id == running_id:
            _deploy_progress["restarted"] = False  # 进程不重启，session token 仍有效，前端跳过重新登录过渡
            _finish_deploy(True)
            _deploy_progress["message"] = "镜像与当前运行版本一致，跳过重建"
            # 顺带对齐 .env，避免其长期偏离实际运行版本
            env_ok = _set_env_docker_image(BASE_DIR / ".env", image)
            if not env_ok:
                _append_deploy_warning(_ENV_MISALIGN_WARN)
            return {
                "success": True,
                "message": f"镜像 {image} 与当前运行版本一致，无需更新，已跳过重建",
                "data": {"new_image": image, "skipped": True},
            }

        # 3) 修改 .env 中的 DOCKER_IMAGE
        _set_deploy_step("update_env", _DOCKER_TAR_STEPS)
        env_ok = _set_env_docker_image(BASE_DIR / ".env", image)
        if not env_ok:
            # .env 写入错位不阻断升级（旁路重建仍会执行）；告警落盘，进程随
            # 旧容器停止而重启后仍可经 /deploy/status 轮询到
            _append_deploy_warning(_ENV_MISALIGN_WARN)

        # 4) 重建容器：必须由旁路容器执行（见 _rebuild_container_via_sibling docstring）
        #    旁路镜像优先用运行容器镜像 ID（本地必存在且含 docker CLI），查询失败时回退 .env 引用
        _set_deploy_step("recreate", _DOCKER_TAR_STEPS, image)
        try:
            await _rebuild_container_via_sibling(running_id or current_image, image)
        except Exception as e:
            # fail-safe：旁路容器启动失败时旧容器仍在运行，服务不中断，明确报错
            _finish_deploy(False, f"重建失败: {e}")
            raise HTTPException(status_code=500, detail=f"重建失败: {e}")
        _finish_deploy(True)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"部署失败: {e}")
    finally:
        try:
            tmp_tar.unlink()
        except Exception:
            pass

    return {
        "success": True,
        "auto_available": True,
        "message": f"镜像已加载 ({image})，容器正在重建...",
        "data": {
            "new_image": image,
            "process_started_at_before": _PROCESS_STARTED_AT,
        },
    }

