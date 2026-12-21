# 生产账套数据库监控指标排查方案（MySQL 连接层）

> **文档用途**：供生产环境 Agent / 实施同学在**不改动数据库、不安装 Agent** 的前提下，用只读 SQL 摸清账套 MySQL 的真实运行状态，并据此决定监控系统最终采集哪些指标、采集频率与告警阈值。
>
> **适用对象**：MyAPS 账套库（MySQL 5.7 / 8.0，Linux 或 Windows 宿主机均可），也适用于任意 MySQL 账套库的上线前巡检。
>
> **验证情况**：附录 A 脚本与全部 SQL 已在一台远程 **MySQL 8.0.25 Community / Win64** 共享账套实例（10+ 账套、InnoDB、开启 binlog 与 event_scheduler）上只读实测通过；脚本同时兼容 MySQL 5.7 的锁视图与复制语法。
>
> **最后更新**：2026-12-21

---

## 目录

1. [背景：现有监控已经覆盖了什么、盲区在哪](#1-背景现有监控已经覆盖了什么盲区在哪)
2. [生产安全红线与执行准备](#2-生产安全红线与执行准备)
3. [Step 0：连接与基础画像](#3-step-0连接与基础画像)
4. [Step 1：连接质量与访问来源](#4-step-1连接质量与访问来源)
5. [Step 2：吞吐、流量与存储过程负载（计数器差分）](#5-step-2吞吐流量与存储过程负载计数器差分)
6. [Step 3：锁、事务与死锁](#6-step-3锁事务与死锁)
7. [Step 4：Buffer Pool、InnoDB I/O 与等待事件](#7-step-4buffer-poolinnodb-io-与等待事件)
8. [Step 5：慢 SQL 与全来源 digest（重点）](#8-step-5慢-sql-与全来源-digest重点)
9. [Step 6：账套容量、碎片与大表](#9-step-6账套容量碎片与大表)
10. [Step 7：复制、binlog 与配置基线](#10-step-7复制binlog-与配置基线)
11. [指标选择决策矩阵（核心产出）](#11-指标选择决策矩阵核心产出)
12. [回归 MyAPS 监控的落地映射（可选）](#12-回归-myaps-监控的落地映射可选)
13. [边界说明：宿主机 OS 层指标（Linux/Windows）](#13-边界说明宿主机-os-层指标linuxwindows)
14. [附录 A：一键只读评估脚本（推荐 Agent 直接执行）](#附录-a一键只读评估脚本推荐-agent-直接执行)
15. [附录 B：生产排查报告模板（Agent 填写）](#附录-b生产排查报告模板agent-填写)
16. [附录 C：无 Python 环境时的分步 SQL 合集](#附录-c无-python-环境时的分步-sql-合集)
17. [附录 D：生产实测复核记录（2026-12-21，累计值近因陷阱）](#附录-d生产实测复核记录2026-12-21)

---

## 1. 背景：现有监控已经覆盖了什么、盲区在哪

MyAPS 监控页「数据库」卡片当前 16 列 + SQL 监控区，其数据来源分属四个不同层面，**不能简单把现有列当成"数据库指标已经采全"**：

| 现有能力 | 实际来源 | 层面与局限 |
|---|---|---|
| 连接状态、最后检查、延迟图表 | 对每个账套执行 `SELECT 1` 并计时（`measure_db_latency`） | 混合值：网络 RTT + 连接池获取/排队 + MySQL 调度，无法区分瓶颈层 |
| 当前/最大/最小/空闲/使用连接、使用率 | 应用进程内 Tortoise **客户端连接池**状态 | 是"本应用自己的池"，**不是 MySQL 服务端连接数**；多实例/外部客户端不可见 |
| 处理记录、数量 | 本进程 `db_manager.stats` 内存累加 | 重启清零，仅本应用业务计数 |
| 熔断器状态、半开成功/失败、告警级别、死锁次数 | 应用侧 Redis 熔断器；死锁是捕获 MySQL 1213 错误后的应用计数 | 只覆盖**经过本应用且被包装**的调用；外部客户端、事件调度器、DBA 工具产生的死锁/慢 SQL 全部漏统 |
| SQL 监控（总数/慢/错误、按操作聚合、最近/慢查询列表） | `db_query_hook` 应用内钩子 | 只统计**本应用发出**的 SQL；实测应用侧慢查询为 0，但实例 digest 中存在平均 8 秒的存储过程调用，即来自应用之外 |

**因此本方案重点补齐 MySQL 服务端视角的五类盲区**：

1. 服务端连接与访问质量（`Threads_*`、`Aborted_*`、`processlist`）；
2. 实例全局吞吐与协议流量（`Questions`、`Com_*`、`Bytes_*`，累计值需差分）；
3. InnoDB 锁/事务/死锁/Buffer Pool/I/O 等待（`SHOW GLOBAL STATUS` + `INNODB_METRICS` + `performance_schema`）；
4. 全来源 SQL 摘要（`events_statements_summary_by_digest`）；
5. 实例容量、复制与配置基线（`information_schema`、`SHOW REPLICA/SLAVE STATUS`、变量巡检）。

> **关键认知**：账套库常见部署形态是"一台数据库宿主机承载十几个甚至几十个账套 schema"。实例级全局指标只需采集一次，再按 `TABLE_SCHEMA` / `SCHEMA_NAME` 拆分到账套，避免按账套重复采集全局状态。

---

## 2. 生产安全红线与执行准备

### 2.1 不可逾越的红线

1. **只读**：整个排查只允许 `SELECT` / `SHOW` / `DESC` / `EXPLAIN`，**禁止** INSERT/UPDATE/DELETE/DDL、禁止 `OPTIMIZE TABLE`、`KILL`、重启、改变量等任何变更动作（发现问题只记录与建议，变更由 DBA 走变更流程）。
2. **最小权限**：优先使用只读监控账号，不使用业务全权限账号。建议 DBA 预先创建：

   ```sql
   -- MySQL 8.0 / 5.7 通用思路；账号来源主机按生产 Agent 实际 IP 收敛，禁止随意 '%%'
   CREATE USER 'monitor_ro'@'<AGENT_IP>' IDENTIFIED BY '<强密码>';
   GRANT SELECT, PROCESS, REPLICATION CLIENT ON *.* TO 'monitor_ro'@'<AGENT_IP>';
   GRANT SELECT ON performance_schema.* TO 'monitor_ro'@'<AGENT_IP>';
   -- information_schema 对所有账号可见；PROCESS 使其能看到全部线程而非仅自己的线程
   FLUSH PRIVILEGES;
   ```

   > 若生产暂时只能提供高权账号（如本项目 `.env` 中的业务账号实际带 ALL/SUPER/FILE/WITH GRANT），排查可以临时使用，但**报告中必须记录该权限风险并建议收敛**；不得把该账号密码写入任何文档、脚本参数或报告。
3. **凭据只走环境变量**：脚本从 `DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/DB_NAME` 读取，不通过命令行参数传密码（会出现在 `ps`/进程审计中），不写入磁盘上的脚本。
4. **控制开销与超时**：
   - 轻量 `SHOW STATUS/VARIABLES`、`processlist`、digest 摘要可在业务时段执行；
   - `information_schema.TABLES` 容量聚合在大实例/公网/慢盘上可能耗时数十秒（实测某 Windows 实例默认 10 秒读超时会断连，需 60–90 秒），应使用独立连接、低频执行，或安排在业务低峰；
   - 禁止用 `COUNT(*)` 统计大表精确行数，容量一律使用 `information_schema.TABLES` 近似值。
5. **脱敏外发**：报告外发前按合规要求处理公网 IP、主机名（如 `10_206_0_16`）、账套/客户名、SQL 中的业务字面量；附录脚本只在本地报告中保留目标地址。
6. **保留证据**：每条结论记录"数值 + 采集时间 + 所用 SQL"，避免凭单次快照下结论；速率类指标至少在业务时段采样 2–3 个窗口。

### 2.2 两种执行方式

- **方式 A（推荐 Agent）**：执行[附录 A 一键脚本](#附录-a一键只读评估脚本推荐-agent-直接执行)，自动完成两次快照差分、风险规则、digest、容量、复制并生成 Markdown 报告。依赖 `python3` + `pymysql`（纯 Python 包，离线环境可提前下载 wheel 带入）。
- **方式 B（无 Python / 仅有 mysql 客户端）**：按第 3–10 章逐步执行，或直接粘贴[附录 C SQL 合集](#附录-c无-python-环境时的分步-sql-合集)，手工填写[附录 B 报告模板](#附录-b生产排查报告模板agent-填写)。

环境变量准备（Linux；Windows PowerShell 用 `$env:DB_HOST="..."` 等价设置）：

```bash
export DB_HOST='<生产数据库主机>'
export DB_PORT='3306'
export DB_USER='monitor_ro'
export DB_PASSWORD='********'      # 不要写进任何提交的文件
export DB_NAME='<主账套库名>'       # 可选
export DB_CONNECT_TIMEOUT='8'
export DB_READ_TIMEOUT='20'
```

---

## 3. Step 0：连接与基础画像

**目的**：先锁定数据库方言、版本、宿主机 OS 标识、实例角色与关键配置，后续所有阈值与 SQL 分支都以这里的结果为前提（MySQL 5.7 与 8.0 的锁视图、复制语法不同；Linux/Windows 仅文件路径等展示差异，SQL 指标口径一致）。

```sql
SELECT VERSION();
SHOW VARIABLES WHERE Variable_name IN (
  'version_comment','version_compile_os','version_compile_machine','hostname','datadir',
  'max_connections','innodb_buffer_pool_size','long_query_time','wait_timeout',
  'interactive_timeout','performance_schema','event_scheduler','read_only','super_read_only',
  'log_bin','innodb_flush_log_at_trx_commit','sync_binlog','transaction_isolation','tx_isolation'
);
SHOW GRANTS FOR CURRENT_USER();   -- 确认实际权限边界
```

**判读要点（基线风险清单）**：

| 配置项 | 常见健康基线 | 风险信号 |
|---|---|---|
| `version` / `version_comment` | 5.7.x 或 8.0.x 官方社区版/企业版/云数据库 | 5.7 已 EOL；云厂商分支部分 performance_schema 指标被裁剪 |
| `version_compile_os` / `datadir` | 识别 Linux（`Linux`、`/var/lib/mysql/`）或 Windows（`Win64`、`C:\ProgramData\MySQL\...`） | 仅决定 OS 层排查命令与路径，不影响 SQL 指标 |
| `max_connections` | 结合 `Max_used_connections` 评估，常见 200–1000 | 默认 **151** 对多账套共享实例偏小，突发时易打满 |
| `innodb_buffer_pool_size` | 专用数据库宿主机通常为物理内存的 50%–70% | 实测发现仅 **8MB（512 个 16KB 页）** 的未调优实例；过小会表现为 `wait_free` 增长、磁盘读高 |
| `long_query_time` | OLTP 建议 1–2s（配合慢查询日志） | 若为默认 **10s**，`Slow_queries` 计数器几乎无观测价值（实测运行 129 天仅 1–2 次），应依赖 digest |
| `wait_timeout` / `interactive_timeout` | 应用池保活与之匹配，常见 600–28800 | 过短会产生大量 `Aborted_clients`；过长会累积 Sleep 连接 |
| `innodb_flush_log_at_trx_commit` / `sync_binlog` | 双 `1` 最安全；允许折中时可分别评估 2/0 | 双 1 在普通 Windows 云盘上 fsync 压力大，需结合 redo/file I/O 等待判断 |
| `event_scheduler` | 按是否使用数据库定时事件 | ON 时存在应用之外的定时调用，是 digest 中慢存储过程的来源之一 |
| `read_only` / `super_read_only` | 主库 OFF，从库 ON | 角色判断辅助；云主备切换后可能变化 |
| `log_bin` | 生产建议 ON | OFF 无法做时间点恢复，也没有 binlog 增长/复制观测 |

记录 `Uptime`（`SHOW GLOBAL STATUS LIKE 'Uptime'`）：所有累计计数器的解读都要结合实例已运行时长，且**实例重启后计数器归零，差分算法必须识别回退并重置基线**。

---

## 4. Step 1：连接质量与访问来源

### 4.1 服务端连接水位与异常断开

```sql
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Uptime','Connections','Aborted_connects','Aborted_clients',
  'Threads_connected','Threads_running','Max_used_connections',
  'Connection_errors_max_connections','Connection_errors_accept'
);
SHOW VARIABLES LIKE 'max_connections';
```

**派生指标与判读**：

- 连接使用率 = `Threads_connected / max_connections`；历史峰值水位 = `Max_used_connections / max_connections`。
  - 起步阈值：当前使用率 **≥70% 关注、≥85% 告警**；峰值水位 ≥80% 就应评估上调 `max_connections` 与应用池上限。
- 中止连接率 = `Aborted_connects / Connections`（均为实例启动以来累计值）。
  - 起步阈值：**≥1% 关注、≥5% 告警**。某公网实例实测为 **21110/367807 ≈ 5.74%**，属于明确异常信号，常见原因：公网扫描与未授权握手、网络中断/NAT 超时、账号或主机白名单鉴权失败、连接被 `wait_timeout` 清理后客户端复用死连接。
  - 注意该比率是长期累计值，排查时应做**两次采样的增量比**（脚本自动完成），避免被历史旧问题长期污染判断。
- `Aborted_clients` 速率突增：通常对应应用/客户端未正常关闭、超时杀连接或网络设备回收空闲 TCP。
- `Connection_errors_max_connections > 0`：发生过连接数打满拒绝，需紧急评估容量与连接泄漏。
- `Threads_running`：瞬时活跃线程（非 Sleep），持续高于 CPU 逻辑核数时说明并发积压，需结合 Step 3/5 看等待与慢 SQL。

### 4.2 谁在连库、在做什么

```sql
-- 按 用户/库/命令/状态 聚合，避免 processlist 明细过多
SELECT USER, DB, COMMAND, STATE, COUNT(*) AS c
FROM information_schema.processlist
GROUP BY USER, DB, COMMAND, STATE
ORDER BY c DESC LIMIT 25;

-- 需要明细时（排障实时执行，避免高频采集全量文本）
SELECT id,USER,HOST,DB,COMMAND,TIME,STATE,LEFT(INFO,200) AS info_head
FROM information_schema.processlist
WHERE COMMAND <> 'Sleep' OR TIME > 60
ORDER BY TIME DESC LIMIT 30;
```

**识别要点**：

- 应用连接池：同一应用出口 IP 对每个账套库保留若干 `Sleep` 连接（实测每账套 3 个），属正常；Sleep 连接 `TIME` 接近 `wait_timeout` 且频繁断连时需检查池保活。
- `Binlog Dump`：说明该实例是**主库且当前有从库连接**；此时 `SHOW REPLICA STATUS` 在主库上为空，不要误判为"没有复制"。
- `event_scheduler / Daemon / Waiting for next activation`：数据库事件调度器线程。
- 大量 `Query / Sending data / Copying to tmp table / Waiting for table metadata lock` 且 `TIME` 很长：分别对应大结果集、磁盘临时表、DDL/长事务阻塞，应立即进入 Step 3/5 定位。
- `HOST` 列可确认连接来源 IP 是否都属于已知应用/办公/堡垒机；公网实例出现未知来源是安全告警信号。

---

## 5. Step 2：吞吐、流量与存储过程负载（计数器差分）

`Questions`、`Com_*`、`Bytes_*`、`Innodb_*` 都是**实例启动以来累计值**，直接看绝对值或画累计曲线没有监控意义。标准做法：间隔 Δt（建议 30s）两次采样，`速率 = (V2 − V1) / Δt`；若 `V2 < V1` 说明实例重启/计数器重置，该窗口标记为"回退"并重建基线。

```sql
-- 采样两次，间隔 30 秒；脚本自动差分
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Questions','Queries',
  'Com_select','Com_insert','Com_update','Com_delete','Com_call_procedure',
  'Bytes_received','Bytes_sent',
  'Slow_queries','Innodb_row_lock_waits','Innodb_deadlocks',
  'Innodb_rows_read','Innodb_rows_inserted','Innodb_rows_updated','Innodb_rows_deleted'
);
```

| 指标 | 监控意义 |
|---|---|
| `Questions/s` | 实例总 QPS（含存储过程内部语句的口径差异：`Queries` 通常大于 `Questions`，存储过程内语句计入 Queries/Com_*） |
| `Com_select/insert/update/delete/s` | 读写比例与业务高峰曲线 |
| `Com_call_procedure/s` | **MyAPS 账套业务核心负载**：存储过程调用频率，可直接用于业务容量与发布前后对比 |
| `Bytes_received/s`、`Bytes_sent/s` | MySQL 协议层入站/出站吞吐；`Bytes_sent` 远大于 `Bytes_received` 通常意味着大结果集/批量拉数（实测某实例累计下行 1.6GB vs 上行 236MB） |
| `Innodb_rows_*/s` | 引擎层实际行读写速率，与 Com_* 对照可发现"少量 SQL 扫描海量行" |
| `Slow_queries` 增量 | 仅当 `long_query_time` 合理（1–2s）时有效；阈值 10s 时忽略 |

**与 MyAPS 现有 HTTP I/O 字节的对账思路**：应用监控已有入站/出站 HTTP body 字节与 `payload_size/response_size`，MySQL `Bytes_sent`（DB→应用）反映结果集大小。若应用服务器与 DB 之间网络流量明显大于 HTTP 出站字节，说明存在"查得多、返回/落地少"的浪费型查询（重复全量拉取、大字段读取后丢弃），用 Step 5 的 `SUM_ROWS_EXAMINED / SUM_ROWS_SENT` 定位具体 SQL。

---

## 6. Step 3：锁、事务与死锁

### 6.1 实例全局死锁与锁等待（注意版本/变量坑）

```sql
-- 推荐：INNODB_METRICS 在 5.7/8.0 均可用，部分计数器比 SHOW STATUS 更全
SELECT NAME, COUNT, COMMENT
FROM information_schema.INNODB_METRICS
WHERE NAME IN (
  'lock_deadlocks','lock_timeouts','lock_row_lock_waits',
  'trx_rseg_history_len','buffer_pool_wait_free'
);

-- 行锁累计耗时（SHOW STATUS 通常可用）
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Innodb_row_lock_waits','Innodb_row_lock_time','Innodb_row_lock_time_avg','Innodb_row_lock_time_max'
);
```

> **实测坑**：在 MySQL 8.0.25 上 `SHOW GLOBAL STATUS LIKE 'Innodb_deadlocks'` 与 `LIKE 'Innodb_history_list_length'` 可能返回**空结果**（不同小版本/状态变量注册有差异），而 `INNODB_METRICS` 的 `lock_deadlocks`、`trx_rseg_history_len` 有值。采集实现必须做"STATUS 取不到就降级 INNODB_METRICS"的兼容，不能据此显示 0 误导用户。

**与应用侧死锁计数的关系**：现有监控页的"死锁次数"是应用捕获 1213 后的 Redis 窗口计数；`lock_deadlocks` 是实例全局计数（含外部客户端、事件、其他服务）。两者应**并存对账**：若实例增量 > 应用增量，说明存在应用之外的死锁来源。

### 6.2 当前锁等待与长事务（实时排障）

```sql
-- MySQL 8.0：当前锁与锁等待
SELECT COUNT(*) FROM performance_schema.data_locks;
SELECT COUNT(*) FROM performance_schema.data_lock_waits;
-- 需要明细时关联：
-- SELECT * FROM performance_schema.data_lock_waits;

-- MySQL 5.7 替代：
-- SELECT COUNT(*) FROM information_schema.innodb_locks;
-- SELECT COUNT(*) FROM information_schema.innodb_lock_waits;

-- 运行超过 30 秒的事务（关注 trx_started、锁定行数、修改行数与 SQL 文本）
SELECT trx_id, trx_started,
       TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS age_s,
       trx_rows_locked, trx_rows_modified,
       LEFT(COALESCE(trx_query,''), 200) AS query_head
FROM information_schema.innodb_trx
ORDER BY trx_started LIMIT 20;
```

**判读与起步阈值**：

- `lock_deadlocks` / `lock_timeouts`：任何增长都应在监控中可见（低频增量告警，如 5 分钟内 ≥1 次即记录，≥3 次告警，结合业务窗口校准）。
- `Innodb_row_lock_time_avg/max`：平均持续偏高（如 >50ms）或最大达秒级，说明存储过程内并发争用（MyAPS 已通过 Redis 分布式锁串行化高风险过程，该指标可验证改造效果）。
- 长事务：`age_s ≥ 30` 关注、`≥ 60` 告警；长事务会持有锁、阻止 purge、推高 `trx_rseg_history_len` 与 undo 表空间。
- `trx_rseg_history_len`：瞬时波动正常（实测同一实例不同时刻为 3937 与 0，purge 后回落），**持续 >10000 且不回落**才是风险信号。
- `data_lock_waits` 持续非 0：立即用明细定位阻塞链，属于排障实时指标，不建议高频持久化。

---

## 7. Step 4：Buffer Pool、InnoDB I/O 与等待事件

### 7.1 Buffer Pool 健康

```sql
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Innodb_buffer_pool_read_requests','Innodb_buffer_pool_reads',
  'Innodb_buffer_pool_pages_total','Innodb_buffer_pool_pages_dirty',
  'Innodb_buffer_pool_wait_free'
);
SHOW VARIABLES LIKE 'innodb_buffer_pool_size';
```

- 命中率 = `1 - Innodb_buffer_pool_reads / Innodb_buffer_pool_read_requests`，健康参考 **≥99%**。
- **命中率高不等于配置合理**：累计逻辑读基数巨大时（实测 4.2 亿次），99.79% 仍对应 87 万次物理读；必须结合 `innodb_buffer_pool_size`（实测 8MB）、`buffer_pool_wait_free`（实测增长到 1355）与物理内存一起判断。
- `Innodb_buffer_pool_wait_free` 持续增长：Buffer Pool 脏页刷不过来、新页申请等待，是 BP 过小或磁盘写慢的强信号。
- 脏页比例 = `Innodb_buffer_pool_pages_dirty / pages_total`，持续很高（如 >50%）且伴随 pending fsync，说明刷脏压力大。

### 7.2 磁盘 I/O 压力的数据库侧间接证据（无 OS 权限时尤其重要）

```sql
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Innodb_data_pending_reads','Innodb_data_pending_writes','Innodb_data_pending_fsyncs',
  'Innodb_os_log_pending_writes','Innodb_os_log_pending_fsyncs'
);

-- 按等待类别汇总（累计等待秒数，需差分）
SELECT EVENT_NAME, COUNT_STAR,
       ROUND(SUM_TIMER_WAIT/1e12, 2) AS total_wait_s
FROM performance_schema.events_waits_summary_global_by_event_name
WHERE COUNT_STAR > 0
ORDER BY SUM_TIMER_WAIT DESC LIMIT 10;

-- 按物理文件拆分 I/O 等待（数据文件 / redo / undo / binlog / 临时表空间）
SELECT FILE_NAME, COUNT_READ, COUNT_WRITE,
       ROUND(SUM_TIMER_READ/1e12, 2)  AS read_wait_s,
       ROUND(SUM_TIMER_WRITE/1e12, 2) AS write_wait_s
FROM performance_schema.file_summary_by_instance
ORDER BY SUM_TIMER_WAIT DESC LIMIT 10;
```

**判读**：

- `*_pending_fsyncs / pending_writes` 正常应瞬时为 0；**持续 >0** 说明磁盘 fsync/写队列堆积（云盘 IOPS 打满、磁盘延迟高），应与 OS 层 `await`/`%util`（Linux）或 `Avg. Disk sec/Transfer`（Windows）联动确认。
- `wait/io/file/innodb/innodb_data_file` 等待高：数据文件读/写瓶颈（BP 不足、全表扫描）。
- `innodb_log_file` 写等待高 + 双 1 配置：redo fsync 瓶颈，关注磁盘写延迟与 `innodb_flush_log_at_trx_commit` 策略（调整属 DBA 变更，不在排查范围）。
- `wait/io/file/sql/binlog` 等待高：binlog 刷盘压力或从库拉取堆积。

### 7.3 低效访问计数器

```sql
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Select_full_join','Select_scan',
  'Created_tmp_tables','Created_tmp_disk_tables','Table_locks_waited'
);
```

- `Select_full_join` 速率：无可用索引的连接，实测累计 4 万+，应结合 digest 的 `SUM_NO_INDEX_USED` 定位 SQL。
- `Created_tmp_disk_tables / Created_tmp_tables`：落盘临时表比例高说明排序/分组内存不足或执行计划差。
- `Table_locks_waited`：InnoDB 表级锁等待，正常应接近 0（多为 DDL/FLUSH 类操作）。

---

## 8. Step 5：慢 SQL 与全来源 digest（重点）

`performance_schema.events_statements_summary_by_digest` 把结构相同的 SQL 归一为模板并汇总，**覆盖所有连接来源**（应用、DBA 工具、事件调度器、外部 Agent），是弥补 `db_query_hook` 盲区的关键数据源。

```sql
SELECT SCHEMA_NAME AS db,
       COUNT_STAR AS calls,
       ROUND(AVG_TIMER_WAIT/1e9, 1) AS avg_ms,
       ROUND(MAX_TIMER_WAIT/1e9, 1) AS max_ms,
       SUM_ROWS_EXAMINED AS examined,
       SUM_ROWS_SENT     AS sent,
       SUM_NO_INDEX_USED AS no_index,
       SUM_CREATED_TMP_DISK_TABLES AS disk_tmp,
       FIRST_SEEN,
       LAST_SEEN,
       TIMESTAMPDIFF(HOUR, LAST_SEEN, NOW()) AS last_seen_hours_ago,
       LEFT(DIGEST_TEXT, 200) AS digest
FROM performance_schema.events_statements_summary_by_digest
ORDER BY SUM_TIMER_WAIT DESC   -- 也可按 AVG_TIMER_WAIT、COUNT_STAR、LAST_SEEN 排序看不同侧面
LIMIT 10;
```

**四个排序视角都要看**：

1. `ORDER BY SUM_TIMER_WAIT`：累计耗时最大，优先优化收益最高；
2. `ORDER BY AVG_TIMER_WAIT DESC` + `HAVING COUNT_STAR >= N`：单次最慢（过滤只执行过一两次的偶发语句）；
3. `ORDER BY COUNT_STAR DESC`：最高频语句，即使单次不慢也可能值得优化；
4. **`ORDER BY LAST_SEEN DESC` + `WHERE LAST_SEEN > NOW() - INTERVAL 1 DAY`：最近仍在发生的语句——告警只应基于这个视角。**

**判读规则**：

- **时间近因优先（实测踩坑，必做）**：digest 的 `AVG_TIMER_WAIT`/`MAX_TIMER_WAIT`/`COUNT_STAR` 都是实例启动以来的累计值，一条 avg 8s 的模板可能最近一次执行在几十天前。**不看 `LAST_SEEN` 直接按累计 avg 告警，会把历史旧账误报成"正在发生的故障"**（实测案例见[附录 D](#附录-d生产实测复核记录2026-12-21)）。告警/实时榜只纳入 `LAST_SEEN` 在业务关注窗口内（如近 24h，可按业务节奏放宽到 7d）的模板；窗口外的进入"历史优化清单"，不触发实时告警。
- 平均耗时 **≥1s** 的模板纳入慢 SQL 关注清单；≥500ms 且高频的同样关注；同时要求 `COUNT_STAR >= 5`（或按业务校准）以排除一次性偶发。
- `examined / sent` 比值巨大（如实测某查询扫描 2268 万行仅返回 23 万行、另一语句 187 万扫描/9299 返回且 5849 次无索引）：典型缺索引或过滤条件失效。
- `no_index` 约等于 `calls`：执行计划稳定不走索引，优先核对索引与统计信息。
- 存储过程在 digest 中显示为 `CALL \`xxx\`(...)`，其内部语句会以独立 digest 行出现；定位过程内瓶颈时，在结果中按相关表名/时间一起筛选，或临时由 DBA 开启慢查询日志（`long_query_time=1`）抓取完整调用链。
- digest 表是累计摘要，实例重启或 `performance_schema` 重置后清零；监控采集应保存每次快照的增量/最新值（含 `FIRST_SEEN/LAST_SEEN`），不要依赖其跨重启历史。注意 `performance_schema_digests_size`（默认 10000）容量，实测约 8000 行，接近上限时最旧/低频模板可能被淘汰。
- **共享实例的账套范围**：digest 覆盖实例内所有 schema（含本应用未配置的账套）。采集可全量保留（DBA 视角），但面向 MyAPS 业务的告警/页面应按 `SCHEMA_NAME IN (<MYAPS_DB_SET>)` 过滤或加"是否纳管账套"标记，避免为其他系统的慢调用负责。

**与慢查询日志的分工**：digest 适合"无侵入、长期、全来源 Top N"；慢查询日志适合"抓取带参数的完整 SQL 与执行计划细节"。排查阶段不建议为了采集而修改生产 `long_query_time` 或重启；如确需开启，由 DBA 评估并在低峰动态调整。

---

## 9. Step 6：账套容量、碎片与大表

```sql
-- 实例内所有账套库容量（元数据近似；独立长超时连接执行）
SELECT TABLE_SCHEMA AS db,
       COUNT(*) AS tables_n,
       ROUND(SUM(DATA_LENGTH)/1024/1024,1)  AS data_mb,
       ROUND(SUM(INDEX_LENGTH)/1024/1024,1) AS idx_mb,
       ROUND(SUM(DATA_FREE)/1024/1024,1)    AS free_mb,
       SUM(TABLE_ROWS) AS approx_rows
FROM information_schema.TABLES
WHERE TABLE_SCHEMA NOT IN ('information_schema','performance_schema','mysql','sys')
GROUP BY TABLE_SCHEMA
ORDER BY (SUM(DATA_LENGTH)+SUM(INDEX_LENGTH)) DESC
LIMIT 20;

-- Top 10 大表
SELECT TABLE_SCHEMA AS db, TABLE_NAME AS tbl, ENGINE,
       ROUND((DATA_LENGTH+INDEX_LENGTH)/1024/1024,1) AS total_mb,
       TABLE_ROWS AS approx_rows
FROM information_schema.TABLES
WHERE TABLE_SCHEMA NOT IN ('information_schema','performance_schema','mysql','sys')
ORDER BY (DATA_LENGTH+INDEX_LENGTH) DESC
LIMIT 10;
```

**判读**：

- 该查询在大实例/公网链路/慢盘上可能耗时 **10 秒以上**（实测默认 10s 读超时触发 2013 断连，放宽到 90s 后成功），监控实现中必须：独立连接、`read_timeout=60~90s`、频率 5–15 分钟一次、失败降级不影响主采集。
- `DATA_FREE` 大（实测某库 37MB 数据伴随 **110MB 碎片**）：频繁删除/批量写入后的表空间碎片，可作为"维护建议"记录；**不要在排查中直接执行 `OPTIMIZE TABLE`**（InnoDB 会重建表并消耗 IO/临时空间，大表需走 DBA 变更窗口，可评估 `innodb_file_per_table` 与低峰 `ALTER TABLE ... ENGINE=InnoDB`）。
- 容量数据要与**宿主机磁盘剩余量**（OS 层，见第 13 章）配合才能做磁盘预警；MySQL 层只能看到逻辑大小与 binlog 增长。
- 多账套共享实例要输出"全实例 Top 账套/Top 表"，而不只是应用配置的 `MYAPS_DB_SET` 账套——实测实例有 20+ 账套库，应用仅配置其中 2 个。

---

## 10. Step 7：复制、binlog 与配置基线

### 10.1 复制状态（先判断主/从角色）

```sql
-- MySQL 8.0.22+
SHOW REPLICA STATUS;
-- 更早版本 / 5.7
SHOW SLAVE STATUS;

-- 主库视角：binlog 与已注册从库
SHOW BINARY LOGS;
SHOW SLAVE HOSTS;
```

- 从库关键字段：`Replica_IO_Running/Slave_IO_Running`、`Replica_SQL_Running/Slave_SQL_Running`、`Seconds_Behind_Source/Seconds_Behind_Master`、`Last_Error/Last_SQL_Error`。
- 起步阈值：IO/SQL 线程必须 Yes；延迟 **≥60s 关注、≥300s 告警**（结合业务对读写分离/灾备的时效要求校准）。
- **主库上 `SHOW REPLICA STATUS` 为空是正常的**；判断主库是否有从库连接看 `processlist` 的 `Binlog Dump` 线程；`SHOW SLAVE HOSTS` 依赖从库注册，可能为空但 Binlog Dump 仍存在（实测即如此），两者不要互相替代。
- `SHOW BINARY LOGS` 汇总 binlog 数量与总大小（实测 2 个文件约 400MB），用于增长趋势与磁盘规划；清理由 `binlog_expire_logs_seconds`（8.0）/`expire_logs_days`（5.7）策略与 DBA 流程决定，排查不执行 `PURGE`。

### 10.2 配置基线巡检（建议每日一次或变更后执行）

将 Step 0 的变量结果与下列基线对照并记录偏差：`max_connections`、`innodb_buffer_pool_size`、`long_query_time`、`wait_timeout`、`innodb_flush_log_at_trx_commit`、`sync_binlog`、`binlog 过期策略`、`event_scheduler`、`transaction_isolation`、`innodb_lock_wait_timeout`、时区与 `NOW()`/业务时间是否一致。配置变更频率低，无需高频采集。

---

## 11. 指标选择决策矩阵（核心产出）

> 用法：Agent 完成第 3–10 章排查后，在「是否采集」列勾选，并按实测基线填写频率/阈值。**默认值是起步建议，不是标准结论**；业务高峰期至少观察 2–3 个采样窗口后再固化阈值。

| # | 域 | 候选指标（来源） | 什么情况下必采 | 建议采集方式/频率 | 起步告警/关注阈值（需基线校准） | 是否采集 |
|---|---|---|---|---|---|---|
| 1 | 存活延迟 | `SELECT 1` 往返 ms（现有） | 所有环境 | 现有 10s | 连续 3 次超阈值（已实现防抖） | ☑ 已有 |
| 2 | 服务端连接 | `Threads_connected`、`Threads_running` | 所有环境，尤其多账套共享实例 | STATUS 瞬时值，15–30s | 连接/`max_connections` ≥70% 关注、≥85% 告警；running 持续 >CPU 核数关注 | ☐ |
| 3 | 连接水位 | `Max_used_connections/max_connections` | 所有环境 | 1–5min | 峰值占比 ≥80% 评估扩容 | ☐ |
| 4 | 连接质量 | `Aborted_connects/Connections` **窗口增量比**、`Aborted_clients` 速率 | 跨公网/NAT、有连接池的环境必采 | 30s–5min 差分（业务低峰窗口新连接可能为 0，需拉长窗口或取多个业务时段） | 增量比 ≥1% 关注、≥5% 告警，且窗口内 `Connections` 增量 ≥20（最小分母，防低分母噪声）；**禁用累计比率直接告警**（129 天旧账会长期污染）；aborted_clients 速率突增关注 | ☐ |
| 5 | 拒绝连接 | `Connection_errors_max_connections` 增量 | 所有环境 | 30–60s | 出现增量即告警 | ☐ |
| 6 | 访问来源 | `processlist` 分组/来源 HOST | 安全巡检与排障；常态可分钟级聚合 | 30–60s 聚合，明细按需实时 | 未知公网来源、单 IP Sleep 异常堆积告警 | ☐ |
| 7 | 吞吐 | `Questions/s`、`Com_select/insert/update/delete/s` | 所有环境 | 30s 差分 | 主要用于基线与高峰曲线，陡降/陡增结合业务判断 | ☐ |
| 8 | 存储过程负载 | `Com_call_procedure/s` | MyAPS 账套库必采 | 30s 差分 | 与业务量级不符的突增/归零关注 | ☐ |
| 9 | 协议流量 | `Bytes_received/s`、`Bytes_sent/s` | 需要与 HTTP I/O 对账、排查大结果集时 | 30s 差分 | 出站持续打满网络带宽或显著大于应用 HTTP 出站时排查 | ☐ |
| 10 | 全局死锁 | `INNODB_METRICS.lock_deadlocks` 增量 | 有存储过程/并发写的账套库必采 | 30–60s 增量 | 5min ≥1 记录、≥3 告警（按业务校准）；与应用计数对账 | ☐ |
| 11 | 行锁等待 | `lock_row_lock_waits`、`Innodb_row_lock_time_avg/max` | 同上 | 30–60s | 平均 >50ms 关注，最大达秒级告警 | ☐ |
| 12 | 长事务 | `information_schema.innodb_trx.age_s`、`trx_rseg_history_len` | 有大批量同步/长事务的环境必采 | 30–60s | 事务 ≥30s 关注、≥60s 告警；history len 持续 >10000 关注 | ☐ |
| 13 | 实时锁等待 | `data_lock_waits`/`innodb_lock_waits` | 排障型指标，不必高频持久化 | 实时/30s | 持续非 0 即定位阻塞链 | ☐ |
| 14 | BP 命中 | `1 − reads/read_requests` | 所有 InnoDB 环境 | 1–5min | <99% 关注（必须结合 BP 绝对大小） | ☐ |
| 15 | BP 容量压力 | `innodb_buffer_pool_size`、`buffer_pool_wait_free` 增量、脏页比例 | BP 未按内存调优（如 ≤16MB）时必采 | 60s | `wait_free` 持续增长关注；脏页比例持续 >50% 关注 | ☐ |
| 16 | InnoDB I/O 积压 | `*_pending_fsyncs/writes` | 磁盘延迟疑似、云盘环境 | 15–30s | 任一 pending 持续 >0 即告警并联动 OS 磁盘指标 | ☐ |
| 17 | I/O 等待分布 | `events_waits_summary`、`file_summary_by_instance` 差分 | 深度性能排障 | 1–5min | 数据/redo/binlog 文件等待秒数速率异常升高 | ☐ |
| 18 | 低效访问 | `Select_full_join`、`Select_scan`、`Created_tmp_disk_tables` 速率 | 性能优化期 | 60s 差分 | 速率持续升高 → 用 #19 定位 SQL | ☐ |
| 19 | 慢 SQL 摘要 | digest Top N（avg/max/calls/**FIRST_SEEN/LAST_SEEN**/无索引/扫描返回行） | **所有环境必采**，弥补应用 hook 盲区 | 1–5min 快照 | **仅对 `LAST_SEEN` 在近 24h（可配）内的模板实时告警**：avg ≥1s 且 calls≥5，或高频且 no_index≈calls；窗口外累计慢模板只进历史优化清单；共享实例按纳管账套过滤 | ☐ |
| 20 | 容量/碎片 | `information_schema.TABLES` 按库/Top 表 | 所有环境，尤其多账套共享实例 | **5–15min 独立长超时** | 结合宿主机磁盘：≥75% 关注、≥85% 告警；DATA_FREE 异常记录维护建议 | ☐ |
| 21 | 复制健康 | `SHOW REPLICA/SLAVE STATUS` 线程与延迟 | 有从库/灾备/读写分离时 | 15–30s | 线程非 Yes 紧急；延迟 ≥60s 关注、≥300s 告警 | ☐ |
| 22 | binlog 增长 | `SHOW BINARY LOGS` 总大小/文件数 | 开启 binlog 的生产库 | 5–15min | 增长速率结合磁盘容量；过期策略缺失提示风险 | ☐ |
| 23 | 配置基线 | Step 0 变量集 | 所有环境 | 每日/变更后 | 与第 3 章基线表偏差项记录并给整改建议 | ☐ |
| 24 | OS 层（CPU/内存/磁盘/网卡） | **不在 MySQL 连接层**，见第 13 章 | 能获得宿主机/云监控权限时 | agent/exporter | 按 OS 与云盘基线 | ☐ 通道受限 |

**精简起步套餐（如果生产要求最小采集面）**：#1（已有）+ #2/#4（连接）+ #8（存储过程 QPS）+ #10/#12（死锁与长事务）+ #14/#16（BP 与 I/O 积压）+ #19（digest）+ #20（容量）+ #21（若有从库）。这组指标全部可由只读账号通过 MySQL 协议获得，覆盖"连不上、变慢、锁、磁盘、慢 SQL、容量、复制"七类生产事故主因。

---

## 12. 回归 MyAPS 监控的落地映射（可选）

若排查后决定把指标并入现有监控页，遵循项目既有结构（仅指引，不在本次排查中改代码）：

- **采集器**：在 [apps/common/monitor/collectors/db_collector.py](file:///data/opt/myaps_api/apps/common/monitor/collectors/db_collector.py) 的 `DatabaseCollector` 中新增"实例级指标"方法；实例全局状态按 `MYAPS_DB_SET` 去重后只对主账套实例采集一次，库级指标（digest/容量）再按 schema 分组。
- **查询通道**：复用现有 Tortoise 连接执行 `SHOW`/系统视图查询，全部加 `asyncio.wait_for` 超时与异常降级；容量类查询使用更长超时并放入独立低频任务，避免拖垮 10 秒轮询。
- **差分器**：累计计数器参考 [resource_collector.py](file:///data/opt/myaps_api/apps/common/monitor/collectors/resource_collector.py) 中 `DiskIOSampler` 与网卡带宽的两次采样差值模式，计数器回退（DB 重启）时重置基线，杜绝负速率。
- **持久化**：如需历史曲线，按 [apps/common/monitor/models.py](file:///data/opt/myaps_api/apps/common/monitor/models.py) 现有 Tortoise 模型 + SQLite 监控库模式新增快照表与幂等迁移（`ensure_sqlite_monitor_tables` 增量列模式）。
- **前端**：新指标优先在数据库卡片内以折叠区/新图表呈现；若新增 JS/CSS，升级 `static/monitor/index.html` 中的 `monitor.js?v=` 缓存版本；文案走 i18n 三语。
- **兼容分支**：MySQL 5.7 用 `innodb_locks/innodb_lock_waits` 与 `SHOW SLAVE STATUS`，8.0 用 `data_locks/data_lock_waits` 与 `SHOW REPLICA STATUS`；`Innodb_deadlocks` 取不到时回退 `INNODB_METRICS`。

---

## 13. 边界说明：宿主机 OS 层指标（Linux/Windows）

本方案刻意限定在"仅靠 MySQL 连接"可获得的指标。**宿主机 CPU、物理内存、磁盘剩余量/IOPS 延迟、网卡与 TCP 重传**无法通过 SQL 直接获得（`SHOW GLOBAL STATUS` 只有 InnoDB 间接计数器）。若生产 Agent 就运行在数据库宿主机上，可补充：

- **Linux**：`/proc/stat`、`/proc/meminfo`、`df -h`、`iostat -x`（`await`、`%util`）、`ss -ti`（RTT/重传）、`vmstat`，或 psutil / node_exporter。
- **Windows**：性能计数器（PDH）`\Processor(_Total)\% Processor Time`、`\Memory\Available MBytes`、`\PhysicalDisk(*)\Avg. Disk sec/Transfer`、`\LogicalDisk(*)\% Free Space`，或 windows_exporter / WMI CIM。
- **跨平台远程通道**：云厂商监控 API（优先，需只读云监控授权）> 宿主机 exporter/agent > SSH(Linux)/WinRM(Windows) 远程拉取（凭据与端口安全成本最高，公网主机禁止裸露 22/5985）。

**联动判据**：OS 磁盘 `await/%util` 高 + MySQL `Innodb_os_log_pending_fsyncs`/`data_pending_fsyncs` 持续 >0 + `file_summary_by_instance` redo/数据文件等待高，三者同时出现即可定位为宿主机磁盘 I/O 瓶颈，而不是 SQL 或锁问题。

---

## 附录 A：一键只读评估脚本（推荐 Agent 直接执行）

> 以下脚本已在 MySQL 8.0.25/Win64 实例实测跑通（9 个报告章节全部正常，容量长查询走独立 90s 连接）。将其保存为 `mysql_metric_assess.py`，`pip install pymysql` 后按第 2.2 节设置环境变量并运行：
>
> ```bash
> python mysql_metric_assess.py --interval 30 --top 10 --out assess_report.md
> # 公网/慢实例若只想快速出核心报告：
> python mysql_metric_assess.py --interval 10 --no-capacity --out assess_report.md
> ```

```python
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MySQL 生产账套库指标只读评估采样器（可迁移到生产环境 agent）

特性：
- 仅执行 SHOW / SELECT 系统视图，不写任何数据、不执行 DDL
- 两次 GLOBAL STATUS 快照差分，输出速率类指标（累计计数器不能直接画曲线）
- 兼容 MySQL 5.7 / 8.0（data_locks 自动降级为 innodb_locks；REPLICA/SLAVE 自动切换）
- 容量聚合使用独立长超时连接，失败只降级不影响主报告
- 密码只从环境变量读取，不接受命令行参数，避免出现在进程命令行

环境变量：
  DB_HOST=127.0.0.1
  DB_PORT=3306
  DB_USER=monitor_ro
  DB_PASSWORD=********
  DB_NAME=mingluo              # 可选，仅用于默认连接库与报告展示
  DB_CONNECT_TIMEOUT=8
  DB_READ_TIMEOUT=20

用法：
  python mysql_metric_assess.py --interval 30 --top 10 --out assess_report.md
  python mysql_metric_assess.py --no-capacity          # 跳过较慢的容量聚合
"""

import argparse
import datetime as dt
import os
import sys
import time

try:
    import pymysql
except ImportError:
    sys.exit("缺少依赖 pymysql，请先执行: pip install pymysql")


# ---------- 连接 ----------

def env(key, default=None):
    return os.environ.get(key, default)


def connect(read_timeout=None, database=None):
    return pymysql.connect(
        host=env("DB_HOST", "127.0.0.1"),
        port=int(env("DB_PORT", "3306")),
        user=env("DB_USER", "root"),
        password=env("DB_PASSWORD", ""),
        database=database if database is not None else env("DB_NAME"),
        connect_timeout=int(env("DB_CONNECT_TIMEOUT", "8")),
        read_timeout=read_timeout or int(env("DB_READ_TIMEOUT", "20")),
        charset="utf8mb4",
    )


def rows(cur, sql, params=None):
    """执行查询并返回 (columns, list[dict])；失败返回 (None, None)。"""
    try:
        cur.execute(sql, params or ())
        cols = [d[0] for d in cur.description] if cur.description else []
        return cols, [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as e:
        return ["error"], [{"error": f"{type(e).__name__}: {str(e)[:200]}"}]


def show_vars(cur, names):
    if not names:
        return {}
    quoted = ",".join("'" + n.replace("'", "") + "'" for n in names)
    _, data = rows(cur, f"SHOW VARIABLES WHERE Variable_name IN ({quoted})")
    return {r.get("Variable_name"): r.get("Value") for r in (data or []) if "Variable_name" in r}


# ---------- 快照与差分 ----------

def status_snapshot(cur):
    cur.execute("SHOW GLOBAL STATUS")
    return {r[0]: _to_float(r[1]) for r in cur.fetchall()}


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def diff_rates(s1, s2, interval):
    """累计计数器差分；DB 重启导致回退时该键标记为 None。"""
    rates = {}
    for k, v2 in s2.items():
        if k not in s1:
            continue
        delta = v2 - s1[k]
        rates[k] = None if delta < 0 else round(delta / interval, 3)
    return rates


def pct(numer, denom):
    try:
        if denom is None or float(denom) == 0:
            return None
        return round(100.0 * float(numer) / float(denom), 2)
    except (TypeError, ValueError):
        return None


# ---------- 各诊断块 ----------

def block_basic(cur, ver_str):
    vars_ = show_vars(cur, [
        "version_comment", "version_compile_os", "version_compile_machine",
        "hostname", "datadir", "max_connections", "innodb_buffer_pool_size",
        "long_query_time", "wait_timeout", "interactive_timeout",
        "performance_schema", "event_scheduler", "read_only", "super_read_only",
        "log_bin", "innodb_flush_log_at_trx_commit", "sync_binlog",
        "transaction_isolation", "tx_isolation", "innodb_lock_wait_timeout",
    ])
    lines = ["| 项 | 值 |", "|---|---|"]
    lines.append(f"| MySQL 版本 | {ver_str} |")
    label_map = [
        ("version_comment", "发行版"), ("version_compile_os", "操作系统标识"),
        ("version_compile_machine", "架构"), ("hostname", "主机名"),
        ("datadir", "数据目录"), ("max_connections", "最大连接数"),
        ("innodb_buffer_pool_size", "Buffer Pool 字节"),
        ("long_query_time", "慢查询阈值(秒)"), ("wait_timeout", "wait_timeout(秒)"),
        ("performance_schema", "performance_schema"), ("event_scheduler", "事件调度器"),
        ("read_only", "read_only"), ("super_read_only", "super_read_only"),
        ("log_bin", "binlog"), ("innodb_flush_log_at_trx_commit", "flush_log_at_trx_commit"),
        ("sync_binlog", "sync_binlog"), ("transaction_isolation", "隔离级别"),
        ("tx_isolation", "隔离级别(5.7)"), ("innodb_lock_wait_timeout", "锁等待超时(秒)"),
    ]
    for k, label in label_map:
        if k in vars_:
            lines.append(f"| {label} | {vars_[k]} |")
    return "\n".join(lines), vars_


def block_rates(rates, s2, interval):
    keys = [
        ("Questions", "总语句速率 Questions/s"),
        ("Com_select", "SELECT/s"), ("Com_insert", "INSERT/s"),
        ("Com_update", "UPDATE/s"), ("Com_delete", "DELETE/s"),
        ("Com_call_procedure", "CALL 存储过程/s"),
        ("Bytes_received", "入站字节 B/s"), ("Bytes_sent", "出站字节 B/s"),
        ("Connections", "新建连接/s"), ("Aborted_connects", "中止连接尝试/s"),
        ("Aborted_clients", "异常断开客户端/s"), ("Slow_queries", "慢查询增长/s"),
        ("Innodb_row_lock_waits", "行锁等待/s"),
        ("Innodb_deadlocks", "死锁/s(部分版本为空,看INNODB_METRICS)"),
        ("Innodb_rows_read", "InnoDB 读行/s"),
        ("Innodb_rows_inserted", "InnoDB 插入行/s"),
        ("Innodb_rows_updated", "InnoDB 更新行/s"),
        ("Innodb_rows_deleted", "InnoDB 删除行/s"),
    ]
    lines = [f"采样间隔 **{interval}s**（速率为该窗口平均值；`回退` 表示计数器重置/DB 重启）", "",
             "| 指标 | 速率 | 当前累计值 |", "|---|---:|---:|"]
    for k, label in keys:
        if k not in s2:
            continue
        r = rates.get(k)
        r_text = "回退/重置" if r is None else r
        lines.append(f"| {label} | {r_text} | {int(s2.get(k, 0))} |")

    # 瞬时/水位类（非速率）
    instant = [
        ("Threads_connected", "当前连接线程"), ("Threads_running", "活跃执行线程"),
        ("Max_used_connections", "历史峰值连接"),
        ("Innodb_buffer_pool_pages_total", "BP 总页(16KB/页)"),
        ("Innodb_buffer_pool_pages_dirty", "BP 脏页"),
        ("Innodb_buffer_pool_wait_free", "等空闲页次数"),
        ("Innodb_data_pending_fsyncs", "待 fsync 数据文件"),
        ("Innodb_os_log_pending_fsyncs", "待 fsync redo"),
        ("Innodb_os_log_pending_writes", "待写 redo"),
        ("Select_full_join", "无索引连接累计"), ("Select_scan", "全表扫描累计"),
        ("Created_tmp_tables", "内存临时表累计"),
        ("Created_tmp_disk_tables", "落盘临时表累计"),
    ]
    lines += ["", "| 瞬时/累计指标 | 值 |", "|---|---:|"]
    for k, label in instant:
        if k in s2:
            lines.append(f"| {label} | {int(s2[k])} |")

    hit = None
    rr = s2.get("Innodb_buffer_pool_read_requests")
    rd = s2.get("Innodb_buffer_pool_reads")
    if rr and rr > 0:
        hit = round(100 * (1 - rd / rr), 3)
        lines.append(f"| Buffer Pool 命中率(累计) | {hit}% |")
    return "\n".join(lines), hit


def block_risks(s2, vars_, hit, metrics_map, digest_rows, trx_rows, interval,
                active_hours=24, rates=None):
    risks = []
    # 连接质量必须用采样窗口增量比：累计比率会被实例启动以来的历史旧账长期污染
    if rates is not None:
        conn_delta = (rates.get("Connections") or 0) * interval
        abort_delta = (rates.get("Aborted_connects") or 0) * interval
        if conn_delta < 20:
            risks.append(f"- [低] 本采样窗口新建连接仅 {conn_delta:.0f} 个（<20 最小分母），"
                         "Aborted 增量率不具统计意义；长连接池常态下新连接很少，应在业务高峰或拉长 interval 复测，"
                         "**不要使用累计 Aborted_connects/Connections 比率直接告警**")
        else:
            win_ratio = pct(abort_delta, conn_delta)
            if win_ratio is not None and win_ratio >= 1:
                level = "高" if win_ratio >= 5 else "中"
                risks.append(f"- [{level}] 窗口内 Aborted 增量率 = **{win_ratio}%**"
                             f"（中止 {abort_delta:.0f}/新建 {conn_delta:.0f}，{interval}s 窗口），"
                             "排查网络中断、公网扫描、鉴权失败、wait_timeout 断连")

    max_conn = _to_float(vars_.get("max_connections"))
    conn_usage = pct(s2.get("Threads_connected"), max_conn)
    if conn_usage is not None and conn_usage >= 70:
        level = "高" if conn_usage >= 85 else "中"
        risks.append(f"- [{level}] 连接数使用率 **{conn_usage}%**"
                     f"（{int(s2.get('Threads_connected',0))}/{int(max_conn)}），关注连接池上限与泄漏")

    if hit is not None and hit < 99:
        risks.append(f"- [中] Buffer Pool 命中率 **{hit}%** < 99%，结合 buffer_pool_size 与物理内存评估扩容")
    if _to_float(vars_.get("innodb_buffer_pool_size")) <= 16 * 1024 * 1024:
        risks.append("- [高] `innodb_buffer_pool_size` ≤ 16MB，疑似安装后未调优（默认实例也常为 128MB 起）")

    wf = metrics_map.get("buffer_pool_wait_free")
    if wf is not None and _to_float(wf) > 0:
        risks.append(f"- [中] INNODB_METRICS buffer_pool_wait_free={wf}，存在等待空闲脏页，BP 可能偏小")

    dl = metrics_map.get("lock_deadlocks")
    lto = metrics_map.get("lock_timeouts")
    if _to_float(dl) > 0:
        risks.append(f"- [高] 实例全局死锁累计 **{dl}** 次（应用侧计数可能漏统外部客户端）")
    if _to_float(lto) > 0:
        risks.append(f"- [中] 行锁等待超时累计 **{lto}** 次")

    hist = metrics_map.get("trx_rseg_history_len")
    if hist is not None and _to_float(hist) > 10000:
        risks.append(f"- [中] undo 历史链长度 trx_rseg_history_len={hist}，可能存在长事务/purge 滞后")

    if trx_rows:
        risks.append(f"- [中] 当前存在 **{len(trx_rows)}** 个运行时间较长的事务，见锁与事务小节")

    slow_th = _to_float(vars_.get("long_query_time"))
    slow_cnt = s2.get("Slow_queries", 0)
    if slow_th >= 10 and slow_cnt <= 5:
        risks.append(f"- [低] long_query_time={slow_th:g}s 过粗且 Slow_queries 仅 {int(slow_cnt)}，"
                     "该计数器无观测价值，建议依赖 digest 或调低到 1~2s")

    if digest_rows:
        slow_procs = [r for r in digest_rows if _to_float(r.get("avg_ms")) >= 1000]
        recent_slow = [r for r in slow_procs
                       if r.get("last_seen_hours_ago") is not None
                       and _to_float(r.get("last_seen_hours_ago")) <= active_hours]
        if recent_slow:
            risks.append(f"- [高] 近 {active_hours}h 仍有 **{len(recent_slow)}** 类 avg≥1s 的 SQL/存储过程在执行，"
                         "见 Top SQL「近期仍活跃」表（实时告警候选）")
        elif slow_procs:
            risks.append(f"- [低] 累计 Top 中有 **{len(slow_procs)}** 类 avg≥1s 模板，但近 {active_hours}h 未再出现，"
                         "属历史旧账，进优化清单即可，不应据此实时告警")

    if not risks:
        risks.append("- 未触发内置经验规则；仍需结合业务峰值时段与两次以上采样判断")
    return "\n".join(risks)


def block_innodb_metrics(cur):
    sql = """
        SELECT NAME, COUNT, COMMENT
        FROM information_schema.INNODB_METRICS
        WHERE NAME IN (
          'lock_deadlocks','lock_timeouts','lock_row_lock_waits',
          'trx_rseg_history_len','buffer_pool_wait_free',
          'buffer_pool_reads','buffer_pool_read_requests')
    """
    _, data = rows(cur, sql)
    if not data or "error" in (data[0] if data else {}):
        return "INNODB_METRICS 不可读（5.7 需确认已启用相关 meter）", {}
    m = {r["NAME"]: r["COUNT"] for r in data}
    lines = ["| 指标 | 值 | 说明 |", "|---|---:|---|"]
    for r in data:
        lines.append(f"| {r['NAME']} | {r['COUNT']} | {r.get('COMMENT','')} |")
    return "\n".join(lines), m


def block_locks_trx(cur, major):
    out = []
    if major >= 8:
        _, locks = rows(cur, "SELECT COUNT(*) c FROM performance_schema.data_locks")
        _, waits = rows(cur, "SELECT COUNT(*) c FROM performance_schema.data_lock_waits")
        c1 = locks[0]["c"] if locks and "c" in locks[0] else "N/A"
        c2 = waits[0]["c"] if waits and "c" in waits[0] else "N/A"
        out.append(f"- 当前 data_locks 持锁记录：**{c1}**；data_lock_waits 等待：**{c2}**")
    else:
        _, locks = rows(cur, "SELECT COUNT(*) c FROM information_schema.innodb_locks")
        _, waits = rows(cur, "SELECT COUNT(*) c FROM information_schema.innodb_lock_waits")
        c1 = locks[0]["c"] if locks and "c" in locks[0] else "N/A"
        c2 = waits[0]["c"] if waits and "c" in waits[0] else "N/A"
        out.append(f"- 当前 innodb_locks：**{c1}**；innodb_lock_waits：**{c2}**（MySQL 5.7 口径）")

    # 运行超过 30s 的事务
    _, trx = rows(cur, """
        SELECT trx_id, trx_started,
               TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS age_s,
               trx_rows_locked, trx_rows_modified,
               LEFT(COALESCE(trx_query,''), 160) AS query_head
        FROM information_schema.innodb_trx
        WHERE TIMESTAMPDIFF(SECOND, trx_started, NOW()) >= 30
        ORDER BY trx_started LIMIT 20
    """)
    long_trx = []
    if trx and "trx_id" in (trx[0] if trx else {}):
        long_trx = trx
        out.append(f"\n运行 ≥30s 的事务 **{len(trx)}** 个：\n")
        out.append("| trx_id | 已运行(s) | 锁行 | 修改行 | SQL 摘要 |")
        out.append("|---|---:|---:|---:|---|")
        for r in trx:
            q = (r.get("query_head") or "").replace("|", "\\|").replace("\n", " ")
            out.append(f"| {r['trx_id']} | {r['age_s']} | {r['trx_rows_locked']} | "
                       f"{r['trx_rows_modified']} | `{q}` |")
    else:
        out.append("\n- 无运行 ≥30s 的事务（或 innodb_trx 不可读）")
    return "\n".join(out), long_trx


def block_processlist(cur):
    _, data = rows(cur, """
        SELECT USER, DB, COMMAND, STATE, COUNT(*) AS c
        FROM information_schema.processlist
        GROUP BY USER, DB, COMMAND, STATE
        ORDER BY c DESC LIMIT 25
    """)
    if not data or "error" in (data[0] if data else {}):
        return "processlist 不可读（需要 PROCESS 权限）"
    lines = ["| USER | DB | COMMAND | STATE | 连接数 |", "|---|---|---|---|---:|"]
    for r in data:
        state = (r.get("STATE") or "").replace("|", "\\|")
        lines.append(f"| {r.get('USER')} | {r.get('DB')} | {r.get('COMMAND')} | {state} | {r.get('c')} |")
    return "\n".join(lines)


def block_digest(cur, top, active_hours=24):
    sql = f"""
        SELECT SCHEMA_NAME AS db, COUNT_STAR AS calls,
               ROUND(AVG_TIMER_WAIT/1e9,1) AS avg_ms,
               ROUND(MAX_TIMER_WAIT/1e9,1) AS max_ms,
               SUM_ROWS_EXAMINED AS examined, SUM_ROWS_SENT AS sent,
               SUM_NO_INDEX_USED AS no_index,
               FIRST_SEEN AS first_seen, LAST_SEEN AS last_seen,
               ROUND(TIMESTAMPDIFF(MINUTE, LAST_SEEN, NOW())/60, 1) AS last_seen_hours_ago,
               LEFT(DIGEST_TEXT, 180) AS digest
        FROM performance_schema.events_statements_summary_by_digest
        ORDER BY SUM_TIMER_WAIT DESC LIMIT {int(top)}
    """
    _, data = rows(cur, sql)
    if not data or "error" in (data[0] if data else {}):
        return "digest 不可读（performance_schema 未开启或无 SELECT 权限）", []
    lines = [f"按累计耗时排序 Top {top}（覆盖**所有客户端来源**，含事件调度器/外部程序）",
             f"⚠️ avg/峰时为实例启动以来累计值；只有“最近发生 ≤ {active_hours}h”的模板才代表近期仍在执行", "",
             "| 账套库 | 次数 | 均时ms | 峰时ms | 最近发生(h前) | 扫描行 | 返回行 | 无索引 | SQL 模板 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    for r in data:
        d = (r.get("digest") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {r.get('db')} | {r.get('calls')} | {r.get('avg_ms')} | {r.get('max_ms')} | "
                     f"{r.get('last_seen_hours_ago')} | {r.get('examined')} | {r.get('sent')} | "
                     f"{r.get('no_index')} | `{d}` |")

    # 近因视角：最近 active_hours 内仍活跃的慢模板（这才是告警候选）
    _, active = rows(cur, f"""
        SELECT SCHEMA_NAME AS db, COUNT_STAR AS calls,
               ROUND(AVG_TIMER_WAIT/1e9,1) AS avg_ms,
               ROUND(MAX_TIMER_WAIT/1e9,1) AS max_ms,
               ROUND(TIMESTAMPDIFF(MINUTE, LAST_SEEN, NOW())/60, 1) AS last_seen_hours_ago,
               LEFT(DIGEST_TEXT, 160) AS digest
        FROM performance_schema.events_statements_summary_by_digest
        WHERE LAST_SEEN > NOW() - INTERVAL {int(active_hours)} HOUR
          AND AVG_TIMER_WAIT/1e9 >= 1000 AND COUNT_STAR >= 5
        ORDER BY AVG_TIMER_WAIT DESC LIMIT {int(top)}
    """)
    lines += ["", f"### 近 {active_hours}h 仍活跃的慢模板（avg≥1s 且次数≥5，实时告警候选）", ""]
    if active:
        lines += ["| 账套库 | 次数 | 均时ms | 峰时ms | 最近(h前) | SQL 模板 |",
                  "|---|---:|---:|---:|---:|---|"]
        for r in active:
            d = (r.get("digest") or "").replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {r.get('db')} | {r.get('calls')} | {r.get('avg_ms')} | {r.get('max_ms')} | "
                         f"{r.get('last_seen_hours_ago')} | `{d}` |")
    else:
        lines.append(f"- 近 {active_hours}h 无满足条件的慢模板（累计 Top 中的高 avg 语句可能是历史旧账）")
    return "\n".join(lines), data


def block_capacity():
    """独立连接 + 长超时；该查询在公网/慢盘实例上可能耗时数十秒。"""
    try:
        conn = connect(read_timeout=90)
    except Exception as e:
        return f"容量采集连接失败: {type(e).__name__}: {str(e)[:160]}"
    try:
        cur = conn.cursor()
        _, schemas = rows(cur, """
            SELECT TABLE_SCHEMA AS db, COUNT(*) AS tables_n,
                   ROUND(SUM(DATA_LENGTH)/1024/1024,1) AS data_mb,
                   ROUND(SUM(INDEX_LENGTH)/1024/1024,1) AS idx_mb,
                   ROUND(SUM(DATA_FREE)/1024/1024,1) AS free_mb,
                   SUM(TABLE_ROWS) AS approx_rows
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA NOT IN ('information_schema','performance_schema','mysql','sys')
            GROUP BY TABLE_SCHEMA
            ORDER BY (SUM(DATA_LENGTH)+SUM(INDEX_LENGTH)) DESC LIMIT 20
        """)
        _, tops = rows(cur, """
            SELECT TABLE_SCHEMA AS db, TABLE_NAME AS tbl, ENGINE,
                   ROUND((DATA_LENGTH+INDEX_LENGTH)/1024/1024,1) AS total_mb,
                   TABLE_ROWS AS approx_rows
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA NOT IN ('information_schema','performance_schema','mysql','sys')
            ORDER BY (DATA_LENGTH+INDEX_LENGTH) DESC LIMIT 10
        """)
        out = ["### 账套库容量（元数据近似值，非精确行数）", "",
               "| 账套库 | 表数 | 数据MB | 索引MB | 碎片MB | 近似行数 |",
               "|---|---:|---:|---:|---:|---:|"]
        for r in schemas or []:
            if "db" not in r:
                return f"容量查询失败: {r.get('error')}"
            out.append(f"| {r['db']} | {r['tables_n']} | {r['data_mb']} | {r['idx_mb']} | "
                       f"{r['free_mb']} | {r['approx_rows']} |")
        out += ["", "### Top 10 大表", "",
                "| 账套库 | 表名 | 引擎 | 总MB | 近似行数 |", "|---|---|---|---:|---:|"]
        for r in tops or []:
            out.append(f"| {r['db']} | {r['tbl']} | {r['ENGINE']} | {r['total_mb']} | {r['approx_rows']} |")
        return "\n".join(out)
    finally:
        conn.close()


def block_replication(cur):
    _, rep = rows(cur, "SHOW REPLICA STATUS")
    if rep and "Replica_IO_Running" in (rep[0] if rep else {}):
        r = rep[0]
        return ("### 复制状态（从库视角）\n\n"
                f"- IO 线程: **{r.get('Replica_IO_Running')}**；SQL 线程: **{r.get('Replica_SQL_Running')}**；"
                f"延迟 Seconds_Behind_Source: **{r.get('Seconds_Behind_Source')}**\n"
                f"- 主库: {r.get('Source_Host')}:{r.get('Source_Port')}；"
                f"最近错误: {str(r.get('Last_Error'))[:200]}")
    _, rep = rows(cur, "SHOW SLAVE STATUS")
    if rep and "Slave_IO_Running" in (rep[0] if rep else {}):
        r = rep[0]
        return ("### 复制状态（从库视角，5.7 语法）\n\n"
                f"- IO 线程: **{r.get('Slave_IO_Running')}**；SQL 线程: **{r.get('Slave_SQL_Running')}**；"
                f"延迟 Seconds_Behind_Master: **{r.get('Seconds_Behind_Master')}**\n"
                f"- 主库: {r.get('Master_Host')}:{r.get('Master_Port')}；"
                f"最近错误: {str(r.get('Last_Error'))[:200]}")
    # 主库视角：binlog 与已连接从库
    _, logs = rows(cur, "SHOW BINARY LOGS")
    _, hosts = rows(cur, "SHOW SLAVE HOSTS")
    out = ["### binlog / 主库视角"]
    if logs and "Log_name" in (logs[0] if logs else {}):
        total_mb = round(sum(_to_float(r.get("File_size")) for r in logs) / 1024 / 1024, 1)
        out.append(f"- binlog 文件 {len(logs)} 个，合计约 **{total_mb} MB**（注意磁盘增长与过期策略）")
    else:
        out.append("- 无 binlog 或无 REPLICATION CLIENT 权限")
    if hosts and "Server_id" in (hosts[0] if hosts else {}):
        out.append(f"- 已注册从库 **{len(hosts)}** 个: " +
                   ", ".join(f"{h.get('Host')}:{h.get('Port')}" for h in hosts))
    else:
        out.append("- SHOW SLAVE HOSTS 无记录（从库未注册或未连接，不代表没有 Binlog Dump 线程）")
    return "\n".join(out)


# ---------- 主流程 ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=30, help="两次 STATUS 快照间隔秒数")
    ap.add_argument("--top", type=int, default=10, help="digest Top N")
    ap.add_argument("--no-capacity", action="store_true", help="跳过慢查询容量聚合")
    ap.add_argument("--active-hours", type=int, default=24, help="慢 SQL 近因窗口（小时），仅窗口内模板触发高风险线索")
    ap.add_argument("--out", default="", help="报告输出路径；缺省输出到 stdout")
    args = ap.parse_args()

    conn = connect()
    cur = conn.cursor()
    ver = rows(cur, "SELECT VERSION() AS v")[1][0]["v"]
    major = int(str(ver).split(".")[0]) if str(ver).split(".")[0].isdigit() else 5

    snap1 = status_snapshot(cur)
    time.sleep(args.interval)
    snap2 = status_snapshot(cur)
    rates = diff_rates(snap1, snap2, args.interval)

    basic_md, vars_ = block_basic(cur, ver)
    rates_md, hit = block_rates(rates, snap2, args.interval)
    metrics_md, metrics_map = block_innodb_metrics(cur)
    locks_md, trx_rows = block_locks_trx(cur, major)
    proc_md = block_processlist(cur)
    digest_md, digest_rows = block_digest(cur, args.top, args.active_hours)
    repl_md = block_replication(cur)
    cap_md = "" if args.no_capacity else block_capacity()

    risk_md = block_risks(snap2, vars_, hit, metrics_map, digest_rows, trx_rows,
                          args.interval, args.active_hours, rates)

    target = f"{env('DB_HOST','127.0.0.1')}:{env('DB_PORT','3306')}/{env('DB_NAME','')}"
    report = f"""# MySQL 生产账套库指标评估报告

- 生成时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
- 目标：`{target}`（报告外发前请按合规要求脱敏 IP/库名）
- 采样间隔：{args.interval}s

## 1. 基础画像

{basic_md}

## 2. 吞吐、流量与关键计数器（差分速率）

{rates_md}

## 3. 内置经验规则自动线索

{risk_md}

> 规则阈值仅为起步默认值，必须结合业务高峰时段与多次采样基线校准，不作为直接告警结论。

## 4. InnoDB 指标（INNODB_METRICS）

{metrics_md}

## 5. 锁与长事务

{locks_md}

## 6. 连接/线程分组（processlist）

{proc_md}

## 7. Top SQL / 存储过程（digest 全来源）

{digest_md}

## 8. 复制与 binlog

{repl_md}
"""
    if cap_md:
        report += f"\n## 9. 容量与大表\n\n{cap_md}\n"

    conn.close()

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report)
        print(f"报告已写入: {args.out}")
    else:
        print(report)


if __name__ == "__main__":
    main()
```

---

## 附录 B：生产排查报告模板（Agent 填写）

```markdown
# <客户/账套> 生产数据库监控指标排查报告

- 排查时间：____  执行 Agent：____  采样窗口：____s × ____ 次
- 连接目标：<host:port>/<db>（外发版本请脱敏）
- MySQL 版本/发行版/宿主机 OS 标识：____
- 实例角色：□ 主库（Binlog Dump 线程：□有 □无） □ 从库（延迟 ____s） □ 单机
- 纳管账套 schema 数量：____；应用已配置账套：____
- 监控账号权限：____（是否高权账号：□是，风险建议：____）

## 一、关键发现（按严重度，每条附数值+时间+SQL 来源）
- P0：
- P1：
- P2/建议：

## 二、核心采样数据（粘贴脚本报告第 2~8 章关键行）
- QPS / Com_call_procedure / Bytes：
- 连接使用率 / Aborted 率：
- 死锁 / 行锁等待 / 长事务 / history len：
- BP 命中率 / wait_free / pending fsync：
- digest Top3（平均耗时、无索引、扫描/返回行）：
- 容量 Top 账套/Top 表 / DATA_FREE：
- 复制与 binlog：

## 三、指标采集决策（勾选第 11 章矩阵）
- 本期纳入采集：#____
- 暂不采集及原因：____
- 频率与阈值本地化结果：____

## 四、容量与风险
- 实例总逻辑大小 ____MB；最大账套 ____；最大表 ____；碎片 ____
- 宿主机磁盘剩余（若可获取）：____
- 配置基线偏差（BP/long_query_time/双1/wait_timeout/过期策略）：____
- 安全风险（公网暴露/高权账号/未知来源 IP）：____

## 五、待 DBA/客户确认事项与下一步
1.
2.
```

---

## 附录 C：无 Python 环境时的分步 SQL 合集

可直接通过 `mysql -h ... -u ... -p < assess.sql` 或客户端逐段执行；**第 C2 段需要执行两次做差分，第 C6 段较慢请使用长读超时（60–90s）并在低峰执行**。

```sql
-- ========== C0 基础画像 ==========
SELECT VERSION();
SHOW VARIABLES WHERE Variable_name IN (
  'version_comment','version_compile_os','version_compile_machine','hostname','datadir',
  'max_connections','innodb_buffer_pool_size','long_query_time','wait_timeout',
  'performance_schema','event_scheduler','read_only','super_read_only','log_bin',
  'innodb_flush_log_at_trx_commit','sync_binlog','transaction_isolation','innodb_lock_wait_timeout');
SHOW GRANTS FOR CURRENT_USER();

-- ========== C1 连接与访问 ==========
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Uptime','Connections','Aborted_connects','Aborted_clients',
  'Threads_connected','Threads_running','Max_used_connections','Connection_errors_max_connections');
SELECT USER,DB,COMMAND,STATE,COUNT(*) AS c
FROM information_schema.processlist
GROUP BY USER,DB,COMMAND,STATE ORDER BY c DESC LIMIT 25;

-- ========== C2 吞吐/流量（执行两次，间隔30s，(V2-V1)/30） ==========
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Questions','Com_select','Com_insert','Com_update','Com_delete','Com_call_procedure',
  'Bytes_received','Bytes_sent','Slow_queries','Innodb_row_lock_waits','Innodb_deadlocks',
  'Innodb_rows_read','Innodb_rows_inserted','Innodb_rows_updated','Innodb_rows_deleted');

-- ========== C3 锁、事务、死锁 ==========
SELECT NAME,COUNT FROM information_schema.INNODB_METRICS
WHERE NAME IN ('lock_deadlocks','lock_timeouts','lock_row_lock_waits',
               'trx_rseg_history_len','buffer_pool_wait_free');
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Innodb_row_lock_time_avg','Innodb_row_lock_time_max');
SELECT COUNT(*) AS data_locks FROM performance_schema.data_locks;        -- MySQL 8.0
SELECT COUNT(*) AS lock_waits FROM performance_schema.data_lock_waits;    -- MySQL 8.0
-- MySQL 5.7 改用：
-- SELECT COUNT(*) FROM information_schema.innodb_locks;
-- SELECT COUNT(*) FROM information_schema.innodb_lock_waits;
SELECT trx_id, TIMESTAMPDIFF(SECOND,trx_started,NOW()) AS age_s,
       trx_rows_locked, trx_rows_modified, LEFT(COALESCE(trx_query,''),200) AS q
FROM information_schema.innodb_trx ORDER BY trx_started LIMIT 20;

-- ========== C4 Buffer Pool / I/O / 低效访问 ==========
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Innodb_buffer_pool_read_requests','Innodb_buffer_pool_reads',
  'Innodb_buffer_pool_pages_total','Innodb_buffer_pool_pages_dirty',
  'Innodb_buffer_pool_wait_free','Innodb_data_pending_fsyncs',
  'Innodb_os_log_pending_fsyncs','Innodb_os_log_pending_writes',
  'Select_full_join','Select_scan','Created_tmp_tables','Created_tmp_disk_tables','Table_locks_waited');
SELECT EVENT_NAME,COUNT_STAR,ROUND(SUM_TIMER_WAIT/1e12,2) AS wait_s
FROM performance_schema.events_waits_summary_global_by_event_name
WHERE COUNT_STAR>0 ORDER BY SUM_TIMER_WAIT DESC LIMIT 10;
SELECT FILE_NAME,COUNT_READ,COUNT_WRITE,
       ROUND(SUM_TIMER_READ/1e12,2) AS read_wait_s,
       ROUND(SUM_TIMER_WRITE/1e12,2) AS write_wait_s
FROM performance_schema.file_summary_by_instance
ORDER BY SUM_TIMER_WAIT DESC LIMIT 10;

-- ========== C5 全来源 Top SQL（digest，含近因字段） ==========
SELECT SCHEMA_NAME AS db, COUNT_STAR AS calls,
       ROUND(AVG_TIMER_WAIT/1e9,1) AS avg_ms,
       ROUND(MAX_TIMER_WAIT/1e9,1) AS max_ms,
       FIRST_SEEN, LAST_SEEN,
       TIMESTAMPDIFF(HOUR, LAST_SEEN, NOW()) AS last_hours_ago,
       SUM_ROWS_EXAMINED AS examined, SUM_ROWS_SENT AS sent,
       SUM_NO_INDEX_USED AS no_index,
       LEFT(DIGEST_TEXT,200) AS digest
FROM performance_schema.events_statements_summary_by_digest
ORDER BY SUM_TIMER_WAIT DESC LIMIT 10;
-- 实时告警候选：仅近 24h 仍活跃、avg>=1s、执行>=5 次的模板
SELECT SCHEMA_NAME AS db, COUNT_STAR AS calls,
       ROUND(AVG_TIMER_WAIT/1e9,1) AS avg_ms,
       ROUND(MAX_TIMER_WAIT/1e9,1) AS max_ms,
       TIMESTAMPDIFF(HOUR, LAST_SEEN, NOW()) AS last_hours_ago,
       LEFT(DIGEST_TEXT,200) AS digest
FROM performance_schema.events_statements_summary_by_digest
WHERE LAST_SEEN > NOW() - INTERVAL 24 HOUR
  AND AVG_TIMER_WAIT/1e9 >= 1000 AND COUNT_STAR >= 5
ORDER BY AVG_TIMER_WAIT DESC LIMIT 10;

-- ========== C6 容量与大表（慢！60~90s 超时，低峰执行） ==========
SELECT TABLE_SCHEMA AS db, COUNT(*) AS tables_n,
       ROUND(SUM(DATA_LENGTH)/1024/1024,1) AS data_mb,
       ROUND(SUM(INDEX_LENGTH)/1024/1024,1) AS idx_mb,
       ROUND(SUM(DATA_FREE)/1024/1024,1) AS free_mb,
       SUM(TABLE_ROWS) AS approx_rows
FROM information_schema.TABLES
WHERE TABLE_SCHEMA NOT IN ('information_schema','performance_schema','mysql','sys')
GROUP BY TABLE_SCHEMA
ORDER BY (SUM(DATA_LENGTH)+SUM(INDEX_LENGTH)) DESC LIMIT 20;
SELECT TABLE_SCHEMA AS db,TABLE_NAME AS tbl,ENGINE,
       ROUND((DATA_LENGTH+INDEX_LENGTH)/1024/1024,1) AS total_mb,TABLE_ROWS
FROM information_schema.TABLES
WHERE TABLE_SCHEMA NOT IN ('information_schema','performance_schema','mysql','sys')
ORDER BY (DATA_LENGTH+INDEX_LENGTH) DESC LIMIT 10;

-- ========== C7 复制 / binlog（按角色执行） ==========
SHOW REPLICA STATUS;   -- MySQL 8.0.22+；5.7 及更早：SHOW SLAVE STATUS;
SHOW BINARY LOGS;
SHOW SLAVE HOSTS;
```

---

## 附录 D：生产实测复核记录（2026-12-21）

> 本附录记录一次"选型结论回传后的二次复核"，核心教训是：**累计型指标（`SHOW GLOBAL STATUS` 计数器、digest 平均耗时）必须做时间近因复核，否则会把几个月前的历史旧账误判为当前故障。** 生产 Agent 输出选型/告警结论前，应按本附录方法再验一次。

### D.1 背景

基于本文档首轮只读评估，有分析给出"优先采 **#19 digest 全来源慢 SQL + #4 Aborted 连接增量比**"的推荐，引用的实测证据为：

- Aborted_connects/Connections 累计 **5.74%**（21110/367807）；
- digest 中存在 avg **8s** 的 `CALL SetNon_WorkDT_WorkCenter`；
- 辅证：`innodb_buffer_pool_size=8MB`、`buffer_pool_wait_free=1355`。

选型方向正确，但上述数值全部是实例已连续运行 **128.9 天**的累计/摘要值。二次复核要回答的问题是：**这些异常现在还在发生吗？**

### D.2 复核方法（只读，约 20 秒）

```sql
-- 1) 连接计数器两次采样（间隔 20s，业务高峰可拉长到 5min），手工差分
SHOW GLOBAL STATUS WHERE Variable_name IN
  ('Uptime','Connections','Aborted_connects','Aborted_clients','Threads_connected','Threads_running');

-- 2) 慢 digest 的首次/最近发生时间
SELECT SCHEMA_NAME, COUNT_STAR,
       ROUND(AVG_TIMER_WAIT/1e9,1) avg_ms,
       FIRST_SEEN, LAST_SEEN,
       TIMESTAMPDIFF(HOUR, LAST_SEEN, NOW()) last_hours_ago,
       LEFT(DIGEST_TEXT,80)
FROM performance_schema.events_statements_summary_by_digest
WHERE AVG_TIMER_WAIT/1e9 >= 500 OR DIGEST_TEXT LIKE '%SetNon_WorkDT%'
ORDER BY AVG_TIMER_WAIT DESC LIMIT 12;

-- 3) 最近 1 小时仍活跃的慢模板
SELECT SCHEMA_NAME, COUNT_STAR, ROUND(AVG_TIMER_WAIT/1e9,1) avg_ms
FROM performance_schema.events_statements_summary_by_digest
WHERE LAST_SEEN > NOW() - INTERVAL 1 HOUR AND AVG_TIMER_WAIT/1e9 >= 1000;
```

### D.3 复核结果

| 证据 | 首轮表面值 | 时间近因复核结果 | 修正解读 |
|---|---|---|---|
| Aborted 连接率 | 累计 5.74%（21110/367807） | 20s 窗口内 `Connections` 增量 **0**、`Aborted_connects` 增量 **0**、`Aborted_clients` 增量 0；长连接池复用导致窗口内没有新连接 | 5.74% 是 129 天历史旧账（可能来自部署初期公网扫描/网络调整），**不能作为"当前连接层故障最上游"的实时证据**；需在业务高峰或拉长到 5–15min 窗口复测，并设最小分母 |
| 8s 存储过程 | demo2/demo5/demo6 的 `CALL SetNon_WorkDT_WorkCenter` avg 6.8–8.6s | `LAST_SEEN` 分别为约 **28 天前（2026-11-23）/ 90 天前（2026-09-21）**；近 1h 满足 avg≥1s 的 digest 模板数为 **0** | 属于历史慢调用，不是"监控说好但用户现在说慢"的正在发生问题；可作为优化清单与变更回归基线（如存储过程/索引调整后对比） |
| 近期慢 SQL | 首轮按累计 SUM 排序未突出 | **mingluo（本应用纳管账套）** `SELECT * FROM t_report` 5 次、avg **5.5s**、`LAST_SEEN=2026-12-18`（约 3 天前） | 这才是与当前应用相关、近因窗口内的线索，应优先核对该报表查询的执行计划/索引与调用入口 |
| 当前实时负载 | — | 最近活跃模板均为 0.1–18ms 的高频语句（mingluo/demo16），`Threads_running=3` | 实例当前处于低负载状态；8MB Buffer Pool 的配置缺陷尚未在当前负载下爆发，但批量同步/业务高峰仍有放大风险 |
| Buffer Pool | 8MB + wait_free 1355 | `wait_free` 为 129 天累计；短窗口无法得到增长率 | 定性为**静态配置整改项**（建议 DBA 按物理内存调大，MySQL 8.0 支持在线调整 `innodb_buffer_pool_size`），运行时仅需低频监控其增量速率与 pending fsync，不必进首批实时告警 |

### D.4 修正后的指标选型与落地形态

1. **#19 digest 仍然入选，但消费形态要改**：
   - 采集必须带 `FIRST_SEEN/LAST_SEEN` 并保存快照；
   - 页面/报告分两个榜：**「近期仍活跃慢 SQL」**（`LAST_SEEN` 近 24h、avg≥1s、calls≥5，告警候选）与**「累计耗时 Top / 历史优化清单」**（仅展示，不实时告警）；
   - 共享实例按 `SCHEMA_NAME` 区分"本应用纳管账套（MYAPS_DB_SET）"与"其他账套"，告警只覆盖纳管范围；
   - 除实时榜外，digest 更适合做**定期巡检报告 + 变更前后对比基线**（例如同一存储过程调优前后的 avg/max/calls）。
2. **#4 Aborted 连接质量入选但告警口径要改**：
   - 只使用采样窗口**增量比**，窗口 `Connections` 增量 ≥20 才计算比率，否则输出"样本不足，高峰复测"；
   - 长连接池环境新连接天然稀少，默认 30s 窗口可能长期分母为 0，生产建议用 5min 滚动窗口或在业务高峰采样；
   - 一次 `SHOW GLOBAL STATUS` 差分天然包含 `Threads_connected/running`、`Questions`、`Com_call_procedure`、`Innodb_deadlocks`、`*_pending_fsyncs` 等全部状态变量——**采集层应"宽打窄用"**：全量快照差分落库，前端卡片与告警首批只呈现 #19/#4 及零额外成本的 `Threads_running`、死锁增量、pending fsync。
3. **#15/#16 Buffer Pool/I/O**：8MB BP 走 DBA 配置整改（非监控告警能解决）；监控侧以 60s 低频采 `buffer_pool_wait_free` 增量与 pending fsync，出现持续增长再升级。
4. **复测时机**：本复核采样于业务低峰时段；所有"当前是否异常"的结论应在**业务高峰 + 一次批量同步窗口**各复测一轮后再固化阈值。

### D.5 给生产 Agent 的结论输出要求

- 任何"异常率/慢调用"结论必须同时给出：**采样窗口长度、窗口内增量（不是只给累计值）、最近发生时间（digest 的 LAST_SEEN）、采样时段（高峰/低峰）**。
- 累计值可以用于"历史趋势/容量/整改优先级"，但**实时告警规则禁止直接使用实例启动以来的累计比率或累计 avg**。
- 报告中区分三类信息：🔴 当前仍在发生（近因窗口内有增量/LAST_SEEN）；🟡 配置缺陷与容量风险（静态基线）；⚪ 历史旧账（仅优化参考，不告警）。
