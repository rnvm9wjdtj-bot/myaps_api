---
name: sqlite-monitor-schema-migration
description: 监控 SQLite 库（storage/local_data.sqlite3）新增表、列、索引时的幂等迁移约定与平滑启动流程。Use when 给 api_requests / outbound_api_requests / system_logs / db_server_status_snapshots 等监控表加字段或索引，或排查启动期 no such column / no such table 报错。Do not use for MySQL 业务表、PostgreSQL staging 表、租户 project_files 业务逻辑。
---

# SQLite 监控库 schema 变更平滑启动

适用对象：`apps/common/monitor/` 相关的 SQLite 监控库（`core.database.SQLITE_DB_PATH`，通常 `storage/local_data.sqlite3`）。业务 MySQL/PostgreSQL 表、租户配置不适用。

## 1. 铁律：SQL 脚本只建表，列与索引全部走 Python 侧

`scripts/migrate/monitor/monitor_tables.sql` 通过 `cursor.executescript()` 在老库上整体执行，是一个隐式事务。**任何「引用后续新增列的索引」写进 SQL 脚本都会让整个 executescript 回滚**——连原本要新建的表（如 `db_server_status_snapshots`）一起建不出来。

正确分工：

| 变更类型 | 落位 |
|---|---|
| 全新表（CREATE TABLE） | `monitor_tables.sql` 一份 |
| 已有表新增列 | `core/database.py` 的 `ensure_sqlite_monitor_tables()` 用 `_ensure_column_exists()` |
| 已有表新增列的索引 | `core/database.py` 在补列完成后用 `CREATE INDEX IF NOT EXISTS` |
| 已有表原有列的索引 | 可留在 `monitor_tables.sql`，但仍要避免与 Python 侧重复 |

老库首次启动时 `CREATE TABLE IF NOT EXISTS` 是 no-op，**不会自动补列**；这就是「no such column: trace_id」一类报错的根源。

## 2. 标准新增字段流程

按以下顺序同步 4 处，缺一不可：

1. **模型层**：`apps/common/monitor/models.py` 对应 Tortoise 模型加 `fields.XxxField(...)`。
2. **新库建表**：`scripts/migrate/monitor/monitor_tables.sql` 的 `CREATE TABLE` 列清单加新列。
3. **老库补列**：`core/database.py` 的 `ensure_sqlite_monitor_tables()` 末尾追加：
   ```python
   added = _ensure_column_exists(cursor, "table_name", "new_col", "INTEGER")
   if added:
       cursor.execute("UPDATE table_name SET new_col = ... WHERE new_col IS NULL ...")
   ```
   只有「本次新增」时才回填，避免每次启动全表扫描。
4. **索引**：在同函数、补列之后追加 `cursor.execute("CREATE INDEX IF NOT EXISTS idx_... ON ...(new_col)")`。

## 3. 平滑启动验证

启动期 `ensure_sqlite_monitor_tables()` 在 lifespan 中调用，有 30s 超时与异常兜底——**失败只 warning 不阻断启动**，所以前端监控页可能立刻拿到「no such table/column」的错误。验证标准：

- 启动日志必须出现 `✅ SQLite 监控表检查完成`；
- 出现 `❌ SQLite 监控表初始化失败: ...` 时必须立刻处理，不要忽略；
- `📦 SQLite 监控表缺失，将自动迁移: [...]` 后必须紧跟着 `✅ SQLite 监控表检查完成`，中间不允许有 ERROR 行。

## 4. 老库应急手工修列（Windows jump server 场景）

目标机若只能交互式敲命令、不能贴长命令：

```python
# 进入 venv 的 python 交互模式
import sqlite3
c = sqlite3.connect('storage/local_data.sqlite3')
c.execute("ALTER TABLE <table> ADD COLUMN <col> <TYPE>")
# 重复每列；duplicate column name 报错即跳过
c.commit()
exit()
```

- 必须 `c.commit()`，否则 Python sqlite3 默认事务未落盘。
- 补完列后重启服务，让 lifespan 里的 `executescript` 走一遍建表，再走 Python 侧索引。
- 服务运行时手工改库会撞 SQLite 写锁（`database is locked`），**先停服务再改库**。

## 5. 已踩过的坑（避免复发）

- `idx_api_requests_trace_id` / `idx_outbound_trace_id` / `idx_logs_trace_id` / `idx_outbound_request_timestamp` 曾写在 SQL 脚本里，老库首次执行时列不存在 → 整张 `db_server_status_snapshots` 表建不出来。已从 SQL 脚本删除，全部由 Python 侧幂等创建。
- `payload_size` / `response_size` / `trace_id` 是分批次加入的，每次都要同步 4 处，否则老库升级时缺列。
- `cursor.executescript` 是隐式事务：任何一条语句失败，**前面已成功的 DDL 全部回滚**。这是它和 `cursor.execute` 的本质区别，不要靠它做「部分成功也能接受」的迁移。

## 6. 收尾

- 仅在用户明确要求时 commit，提交信息用中文。
- 改动完成后输出「启动日志关键行 + 受影响租户/部署版本 + 前端是否需要硬刷新」三件套。
