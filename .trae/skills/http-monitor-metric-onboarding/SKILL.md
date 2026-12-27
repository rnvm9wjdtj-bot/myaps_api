---
name: http-monitor-metric-onboarding
description: Add/verify HTTP monitor metrics across model, SQLite migration, collector, hourly API, and Chart.js. Use for monitor fields, traffic bytes, HTTP I/O charts, or 新增监控字段与流量口径排查。
---

# HTTP 监控指标全链路接入

适用于 `apps/common/monitor/` 中 HTTP 出入站监控字段、流量字节、hourly 聚合和 Overview 趋势图的新增、修改与口径排查。业务 MySQL/PostgreSQL 表、租户 `project_files/` 业务逻辑不适用本流程。

## 1. 先冻结统计口径

先画清数据流，再改代码：

- 入站：客户端 → FastAPI 中间件 → `api_requests`。
- 出站：本服务 → 外部 HTTP → `outbound_api_requests`。
- 同一字节不能在相邻链路上重复相加；“请求体/响应体”必须按当前表的 HTTP 方向定义，不能把代理转发量与入站接收量混在同一字段。

字节字段当前约定：

| 表 | 请求体列 | 响应体列 |
|---|---|---|
| `api_requests`（入站） | `payload_size` | `response_size` |
| `outbound_api_requests`（出站外呼） | `payload_size` | `response_size` |

hourly SQL 复用通用别名，含义会随表变化：

- `inbound_bytes = SUM(payload_size)`：在入站表是“入站请求体”，在出站表是“出站请求体”。
- `outbound_bytes = SUM(response_size)`：在入站表是“入站响应体”，在出站表是“出站响应体”。

## 2. 持久化与幂等迁移

1. 在 `apps/common/monitor/models.py` 的对应 Tortoise 模型增加 `fields.IntField(null=True, description=...)`。
2. 同步 `scripts/migrate/monitor/monitor_tables.sql`，保证新库建表包含该列。
3. 已有 SQLite 库的增量列迁移放在 `core/database.py` 的 `ensure_sqlite_monitor_tables()`：
   - 使用 `_ensure_column_exists(cursor, table, column, "INTEGER")`，它返回 `bool` 表示“本次是否新增列”。
   - 只有新增列时才执行一次历史回填，避免每次启动全表扫描。
   - 文本 body 回填使用 SQLite `LENGTH(body)`；`body IS NULL` 的行保持 size 为 `NULL`，与“无 body 即无大小”的口径一致。
   - 迁移函数是 `async def`，独立验证时用 `asyncio.run(ensure_sqlite_monitor_tables())`。
4. 监控数据在独立 SQLite 文件，不涉及 MySQL/PostgreSQL 迁移。真实路径以 `core.database.SQLITE_DB_PATH` 为准（通常是 `storage/local_data.sqlite3`）；`SQLITE_FILE` 是逻辑连接名（如 `local_data`），不是文件路径。

## 3. 采集落库

- 入站链路在 `apps/common/monitor/middleware.py`：确认真实 `request_bytes/response_bytes` 已传给 collector 的 `request_size/response_size`。
- 出站链路在 `apps/common/monitor/collectors/outbound_http_collector.py`：异步 `record_request` 和同步 `record_request_sync` 两个方法都要改，漏一个会导致部分运行模式无数据。
- `http_client_wrapper.py` 已优先按真实 bytes 计算 size；collector 中保留兜底：调用方未传或传 0 时，用截断后 body 的 `len()`，无 body 存 `None`。
- 落库 dict 的键必须与模型列名一致（如 `payload_size`、`response_size`）。

## 4. hourly 聚合与接口

- 聚合在 `apps/common/monitor/storage.py` 的 `_query_single_hour_bucket()`。只有确实具备对应列的表才能加入字节聚合分支；其他监控表保持零值占位。
- `_hourly_sqlite()` 会透传 bucket，`_empty_hourly()` 提供零值结构；通常不需要改 service。
- 接口：
  - 入站：`GET /monitor/api/http`
  - 出站：`GET /monitor/api/outbound-http`（不是 `/outbound-http/metrics`）
- 两接口的 `summary_24h.hourly[]` 应包含 `hour/requests/errors/inbound_bytes/outbound_bytes`。
- 出站 summary 固定带 `extra_where="AND is_internal = 0"`；不要把内部健康检查混入外呼口径。

## 5. 前端图表与顶部卡片

主文件：`static/monitor/js/monitor.js`。

- 缓存：`_inboundHourlyCache`、`_outboundHourlyCache`，两者最终传入 `updateHttpIoTrendChart(inbound, outbound)`。
- 截至本 skill 创建时，HTTP I/O 图有 8 个 dataset：
  - `[0]` 入站正常柱，`[1]` 入站错误柱
  - `[2]` 出站正常柱，`[3]` 出站错误柱
  - `[4]` 入站请求体线，`[5]` 入站响应体线
  - `[6]` 出站请求体线，`[7]` 出站响应体线
- 颜色按方向：入站蓝 `#87ceeb`，出站绿 `#98fb98`；实线表示请求体，虚线 `borderDash: [6, 4]` 表示响应体。修改顺序时必须同步更新初始化、`updateHttpIoTrendChart()` 和 tooltip `footer` 的索引注释。
- 顶部汇总表四个格子的历史命名容易误导，按业务口径映射：
  - `http-total-inbound`：入站请求体
  - `http-total-outbound`：入站响应体
  - `outbound-total-request`：出站请求体
  - `outbound-total-response`：出站响应体
- 卡片字节优先用 `_sumHourlyBytes(summary_24h.hourly, key)` 求和，与总请求数、趋势图保持同为 24h DB 聚合；collector 内存 `summary.total_*_bytes` 仅作为无 hourly 时的兜底，因为进程重启会清零。
- 优先复用已有 i18n key（如 `monitor.metric.request_body/response_body`）。确需新增文案时，同步修改 `static/lib/i18n/zh-CN.js`、`en-US.js`、`de-DE.js`。
- tooltip 是 canvas 绘制，行数过多会被裁剪；新增指标优先合并为紧凑行，不要恢复成长列表。
- y2 轴继续使用 `_formatShortBytes()`，全 0 数据也要避免负指数访问单位数组，防止出现 `819undefined`。

## 6. 验证闭环

### Python 静态检查

```bash
cd /data/opt/myaps_api
./venv/bin/python3 -m py_compile \
  apps/common/monitor/models.py \
  core/database.py \
  apps/common/monitor/collectors/outbound_http_collector.py \
  apps/common/monitor/storage.py
```

导入 app 模块或读取 `core.settings` 前先加载环境变量：

```bash
set -a && source .env 2>/dev/null; set +a
```

### 迁移与真实库校验

```bash
./venv/bin/python3 - <<'PY'
import asyncio, sqlite3
from core.database import ensure_sqlite_monitor_tables, SQLITE_DB_PATH

asyncio.run(ensure_sqlite_monitor_tables())  # 再跑一次验证幂等
conn = sqlite3.connect(str(SQLITE_DB_PATH))
print([r[1] for r in conn.execute("PRAGMA table_info(outbound_api_requests)")])
print(conn.execute("""
  SELECT COUNT(*), COALESCE(SUM(payload_size),0), COALESCE(SUM(response_size),0)
  FROM outbound_api_requests
""").fetchone())
conn.close()
PY
```

回填校验要点：size 的 SUM 应与对应 `LENGTH(body)` 的 SUM 一致；body 为 NULL 的行 size 也应为 NULL；第二次迁移数值不变。

### 服务与接口

- 优先使用 `./scripts/dev_server.sh stop|start|restart|status|logs`。
- 若当前 Shell 沙箱中脚本报告启动成功但进程随后被回收，使用脱离会话的方式启动：

```bash
cd /data/opt/myaps_api
set -a && source .env 2>/dev/null; set +a
setsid nohup env PORT=8001 GUNICORN_BIND=0.0.0.0:8001 GUNICORN_WORKERS=1 \
  ./venv/bin/python -m gunicorn -c scripts/deploy/gunicorn.conf.py main:app \
  >> logs/dev_server.log 2>&1 < /dev/null &
```

下一次独立 Shell 调用再检查 `pgrep -af "gunicorn.*main:app"`、`ss -ltnp | grep 8001` 和 curl。

- 近 24h 没有出站外呼时，出站 hourly 为 0 是正常现象，不代表迁移失败。可直接用历史时间调用 `_query_single_hour_bucket("outbound_api_requests", hour_start, extra_where="AND is_internal = 0")`，并与手工 SQL 对照。

### 浏览器验证

使用 `integrated_code_mode` MCP 的 `Exec`，在其中 `await tools.browser_*`：

1. 打开 `http://localhost:8001/static/monitor/index.html?cb=<Date.now()>`，等待约 9 秒完成首轮轮询。
2. 用同步 XHR 拉取最新 `monitor.js?cb=...`，再 `new Function(source)` 做语法检查（环境中通常没有 node）。
3. 用 `Chart.getChart('http-io-trend-chart')` 检查 dataset 数量、labels 和每个 `datasets[i].data`。
4. 注入仿真 hourly 后，断言每个 dataset 等于对应输入序列；注入、`setActiveElements()`、`chart.update()`、`browser_take_screenshot()` 必须放在同一个 Exec 中连续完成，避免约 10 秒轮询覆盖仿真数据。
5. 截图后用 Read 查看图片，确认 tooltip 未裁剪、右轴无 `undefined`、实/虚线和颜色符合预期。
6. 用 `browser_console_messages` 检查 error/warning；返回文本需要从第一个 `[` 截取后再 `JSON.parse`。

## 7. 收尾边界

- 只有用户明确要求时才执行 git commit；提交信息使用中文。
- 工作区可能存在用户自己的 `project_files/SMSSGTC/client.py` 等改动，不要触碰、暂存或提交。
- 最终回复用中文说明：改动文件、迁移/回填结果、接口与浏览器验证、真实数据时间窗口、硬刷新提示，以及未提交状态。
