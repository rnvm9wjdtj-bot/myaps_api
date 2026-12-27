---
name: mds-schema-drift-onboarding
description: MDS PostgreSQL staging 表的启动只读 schema 漂移检测、drift-status 缓存接口与前端待迁移徽标的接入、维护和排障。用于新增 staging 模型或字段后存量库不生效、启动漂移告警、迁移后徽标不刷新、右下角迁移隐藏入口等场景。不用于自动执行 DDL、删列改类型或版本化迁移。
---

# MDS PostgreSQL 表结构启动漂移检测与迁移徽标

适用于 `apps/data_opt/mds/` 下 MDS staging 模组的 ORM 模型与 PostgreSQL 存量表结构漂移的检测、告警、缓存接口和前端提示。业务 MySQL 账套库、监控 SQLite 库、租户 `project_files/` 业务逻辑不适用本流程。

## 1. 先冻结方案边界

本技能对应**方案 A：启动只读漂移检测**，数据流固定为：

```
应用启动（Tortoise 初始化后）→ ModelDiffer 只读查 information_schema
  → 写日志 + 进程内缓存报告 → GET /api/mds/migrate/drift-status
  → MDS 页面红色"N 项待迁移"徽标 → 点击复用手动迁移权限/确认流程
```

不可逾越的边界：

- **只检测和告警，绝不自动执行 DDL**。自动迁移（方案 B）与版本化迁移（方案 C）均未获批准，不要借"修复"之名引入。
- MDS PostgreSQL 迁移域是**纯手动**的：`VersionManager` 全仓无实例化，`scripts/migrate/auto_migrate.py` 不存在；唯一执行通道是隐藏入口 → `/api/mds/migrate/diff` → `/api/mds/migrate/execute`。
- 不要把 `apps/common/monitor/` 的 SQLite 自动迁移模式（`_ensure_column_exists`、建表时回填）照搬到 PostgreSQL。
- 检测能力与 `ModelDiffer` 现状保持一致：**只发现"模型有、库无"的列以及缺失表**；不检测类型/长度差异、不删列、不做数据回填。

## 2. 改动前必须知道的域事实

- **路由挂载链**：`migrate_router`（prefix `/migrate`，见 `apps/data_opt/mds/migrations/migrate_router.py`）→ `apps/data_opt/mds/staging_routers.py` include 到 `/mds` → `core/routes_register.py` 挂到 `/api`。完整端点为 `/api/mds/migrate/{check-permission,diff,drift-status,execute,versions}`。
- **纳管表集合**：`STAGING_MODEL_MAPPING` 由 `apps/data_opt/mds/staging_cleaner.py` 的 `STAGING_TABLE_CONFIG` 推导（当前 7 张模型表）；`ensure_config_initialized()` 幂等，检测前必须先调。
- **缺表时的建表来源**：`ModelDiffer.diff()` 优先解析 `scripts/migrate/staging/staging_tables.sql` 中对应表的建表段（保留索引、注释、`DO $$ ... END $$` 版本登记块），SQL 文件缺失才降级为动态 `CREATE TABLE`。
- **无 PG 配置即跳过**：`core.settings.THIS_DB_NAME` 为空表示该租户没有独立 PostgreSQL；检测函数返回 `None`，接口返回 `status="skipped"`，这是正常分支而非错误。
- **独立脚本的 Tortoise 坑**：`get_db_connection_safely()` 在 `Tortoise._inited` 为假时会走 `db_init_manager.wait_for_init()` 并最终抛出 FastAPI `HTTPException`。任何不起完整 app 的脚本，必须先 `Tortoise.init(...)` 初始化 PG 连接，不能直接调 `ModelDiffer`。
- **MDS 页面是动态渲染的**：浏览器访问的页面是 `GET /mds`，由 `core/routes_register.py` 的 `render_mds_index()` 读取 `static/mds/index.html` 并替换 `{cards}`、`{modules_config}` 占位符。直接打开静态文件 `/static/mds/index.html` 时占位符不被替换，内联脚本会报错；前端验证一律走 HTTP `/mds`。
- **隐藏迁移入口的安全机制不要破坏**：`#migrateTriggerZone` 是右下角 120×120 固定区，`#migrateBtn` 默认 `disabled + opacity:0 + pointer-events:none`，鼠标悬停满 5 秒才解锁。漂移徽标是独立的**常显提示通道**，但点击后必须调用既有的 `handleMigrateClick()`（权限校验 → `/diff` → 确认弹窗），不得让徽标直接调 `/execute`。
- `static/mds/js/migrate-controller.js` 是 IIFE，仅 `return { init, refreshDriftBadge }`；其中文案全部硬编码中文，**没有** i18n 三语文件，无需改 `static/lib/i18n/`。`index.html` 引用该 JS 不带版本 query，改动后要提示用户 Ctrl+F5 硬刷新。

## 3. 已落地的实现地图（维护入口）

| 文件 | 关键符号与职责 |
| --- | --- |
| `apps/data_opt/mds/migrations/model_diff.py` | `_latest_drift_report` 进程内缓存、`get_latest_drift_report()`、`check_staging_schema_drift()`：函数内导入 `STAGING_MODEL_MAPPING/ensure_config_initialized` 规避循环导入；`asyncio.wait_for(..., 20s)`；超时与所有异常都兜底成 `status="error"` 报告并写缓存，不抛出；报告明细精简为 `table/db_field/sql_type` 且最多保留 50 条 |
| `core/lifespan.py` | 检测挂在"Tortoise ORM 已初始化"日志之后、DB 查询 hook 安装之前；外层再套 `asyncio.wait_for(..., 25s)` 与 try/except，任何失败只 warning，不阻断启动 |
| `apps/data_opt/mds/migrations/migrate_router.py` | `GET /drift-status`：缓存优先；缓存为 `None` 时现场 `await check_staging_schema_drift()` 降级；仍为 `None` 返回 `status="skipped"`。`POST /execute` 在两个出口刷新缓存：零差异提前返回分支、DDL 循环完成后的成功返回前 |
| `static/mds/index.html` | `#migrateTriggerZone` 内的 `#migrateDriftBadge`，默认 `display:none`，红底白字圆角固定在右下角 |
| `static/mds/js/migrate-controller.js` | `API.driftStatus`、`cacheDOM()` 缓存徽标、徽标 click/keydown 复用 `handleMigrateClick`、`renderDriftBadge()`（仅 `status==="drift" && total_fields>0` 显示"N 项待迁移"，ok/error/skipped 一律隐藏）、`checkDriftBadge()`（fetch 失败静默）、`init()` 不 await 调用一次、`executeMigration` 成功后的 `setTimeout` 内再刷一次 |

缓存一致性是最容易回归的点：**任何新的 DDL 执行路径完成后，都必须重新 `await check_staging_schema_drift()`**，否则徽标要等进程重启才会消失。

## 4. 常见变更的操作规则

1. **模型新增字段、存量库不生效**（`CREATE TABLE IF NOT EXISTS` 不会给已存在的表加列，这是本技能要解决的典型痛点）：
   - 同步修改 `apps/data_opt/mds/staging_models.py` 模型与 `scripts/migrate/staging/staging_tables.sql`（保证新库建表即含新列）；
   - 存量库不手工改库：部署后由启动检测在日志和徽标中报出，管理员通过隐藏入口或 `/diff`、`/execute` 手动 ADD COLUMN。
2. **新增一张纳管 staging 表**：在 `STAGING_TABLE_CONFIG` 登记（自动推导 `STAGING_MODEL_MAPPING`）、在 `staging_models.py` 加模型、在 `staging_tables.sql` 加建表段；检测、接口、徽标自动覆盖，不需要改检测函数。
3. **调整徽标展示**：只改 `#migrateDriftBadge` 样式与 `renderDriftBadge()`；保持"非 drift 必隐藏"，error/skipped 不允许显示红点造成误报；点击行为保持走 `handleMigrateClick()`。
4. **调整启动挂载位置**：检测必须在 `Tortoise._inited` 为真之后（当前位于 `core/lifespan.py` 等待循环与成功日志之后），不得前移到 `register_tortoise` 之前；保持只读、超时、全异常兜底三要素。
5. **报告字段变更**：缓存报告是 `/drift-status` 与前端之间的契约，核心字段为 `checked_at/status/database/total_tables/total_fields/truncated/differences[]`；增字段可以，删改 `status` 取值或 `total_fields` 语义时同步改 `renderDriftBadge()`。

## 5. 验证闭环

### 5.1 Python 静态编译

```bash
cd /data/opt/myaps_api
./venv/bin/python3 -m py_compile \
  apps/data_opt/mds/migrations/model_diff.py \
  apps/data_opt/mds/migrations/migrate_router.py \
  core/lifespan.py
```

### 5.2 函数级实测（不起完整 app，首选）

导入 `core.settings` 前必须先加载 `.env`。用最小 Tortoise 配置只初始化 PostgreSQL 连接，再直接驱动检测函数与路由函数：

```bash
cd /data/opt/myaps_api
set -a && source .env 2>/dev/null; set +a
./venv/bin/python3 - <<'PY'
import asyncio
from tortoise import Tortoise
from core.settings import THIS_DB_NAME
from core.database import connections

async def main():
    assert THIS_DB_NAME, "未配置 THIS_DB_NAME，跳过本实测"
    await Tortoise.init(config={
        "connections": {THIS_DB_NAME: connections[THIS_DB_NAME]},
        "apps": {"mds": {"models": ["apps.data_opt.mds.staging_models"],
                         "default_connection": THIS_DB_NAME}},
    })
    from apps.data_opt.mds.migrations.model_diff import (
        check_staging_schema_drift, get_latest_drift_report)
    from apps.data_opt.mds.migrations.migrate_router import get_drift_status

    report = await check_staging_schema_drift()
    assert report and report["status"] in ("ok", "drift", "error")
    assert get_latest_drift_report() is report  # 已写缓存
    resp = await get_drift_status(None)         # request 形参未使用
    assert resp["success"] == 1
    assert resp["data"]["status"] == report["status"]
    await Tortoise.close_connections()
    print("OK", report["status"], report["total_tables"], report["total_fields"])

asyncio.run(main())
PY
```

需要验证 `drift`/`skipped` 分支而真实库恰好 0 差异时，直接给 `model_diff._latest_drift_report` 赋伪造报告调用 `get_drift_status(None)`，或把 `model_diff.THIS_DB_NAME` 临时置空验证 skipped；**不要为了造漂移对 PostgreSQL 执行 DDL**。

### 5.3 完整启动与 HTTP 验证（用临时端口，勿动 8001）

```bash
cd /data/opt/myaps_api
set -a && source .env 2>/dev/null; set +a
TRUNON_SCHEDULER=false TURNON_BINLOG_LISTENER=false \
  ./venv/bin/python3 -m uvicorn main:app --host 127.0.0.1 --port 8011
```

- 启动日志顺序应为：`✅ Tortoise ORM 已初始化` → `✅ MDS staging 表结构启动漂移检测通过…`（或漂移 WARNING）→ `DB 查询监测 hook 已安装`；检测异常时只出现 WARNING，应用仍启动完成。
- 另开终端验证接口：

```bash
curl -s http://127.0.0.1:8011/api/mds/migrate/drift-status
```

- 对 0 差异的库 `POST /api/mds/migrate/execute`（body `{"tables":[],"force":false}`）应返回"无需迁移"，随后再 GET 时 `checked_at` 被刷新，即证明执行路径的缓存失效生效（该分支不产生 DDL）。
- 验证结束立即停止临时实例并确认端口释放；**不要重启或停止 8001 上既有的 gunicorn/uvicorn 服务**，也不要复用会触发定时任务与 binlog 消费的默认环境变量。

### 5.4 前端 JS 验证（本机无 node 时）

- 先用编辑器诊断（GetDiagnostics）检查 `migrate-controller.js` 语法。
- 需要运行时验证时，把 quickjs 装到 `/tmp`（`./venv/bin/python3 -m pip install --target /tmp/jscheck quickjs`，不写入项目 venv），在 quickjs 中桩掉 `document.getElementById`（返回带 `style/textContent/addEventListener/setAttribute` 的假元素）、`fetch`（按 URL 返回 check-permission/diff/drift-status 的 JSON）、`bootstrap`、`alert`，`eval` 控制器源码后循环 `ctx.execute_pending_job()` 排空微任务。至少断言四条序列：init 后 ok 报告徽标 `display==="none"`；注入 `status:"drift",total_fields:2` 后显示文本"2 项待迁移"且 `display==="inline-block"`；派发徽标 click 后 fetch 链依次包含 `/migrate/check-permission` 与 `/migrate/diff`；恢复 ok 并调用 `refreshDriftBadge()` 后徽标重新隐藏。完成后删除 `/tmp/jscheck`。
- 内置浏览器 MCP 的浏览器实例可能与宿主机 `127.0.0.1` 网络不通（表现为 `ERR_CONNECTION_REFUSED`，即使 curl 正常）。遇到此情况不要反复重启服务，改用上述 quickjs 方案，或让用户在本机浏览器访问并 Ctrl+F5 硬刷新。
- 真实库为 0 差异时徽标隐藏是正确状态；drift 视觉与渲染逻辑用桩响应验证，不要为截图去改库结构。

## 6. 排障速查

| 现象 | 优先检查 |
| --- | --- |
| 启动日志没有漂移检测行 | 检测代码是否仍在 lifespan 的 Tortoise 等待循环之后；`THIS_DB_NAME` 是否为空（为空时是 info 跳过而非缺失） |
| 独立脚本卡在差异检测后超时报错 | 是否漏了 `Tortoise.init`；`get_db_connection_safely` 在未初始化时只会等待并抛 HTTPException |
| 接口一直返回旧报告/迁移后徽标不消失 | 是否走了未经 `/execute` 的其他 DDL 路径；该路径完成后有没有调用 `check_staging_schema_drift()` 重算缓存 |
| 接口返回 `status:"error"` | 看报告里的 `error` 字段与服务 WARNING 日志；常见为 PG 不可达、`staging_models` 导入失败、查询超过 20s |
| 徽标不显示但 `/diff` 有差异 | 徽标只认缓存报告的 `status==="drift"` 且 `total_fields>0`；确认 `/drift-status` 返回与 `/diff` 一致，并硬刷新浏览器加载新 JS |
| 打开 `/static/mds/index.html` 报 JS 错误 | 该文件是模板，`{modules_config}` 等占位符只有 `/mds` 路由会替换；改访问 `http://<host>:<port>/mds` |
