# 生产环境 MySQL 中止连接率排查指南

> 适用场景：监控面板（index 页）「滚动窗口中止连接率」出现红色高值告警。
> 编写日期：2026-12-30

## 1. 背景（本次触发现场）

监控面板 MySQL 服务端指标（实例级）实测值：

| 指标 | 值 | 说明 |
|---|---|---|
| 滚动窗口中止连接率 | **96.78%**（红色告警） | ΔAborted 601 / ΔConn 621 · 601s |
| 窗口新建/中止 | 63 / 61 | 单轮 60s 窗口 |
| Aborted_clients Δ | 0 | 已建立连接无异常断开 |
| 运行/连接线程 | 3 / 7 | max_used 16 / max 300 |
| 实例运行时长 | 4d 02:29 | — |

**初步定性**：样本量 621 远超最小分母阈值 20，统计可信，非伪比率。
`Aborted_clients = 0` 且连接水位极低 → **本应用连接池工作正常**，异常来自**外部来源持续发起失败的连接尝试**（约 1 次/秒，持续整个窗口）。

## 2. 指标语义（排查前必读）

两个计数器的分工决定排查方向：

| 计数器 | 语义 | 本次值 | 推论 |
|---|---|---|---|
| `Aborted_connects` | 连接**握手/认证阶段**失败即断开（未建立成功） | 窗口内 601 | 有第三方反复尝试连接但失败/放弃 |
| `Aborted_clients` | 连接**已建立后**客户端异常断开（未正常关闭） | 窗口内 0 | 已建立的连接全部被正常使用/关闭 |

判定矩阵：

- `Aborted_connects` 高 + `Aborted_clients` = 0 → **外部来源连接尝试失败**（本案例），方向：探针/扫描/认证失败；
- `Aborted_clients` 突增 → 应用侧连接未正常关闭或被网络设备回收空闲 TCP（`wait_timeout` 过短等）。

## 3. 排查步骤（全部为只读 SQL，按顺序执行）

### Step 1：确认是谁在被记错误（核心步骤）

```sql
SELECT HOST, SUM_CONNECT_ERRORS,
       COUNT_HANDSHAKE_ERRORS, COUNT_AUTHENTICATION_ERRORS,
       COUNT_TCP_ERRORS, FIRST_ERROR_SEEN, LAST_ERROR_SEEN
FROM performance_schema.host_cache
ORDER BY SUM_CONNECT_ERRORS DESC
LIMIT 10;
```

判读要点：

- `HOST` 列出可疑来源 IP；内网网关/LB IP → 健康检查探针嫌疑；陌生公网 IP → 扫描/爆破嫌疑；
- `COUNT_HANDSHAKE_ERRORS` 高 → 探针类（TCP 连上后不完成协议握手即断开）；
- `COUNT_AUTHENTICATION_ERRORS` 高 → 认证失败（密码/白名单配置错误的客户端在重试）；
- `LAST_ERROR_SEEN` 确认错误是否**仍在持续发生**（区分历史旧账与当前活跃）。

### Step 2：确认是否已有主机被 block

```sql
SHOW GLOBAL STATUS LIKE 'Connection_errors%';
```

判读要点：

- `Connection_errors_max_connections > 0` → 曾因连接数打满拒绝过连接，需另评估容量；
- 若 `performance_schema.host_cache` 中某来源 `SUM_CONNECT_ERRORS ≥ max_connect_errors`（默认 100），该主机已被 MySQL **block**，业务/探针会报
  `Host 'xxx' is blocked because of many connection errors`。
  确认是否已发生：检查 Step 1 结果中错误数是否接近/超过 100。

### Step 3：当前连接来源分布（对照正常流量）

```sql
SELECT SUBSTRING_INDEX(HOST, ':', 1) AS src_ip, USER, DB, COMMAND, COUNT(*) AS cnt
FROM information_schema.processlist
GROUP BY src_ip, USER, DB, COMMAND
ORDER BY cnt DESC
LIMIT 25;
```

判读要点：正常业务连接的来源 IP 与 Step 1 中错误来源 IP 对比——错误来源若不在正常列表中，即为外部来源。

### Step 4：实例基础连接水位（辅助核对）

```sql
SHOW GLOBAL STATUS WHERE Variable_name IN (
  'Threads_connected','Threads_running','Max_used_connections',
  'Connections','Aborted_connects','Aborted_clients');
SHOW VARIABLES LIKE 'max_connections';
SHOW VARIABLES LIKE 'max_connect_errors';
```

注：`Connections` / `Aborted_*` 为实例启动以来累计值，仅作参考，判读以窗口增量为准。

## 4. 根因判定与处置方案

| Step 1 发现 | 根因 | 处置 |
|---|---|---|
| 来源 IP 为 LB/网关，handshake 错误为主 | TCP 健康检查探针连上即断 | 优先改探针方式（真实 MySQL 协议探针）；或调大 `max_connect_errors` 防误 block；该指标在探针流量排除前会长期高位，属已知噪声 |
| 来源 IP 为陌生公网 IP | 端口扫描/爆破 | 防火墙/IP 白名单封禁 3306 外部访问；已 block 的来源无需处理（block 即保护） |
| 来源 IP 为业务主机，authentication 错误为主 | 客户端配置错误死循环重连 | 修正该客户端的账号/密码/白名单配置 |
| host_cache 为空但指标持续高 | 错误发生在 host_cache 之外的层面（网络层 RST） | 在 DB 服务器上抓包核实：`tcpdump -i any port 3306 -c 100`，看高频来源 IP 与断开方向 |

**关键分水岭**：先确认这台 MySQL 的 3306 是否经过负载均衡/端口映射暴露。
经过 LB → 大概率探针噪声；直接暴露公网 → 按安全事件处置。

### 被 block 后的恢复（如已影响业务/探针）

```sql
-- 方式一：清空 host_cache，解除所有主机的 block（立即生效）
TRUNCATE TABLE performance_schema.host_cache;

-- 方式二（MySQL 5.7 及以下）：FLUSH HOSTS;
```

根治手段：将探针/业务来源 IP 加入 MySQL 层白名单，或调大 `max_connect_errors`。

## 5. 处置后验证

1. 处置完成后等待 10 分钟（滚动窗口跨度 601s，需一个完整窗口刷新）；
2. 回到监控 index 页观察「滚动窗口中止连接率」：
   - 探针改造/封禁生效 → 比率应回落至 0% 或「样本不足」（长连接池常态）；
   - 认证失败修复后 → 同样回落；
3. 复查 `performance_schema.host_cache`，确认目标来源 `SUM_CONNECT_ERRORS` 不再增长。

## 6. 注意事项

- 监控应用的 `IP_WHITELIST` 只作用于 API 层，**管不到 3306 端口本身**，MySQL 层需独立处理；
- 中止连接率告警阈值口径：≥1% 关注、≥5% 告警，且窗口新连接 ≥20 才计算比率（样本不足时面板会显式提示，不展示伪比率）；
- 所有排查 SQL 均为只读，可在业务时段安全执行；唯一写操作是 Step 4 后的 `TRUNCATE host_cache`（仅在确认已被 block 且影响业务时执行）。
## 7. 本次实际排查结果（2026-12-30）

### 7.1 现场环境

- MySQL 端口：3333（非默认 3306）
- 服务初始状态：未运行，已手动启动后执行排查
- root 密码已由用户提供，用于连接执行只读 SQL

### 7.2 Step1–Step4 执行结果

| 步骤 | 查询/命令 | 关键结果 |
|---|---|---|
| Step1 | `SELECT ... FROM performance_schema.host_cache` | **空结果集**，无任何来源 IP 被记录 |
| Step2 | `SHOW GLOBAL STATUS LIKE 'Connection_errors%'` | `Connection_errors_peer_address = 115003`，其余均为 0 |
| Step3 | `SELECT ... FROM information_schema.processlist` | 仅内网 172.18.16.6（api 用户）和 localhost（root/event_scheduler），无异常来源 |
| Step4 | 连接水位与阈值 | `Aborted_connects=140551`（累计），`Aborted_clients=76`；`Threads_connected=8`，`Max_used_connections=16`，`max_connections=300`，`max_connect_errors=100` |

### 7.3 根因判定

符合本文档第 4 节「host_cache 为空但指标持续高 → 网络层 RST」场景：

- `Connection_errors_peer_address` 极高（115003），表明大量连接在 TCP 握手阶段即被 RST/断开，MySQL 未能获取对端 IP，故 host_cache 无条目；
- `Aborted_connects` 累计 140551，与 peer_address 错误量级一致；
- 当前业务连接正常、水位极低，`Aborted_clients` 极少，应用侧连接池无异常；
- 来源大概率为 LB 健康检查探针或公网扫描器在端口 3333 上发起的无效 TCP 连接。

### 7.4 处置建议

1. **抓包确认来源**：在 DB 服务器执行 `tcpdump -i any port 3333 -c 200`，确认高频 RST 的来源 IP 及方向；
2. **若来源为 LB/网关内网 IP**：将探针改为真实 MySQL 协议探针，或调大 `max_connect_errors` 防止误 block；
3. **若来源为陌生公网 IP**：通过安全组或 iptables 封禁 3333 端口的外部访问；
4. **当前无需 TRUNCATE host_cache**：host_cache 为空，无主机被 block。

### 7.5 后续验证

按本文档第 5 节要求，处置完成后等待 10 分钟（完整滚动窗口），观察监控面板「滚动窗口中止连接率」是否回落至 0% 或「样本不足」，并复查 `performance_schema.host_cache` 确认目标来源 `SUM_CONNECT_ERRORS` 不再增长。
## 8. 根因确认（2026-12-30，抓包实证）

### 8.1 抓包结果

在 DB 服务器执行抓包（端口 3333），确认高频 RST 来源为两个固定内网 IP：

- 来源 IP：`100.126.4.2`、`100.126.3.194`
- 归属：`100.64.0.0/10`（100.64.0.0 ~ 100.127.255.255），RFC 6598 运营商级 NAT / 云内网保留网段，阿里云用于 SLB、网关、健康检查探针，**非公网 IP**
- 探针行为特征：两个固定 IP 每**约 2 秒**发起 SYN → 收到 SYN-ACK 后**立即回 RST**，为典型 TCP 健康检查探针行为
- 对照：本机业务 IP `172.18.16.6` 三次握手完整，业务连接正常

### 8.2 最终结论

中止连接率高告警由 **SLB TCP 健康检查探针**引起：探针只完成 TCP 半握手后立即 RST，MySQL 在 TCP 层拿不到对端有效连接（对应 `Connection_errors_peer_address` 累计 115003、host_cache 为空），并全部计入 `Aborted_connects`。

**非安全事件、非业务异常**，属于探针噪声。指标口径符合第 7.3 节判定。

### 8.3 处置建议（按优先级）

1. **推荐**：SLB 健康检查从 TCP 探针改为 MySQL 协议探针（如执行 `SELECT 1`），探针将正常完成握手并退出，`Aborted_connects` 增量消失，中止率回落；
2. **临时缓解**：调大 MySQL `max_connect_errors`（当前默认 100），防止探针流量累积触发 host block 影响后续连接；
3. **当前无需 TRUNCATE host_cache**：host_cache 为空，无主机被 block。
## 9. 应用侧降噪处置（2026-12-30 实施记录）

由于无权修改 SLB 探针与 MySQL 配置，在监控面板采集/展示层做数据驱动降噪（不改告警阈值、不写死环境知识）：

**口径变更**：中止连接率的分子分母同步扣除 `Connection_errors_peer_address` 增量（TCP 半握手即断的连接，即探针噪声）：

- 原始口径：ΔAborted 601 / ΔConn 621 = 96.78%（红）
- 新口径：分子 max(0, ΔAborted − ΔPeer)，分母 max(0, ΔConn − ΔPeer)；纯探针场景 → 0% 或「样本不足」（绿/中性）
- 真异常不受影响：认证失败、协议错误等完成三次握手的连接不进 `Connection_errors_peer_address`，混入探针噪声时仍正常计率告警

**改动范围**：

1. 模型：快照表新增 `peer_address_errors_total` / `peer_address_errors_delta` / `roll_peer_address_errors_delta` 三列（nullable，启动时幂等迁移自动补列）；
2. 采集器：`SHOW GLOBAL STATUS` 本就全量拉取，零新增查询，仅差分运算与落库扩展；滚动窗口环形缓冲元组扩至 4 元（兼容旧 3 元组）；
3. 前端：`dbSrvRatioPercent` 按剔除后的有效样本量重新判定最小分母闸门（阈值 20 不变）；卡片注释小字附加 `ΔProbe n` 透传探针增量；卡片、徽章、mini 徽章、趋势图四处展示同口径。

**上线过渡期**：重启后前约 10 分钟，旧快照（无 peer 列）仍按原口径显示；新快照滚动窗口补齐后自动回落。
## 10. 新噪声类型的扩展方式（2026-12-30 决策记录）

当前噪声剔除设计留有天然扩展点：前端只认一个聚合噪声字段（`peer_address_errors_delta` / `roll_peer_address_errors_delta`），不关心背后聚合了几种计数器。发现新噪声类型时有三条路径：

### 10.1 三种扩展路径对比

| 路径 | 做法 | 优点 | 缺点 | 结论 |
|---|---|---|---|---|
| 路径 1：按模板再扩 | 照第 9 节抄一遍：采集计数器 → 单轮差分 → 滚动窗口 → 落库列 → 前端扣除（约 6 个触点） | 零额外设计 | 每次需改代码、发版、迁移列 | **当前采用**（决策：暂不通用化改造，待真需求出现再升级） |
| 路径 2：环境变量聚合 | 后端读 `DB_ABORT_NOISE_COUNTERS`（逗号分隔计数器名，默认 `connection_errors_peer_address`），每轮把清单内计数器增量求和写入现有 3 个聚合列 | 追加新类型 = 改环境变量重启，前端与表结构零改动 | 聚合后无分类型明细（需 debug 日志补）；配置写错静默按 0（需启动校验 + WARNING） | 预留方案，遇第二种噪声时升级 |
| 路径 3：每类型独立列 | 每种噪声类型独立落库列 | 明细清晰 | 列数随类型线性增长，前端需改扣除逻辑 | 不推荐（过度设计） |

### 10.2 候选与红线

- **候选范围**：MySQL 中真正可追加的噪声计数器极少，限 `Connection_errors_*` 家族（保证 ⊆ Connections 分母的包含关系不变式）。已知候选：`connection_errors_tls`（TLS 握手失败，SLB 改 TLS 探针时可能命中）。
- **不得剔除**（剔除会静默吞掉真故障）：
  - `connection_errors_accept` —— 服务器自身 fd 耗尽，属服务器故障信号；
  - `Aborted_clients` —— 连接建立后才断开，属应用侧信号（对应第 2 节判定矩阵的另一分支）。

### 10.3 追加流程

1. 监控面板中止率再次异常 → 按第 3 节排查 SQL 定位具体计数器；
2. 确认该计数器属 `Connection_errors_*` 家族且为外部噪声（非服务器故障）；
3. 按第 9 节改动模板扩展（路径 1），或若已是第二种类型则先升级到路径 2（`DB_ABORT_NOISE_COUNTERS` 环境变量聚合），此后追加仅需改配置；
4. 补充本节记录：噪声类型、计数器名、判定证据、变更轮次。

### 10.4 代码内锚点

采集器 `cur_counters` 中 `peer_address_errors` 行已留注释（`db_server_metrics_collector.py`），指向本节；改动该文件时保持注释同步。