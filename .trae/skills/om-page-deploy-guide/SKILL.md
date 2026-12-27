---
name: om-page-deploy-guide
description: MyAPS API 服务（myaps_api 仓库）om 运维页（static/monitor/om.html）部署升级链路的改动指南，覆盖 bundle 上传升级、tar 上传升级、原地重启、进度条缓动、鉴权过渡与部署结果反馈。用于新增 om 部署入口、调整部署步骤、修复上传/重启失败提示，或排查「升级成功但页面显示失败」「进度条卡 95%」「.env 修改后重启不生效」类问题。运维对象是 myaps_api 这个 FastAPI 服务本身，不是 MyAPS 整个系统。不用于监控面板通用改动、MDS schema 漂移或定时任务手动触发。
---

# om 部署页改动指南

运维对象是 **myaps_api 这个 FastAPI 服务本身**（不是 MyAPS 整个系统）。om 运维页 = `static/monitor/om.html`（内联 JS）+ 后端 `apps/common/monitor/routers.py` 的 `/monitor/api/deploy/*` 端点。改动部署链路时，前后端步骤表必须显式对齐，否则进度条静默失效。

## 边界（重要）

**本 skill 仅覆盖「运行时运维」**——即 myaps_api 服务**已经启动**之后的升级/重启/配置修改（bundle 上传、tar 上传、原地重启）。所有概念（om 页、pollHealth、`_OM_SESSIONS` token、`/deploy/current` 自定位）都依赖服务已在运行。

**「首次部署」不在本 skill 范围内**——干净机器的冷启动（Docker 安装 → 镜像 load → .env 首次填写 → `docker compose up -d` 首次拉起 → healthcheck 验证）是独立场景，需要单独 runbook。遇到首次部署需求时，不要套用本 skill 的运行时概念（om 页还不存在、无旧容器、无旧 .env）。

## 关键文件

| 文件 | 作用 |
|---|---|
| `static/monitor/om.html` | 部署模态框、进度条、结果条、轮询、探活、登录遮罩 |
| `static/monitor/js/om-auth.js` | challenge-response 登录 + `fetchWithAuth` 自动注入 `X-Om-Token`，401 清 token 抛 `unauthorized` |
| `apps/common/monitor/routers.py` | `/deploy/current` `/deploy/docker` `/deploy/docker/tar` `/deploy/bundle` `/deploy/status` `/restart` |
| `core/websocket.py` 无 | 部署链路不走 WS，全部 HTTP 轮询 |

## 已固化的设计约定

### 1. 部署进度 `_deploy_progress` 字段

后端 `_deploy_progress`（routers.py 模块级字典）必须包含：
- `flow`: `"bundle" | "docker" | "tar"` — 前端据此判断是否启用步骤缓动
- `restarted`: `True | False` — 本次是否会杀进程（同版本短路时为 `False`，前端跳过「重新登录」过渡）
- `step` / `step_label` / `percent` / `message` / `done` / `success` / `error` / `warnings`

**三个部署端点入口处必须重置** `_deploy_progress` 并设置 `flow`，否则前端轮询拿到旧状态。

### 2. 步骤表对齐（硬约束）

后端 `_DOCKER_TAR_STEPS` 的步骤 key 必须与前端 `_DEPLOY_STEPS_PROFILE` 一一对应：

```python
# 后端：percent 语义 = 步骤起点值（from）
_DOCKER_TAR_STEPS = [
    ("upload",       "接收上传数据",        0),
    ("load",         "加载镜像到本地",      5),
    ("verify_image", "校验加载出的镜像",    35),
    ("update_env",   "更新 .env 配置",      50),
    ("recreate",     "重建容器",           65),
    ("finished",     "完成",               100),
]
```

```javascript
// 前端：from 与后端 percent 对齐，to 仅前端维护（区间上限）
const _DEPLOY_STEPS_PROFILE = [
    { step: 'upload',        from: 0,  to: 5  },
    { step: 'load',          from: 5,  to: 35 },
    { step: 'verify_image', from: 35, to: 50 },
    { step: 'update_env',    from: 50, to: 65 },
    { step: 'recreate',      from: 65, to: 85 },
    { step: 'finished',      from: 85, to: 100},
];
```

**新增步骤时**：后端加 key 后必须同步前端 profile，且注释提醒「不要新增前端未维护的步骤名」。

### 3. 前端缓动爬升（仅 `flow === 'tar'` 启用）

长耗时步骤（如 `docker load` 大包）期间，前端按时间从 `from` 爬到 `to × 90%`（60 秒爬完），避免进度条长时间静止在 0%。`bundle` / `docker pull` 流程标签体系不同，**不套用缓动**（`d.flow === 'tar'` 判断是硬防护）。

### 4. 网络中断兜底（Failed to fetch 误判）

容器重建时 API 进程随旧容器被杀，fetch 抛 `Failed to fetch`（TypeError）。但后端实际已执行完 load/.env/up——**不能立即判死**，统一走 `handleDeployNetworkError(e)`：
- `TypeError` / `/failed to fetch|networkerror/i` → 显示中性 pending 样式「部署请求中断，正在确认服务状态…」→ 走 `pollHealth()` 探活
- 其他异常 → 显示「❌ 部署失败」并关闭模态框
- `unauthorized` → 单独处理「登录已过期」

**四个部署入口（deployDocker / deployDockerTar / deployBundle / restartInPlace）的 catch 必须全部走 `handleDeployNetworkError`**，不得直接 `showDeployResult(false, ...)`。

### 5. 升级成功后的「重新登录」过渡

进程重启后，新进程的 `_OM_SESSIONS` 内存字典为空，旧 token 失效。此时调 `loadDeployInfo` 会 401 立即弹遮罩，盖住成功反馈。

`pollHealth(processRestarted = true)` 分两路：
- `true`（默认，真升级/原地重启）：显示「✅ 升级完成，即将返回登录页…」→ 3 秒后 `OmAuth.clearToken()` + `showAuthOverlay()`
- `false`（同版本短路）：原地 `loadDeployInfo(true)` 刷新版本号，token 仍有效

后端短路分支必须设 `_deploy_progress["restarted"] = False`。

### 6. 上传 Content-Type（tar 包）

`deployDockerTar()` 的 fetch 必须显式 `headers: { 'Content-Type': 'application/x-tar' }`，否则浏览器按 File.type 为空时隐式编码为 multipart/form-data，后端 `await request.body()` 拿到带 boundary/Content-Disposition 头的字节流，`docker load` 报 `invalid tar header`。

### 7. 部署结果条（showDeployResult）

签名：`showDeployResult(success, msg, tone?)`
- `tone` 优先于 success/error：`'pending'` 中性灰蓝（探活中）、`'success'` 绿、`'error'` 红
- 网络中断兜底、探活中必须用 `'pending'`，不能传 `true`（会被染成成功绿，误导用户）

### 8. 版本元素闪烁动画

`flashVersionEl(el)`：成功刷新 `docker-current-image` / `bundle-current-version` 时触发，缩放+脉冲 3 秒（0.9s × 3 次），CSS 类 `.deploy-value.flash-success`，3 秒后自动移除。

### 9. `.env` 修改后原地重启不生效（两层根因，禁止改 override=True）

用户在 om 改了 `.env` → 原地重启后配置仍是旧值。根因是两层叠加：

1. **Docker `env_file: .env` 只在容器创建时注入**——`docker restart`（容器 ID 不变）不重新执行；只有 `--force-recreate` 销毁重建才重新注入
2. **`core/settings.py` 的 `load_dotenv(..., override=False)`**——已存在的环境变量（被 Docker 注入过的）不会被 .env 文件新值覆盖

**禁止把 override 改成 True**——那会破坏 docker-compose.yml `environment:` 块的 host 网络覆盖（`REDIS_HOST=localhost` 等），导致连不上 Redis。正确修复是让 Docker 场景的 `/restart` 走旁路容器 `--force-recreate`（销毁重建 = Docker 重新注入 env_file）。

### 10. Docker 场景 `/restart` 走旁路容器 force-recreate

Docker 容器内不能用 `_os._exit(0)` 等 Docker restart 策略拉起（旧容器重启不会重新执行 env_file）。正确做法：

- 后端 `/restart` 检测到 `_resolve_self_container_ref()` 命中 → 调 `_rebuild_container_via_sibling(force_recreate=True)`
- **镜像参数两个角色必须分离**：`cli_image` 用 `info["Image"]`（sha256 镜像 ID，`docker run` 接受）；`new_image` 用 `info["Config"]["Image"]`（tag 引用，传给 compose 的 `DOCKER_IMAGE` 变量）。把镜像 ID 传给 compose 会被归一化成 `docker.io/library/sha256:xxx` → pull 失败 → 重建必败
- 后台任务开头 `await asyncio.sleep(0.5)` 让 200 响应先发出，再进入同步 docker 子进程阻塞
- 非 Docker 场景（Windows nssm / Linux dev_server.sh）保持 `_os._exit(0)` 进程退出逻辑

### 11. 卡 95% 的连环根因（进度条卡在「等待服务恢复」）

按顺序排查：

1. **后端漏调 `_finish_deploy(True)`**——bundle 成功路径只调了 `_set_deploy_step("restart", ...)` 推 95%，没标 done=True。对比同版本短路和失败路径都有调
2. **轮询时序竞争**——进程在轮询读到 done=True 之前就被杀，`_deploy_progress` 是新进程的初始值（done=False），轮询永远等不到。修复：bundle 响应 success 后前端直接 `clearInterval` 停轮询 + 走 `pollHealth(true, expected)`，不等 done
3. **nssm restart 慢**——STOP 优雅退出 10-30s + 新进程初始化 10-20s，pollHealth 超时窗口必须 ≥120s（`maxAttempts: 60` × 2s）

### 12. 三链路时序对比（理解 expected 校验为何分两种读法）

| 链路 | 重启方式 | 进程被杀时机 | 响应是否可靠返回 | expected 基线读法 |
|---|---|---|---|---|
| **bundle** | nssm restart（进程级杀 uvicorn） | 响应后 0.5s | ✅ 可靠（nssm 不杀父进程） | 可从响应体读（`process_started_at_before`） |
| **tar 上传** | 旁路容器 `compose up -d` | 响应后数秒（旧容器被 stop） | ❌ 不可靠（本进程随旧容器死） | **必须部署前读**（响应可能发不回来） |
| **原地重启（Docker）** | 旁路容器 `compose up -d --force-recreate` | 响应后数秒（旧容器被 stop） | ❌ 不可靠 | **必须部署前读** |
| **原地重启（nssm/裸进程）** | `_os._exit(0)` | 响应后 0.5s | ✅ 可靠 | 可从响应体读 |

**关键推论**：
- tar / Docker 原地重启：`_deployExpectedProcessStart` 在**上传/请求前**调 `/deploy/current` 记录，两条路径（轮询读 done / 网络中断兜底）都复用此值
- bundle / nssm 原地重启：响应体可靠返回，`process_started_at_before` 可作为补充兜底

### 13. `process_started_at` 重启校验契约（pollHealth expected）

防止「代码已更新但重启真失败」被误判为成功：

- 后端模块级 `_PROCESS_STARTED_AT = time.time()`（进程启动时赋值），`/deploy/current` 暴露
- 前端**部署启动前**先调 `/deploy/current` 记录旧进程时间戳 `_deployExpectedProcessStart`——**不能依赖响应体里的 expected**（响应可能发不回来：旧容器被 stop 时本进程已死）
- pollHealth 探到 /health 200 后调 `/deploy/current` 校验：
  - **401**（旧 token 失效）= 新进程 = 重启成功 → 推 100%
  - **200 + 时间戳变了** = 新进程（token 还没失效，少见）→ 推 100%
  - **200 + 时间戳没变** = 旧进程/旧容器仍在应答：
    - 宽限期内（`attempts < 20` ≈40s）= 优雅退出/重建进行中 → **必须 `return` 继续等，绝不能推 100%**（否则校验形同虚设）
    - 跨宽限期（`attempts >= 20`）仍如此 = 重启真失败 → 报「代码/镜像已更新但服务未重启，请手动重启」
- **同版本短路**（`restarted === false`）不传 expected——进程没重启，探到同时间戳是正常的，传了会误报

## 改动检查清单

新增/修改部署入口时，逐项确认：

1. 后端 `_deploy_progress` 重置 + 设置 `flow`
2. 步骤表 `_DOCKER_TAR_STEPS` 与前端 `_DEPLOY_STEPS_PROFILE` 对齐
3. catch 块走 `handleDeployNetworkError(e)`
4. 上传 tar 显式 `Content-Type: application/x-tar`
5. 同版本短路设 `restarted = False`
6. `showDeployResult` 探活中用 `'pending'` tone
7. **bundle 成功路径必须调 `_finish_deploy(True)`**（漏调 = 前端轮询永远等不到 done）
8. **部署启动前记录 `_deployExpectedProcessStart`**（调 `/deploy/current` 读旧进程时间戳，不依赖响应体）
9. **同版本短路不传 expected**（`restarted === false` 时 pollHealth 第二参数为 null）
10. 前后端语法校验：`python3 -c "import ast; ast.parse(open('routers.py').read())"` + JS 括号配对

## 常见误判

| 现象 | 真实根因 | 不是 |
|---|---|---|
| tar 上传 `invalid tar header` | 浏览器把 File 按 multipart 编码（未设 Content-Type） | tar 包损坏 |
| 升级成功但显示「❌ 部署失败: Failed to fetch」 | 容器重建时 fetch 流被切断，后端实际成功 | 部署真失败 |
| 升级成功立刻弹登录框 | 新进程 `_OM_SESSIONS` 为空，旧 token 失效 | 登录系统 bug |
| 进度条 0% 卡很久突然跳 95% | 步骤表只有 4 节点，长耗时步骤（docker load）无缓动 | 后端慢 |
| 同版本短路也弹登录框 | 后端没设 `restarted = False`，前端默认 `true` | token 真失效 |
| `.env` 改了原地重启不生效 | env_file 只在容器创建时注入 + `load_dotenv(override=False)` | 改 override=True 能修（会破坏 host 网络覆盖） |
| 进度条卡 95%「等待服务恢复」 | 漏 `_finish_deploy` 或轮询时序竞争（进程死后轮询读不到 done） | nssm 慢 |
| 重启真失败却报「升级成功」 | 宽限期内探到旧时间戳时穿透推了 100%（应 return 继续等） | 校验形同虚设 |
