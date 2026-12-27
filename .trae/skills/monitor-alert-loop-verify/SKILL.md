---
name: monitor-alert-loop-verify
description: 重启 MyAPS 8001 监控服务并执行 clear→health→alerts 闭环强断言与浏览器取证。用于监控铃铛告警、resource 连续防抖与 5 秒缓存对账、汇总句误入铃铛、重复堆积、health affects_overall 口径验证。不用于新增监控字段或业务接口测试。
---

# 监控 clear → health → alerts 闭环验证

本技能固化 `apps/common/monitor/` 告警链路的重启与闭环验收流程。核心教训：**只断言“存在 1 条告警”会得到假 PASS**——clear 后立即 health 命中资源缓存时，曾把 health check 的汇总文案“有 1 个告警”写进铃铛，而不是具体阈值文案。验收必须检查每条 resource 告警的 `message` 内容。

## 1. 链路事实（改动前先核对，用户可能刚微调过代码）

主文件 [service.py](file:///data/opt/myaps_api/apps/common/monitor/service.py)，路由 [routers.py](file:///data/opt/myaps_api/apps/common/monitor/routers.py)。

- `MonitorService` 是单例，告警保存在内存 `self._alerts`（上限 100），`clear_alerts()` 只执行 `self._alerts = []`，**不重置** `_resource_fail_count` 与 `_last_confirmed_resource_alerts`。
- 资源告警防抖口径：`get_resource_metrics()` 有 5 秒缓存；缓存未命中才采集并推进 per-key 连续计数，连续 `_resource_fail_consecutive = 3` 次才确认，写入 `_last_confirmed_resource_alerts` 并 `_add_alert`。`get_resource_alert_state()` 只复用判定结果，不独立推进计数。
- `_add_alert(level, message, source)` 用 `f"{source}_{normalize_alert_message(message)}"` 作为 alert_type，同类型替换刷新、不堆积；文案数值抖动（53.0%→56.3%）经归一化后视为同一类型。
- `get_health_status()` 中 resource 的 check.message 只是汇总句 `f"有 {len(resource_alerts)} 个告警"`；具体文案必须通过 `_ensure_baseline_health_alerts(checks, resource_alerts=...)` 的 resource 分支逐条写入。**禁止把汇总句 `^有 \d+ 个告警$` 写入 `_alerts`。**
- 参与 overall 聚合的只有 `resource/database/scheduler/redis`；`http/outbound_http` 固定带 `affects_overall=False`，仅观测与告警。
- 接口：`GET /monitor/api/health`、`GET /monitor/api/alerts?limit=100`、`POST /monitor/api/alerts/clear`（返回 `{"message": "告警已清空"}`）、`GET /monitor/api/resource`。
- 浏览器轮询 `/monitor/api/resource` 或 `/health` 都可能推进防抖计数，线上等待时以实际接口为准。

## 2. 何时需要重启

- 改了 Python（`apps/common/monitor/**`、`core/**` 等）：Gunicorn 未开 `--reload`，**必须重启**。
- 只改 `static/monitor/**` 的 JS/CSS：通常无需重启；若改了 JS，需要同步升级 [index.html](file:///data/opt/myaps_api/static/monitor/index.html) 中 `monitor.js?v=...` 版本号破缓存。
- 重启前若用户正在用后台 Shell 托管服务，优先用 StopCommand 停旧 command_id，不要盲目 `kill -9`，也不要用 `scripts/dev_server.sh restart` 作为首选（本环境曾出现脚本报告成功但进程被执行环境回收）。

## 3. 标准重启闭环

1. 停止旧后台命令后，用 psutil 精确确认无残留且端口释放。不要用 `pgrep -f 'gunicorn.conf.py main:app'`——检查命令自身的 bash 完整命令行会匹配该字符串。参考判定：

   ```python
   import psutil, socket
   matches = []
   for p in psutil.process_iter(["pid", "ppid", "cmdline"]):
       cmd = p.info.get("cmdline") or []
       if cmd[:5] == ["./venv/bin/python", "-m", "gunicorn", "-c",
                      "scripts/deploy/gunicorn.conf.py"] and "main:app" in cmd:
           matches.append((p.info["pid"], p.info["ppid"]))
   pids = {pid for pid, _ in matches}
   masters = [pid for pid, ppid in matches if ppid not in pids]
   # masters 即主进程；同时用 socket 连 127.0.0.1:8001 确认 closed
   ```

2. 用 Shell `run_in_background=true` 在工作区根目录启动（保留后台 command_id 供下次 StopCommand）：

   ```bash
   env PORT=8001 GUNICORN_BIND=0.0.0.0:8001 GUNICORN_WORKERS=1 \
     ./venv/bin/python -m gunicorn -c scripts/deploy/gunicorn.conf.py main:app
   ```

3. 用轮询代替固定 sleep 等待就绪（最多约 40 秒），成功后用上面的 psutil 片段识别新 master PID，写入 [storage/.dev_server.pid](file:///data/opt/myaps_api/storage/.dev_server.pid)。就绪信号以 `GET /monitor/api/health` 返回 200 为准，端口监听不代表应用启动完成。

## 4. 执行闭环强断言脚本

优先使用技能内置脚本（仅标准库，可重复执行）：

```bash
./venv/bin/python .trae/skills/monitor-alert-loop-verify/scripts/verify_clear_health_alerts.py
```

参数：`--base-url`（默认 `http://127.0.0.1:8001`，也可用环境变量 `MONITOR_BASE_URL`）、`--rounds 6`、`--interval 6.2`（必须大于 resource 缓存 TTL 5 秒）。

脚本覆盖的断言（这是最低验收口径，手工验证时同样遵守）：

1. health 含 `resource/database/scheduler/redis` 四个 check；`http/outbound_http` 的 `affects_overall is False`。
2. clear 返回固定文案，随后立即 GET alerts 必须为空。
3. clear 后立即 health（缓存可能命中）：任何 `source=resource` 告警的 message 都不得匹配 `^有 \d+ 个告警$`。
4. 按 >5 秒间隔轮询至多 6 轮，等待连续 3 次防抖确认出具体告警（真实资源越限通常第 1 轮就能观察到，因为进程启动后计数已在累积）。
5. **二次 clear 后立刻 health**（核心复现时序）：必须重建 resource 告警，文案是具体阈值句（如 `Swap使用率 (56.3%) 超过阈值 (50.0%)`）或 `资源检查失败: ...`，不能是汇总句。
6. 缓存命中窗口内连续 2 次 health：resource 告警 message 集合与基线完全一致，不堆积。
7. 再等 >5 秒触发真实采集：无汇总句；按数值归一化后的类型键不得重复（同 alert_type 幂等替换）。

退出码：`0` 全部通过（若当前环境无持续资源告警，重建分支输出 SKIP 但通用硬断言已通过，仍为 0）；`1` 断言失败；`2` 服务不可达或响应结构异常（先回到第 3 步重启就绪）。

若改动了防抖/对账逻辑本身，建议另写 `/tmp` 离线确定性脚本（mock `resource_collector.get_current_metrics` 返回非空 dict、`check_thresholds` 返回固定文案，mock db/scheduler/redis/http 为正常），验证“3 轮才确认 → clear → 不清缓存直接 health → 恰好 1 条具体告警”，运行后删除临时脚本。

## 5. 浏览器取证（涉及前端铃铛/title 改动时必做）

用 browser_use 子代理访问带唯一版本参数的 URL（避免缓存与历史标签干扰）：

```text
http://127.0.0.1:8001/static/monitor/index.html?verify=<唯一标记>
```

验收三条可见证据，并要求子代理回报 PASS/FAIL/BLOCKED 与截图路径：

1. 铃铛按钮可见、角标数字与未读数一致、title 灯色符合告警级别（warning 黄灯；未读 error 或 health 通道失联红灯）。
2. 打开铃铛面板，条目展示具体资源文案（含“超过阈值”等），页面任何位置不出现“有 1 个告警”铃铛条目。
3. 浏览器 console 无 error。

前端未读去重口径在 [monitor.js](file:///data/opt/myaps_api/static/monitor/js/monitor.js) 的 `getAlertType()`，与后端归一化保持一致，避免百分比波动产生新未读。

## 6. 边界与注意事项

- **禁止触碰、读取后编辑、暂存或提交 `project_files/SMSSGTC/client.py`**，那是用户自己的未提交改动；不要擅自 `git add`/`git commit`，用户会自行暂存文件。
- 监控告警仅存内存，clear 只清空铃铛状态，不影响业务数据与数据库；但闭环脚本会再次 clear 当前铃铛，属可安全重复执行的操作。
- 临时验证脚本放 `/tmp`，收尾删除；可复用逻辑沉淀到本技能 `scripts/`，不要在工作区根目录新增一次性脚本或文档。
- 脚本断言失败时，先区分是代码回归还是环境变化（例如 Swap 已恢复正常会走 SKIP；真实新增了其他 resource 告警类型时，阶段 6 的去重判断仍应通过，但若基线集合变化需人工确认）。
- 最终汇报必须与实际执行结果一致：弱断言通过不等于闭环通过；要给出具体告警文案、PID、浏览器截图与 console 结论。
