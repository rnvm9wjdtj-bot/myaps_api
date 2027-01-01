# db-admin 统一后端取数（query 页签后端分页 + filter 统一）优化 Plan

> 状态：已全部实施（action 的 set/do 结构化 + 方案 B：query 后端分页 + filter 统一），审计列不由 db-admin 维护
> 起草日期：2027-01-01
> 关联代码：`apps/common/monitor/db_admin_actions.py`、`static/monitor/js/db-admin.js`

## 1. 背景与问题

当前 db-admin 存在**两套互不相同的取数/筛选/分页模型**，用户心智割裂：

| | query 页签（现状） | 表数据页签（现状） |
|---|---|---|
| 取数时机 | 切页签**一次性** `LIMIT page_size` 全拉进前端缓存 | 每次翻页 / filter 都**重新请求**后端 |
| filter | **内存** `applyQueryFilter`（对缓存行集做包含匹配） | **后端**拼参数化 `LIKE %s` WHERE 重新查库 |
| 分页 | 前端对缓存切片 | 后端 LIMIT/OFFSET |
| 触发 | 输入即过滤（无防抖、无查询按钮） | 回车 / 🔍 手工触发 |

由此带来的**实际困惑**：
1. **语义断层**：用户用 DB 工具查出符合条件的 500 行，但 query 页签只缓存前 `page_size`（如 60 行），全选只能操作这 60 行——"预览上限 = 操作范围"的边界不直观。
2. **两套 filter 行为不一致**：用户无法预期"这个输入框是即时内存过滤，还是要走后端全表查询"。
3. **防抖缺失**：query 页签输入即过滤，虽然后台内存操作无网络代价，但与表数据页签"按钮触发"的交互不一致。

## 2. 目标

**统一成一套模型**：query 页签与表数据页签一样，都走「后端分页 + 后端参数化 filter + 🔍 查询按钮手工触发（防抖）」。

统一后用户心智：
- 任何页签的筛选都是"全表实时查库"，不是"在缓存里缩小"
- 任何页签的翻页都是"向后端要下一页"，不是"切片本地缓存"
- filter 输入后必须点 🔍 才生效（防抖、防误触）

## 3. 现状关键代码（改造前先读）

- **后端 query 分支**：[db_admin_actions.py run_action](file:///data/opt/myaps_api/apps/common/monitor/db_admin_actions.py)（`target_action["kind"] == "query"` 分支）
  - 现状：`build(p)` 返回固定 SQL → 后端清洗 LIMIT → 拼 `LIMIT page_size` → 一次执行 → 返回全部行到前端缓存
- **前端 query 渲染**：[db-admin.js renderQueryPane](file:///data/opt/myaps_api/static/monitor/js/db-admin.js)
  - 现状：从 `queryTabCache[actionId].data.rows`（缓存）取数 → `applyQueryFilter` 内存过滤 → 切片分页 → 渲染
- **前端 filter 触发**：[db-admin.js onQueryFilterInput](file:///data/opt/myaps_api/static/monitor/js/db-admin.js)
  - 现状：输入即更新 `queryFilters[actionId]` → 立即 `renderQueryPane` 重渲染（无按钮）
- **表数据页签的后端 filter 参考实现**：[db_admin_actions.py get_table_rows](file:///data/opt/myaps_api/apps/common/monitor/db_admin_actions.py)（`filters` 参数、`filterable_columns` 白名单、参数化 LIKE）

## 4. 目标模型（统一后）

```
切 query 页签
  → 首次请求 POST /actions/{id}/run?page=1&size=page_size&filters={}
  → 后端装配：SELECT(columns) FROM(orm_model) WHERE(build_where + 用户filter) ORDER BY(build_order_by) LIMIT size OFFSET (page-1)*size
  → 返回 {rows: 当前页行, total: 符合条件总行数(实时COUNT), page, page_size, truncated}

filter 输入 → 只更新 queryFilters[actionId]，不发请求
点 🔍 → 重新请求 page=1 + 当前 filters
翻页 ◀▶ → 重新请求 page=N + 保留当前 filters
```

## 5. 必须解决的 3 个难点

### 难点 1：build 片段化 + filters WHERE 追加（最核心）

**拍板结论（方案 B）**：build 从「返回完整 SQL」降级为「返回 WHERE 片段」，后端装配函数自动拼 SELECT/FROM/ORDER BY。

- **旧签名**（废弃）：`build(p) -> (完整_sql, params)` —— 含 SELECT/FROM/WHERE/ORDER BY
- **新签名**：`build(p) -> (where_sql, where_params)`，where 片段可空（空串 = 全表）
  - where 片段示例：`"ApiEx_Info LIKE %s"`，参数 `["%失败%"]`
- **order_by 提升为一级 key**：`"order_by": "ApiEx_Info DESC"`（静态字符串，可省略）
  - 理由：ORDER BY 无参数、硬编码，跟 page_size/filterable/columns 一样是配置项，不进 lambda
  - 启动校验：order_by 引用的列名过 `_check_ident`（防注入）

**框架装配（后端统一函数）**：

```sql
SELECT `col1`, `col2`, ...        -- 来自 query.columns（或继承类级）
FROM `表名`                        -- 来自 orm_model._meta.db_table
WHERE (build_where)               -- build 片段（包括号，兼容内部 OR）
  AND (`filter_col1` LIKE %s)     -- 用户 filter 追加（白名单内列）
ORDER BY build_order_by           -- 来自一级 key，缺省不拼
LIMIT page_size OFFSET (page-1)*page_size
```

- **filters 追加**：纯字符串拼接到 WHERE 末尾（不再需要摘 ORDER BY 的字符串手术）
- **filters 白名单**：列名必须在 query 的 `filterable` 内（防 SQL 注入，与表数据页签同一套）
- **filter 值转义**：`\ % _` 三字符转义，与前端 `indexOf` 子串语义一致
- **COUNT**：把 SELECT 列换成 `COUNT(*)`，WHERE 原样复用（同口径，不会分页 30 行 / COUNT 50 行的脱节）

**收窄边界（写入 AGENTS.md）**：build 不再支持任意 SQL——不支持 JOIN、计算列/别名（如 `DATEDIFF(...) AS DelayDays`）、GROUP BY。所有 query 都是单表 `表 + 可选 WHERE + 可选 ORDER BY`。符合 db-admin「预设运维页」定位。

**签名兼容策略**：不兼容旧二元组 `(完整_sql, params)`。启动检测到旧签名直接报错拒启动（fail-fast），存量 4 处（SupplyAdmin 3 个 + ZEST 租户 1 个测试）一并迁移。

### 难点 1.5：apply_sql 结构化（action 写库的配置化）

**拍板结论**：apply_sql 从「手写 SQL 片段」改成「字段名 → 新值的键值对」，框架自动拼 UPDATE/DELETE。

**UPDATE 形态（现状 90% 场景）**：

```python
# 现状
{
    "apply_sql": "UPDATE t_supply SET Status = %s, Sys_Date = NOW()",
    "apply_values": [OrderStatusEnum.CRE.value],
}

# 优化后
{
    "set": {
        "Status": OrderStatusEnum.CRE.value,   # 字段名 → 数据值
    },
    # 审计列（Sys_Date 等）不由 db-admin 维护：不自动追加，set 也禁写
}
```

框架装配：`UPDATE t_supply SET Status = %s WHERE SupplyNo = %s AND MaterialNo = %s`

**DELETE 形态（本次新增）**：

```python
{
    "do": "DELETE",          # 没有 set，只有 do（配置了 set 启动报错）
    "for_query": ["query_supply_push_failed"],
}
```

框架装配：`DELETE FROM t_supply WHERE SupplyNo = %s AND MaterialNo = %s`

**DELETE 风险控制**：
- `do: "DELETE"` 的 action 按钮前端强制 `btn-danger` 样式（红色，配置 style 也覆盖不掉）
- 确认弹窗专属文案「⚠ 确认删除」+ 永久删除不可恢复二次确认
- dry-run 预览显示「将删除」而不是「将影响」

**审计列不由 db-admin 维护**：
- 框架不自动追加 `Sys_Date = NOW()`（无 auto_audit 机制）
- `set` 禁止包含审计列（sys_user/sys_date/sys_stamp/vid/treeno，大小写不敏感），启动校验直接报错
- 理由：审计列属于业务链路/数据库职责，运维页写库不应越界刷新审计信息

**字段名白名单校验**：`set` 的 key 必须在该表 ORM 已知列内且非审计列（启动校验），运行期再过 `_check_ident` 正则纵深防御。

**兼容策略**：不兼容旧 `apply_sql` / `apply_values`。启动检测到旧字段（按键存在与否判定，值为 None 也算）直接报错拒启动，存量 3 处（SupplyAdmin 1 个 + ZEST 租户测试 2 个）一并迁移。

**钩子通道保留**：set 可不配（且不 `do: "DELETE"`）= 跳过内置循环，完全由 before/after 钩子接管（任意 SQL，包括 INSERT）。这是「内置便捷通道」之外的逃生门。

### 难点 2：跨页勾选语义重新设计（最大风险）
- **现状**（缓存模式）：querySelectedRows 天然跨页累积（因为缓存里有全部行）
- **改后**（后端分页）：每次翻页缓存只有当前页 `page_size` 行
- **问题**：用户在第 1 页勾 5 行 → 翻第 2 页勾 3 行 → action 候选行是哪 8 行？
- **解法方向**（待讨论）：
  - querySelectedRows 仍存业务键 key（不依赖缓存行对象）
  - 翻页后重渲染时，从 querySelectedRows 恢复当前页各行的勾选状态（已存在逻辑，见 db-admin.js rowKey formatter）
  - action 发起时，候选 = querySelectedRows 里**所有** key（跨页累积），后端 dry-run 按 key 反查
  - **要验证**：这个逻辑在「后端分页、每页缓存被替换」后是否仍然成立
  - **实施结论**：成立，但 `loadQueryAction` 的旧「失效勾选清理」（全量缓存时代遗留）必须删除——否则翻页即误删其他页勾选；勾选改由写库成功后 `showResult` 统一清空 for_query 全部关联页签

### 难点 3：total 语义变化
- **现状**：`total = 缓存行数 = page_size`（截断提示）
- **改后**：`total = 符合 WHERE 条件的总行数`（数据库实时 COUNT）
- **影响**：前端「共 N 行」从"缓存行数"变成"全表命中行数"——更准确，但截断提示逻辑要重写

## 6. 实施步骤（一步到位）

1. **后端 build 签名迁移**：SupplyAdmin 3 个 query 的 build lambda 改成二元组 `(where, where_params)`，order_by 提升为一级 key；ZEST 租户 client.py 的 `zest_query_x` 同步改。
2. **后端 set 结构化迁移**（已实施）：SupplyAdmin 的 `batch_reset_failed_supply` 从 `apply_sql`/`apply_values` 改成 `set` 字典；ZEST 租户的两个测试 action 同步改。启动校验旧字段拒启动。
3. **后端 query 分支重写**：接收 page/filters → 装配 SELECT/FROM/WHERE(含用户 filter)/ORDER BY → 实时 COUNT → LIMIT/OFFSET → 返回 {rows, total, page, page_size, truncated}。
4. **后端 batch_update 分支重写**（已实施）：按 `set` 字典装配 UPDATE（审计列不写）；支持 `do: "DELETE"`（前端据此强制红色 + 二次确认）。dry-run 按 do 类型显示「将更新/将删除」。
5. **前端 query 渲染重写**：renderQueryPane 从「读缓存切片」改成「请求驱动翻页」；filter-bar 加 🔍 按钮手工触发（回车也触发）；请求序号防并发；翻页不强制最小 loading。
6. **前端 action 按钮适配**：`do: "DELETE"` 的 action 按钮强制 `btn-danger` 样式；确认弹窗加删除警示文案与二次确认。
7. **跨页勾选**：pendingKeys 从 rowKey 反解（不依赖缓存行对象）；全选语义收敛为「全选当前页」。
8. **截断提示/total 重写**：total = 实时 COUNT；分页模式下不存在截断，truncated 恒 False（字段保留仅为兼容），前端移除「已达预览上限」提示；后端另加页码钳位（offset 越界钳末页并回传实际 page）。
9. **文档同步**：AGENTS.md 的 build/set 契约段重写；租户扩展全局 skill 文档同步。
10. **重启 + 浏览器走查**：`./scripts/dev_server.sh restart`，/monitor/db-admin 验证 3 个 query 页签的翻页/filter/勾选/action/DELETE 全链路。

## 7. 开放问题拍板结论（2027-01-01 讨论）

1. **实施路径**：一步到位，跳过第一步（触发方式统一）。第一步是在即将废弃的前端缓存模型上叠 UI 胶水；真正风险（跨页勾选）只有一步到位才暴露，改触发方式不降低其风险。
2. **跨页勾选**：保留。pendingKeys 不再从全量缓存行还原，改为直接反解 `querySelectedRows` 的 rowKey（JSON 字符串数组按 `business_keys()` 列序拼成 `{列: 值}` dict），不依赖缓存行对象。
3. **filterable 白名单**：复用 query 级 `filterable`（页签级粒度，区别于表数据页签的类级 `filterable_columns`）。启动校验 `filterable ⊆ 该 query 显示列`。
4. **高频翻页**：前端请求序号防并发（复用表数据页签 `_tableRowsReqSeq` 机制）+ 翻页不强制最小 loading。不做前端翻页结果缓存（运维页低频，缓存引入一致性困惑）。
5. **queryTabCache**：降级为「当前页缓存」（loaded/loading/columns/total/page），不再存全量行集。全选语义收敛为「全选当前页」。

补充结论：
- **total**：带 filter 时实时 COUNT（与表数据页签口径一致）。
- **rowKey 反解 pendingKeys**：确认可行（boot 时已下发 `table_keys` 列序）。
- **filterable 校验**：`filterable ⊆ 该 query 显示列`（columns）。build 片段化后 SELECT 由 columns 自动拼，filterable ⊆ columns 天然保证「过滤生效的列用户能看到」。
- **build 片段化（方案 B）纳入本次**：SELECT 列、FROM 表名都从 columns/orm_model 自动生成，build 只写 WHERE/ORDER BY 片段。消除「columns 有 Type 但 build 没 SELECT Type → Type 列永远空」的漂移 bug。存量迁移成本极小（SupplyAdmin 3 个 + ZEST 1 个）。

## 8. 不做的事（边界）

- 不改表数据页签的现有后端取数逻辑（它已经是目标模型）
- 不动 action 的 set / 钩子机制（before/after 与取数无关）
- 不改 business_keys / 勾选标识（rowKey 业务键）逻辑本身，只改它依赖的缓存来源
