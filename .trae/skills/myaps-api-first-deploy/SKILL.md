---
name: myaps-api-first-deploy
description: MyAPS API 服务（myaps_api 仓库）首次冷部署 runbook，覆盖干净机器从零拉起 Docker 栈。用于新宿主机初始化、离线 tar 包首次部署、docker compose up -d 首次验证。不用于服务已运行后的升级/重启——那是 om-page-deploy-guide 的范围。
---

# myaps_api 首次冷部署

运维对象是 **myaps_api 这个 FastAPI 服务本身**（不是 MyAPS 整个系统）。首次部署 = 从零拉起服务（Docker 栈 / Linux 裸进程 / Windows nssm 三选一）。

## 三条部署链路

| 链路 | 适用场景 | 启动方式 | 本 skill 章节 |
|---|---|---|---|
| **Docker** | 生产环境、多租户、离线/内网 | `docker compose up -d` | §1-§6 |
| **Linux 裸进程** | 开发环境、无 Docker 限制 | `./scripts/dev_server.sh start` | §7 |
| **Windows nssm** | Windows Server、企业内网 | `nssm install` + `nssm start` | §8 |

**启动方式参考**：三条链路的重启/进程管理细节（nssm _detached_process、dev_server.sh 租户 PROJECT_DIR 还原等）已在 [om-page-deploy-guide](file:///data/opt/myaps_api/.trae/skills/om-page-deploy-guide/SKILL.md) 中固化，本 skill 只列首次部署冷启动步骤。

## 边界（重要）

**本 skill 仅覆盖「冷启动部署」**——宿主机无 myaps_api 容器、无 .env、无 tar 包的状态。

**「运行时运维」不在本 skill 范围内**——服务已启动后的升级/重启/配置修改走 [om-page-deploy-guide](file:///data/opt/myaps_api/.trae/skills/om-page-deploy-guide/SKILL.md)。两条链路互补，不要混用概念：
- 首次部署：命令行/SSH 执行（om 页还不存在）
- 运行时运维：浏览器访问 om 页（服务已跑起来）

## 关键文件

| 文件 | 作用 |
|---|---|
| `docker-compose.yml` | 四服务编排（redis / postgres / app / uptime-kuma），host 网络模式 |
| `.env.example` | 环境变量模板，首次部署从它复制 |
| `Dockerfile` | 多阶段构建，含 docker CLI（om 部署链路用） |
| `docker-compose.yml` 顶层 `name` 字段 | `name: ${COMPOSE_PROJECT_NAME:-myaps_api}` — 项目名固定 |
| `docker-compose.yml` `services.app` 块 | app 服务的 `image` / `container_name` / `environment` / `volumes`（含 `.env`、`project_files/${PROJECT_DIR}`、`/var/run/docker.sock` 挂载）/ `depends_on` / `healthcheck` |

## 首次部署标准流程

### 1. 前置检查（宿主机）

```bash
# Docker 必须可用
docker --version          # ≥ 20.10
docker compose version    # Compose V2（docker compose，不是 docker-compose）

# 宿主机端口未被占用（host 网络模式）
# 检查：8000（app）、5432（postgres）、6379（redis）、3001（uptime-kuma）
ss -tlnp | grep -E ':(8000|5432|6379|3001)\b'
```

### 2. 准备部署目录

```bash
# 宿主机部署目录（HOST_DEPLOY_DIR 必须与此一致）
mkdir -p /opt/myaps_api
cd /opt/myaps_api

# 创建数据卷目录（compose bind mount 源）
mkdir -p volumes/redis volumes/postgres volumes/uptime-kuma
mkdir -p logs storage project_files
```

**硬约束**：`HOST_DEPLOY_DIR`（.env 中）必须 = docker-compose.yml 实际所在的宿主机绝对路径。compose 文件被挂进 app 容器后，容器内执行 docker compose 时 bind mount 源路径必须在宿主机上真实存在——用相对路径 `./` 会解析成容器内 `/app/xxx`，导致数据"丢失"。

### 3. 传输镜像 tar 包（离线/内网场景）

```bash
# 从已有新版本镜像的机器导出（参考 om 页「如何获取镜像tar包」按钮）
docker save -o myaps-api-image-<tag>.tar gitea.chaoge.xyz/chaoge/myaps-api:<tag>

# 拷贝到目标宿主机
scp myaps-api-image-<tag>.tar user@target:/opt/myaps_api/

# 目标宿主机加载
cd /opt/myaps_api
docker load -i myaps-api-image-<tag>.tar
```

**注意**：本环境禁止从外部 registry 拉取镜像，所有镜像由部署人员自带 tar 包。

### 4. 配置 .env（首次填写）

```bash
cp .env.example .env
vi .env
```

**必填项**（首次部署的核心配置）：

| 变量 | 说明 | 示例 |
|---|---|---|
| `PROJECT_DIR` | 租户配置目录名 | `demo16` |
| `PROJECT_JSON` | 配置文件名（不含 .json） | `dev` |
| `HOST_DEPLOY_DIR` | 宿主机部署绝对路径 | `/opt/myaps_api` |
| `MYAPS_DB_HOST` | MySQL 业务库地址 | `192.168.x.x` |
| `MYAPS_DB_PORT` | MySQL 端口 | `3333` |
| `MYAPS_DB_USER` / `MYAPS_DB_PASSWORD` | MySQL 账密 | - |
| `MYAPS_DB_SET` | 多账套逗号分隔 | `db1,db2` |
| `MYAPS_MAIN_DB` | 主账套库 | `db1` |
| `THIS_DB_HOST` | PostgreSQL 地址（容器内用 localhost） | `localhost` |
| `THIS_DB_PORT` | PostgreSQL 端口 | `5432` |
| `THIS_DB_USER` / `THIS_DB_PASSWORD` / `THIS_DB_NAME` | PG 账密库名 | - |
| `REDIS_HOST` | Redis 地址（容器内用 localhost） | `localhost` |
| `ADMIN_PASSWORD` | om 页管理员密码（可选，未配置则 om 手动触发置灰） | - |

**关键**：`THIS_DB_HOST` 和 `REDIS_HOST` 在 .env 里写 `localhost`——compose 的 `services.app.environment` 中这两项写作 `${REDIS_HOST:-localhost}` / `${THIS_DB_HOST:-localhost}`，未显式指定时即为 host 网络模式下的 localhost，不要写成宿主机 IP。

### 5. 拉起容器栈

```bash
cd /opt/myaps_api

# 首次拉起（不带 --force-recreate，纯 compose up）
docker compose up -d

# 查看状态
docker compose ps
docker compose logs -f app   # 观察启动日志
```

**首次拉起顺序**：
1. redis 起来 → healthcheck 通过
2. postgres 起来 → healthcheck 通过
3. app 起来（depends_on: redis/postgres healthy）
4. uptime-kuma 并行起来

### 6. 验证服务可用性

```bash
# 健康检查
curl -f http://localhost:8000/docs          # app 文档页
curl -f http://localhost:8000/monitor/api/health  # 健康端点

# 容器状态
docker compose ps
# 期望：4 个容器全部 Up，health 状态 healthy
```

**启动成功标志**：
- `/docs` 返回 200
- app 日志无 ERROR（Tortoise ORM 初始化完成、定时任务注册成功）
- postgres healthcheck 通过（`pg_isready`）

### 6.1 验证 om 页可访问

```bash
# om 页地址
# http://<host>:8000/monitor/om.html
# 首次访问会弹登录框，用 ADMIN_PASSWORD 登录
```

**om 页可用** = 首次部署完成。之后的升级/重启走 om-page-deploy-guide。

---

## 7. Linux 裸进程部署（开发/无 Docker 场景）

### 7.1 前置依赖

```bash
# Python 3.12+
python3 --version

# 数据库驱动无需编译：MySQL 用 aiomysql（纯 Python）、PostgreSQL 用 asyncpg（官方 manylinux wheel），
# requirements.txt 全表均有预编译 wheel，不需要 gcc / libpq-dev / default-libmysqlclient-dev

# 虚拟环境
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
# 离线场景：在有外网机器用 .offline_dev/to_linux/scripts/download_packages.sh 产出 wheel 包，
# 目标机执行 pip install --no-index --find-links <packages目录> -r requirements.txt
```

### 7.2 配置 .env

同 §4，但**不设 `HOST_DEPLOY_DIR`**（无 bind mount）。`THIS_DB_HOST` / `REDIS_HOST` 指向本机已装的 PostgreSQL / Redis（或 localhost）。

### 7.3 启动

```bash
# 开发服务器脚本（自动管理进程、日志、租户 PROJECT_DIR）
./scripts/dev_server.sh start

# 查看状态
./scripts/dev_server.sh status
./scripts/dev_server.sh logs -f
```

**关键**：dev_server.sh 会自动还原租户 PROJECT_DIR 环境变量（避免脚本内部重赋值覆盖租户值），这是 om 部署链路透传的关键，见 om-page-deploy-guide §10。

### 7.4 验证

```bash
curl -f http://localhost:8000/docs
./scripts/dev_server.sh status   # 进程在跑
```

---

## 8. Windows nssm 部署（Windows Server 场景）

### 8.1 前置依赖

```powershell
# Python 3.12+（Windows 原生，不用 WSL）
python --version

# 依赖安装：requirements.txt 全表都有 win_amd64 预编译 wheel，无需 Visual C++ Build Tools
pip install -r requirements.txt
# 离线场景：在有外网机器用 .offline_dev/to_windows/scripts/download_packages.ps1 产出 wheel 包，
# 目标机执行 pip install --no-index --find-links <packages目录> -r requirements.txt
```

**注意**：Windows 不支持 gunicorn，必须用 **uvicorn 单进程**。

### 8.2 配置 .env

同 §4，`THIS_DB_HOST` / `REDIS_HOST` 指向 Windows 本机或局域网 PG / Redis。

### 8.3 nssm 安装服务

```powershell
# 下载 nssm.exe 到 PATH

# 安装服务（uvicorn 单进程）
nssm install MyAPS_API "C:\path\to\venv\Scripts\uvicorn.exe" "main:app --host 0.0.0.0 --port 8000"
nssm set MyAPS_API AppDirectory "C:\opt\myaps_api"
nssm set MyAPS_API AppEnvironmentExtra "PROJECT_DIR=demo16" "THIS_DB_HOST=localhost" "REDIS_HOST=localhost"

# 启动
nssm start MyAPS_API
```

**关键**：nssm 重启时必须用 `DETACHED_PROCESS` 标志脱离父进程控制台组，否则服务停止时会连带杀掉重启进程——这是 om 部署链路 _trigger_exit 的关键约束，见 om-page-deploy-guide §10。

### 8.4 验证

```powershell
curl http://localhost:8000/docs
nssm status MyAPS_API   # SVC_RUNNING
```

---

## 常见坑（首次部署专属）

| 现象 | 根因 | 不是 |
|---|---|---|
| app 容器起来即退出 | `MYAPS_DB_HOST` 连不上 MySQL 业务库（首次部署最常见） | 镜像损坏 |
| postgres 容器 healthcheck 失败 | `THIS_DB_PASSWORD` 与 .env 不一致，或 PG 数据卷目录权限不对 | 端口占用 |
| app 连不上 Redis | `REDIS_HOST` 写成了宿主机 IP（host 网络模式应写 localhost） | Redis 未启动 |
| 数据"丢失"（重启后 volumes 空） | `HOST_DEPLOY_DIR` 与 compose 实际路径不一致，bind mount 源用了相对路径 | 磁盘故障 |
| om 页 401 无限弹登录 | `ADMIN_PASSWORD` 未配置或输入错误 | 鉴权系统 bug |
| 端口冲突（8000/5432/6379） | 宿主机已有服务占用 host 网络端口 | Docker 配置错误 |
| Linux 启动失败 `import project_files.<绝对路径>` | dev_server.sh 内部重赋值 PROJECT_DIR 未还原租户值 | 代码 bug |
| Windows nssm 重启后服务起不来 | nssm 进程被父进程组连带杀掉（未用 DETACHED_PROCESS） | nssm 配置错 |

## 与运行时运维的分界

| 场景 | 用哪个 skill |
|---|---|
| 新机器从零拉起 | **本 skill**（首次冷部署） |
| 服务已跑，升级镜像 | om-page-deploy-guide（tar 上传） |
| 服务已跑，改 .env 后重启 | om-page-deploy-guide（原地重启） |
| 服务已跑，回滚版本 | om-page-deploy-guide（bundle 上传） |
