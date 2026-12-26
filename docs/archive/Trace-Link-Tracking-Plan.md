# 全链路 Trace 追踪实施方案

> 目标：让「外部事件（HTTP 入站）」与「内部事件（后台逻辑发起）」两类链路都能被一个统一的 `trace_id` 贯穿，
> 使历史页的时间线不再混排，可按链路下钻查看完整生命周期。
>
> 本文档为设计决策沉淀，指导后续落地实施。落地时按「阶段」分步执行，每步独立可验证。

---

## 1. 背景与问题

历史页（`static/monitor/history-logs.html`）的「时间线」页签，把 `api_requests` / `outbound_api_requests` / `system_logs`
三张 SQLite 表的数据按时间堆在一起展示。不同链路的日志与出入站请求相互混杂，无法单独追踪某一条连贯的业务链路。

**根因**：系统虽有 `api_requests.request_id`（UUID），但它只存在于入站那一行，没有透传到后续动作——

- 出站外呼 `outbound_api_requests` 无任何链路标识字段
- 业务日志 `system_logs` 无任何链路标识字段
- 后台发起的链路（定时任务、binlog 事件）根本不经过入站中间件，从未生成过这个 UUID

---

## 2. 链路入口分类（两类）

| 大类 | 子类 | 触发源 | 打戳点（框架层统一处理，业务零侵入） |
|---|---|---|---|
| **外部事件** | HTTP 入站 | 外部请求进 FastAPI | 入站中间件 |
| **内部事件** | ① 定时任务 | `cron_task` 调度（含补偿任务——补偿任务本质就是一个 cron_task，见 `project_files/JYHDXS/client.py:894`） | `cron_task` 装饰器内统一打戳 |
| | ② binlog 事件驱动 | MySQL 数据变更 → `binlog_listener` → `EVENT_AGGREGATOR` 攒批 → Redis `db_events` 队列 → 消费端 | handler 入口打戳 + 事件级透传 Redis + 消费端逐条 rebind |

**设计原则（两头原则）**：

- 第一头「界定链路」：只在 3 个框架入口打戳，业务代码零侵入。
- 第二头「消费链路」：出站外呼 wrapper、日志 DB handler 统一从 `contextvars` 读 trace_id 落库。
- 中间业务差异全部不管，trace_id 只是透明的贯穿键。

---

## 3. 数据模型变更

### 3.1 新增字段

| 表 | 字段 | 类型 | 说明 |
|---|---|---|---|
| `api_requests` | `trace_id` | `VARCHAR(20)` null | 链路追踪 ID（与其他两表同名字段对齐） |
| `outbound_api_requests` | `trace_id` | `VARCHAR(20)` null | 链路追踪 ID |
| `system_logs` | `trace_id` | `VARCHAR(20)` null | 链路追踪 ID |

- **长度取 20**：trace_id 统一用 **8 位 yyyymmdd 日期 + 短横「-」+ 8 位随机哈希 = 17 位短 ID**（例：`20261226-a3f9c2e1`），VARCHAR(20) 留 3 位余量给未来可选的 1 位链路类型前缀（如 `C20261226-a3f9c2e1`）。
  冲突率估算（生日悖论）：随机段 8 位十六进制 = 32bit ≈ 43 亿空间，按 15 天轮转、每日约 700~1000 条新 trace 计，单日冲突概率 ≈ 0.012%（约 1/8000 天），在本项目规模下可忽略。
- **短 ID 生成规则**（内部链路 / cron / binlog / HTTP 入站统一）：

```python
import secrets
from datetime import datetime

def new_trace_id() -> str:
    # yyyymmdd-xxxxxxxx，17位（8位日期 + 短横 + 8位随机）
    return f"{datetime.now():%Y%m%d}-{secrets.token_hex(4)}"
```

- **历史行不回填**：启发式猜补既不准又会制造「看似串对其实错」的数据，比 NULL 更危险。新列从 NULL 起步。
- **三表均建索引**：实际命名为 `idx_api_requests_trace_id`、`idx_outbound_trace_id`、`idx_logs_trace_id`（初期几乎全 NULL，体积极小）。

### 3.2 `api_requests` 双字段并存：`trace_id` 与 `request_id`

- **`trace_id`（新增）**：三表统一的链路追踪字段，HTTP 入站中间件也按 16 位短 ID 规则生成，使三表同名同规则。
- **`request_id`（保持不动）**：现有 UUID 字段，**独立延用于对外契约**——响应头回写给调用方、`/history/http/by-request-id/{request_id}` 接口在用。
- 两者职责分离、互不影响：trace_id 用于内部链路串联（三表同名精确匹配查询），request_id 用于对外暴露。无需 RENAME，存量 UUID 行继续保留。
- 统一查询不再需要字段映射，三表同名同规则：

```python
for model in (APIRequest, OutboundAPIRequest, SystemLog):
    await model.filter(trace_id=tid)
```

---

## 4. 落地实施（按阶段分步）

### 阶段 0：数据层（本次先落地，无歧义）

1. **ORM 模型**（`apps/common/monitor/models.py`）：
   - `APIRequest`、`OutboundAPIRequest`、`SystemLog` 各加：
     `trace_id = fields.CharField(max_length=20, null=True, index=True, description="链路追踪ID")`
2. **新建表 SQL 脚本**（`scripts/migrate/monitor/monitor_tables.sql`）：
   - 三张表的 `CREATE TABLE` 内加 `trace_id VARCHAR(20)` 列 + 对应 `CREATE INDEX IF NOT EXISTS`
   - ⚠️ 必须同步：`_ensure_column_exists` 只管老库补列，**全新部署走此脚本**，不改则新库无此列。
3. **启动期幂等迁移**（`core/database.py` `ensure_sqlite_monitor_tables`，`conn.commit()` 之前追加）：

```python
_ensure_column_exists(cursor, "api_requests", "trace_id", "VARCHAR(20)")
_ensure_column_exists(cursor, "outbound_api_requests", "trace_id", "VARCHAR(20)")
_ensure_column_exists(cursor, "system_logs", "trace_id", "VARCHAR(20)")
cursor.execute("CREATE INDEX IF NOT EXISTS idx_inbound_trace_id ON api_requests(trace_id)")
cursor.execute("CREATE INDEX IF NOT EXISTS idx_outbound_trace_id ON outbound_api_requests(trace_id)")
cursor.execute("CREATE INDEX IF NOT EXISTS idx_logs_trace_id ON system_logs(trace_id)")
```

### 阶段 1：trace 上下文模块

新建 `globalobjects/trace.py`（contextvars 封装）：

```python
import contextvars, secrets
from datetime import datetime

_trace_id = contextvars.ContextVar("trace_id", default=None)

def new_trace_id() -> str:
    # yyyymmdd-xxxxxxxx，17位短ID（三表统一规则）
    tid = f"{datetime.now():%Y%m%d}-{secrets.token_hex(4)}"
    _trace_id.set(tid)
    return tid

def current_trace_id() -> "str | None":
    return _trace_id.get()

def bind(trace_id: str):
    _trace_id.set(trace_id)
```

### 阶段 2：打戳点 ×3（框架层）

1. **入站中间件**（`apps/common/monitor/middleware.py:501`）：调用 `new_trace_id()` 生成短 ID 并 `bind()`；同时保留原有 `request_id`（UUID）用于对外响应头 `X-Request-Id` 回写。
2. **cron_task 装饰器**（`apps/data_opt/utils/scheduler.py:694`）：任务执行体包裹 `new_trace_id()`，覆盖所有定时任务（含补偿）。
3. **binlog handler 入口**（`project_files/__init__.py` 各 `handle_*`）：函数体首行 `new_trace_id()`。

### 阶段 3：跨边界透传（binlog 链路关键）

⚠️ **trace_id 快照在「事件级」而非「消息级」**。

原因：`EVENT_AGGREGATOR` 会把来自不同 MySQL 行变更、各自带不同 trace_id 的事件攒成同一条 Redis 消息。
若快照在消息级，整条批次只能共用一个 ID，其余事件链路全丢。

```python
# add_event 时（project_files/__init__.py:157）：事件 dict 上附着
cleaned_data['trace_id'] = current_trace_id()

# 消费端（core/lifespan.py blpop 取出后）：按 trace_id 分组 rebind
groups = []  # [(trace_id, 同组事件列表)]，保持事件原顺序
for event in event_message['data']:
    tid = event.get('trace_id')
    # 同 trace_id 的事件仍整批传给 handler（保 batch_handle_* 整批契约：批内去重/create_batch/聚合告警）
    # 不同 trace_id 之间各自 bind（防串号）；无 trace_id 的逐条独立成组并就地 new
    ...
for tid, events in groups:
    bind(tid or new_trace_id())
    handler(events)
```

- **消费端按 trace_id 分组 rebind**（⚠️ 不是逐条拆批调用 handler）：`batch_handle_*` 依赖整批契约（批内去重 / create_batch / 聚合告警），逐条拆批会破坏这些逻辑。正确做法是「同 trace 整批传 handler，组间各自 bind」。
- **消费端 rebind 无 trace_id 时就地 new**：保证每条后台链路都有独立 trace。
- ⚠️ 禁止整批共用一个上下文（否则 N 条事件全串到同一 trace）。

### 阶段 4：落库点 ×2

1. **出站外呼 wrapper**：发外呼那一刻从 `current_trace_id()` 取值写入 `outbound_api_requests.trace_id`；请求头带 `X-Trace-Id`（便于跨服务串联）。
2. **日志 DB handler**（`globalobjects/logger/`）：

> ⚠️ logger 是异步队列写库。**contextvars 在「采集线程」与「写库线程」之间会丢失**。
> 因此必须在**入队时把 trace_id 快照进日志消息体**，而非写库时才读。实现时需验证队列传递链，
> 确保落库那行 `system_logs.trace_id` 正是采集时刻的那个值。

### 阶段 5：查询接口

1. **精确追踪**：`GET /history/trace/{trace_id}`
2. **孤儿链路观测**：`GET /history/orphans?start_time=&end_time=&limit=`
   - 用于观察打戳覆盖率（NULL 占比）。**时间窗必填**——`WHERE trace_id IS NULL` 必带时间窗，否则扫全表历史。
   - **严格时间解析**：外部查询参数用 `_parse_query_datetime`（解析失败抛 ValueError→400），**不静默兜底**——静默归到 `datetime.min` 会让非法参数伪装成「空结果」，调用方无法区分「参数错」与「真的无数据」。内部数据投影才用 `_to_datetime`（宽容兜底）。
   - **start_time > end_time 校验**：非法时间窗直接 400。
   - **limit ≤ 500**：防超大值拉爆内存。

### 阶段 6：对外响应体 meta 挂标识

**改造点**：`apps/io_api/routers.py` 各路由的 return 统一走 `api_response()`（定义于 [apps/io_api/utils/common.py:78](file:///data/opt/myaps_api/apps/io_api/utils/common.py#L78)），
其响应体结构含 `meta` 键。需在 `meta` 上挂载链路追踪标识：

```python
meta={
    "trace_id":   "...",   # 17位短ID（本方案新增，供调用方反向定位链路）
}
```

**实施要点**：
- 优先在统一出口 `api_response()` / `standard_response` 内自动注入（从 `contextvars` 读 `current_trace_id()`），避免逐路由手动改。
- 这样调用方拿到响应里的 `trace_id`，即可直接用 `GET /history/trace/{trace_id}` 下钻整条链路，形成「对外契约」与「内部追踪」的闭环。
- **meta 不暴露 `request_id`**：当前 request_id 是内部监控审计键（去重用途），无对外契约需求，不挂到响应体。

### 阶段 7：前端时间线改造（具体工作清单）

**目标页面**：`static/monitor/history-logs.html`（历史查询页，时间线页签所在页面，复用其现有 `switchResultTab` / `loadTimeline` / `renderTimeline` 体系）。

**改造内容**：

1. **「链路追踪」输入框**：在时间线页签（`#result-tabs`）工具区新增输入框 + 查询按钮。
   - 输入完整 trace_id（17 位，格式 `yyyymmdd-xxxxxxxx`），点击后调用 `GET /history/trace/{trace_id}`。
   - 命中：渲染该链路纯净时间轴；未命中/空链路：提示「该链路无数据」。

2. **事件行下钻**：时间线每条事件行（📥 入站 / 📤 外呼 / 日志）新增「🔗 查看此链路」入口。
   - 该事件自带 trace_id 时：直接下钻，无需用户手输。
   - 该事件 trace_id 为 NULL（孤儿）：提示「该事件无链路归属」，并提供「查看同时段孤儿」跳转。

3. **纯净链路视图**：下钻后页面切换为「单链路时间轴」模式：
   - 顶部显示当前 trace_id + 链路类型（HTTP 入站 / cron / binlog）。
   - 事件按 `event_time` 升序排列，复用现有 `renderTimeline` 的行渲染，不重写样式体系。
   - 提供「返回全局时间线」出口，不破坏原有「全局时间线」模式作对照。

4. **孤儿链路观测入口**：在时间线页签提供「孤儿链路」开关，调用 `GET /history/orphans?start_time=&end_time=`（时间窗默认沿用当前查询条件）。

5. **配套要求**（遵循项目既有硬约束）：
   - **i18n 三语**：所有新增 UI 文案（输入框 placeholder、按钮、提示语）补充 `data-i18n` key 并接入三语配置。
   - **静态资源版本号**：若新增 JS/CSS 文件或改动现有引用，URL 追加版本号参数，防浏览器缓存旧资源。
   - **等宽字体**：trace_id 展示用项目统一的等宽字体，便于复制比对。

**依赖**：依赖阶段 5 的 `GET /history/trace/{trace_id}` 与 `/history/orphans` 接口先就绪。

---

## 5. trace 视图的展示口径（审计查询规范）

审计 `trace_id=X` 时，返回**该链路全部事件按发生时刻升序排列的完整时间轴**，不是「同一批消息」的堆积。

### 5.1 统一事件时间投影 `event_time`

三表时间戳语义不一致，统一投影成「事件发生时刻」：

| 表 | event_time 取值 |
|---|---|
| `api_requests` | `timestamp`（请求到达） |
| `system_logs` | `timestamp`（日志产生） |
| `outbound_api_requests` | `request_timestamp`（外呼**发出**时刻），缺省回退 `timestamp`（落库时刻） |

> ⚠️ 外呼不能用 `timestamp`（=记录写完时刻），否则耗时几秒的外呼在时间轴上偏晚于真实发生点，与前后日志错位。

### 5.2 排序规则

```python
events = []
events += await APIRequest.filter(trace_id=tid)              # 根行（内部链路可能无）
events += await OutboundAPIRequest.filter(trace_id=tid)
events += await SystemLog.filter(trace_id=tid)
events.sort(key=lambda e: (e.event_time, e.source_rank, e.id))
```

- **方向：升序**（链路回放性质，从头往后看）。
- **同分破平 `source_rank`**：同一毫秒内「根行 → 外呼 → 日志」，即 `api_requests(0) → outbound(1) → logs(2)`，保证时间轴稳定不随机。

### 5.3 SQLite 时间格式坑

SQLite DatetimeField 存**空格分隔格式**（`2026-12-26 10:00:00`），非 ISO `T` 分隔。
跨表合并排序必须用**解析后的 datetime 对象**做 key，禁止对原始字符串直接比较/ORDER BY（格式不一致时会静默错乱）。

---

## 6. 决策记录（已拍板）

| # | 决策 | 结论 |
|---|---|---|
| 1 | trace_id 列长度 | VARCHAR(20)；格式 yyyymmdd-xxxxxxxx（17位，8日期+短横+8随机） |
| 2 | 历史行回填 | 不回填，NULL 起步 |
| 3 | 索引 | 三表均建 |
| 4 | NULL 孤儿链路查询 | 支持，时间窗必填 |
| 5 | logger 快照时机 | 入队时快照进消息体，写库时验证 |
| 6 | 消费端无 trace_id | 就地 new，保证独立 trace |
| 7 | HTTP 链路标识 | 双字段并存：新增 `trace_id`（17位短ID，三表同名串联）；`request_id`（UUID）不动。**request_id 当前仅用于内部监控审计**：①入站落库生成、②`sqlite_batch_writer` 按 request_id 两级去重（批内+查库，防止同一请求重复收集，是其唯一硬依赖）、③`/history/http/by-request-id/{request_id}` 内部调试查询。**无对外契约用途**，响应体不暴露。两者职责正交，互不干扰 |
| 8 | binlog trace 透传粒度 | 事件级（非消息级），消费端逐条 rebind |
| 9 | trace 视图排序 | event_time 升序 + source_rank 破平 |

---

## 7. 实施进度与验证记录

### 7.1 已完成阶段（0~5 已落地并实测）

| 阶段 | 状态 | 实测验证结果 |
|---|---|---|
| 0 三表加列 | ✅ 完成 | ORM/SQL脚本/幂等迁移三处同步；真实库 `storage/local_data.sqlite3` 三表 trace_id 列全部就位（手动核对） |
| 1 `globalobjects/trace.py` | ✅ 完成 | 格式 `20261226-xxxxxxxx` 校验通过；new/current/bind/clear 全通过；两次 new 不重复 |
| 2 打戳点×3 | ✅ 完成 | cron_task 实测任务内 `current_trace_id()` = `20261226-8569bc45`；middleware `record_request(trace_id=...)` 贯通落库 |
| 3 binlog 事件级透传 | ✅ 完成 | **攒批不串号实测**：MO001/AAA 与 MO002/BBB 攒同一 Redis 消息，消费端逐条 rebind 后各自绑定自己的 trace_id |
| 4 落库点×2 | ✅ 完成 | **logger 跨线程实测**：采集时刻 `20261226-cee1675d` → 写库线程 `current_trace_id()` 返回 None，但 record.trace_id 快照仍保留正确值（🔴 最高风险项实锤通过） |
| 5 查询接口 | ✅ 完成 | `/history/trace/{id}` 四事件合并升序正确；**同分破平生效**（outbound 12:00:01 正确排在 log 12:00:01 之前）；白名单拦截注入串 |

### 7.2 进行中 / 待办（阶段 6、7）

- [ ] 阶段 6：对外响应体 meta 挂 trace_id（统一出口 `api_response()` 自动注入）
- [ ] 阶段 7：前端时间线「按链路下钻」（history-logs.html，依赖阶段 5 接口已就绪）

### 7.3 已消除的疑虑（核实结论）

- **库文件位置**：`SQLITE_DB_PATH = BASE_DIR/storage/local_data.sqlite3` 为绝对路径，所有连接点（ORM `file_path`、原生 `sqlite3.connect`）均用此绝对路径，无工作目录漂移风险。
- **根目录空壳库**：项目根目录曾出现的 `local_data`（4KB、无表、wal=0字节）系人工/调试脚本直连残留，已删除；系统唯一正确库为 `storage/local_data.sqlite3`（WAL 三件套）。
- **空壳复现与守卫（已修复）**：
  - **现象**：重启服务后根目录又自动生成 0 字节 `local_data` 空文件。经 `file`/`xxd`/`lsof` 核实：0 字节、无 SQLite 文件头、无 shm/wal 附属——**非真库**，仅冷启动早期某一次性逻辑以相对名 `local_data` 触碰产生（180 秒运行期监控不复现）。
  - **影响**：对功能零影响（真实数据全在 storage 三件套），仅干扰目录整洁。
  - **修复**：[core/settings.py:218-250](file:///data/opt/myaps_api/core/settings.py#L218) 新增 `_cleanup_stray_sqlite_shell()` 启动守卫——每次启动检测根目录同名无后缀文件，仅清理「非 SQLite 文件头 且 <4KB」的空壳，真库（`SQLite format 3` 头或有数据）一律保留防误删。清理时打 WARNING 日志便于观测。

### 7.4 风险点清单（对照）

- [x] logger 异步队列：入队快照已实测通过（7.1 阶段4）
- [x] 消费端逐条 rebind：已落地并实测（7.1 阶段3）
- [x] 孤儿查询接口强制时间窗：已实现
- [x] 阶段 0 三处同步：已完成（7.1 阶段0）

---

## 8. 实施难度与风险评估

### 8.1 分阶段难度

| 阶段 | 内容 | 难度 |
|---|---|---|
| 0 | 三表加列（ORM+SQL脚本+幂等迁移） | ⭐ 低 |
| 1 | 新建 `globalobjects/trace.py` | ⭐ 低 |
| 2 | 3 个框架打戳点 | ⭐⭐ 中 |
| 3 | binlog 事件级透传 Redis | ⭐⭐⭐ 中高 |
| 4 | 落库点 ×2（出站 wrapper + logger） | ⭐⭐⭐ 中高 |
| 5 | 查询接口（trace + orphans） | ⭐⭐ 中 |
| 6 | 对外响应体 meta 挂 trace_id | ⭐ 低 |
| 7 | 前端时间线下钻 | ⭐⭐ 中 |

### 8.2 核心风险项（按严重度排序）

- 🔴 **高：logger 异步队列丢 trace_id（阶段4）**——contextvars 不跨线程，采集线程读到的值到写库线程已为 None。若「写库时读 contextvars」会导致 `system_logs.trace_id` 全 NULL，日志侧失效。**必须入队时快照进消息体**（决策#5），实现时实测验证传递链。这是方案成败关键。
- 🟠 **中高：binlog 攒批串号（阶段3）**——消费端若整批共用一个 context，N 条事件会全串到同一 trace_id，审计出「同一批所有数据」。**必须事件级快照 + 逐条 rebind**，一行偷懒就出错，需 code review 盯死循环结构。
- 🟡 **中：三处加列不同步致环境分叉（阶段0）**——ORM/SQL脚本/幂等迁移须一次同步提交，建议加启动自检（三表缺 trace_id 列即告警）。
- 🟡 **中：SQLite 时间排序格式（阶段5）**——空格分隔格式，跨表合并用解析后 datetime 对象做 key（见 5.3）。

### 8.3 推进节奏建议

先做阶段 0（纯加列，零逻辑风险）→ 再做 1+2（本机内传递，好验证）→ **重点攻 3+4（跨边界透传，成败关键）**→ 最后 5/6/7。

**整体判断**：难度中等偏上，但风险高度集中在「trace_id 穿过 logger 队列与 binlog 攒批两个异步边界」上，数据层与 UI 层都是成熟模式。阶段 4 的 logger 快照验证通过即大局稳。
