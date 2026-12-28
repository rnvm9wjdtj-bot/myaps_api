# 首次部署自举方案 Spec（多客户 / 全离线 / Docker-only）

> 状态：待审核（v3，按「客户机只需 Docker；无仓库裸机由包内 host-skel 补齐宿主文件」前提重写）
> 日期：2026-12-28
> 作者：CodeArts
> 关联：`docker-compose.yml`、`Dockerfile`、`.dockerignore`、`apps/common/monitor/routers.py`、`scripts/migrate/`、`.trae/skills/myaps-api-first-deploy`、`.trae/skills/om-page-deploy-guide`

## 1. 背景与目标

运行时升级已经做到远程无人工干预：om 页上传镜像 tar，后端自动 load → 改 `.env` → 旁路重建（见 `om-page-deploy-guide`）。但**首次部署仍是纯手工**：登录宿主机 → 建目录 → `docker load` → 复制并填写 `.env` → `compose up` → 手工建表 → 验证，约 8 个动作。

项目会复用到多个客户、不同生产环境，人工步骤数直接等于交付成本和故障面。

**部署前提（已确认，本 spec 全篇以此为基线）**

> 客户机**只有 Docker**（不再要求仓库工作副本），其余一概没有：无 Python 解释器、无 pip 与依赖包、无 PostgreSQL、无 Redis、无 `psql` / `sqlite3` 客户端，且不可访问任何外部源（registry / PyPI / apt）。所有运行时、中间件、依赖**全部来自离线镜像 tar**；装配器在宿主机上必需的文件（`docker-compose.yml`、`.env.example`、`scripts/migrate/staging/`）由交付包 `inbox/host-skel/` 自带，S1 自动补齐（现场已有仓库工作副本时不覆盖）。

这条前提带来两个直接结果：

1. **交付链路只剩容器化一条**：Python 运行时（`Dockerfile` 基于 `python:3.12-slim`）与 `requirements.txt` 全部依赖（`pip install --user` 装入 `/root/.local`）都在镜像内，因此**不再需要**便携 Python、离线 wheel 包（`.offline_dev/` 整套退出交付链路）、`.deb` 包、`Memurai` / EDB 二进制包。
2. **裸进程 / nssm 路线不再属于交付路径**：仅存在于开发机与历史遗留客户，其步骤继续由 `myaps-api-first-deploy` skill 的 §7 / §8 描述，本 spec 不再覆盖。

**目标（可衡量）**

- **G1** 首次部署收敛为：**投递 1 个资源包 + 执行 1 条命令**。Linux 与 Windows 共用同一份契约，差异只在 compose override（§6.1）；可选再省掉这 1 条命令（§9）
- **G2** 全程离线：交付件固定为 **4 个镜像 tar + 1 个租户包 + 1 个 `boot.env` + `manifest.in` + `host-skel/` 宿主骨架**，客户机零联网
- **G3** 幂等可重跑；任一步失败不破坏已有环境，并产出可远程阅读的报告
- **G4** 部署完成后自动接入 om 既有链路。Docker 场景后续升级仍以镜像 tar 为主链路；bundle 单通道作为 P2 可选优化（§13）

**非目标**

- 不做配置中心 / 部署平台改造，不引入 Ansible、Terraform、K8s 等外部编排
- 不覆盖裸进程（Linux `dev_server.sh` / Windows nssm）首次部署——按上述前提已退出交付路径
- 不修改 om 页既有升级语义（只新增"首次部署完成"标记的消费方）
- 不支持多机集群编排（本方案范围 = 单机单实例）

## 2. 现状拆解：人工点与故障面

| # | 当前人工步骤 | 人工点 | 对应典型故障（skill「常见坑」） |
|---|---|---|---|
| 1 | 建部署目录 + `volumes/` `logs/` `storage/` | 目录名与 `.env` 不一致 | 数据"丢失"（bind mount 源为相对路径） |
| 2 | `docker load -i` 镜像 tar | 镜像名靠 `docker images` 肉眼抄 | `.env` 的 `DOCKER_IMAGE` 写成不存在的镜像名 |
| 3 | `cp .env.example .env` 后逐项填写 | **手写 `HOST_DEPLOY_DIR` 绝对路径** | 容器重建后挂到空目录 |
| 4 | 同上 | **`REDIS_HOST` / `THIS_DB_HOST` 写成宿主机 IP** | app 连不上 Redis / PG |
| 5 | 同上 | `THIS_DB_PASSWORD` 与 PG 实际密码不一致 | postgres healthcheck 失败 |
| 6 | `docker compose up -d` | Windows Docker 不支持 host 网络，需 override 却无人处理 | 客户浏览器打不开 8000 / app 连不上中间件 |
| 7 | `scripts/migrate/*/setup_*.sh` 建表 | 容易漏跑，且脚本有「容器 / 宿主机」两条分支 | 起来后监控页无数据、缓冲表不存在 |
| 8 | curl `/docs`、开 om 页验证 | 靠人判断 | 「升级成功但页面显示失败」类误判 |

**结论**：故障集中在四个纯人工点——手写绝对路径（#3）、`localhost`/IP 写错（#4）、密码与模板不一致（#5），以及新前提下暴露的 Windows 网络模式（#6）。自动化的首要收益就是把这四点从"人来填"变成"脚本推导 + 断言"。

> #7 需特别注意：`setup_staging_tables.sh` 同时实现了「`docker exec myaps_postgres psql`」与「宿主机 `psql -h`」两条路径，**客户机没有宿主机 psql 客户端**，装配器必须显式走容器分支；`setup_monitor_tables.sh` 走 `docker exec <app 容器> sqlite3`，但 app 镜像的 apt 安装清单（`libpq5 / libmariadb3 / curl / gnupg / docker-ce-cli / docker-compose-plugin`）**不含 sqlite3 CLI**，该脚本在客户机不可用——监控表改由应用启动时的 `ensure_sqlite_monitor_tables()` 自动创建（见 §6 S8）。

## 3. 方案总览

| 阶段 | 名称 | 机制 | 覆盖范围 | 详见 |
|---|---|---|---|---|
| **P0** | inbox 资源包 + `assemble` 装配器 | 离线投递镜像 tar，本机一次性容器化装配 | Linux Docker（主线） | §4–§10、§13 B1–B5 |
| **P0.5** | Windows compose override | 显式 `ports:` + 容器网络服务名替代 host 网络 | Windows Docker | §6.1、§13 B6 |
| **P1** | 激活码自举（拉模式） | 冷启动只给中心地址 + 激活码，容器自取配置 | 仅客户机可出网到我方部署服务 | §11、§13 B7 |
| **P2** | bundle 单通道（可选） | 代码外置挂载 + 放开 `deploy_bundle` 的 docker 分支 + 依赖对账 | 全 Docker 客户 | §13 B8–B9 |

P0 是所有交付的默认路径。P1 / P2 是增强项，均复用 P0 的 `.env` 渲染与租户包契约，不另立契约。

## 4. P0 资源包（inbox）契约

### 4.1 投递布局

```
/opt/myaps_api/                     # Windows：C:\opt\myaps_api
├── inbox/                          # ← 部署人员只碰这个目录
│   ├── manifest.in                 # 包元数据 + 校验和（准备机生成，见 4.4）
│   ├── images/                     # 离线镜像 tar，全部 docker load
│   │   ├── myaps-api-<tag>.tar     #   app（含 Python 运行时 + 全部依赖）
│   │   ├── redis-7-alpine.tar
│   │   ├── postgres-16-alpine.tar
│   │   └── uptime-kuma-1.23.13.tar #   可选，不用监控面板则不投递
│   ├── host-skel/                  # 宿主骨架：裸机（无仓库）时由 S1 补齐到部署根
│   │   ├── docker-compose.yml
│   │   ├── .env.example
│   │   └── scripts/migrate/staging/{setup_staging_tables.sh, staging_tables.sql}
│   │   # 仓库存在 docker-compose.windows.yml 时一并入骨架（HOST_OS=windows 的包必需，§6.1 #1）
│   ├── tenant.tar.gz               # project_files/<DIR>/{<PROJECT_JSON>.json, client.py, remind.py}
│   └── boot.env                    # 环境必填项（5~8 个，见 §5）
└── scripts/bootstrap/              # 装配器，属本仓模块（见 §15）
    ├── assemble.sh / assemble.ps1
    └── lib/preflight.sh
```

**没有 `packages/` 与 `runtime/` 目录**——解释器与依赖都在 app 镜像内，客户机不需要 Python、pip、wheel。

### 4.2 Linux / Windows 客户机差异矩阵

| 维度 | Linux Docker（主线） | Windows Docker | 裸进程（已退出交付，仅存档） |
|---|---|---|---|
| 网络模式 | `network_mode: host`（compose 现状，4 个服务全用） | **不可用**，需 override 改显式 `ports:` + bridge 网络，见 §6.1 | — |
| `REDIS_HOST` / `THIS_DB_HOST` | `localhost` | 同 bridge 网络内用服务名 `redis` / `postgres`（或 `host.docker.internal`） | `localhost` |
| 中间件 | compose 的 redis / postgres 服务 | 同左，仅网络与端口暴露形式不同 | 需另装，本 spec 不覆盖 |
| bind mount 根 | `HOST_DEPLOY_DIR=/opt/myaps_api` | `HOST_DEPLOY_DIR=C:\opt\myaps_api`（路径分隔符由装配器归一化，需 Docker Desktop 文件共享授权） | — |
| 开机自启 | compose `restart: unless-stopped` + Docker 服务自启 | 同左（Docker Desktop 需设开机启动或计划任务拉 `com.docker.service`） | systemd unit / nssm |
| 建表 | `docker exec myaps_postgres psql` | 同左 | 宿主机 `psql`（客户机没有，见 §2 注） |

### 4.3 中心准备机产出流程（有外网机器执行）

1. `docker build -t gitea.chaoge.xyz/chaoge/myaps-api:<tag> .` 产出 app 镜像（**按目标机 CPU 架构构建**，aarch64 客户需 `docker buildx --platform linux/arm64`，见 §12）
2. `docker save` 产出镜像 tar：app + `redis:7-alpine` + `postgres:16-alpine`（+ 可选 `louislam/uptime-kuma:1.23.13`）。**镜像名与 tag 必须与 compose 里写的完全一致**，否则 `compose up` 会试图联网拉取而失败
3. 从交付配置库导出该客户的 `project_files/<DIR>/` → `tenant.tar.gz`
4. 生成 `manifest.in`（含每个 tar 的 sha256 与镜像 platform），整体打成交付包：

```bash
tar -czf myaps-bootstrap-<ver>-<TENANT>.tar.gz inbox/ scripts/bootstrap/
```

现场动作只剩两个：`tar -xzf myaps-bootstrap-*.tar.gz && ./scripts/bootstrap/assemble.sh`（Windows：`Expand-Archive` + `assemble.ps1`）。

**准备机与目标机的绑定项从三项降为一项**：只剩 **CPU 架构**（`linux/amd64` vs `linux/arm64`）。发行版与 glibc 不再是约束（已无 .deb / wheel 投递），但镜像 tar 的 platform 必须匹配，S0 会用 `docker image inspect` 断言。

### 4.4 `manifest.in`

准备机生成、现场只读，用于装配前的完整性断言与装配后的溯源：

```ini
[package]
ver=1.0.0
built_at=20261227T1030
[target]
arch=x86_64                 # x86_64 | aarch64（唯一强绑定项）
host_os=linux               # linux | windows，决定是否叠加 compose override
[image]
app=gitea.chaoge.xyz/chaoge/myaps-api:74f52b6
platform=linux/amd64
[files]
images/myaps-api-74f52b6.tar=sha256:...
images/redis-7-alpine.tar=sha256:...
images/postgres-16-alpine.tar=sha256:...
images/uptime-kuma-1.23.13.tar=sha256:...
tenant.tar.gz=sha256:...
# 宿主骨架：裸机（无仓库）时 S1 按这些登记条目补齐（S0 逐个校验 sha256 + 反向检出未登记骨架）
host-skel/docker-compose.yml=sha256:...
host-skel/.env.example=sha256:...
host-skel/scripts/migrate/staging/setup_staging_tables.sh=sha256:...
host-skel/scripts/migrate/staging/staging_tables.sql=sha256:...
```

## 5. `boot.env` 字段清单

装配器由 `.env.example` 渲染出正式 `.env`，`boot.env` 只提供无法推导的项。目标是把人工填写量从 ~25 项压到 **5~8 项**（新前提下 `THIS_DB_PASSWORD` 也转为自动生成）。

**业务库配置的双来源契约**：`MYAPS_DB_*` 六项允许整行留空，留空的语义是“该值取 `tenant.tar.gz` 内 `<租户>/<PROJECT_JSON>.json` 的 `env` 段”（运行期由 `core/settings.py` 的 `os.getenv() or json` 兜底）。优先级仍是 **boot.env 的非空值赢**：`.env` 是本机现场证据，交付后改口令只改 `.env` 即可生效，不必回去改租户 json。两个硬约束：

- “没配”的信号是 **整行留空**（`MYAPS_DB_HOST=`），不是删掉该行——S6 以 `.env.example` 为基线渲染，基线里 `localhost` / `root` / `db1,db2,db3` 都是非空真值，留着等于“配了个错的”，json 永远兜不到。
- 两边各自填了不同真值时 **S6 直接中止**，不静默覆盖（静默赢一方会让现场改动消失且无人知晓）。占位值（`CHANGEME` 等）视同没填且告警，留空才合法；占位值词表只有一份（`lib/preflight.sh` 的 `_env_is_placeholder`），S0 与 S6 共用，分两处写必漂成一边放行一边拦。

两条因双来源而变的判定规则：

- **boot.env 的值里 `#` 只有被空白引出才算注释起点**（`_boot_get` 剔的是 `[[:space:]]#.*$`）。无条件截 `#` 会把 `ab#cd` 这类口令静默截成 `ab`，而 S6 正是拿这个返回值写 `.env` 的——现象是鉴权失败，根因在解析层。同理：值里不要放空格（会被剔掉）。
- **`MYAPS_MAIN_DB ∈ MYAPS_DB_SET` 的自洽校验只能由看得见两个值的一方做**：两项都来自 boot.env 时 S0 就能判；任一项来自 json 时壳侧拿不到值（S0 只校 json 里的键名，不解析值），该校验由 S3 容器探针在**合并后**执行（`MAIN_OUT_OF_SET`，失败即中止）——那里是 `eff()` 唯一同时拿得到两个来源的地方。**主账套必然属于账套列表**（2026-12-28 向需求方确认，不存在“故意把主账套写在列表外”的租户配置），所以这里定成硬失败而不是告警，也不要因为某台机器报错就降级。

兜底校验用的临时抽取件：`_tenant_json_prepare` 从 `tenant.tar.gz` 里只抽出那一个 json 到 `storage/.tenant_json.env`（umask 077，实测 600），**S3 用完立即删**（`storage/` 是挂进 app 容器的，留着等于把明文业务库口令常驻）；S0～S3 之间就中止的情形由 `on_exit` 兜底删。

| 字段 | 必填 | 来源 | 说明 |
|---|---|---|---|
| `HOST_OS` | 🚫 不需人工填 | **S2 由 `docker info` 的 `Server.Os` 推导** | 包侧的目标系统声明写进 `manifest.in [target].host_os`（S0 交叉比对）；现场手写反而会造成与 daemon 实况不一致 |
| `PROJECT_DIR` | 🚫 不由现场填 | **产包参数 `TENANT` 在 P5 注入** | 租户目录名，必须与 `tenant.tar.gz` 里的目录名同源；残留上一轮值（跨租户）时 P5 直接 die |
| `PROJECT_JSON` | 🚫 不由现场填 | **产包参数 `PROJECT_JSON` 在 P5 注入**，默认 `dev` | 租户配置文件名（不含 `.json`）；与 P0 校验的是同一个文件，产包侧先断言存在 |
| `MYAPS_DB_HOST` / `MYAPS_DB_PORT` | ⚠️ 两来源任一 | 人工 或 租户 json 的 `env` 段 | MySQL 业务库，客户环境唯一真正差异项；填了赢，留空走 json |
| `MYAPS_DB_USER` / `MYAPS_DB_PASSWORD` | ⚠️ 两来源任一 | 同上 | 口令：占位值仍拦截，留空合法；交付后改密只改 `.env` |
| `MYAPS_DB_SET` / `MYAPS_MAIN_DB` | ⚠️ 两来源任一 | 同上 | 多账套逗号分隔 + 主账套；**CHANGDE 的 json 没有 `env` 段，它的六项必须在 boot.env 填全** |
| `THIS_DB_PASSWORD` | ❌ 不再人工填 | **装配器随机生成** | PG 容器由装配器用同一个值起（`POSTGRES_PASSWORD`），写完 .env 立即对齐，#5 类故障从结构上消失；同步写入 `.first_boot` |
| `THIS_DB_NAME` / `THIS_DB_USER` | ❌ | 默认沿用 `.env.example`（`appsmith` / `postgres`） | 不填则不改基线值；填了走 S6 透传（前提：该键已在 `.env.example` 里） |
| `HOST_DEPLOY_DIR` | 🚫 **禁止人工填写** | **装配器由脚本自身路径推导** | 沿用 `dev_server.sh` 已有的 `$(cd "$(dirname "$0")/.." && pwd)` 惯用法，消灭 #3 类故障 |
| `REDIS_HOST` / `THIS_DB_HOST` | 🚫 禁止人工填写 | S2 自动推导：Linux → `localhost`（host 网络）；Windows → `redis` / `postgres` 服务名（bridge 网络） | 装配后断言：Linux 分支不得出现宿主机 IP；Windows 分支必与 override 的 `ports:`/网络名一致 |
| `ADMIN_PASSWORD` | ❌ | 未提供则随机生成 | 见 §10.3 |
| `APP_PORT` / `UPTIME_KUMA_PORT` | ❌ | 默认 8000 / 3001；boot.env 里用 `APP_PORT` 输入，**S6 写入 `.env` 时映射为 `PORT`**（与 compose/后端的实际读法对齐）；preflight 探到占用后用 `PROPOSED_APP_PORT` 替代 | 改动写回 `.env` 并记入报告 |
| 其余（`TRUNON_SCHEDULER`、`TURNON_BINLOG_LISTENER`、`LOG_LEVEL`、`GUNICORN_*` 等） | ❌ | 吃 `.env.example` 默认值；boot.env 里填了则 **S6 透传** | 透传仅允许命中基线已有的键，否则告警忽略（并提示先补 `.env.example`）；客户专属差异由 `tenant.tar.gz` 内的租户 json 承担 |

## 6. `assemble` 装配器状态机

约定：每步幂等（先判现状再动作），统一进度上报（§10.2），失败按 §8 处置。**所有动作只依赖 docker CLI + compose 插件（客户机已具备）与 bash / pwsh，不需要宿主机 Python**。

| 步 | 名称 | 动作 | 幂等判定 |
|---|---|---|---|
| S0 | preflight | §7 全部自检项；不通过则**中止于起服务之前** | 无副作用，可反复跑 |
| S1 | 解包定位 | 由装配器自身所在目录推导项目根 → 导出 `HOST_DEPLOY_DIR`（Windows 路径分隔符归一化）；建 `logs/` `storage/` `volumes/{redis,postgres,uptime-kuma}`；裸机（部署根无仓库文件）时按 manifest `[files]` 的 `host-skel/` 条目把宿主骨架补到部署根（已存在不覆盖、未登记不补、拒绝非法键名） | `mkdir -p` / 文件已存在则跳过 |
| S2 | 网络模式判定 | 读 `manifest.in` 的 `host_os` + `docker info` 探测 Server OSType → 决定是否叠加 `docker-compose.windows.yml`；据此确定 `REDIS_HOST` / `THIS_DB_HOST` 取值 | 只读探测 + 写两个 .env 变量 |
| S3 | 加载镜像 | `docker load -i inbox/images/*.tar`，从 stdout 解析 `Loaded image: <name>`（与后端 `deploy_docker_tar` 同一解析规则）；断言 `docker image inspect` 的 platform 与 manifest 一致 | 镜像已在本地且 ID 相同则跳过 |
| S4 | 中间件 | `docker compose up -d redis postgres`，等两者 healthcheck 通过（compose 已定义 `redis-cli ping` / `pg_isready`）；`uptime-kuma` 仅当对应 tar 已投递才起 | `compose up -d` 本身幂等（配置未变则不重建）；已 healthy 则立即返回 |
| S5 | 租户配置 | 解 `tenant.tar.gz` 到宿主机 `project_files/`（**必须走宿主机挂载**：`.dockerignore` 排除了 `project_files/**/dev.json`，镜像内没有）；断言 `<PROJECT_JSON>.json` 存在；用 app 镜像本身跑一次语法校验：`docker run --rm -v ${HOST_DEPLOY_DIR}/project_files:/app/project_files <app-image> python -m compileall project_files/<DIR>` | 目录已存在且校验和一致则跳过 |
| S6 | 渲染 `.env` | `.env.example` + `boot.env` + S1/S3/S4 产物 → `.env`；已存在则先备份 `.env.bak-<ts>` 再增量更新（不整体覆盖，保护人工微调）；`DOCKER_IMAGE` 写 S3 解析出的**实际镜像名** | 内容一致则不写；写后回读校验（对齐后端 `_set_env_docker_image` 的回读+告警语义） |
| S7 | 起 app | `docker compose up -d app`（Windows 追加 `-f docker-compose.yml -f docker-compose.windows.yml`）。**无 nssm / dev_server.sh 分支** | `compose up -d` 幂等；已 running+healthy 则不重建 |
| S8 | 建表 | 只跑 PG 缓冲表，**直接复用** `scripts/migrate/staging/setup_staging_tables.sh -d <db> -c <容器ID>`（即其容器分支，不另拷一份 SQL 以免漂移）；**不调 `setup_monitor_tables.sh`**（app 镜像无 sqlite3 CLI），监控表由应用启动时 `ensure_sqlite_monitor_tables()` 创建，S9 后校验表数量即可 | SQL 幂等（`CREATE TABLE IF NOT EXISTS`） |
| S9 | 健康等待 | 轮询 `/monitor/api/health` + `/docs`，窗口 ≥120s（对齐 om 页 `pollHealth` 的 60×2s）；失败抓 app 容器日志尾部 200 行 | 只读 |
| S10 | 交接 | 写 `storage/deploy_manifest.json`（§10.1）+ `storage/first_deploy_report.md`；`inbox/` 改名 `inbox.done-<ts>/` 防重复触发 | manifest 已存在且版本一致则跳过 |

> **执行序 ≠ 表格序**：`assemble.sh` 的实际调用序是 `S0 → S1 → S2 → S3 → S5 → S6 → S4 → S7 → S8 → S9 → S10`。
> 关键原因是 **S6 必须先于 S4**：postgres 块靠 `env_file: .env` 插值 `THIS_DB_USER/PASSWORD/NAME`，.env 未渲染就 `up` 会插值失败；
> 而 `THIS_DB_PASSWORD` 只在容器**首次 initdb** 时写入数据卷，若先起库后渲染，随机口令与数据卷永久错配且不可补救（只能删卷重建）。
> 另一处是 S5 先于 S4：租户目录与语法校验不需要任何容器在跑，失败时能保持“零残留”。
> 表格仍按职责划分保留原编号，便于对照 §7/§8 的失败矩阵；改动只在执行层。

### 6.1 Windows Docker 必须单独处理的四处差异（P0.5）

| # | 差异 | 不改会怎样 | override 处置 |
|---|---|---|---|
| 1 | `network_mode: host` 不生效 | 容器全 Up 但 Windows 侧端口不通，客户浏览器打不开 8000（最难自查的故障） | override 去掉 host 网络，改自定义 bridge + `ports: "8000:8000"`（uptime-kuma `3001:3001`）；redis / postgres **不发布端口**，仅容器网络内可见（比 host 网络更安全） |
| 2 | `localhost` 不再指向宿主机 | app 连不上 redis / pg | `REDIS_HOST=redis`、`THIS_DB_HOST=postgres`（compose 服务名）——Linux 下「必须写 localhost」的铁律在 Windows 分支失效，`myaps-api-first-deploy` skill 需同步为分环境规则 |
| 3 | `/var/run/docker.sock` 挂载不保证可用 | om 页远程升级链路（容器内 `docker load` / `compose up`，即 `_rebuild_container_via_sibling`）失效 | S0 用一次性容器实测；不通则报告标注「远程升级降级为手动」。**不阻断首次部署**——后端已有兜底分支（检测不到 sock 时返回 `auto_available: false` + 手动指引） |
| 4 | 盘符路径与文件共享授权 | 挂载静默失败或挂成空目录（与 #3 类数据"丢失"同源） | 归一化 `C:\opt\myaps_api` 为 Docker Desktop 可接受形式，并断言该盘已在 Desktop → Resources → File sharing 列表中 |

>  Windows 客户机同样**默认没有 git 仓库/工作副本**：`docker-compose.yml`、`.env.example`、建表脚本、`docker-compose.windows.yml` 均从 `inbox/host-skel/` 取（先看部署根、缺则回退包内骨架），`assemble.ps1` 已实现这套判定与回退；但上表四项未完成前仍不得对 Windows 客户交付。

## 7. 前置自检（S0）项表

| 类别 | 断言 | 失败处置 |
|---|---|---|
| Docker 可用性 | `docker version` 的 Client + Server 均应答、`docker info` 可取 Server OSType/Arch、`docker compose version` 存在（V2） | 中止，提示客户机 Docker 未就绪 |
| 架构匹配 | 三路交叉：`uname -m` 归一后与 daemon 报的 `docker info Architecture` 比对（不等价 = 存在 QEMU/Rosetta 模拟层，告警）、`manifest [target].arch` 必须等于本机 daemon 架构、`[image].platform` 与之一致；最后**不 load 直接读每个 tar 的 `manifest.json → <config>.json`** 取实际 `os/architecture` | 中止，明示「包与目标机架构不匹配」（如 x86_64 包用于 aarch64 机）——这是容器化后**唯一剩下的产物绑定项**；读不出 meta（非 docker-save 布局 / OCI index）则降级为告警，推迟到 S3 后 `docker image inspect` |
| 完整性 | `manifest.in [files]` 的每个 `sha256:` 逐个校验（`sha256sum`，属 coreutils，客户机可用）；反向检出 inbox 里未登记的 tar 与 `inbox/host-skel/` 下未登记的骨架文件；占位值（全 0）计告警而非静默通过 | 不符 → 中止并列损坏文件；有未登记/占位项 → 告警进报告 |
| 目标系统 | `manifest [target].host_os` 必须等于 daemon 的 `Server.Os`（未声明或探不到 → 告警跳过）。裸机客户机没有仓库工作副本，也就没有“换一份脚本重跑”的第二条路，装错机器只能在这里停；Docker Desktop 跑 Linux 容器时 `Server.Os` 也是 linux，该情形只从 `docker info OperatingSystem` 厂商串告警 | 不一致 → 中止（Linux 包用 override 缺失的 Windows 形态就是“容器全 Up 但页面打不开”）|
| 宿主文件 | `docker-compose.yml`、`scripts/migrate/staging/{setup_staging_tables.sh,staging_tables.sql}`、`.env.example`（无 `.env` 时）：部署根已有（仓库工作副本）则用现场，否则必须能在 `inbox/host-skel/` 找到且**已登记进 manifest `[files]`**（新包自带，S1 只补登记过的条目）；S0 全程只读，仅做存在性与登记判定。Windows 侧 `assemble.ps1` 的 `Test-HostSkeleton` 用同一判据（`Resolve-HostSkeleton` 已实现，接入写操作阶段随 §6.1 一起做） | 两处都没有、或骨架未登记 → 中止并点名缺件（旧包需客户机备有仓库副本） |
| 镜像名一致性 | **双向**校验 compose 的 `image:` 引用与 `manifest.in [image]`：字面量必须命中交付镜像；`${DOCKER_IMAGE:-...}` 若默认值不在交付包内则告警（依赖 S6 写入，.env 残留旧值会变 pull）。强约束范围 = **S7 启动集合**（`app` + 其 `depends_on` 闭包），集合外服务（uptime-kuma）未交付仅告警 | 启动集合内不一致 → 中止——否则 `compose up` 会试图联网拉取，客户机必失败 |
| 端口 | 优先解 `/proc/net/tcp{,6}`（状态 `0A`，端口字段是十六进制），无则退 `ss`/`netstat`。Linux：host 网络下直接占宿主机端口；Windows：bridge 网络不等价，转 `assemble.ps1` | app 端口被占 → S0 只算备选（8010~8090）存入 `PROPOSED_APP_PORT` 并告警，**由 S6 写 `.env`（S0 保持只读）**；redis/postgres 在 host 网络下**没有改监听端口的通道**（redis 镜像固定 6379，postgres 官方镜像不支持 `POSTGRES_PORT`），所以 boot.env 的 `REDIS_PORT`/`THIS_DB_PORT` 只决定 app 连哪——声明值 ≠ 实际绑定值 → 中止；中间件端口被占 → 中止；uptime-kuma 端口被占 → 仅告警 |
| MySQL 可达性（**容器网络视角**） | 先按 §5 的双来源定真值：S0 从 `tenant.tar.gz` 里只读抽出 `<租户>/<PROJECT_JSON>.json` 的 `env` 段（`_tenant_json_prepare`，落盘 0600，S3 后删除），boot.env 填了就用 boot.env、留空就问 json，**两边都没给才中止**（CHANGDE 这种无 `env` 段的租户会被点名）。然后做字符集校验、`MYAPS_MAIN_DB ∈ MYAPS_DB_SET` 自洽校验（仅当两项都来自 boot.env；否则推到 S3）、以及纯 bash `/dev/tcp` 端口探测（Linux host 网络下容器与宿主同 netns，此探测即容器视角，且不依赖 nc/telnet）；地址取自 json 时 S0 拿不到 host 做不了端口探测，只告警并交由 S3 兜底。S3/S6 后用 app 镜像起一次性容器做 **TCP + 认证 + 账套库存在 + 主账套归属** 四级复检（`pf_mysql_container_probe`，口令经 0600 env-file 传入而非命令行；已渲染的 `.env` 优先于 boot.env 取数，并在日志里标明取的是哪份文件——否则重跑时“.env 错、boot.env 对”会被误读成 boot.env 写错；租户 json 只读挂进容器，`.env 非空值 > json` 的合并语义在容器内 python 里做，与 `core/settings.py` 同源，端口默认值也对齐 `or 3333`）。复检实测到的生效值回吐给 S10 报告，避免 `.env` 留空时报告一片空白。Windows 下 S0 结果只代表宿主视角，必须走容器复检 | 中止——首次部署最高频根因，必须早失败 |
| 资源 | `df -P -k` 取部署目录可用块、`/proc/meminfo` 的 `MemAvailable` 取内存（均为 kB 口径）；阈值磁盘 ≥ 6GB（4 个镜像解包 + PG 数据卷 + 日志）、内存 ≥ 2GB，两者均可由 `PF_MIN_DISK_GB` / `PF_MIN_MEM_MB` 覆盖（开发机内存常年不足 2GB，否则跑不通完整链路）；另对 `images/` 合计体积 < 100MB 给出「包可能没传完」告警 | 中止 |
| 权限 | 部署目录可写；已存在的 `logs/`、`storage/` 可写（重跑场景）；**`.env` 已存在时必须可写**（S6 要覆盖）；compose 可读；非 root 且不在 docker 组 → 仅告警（rootless 下 sock 路径不同） | 中止并打印当前用户；sock 可访问性转 `_pf_om_handoff`/`om_handoff_probe` 实测 |
| Windows 专项 | Server OSType=windows 时强制要求 override 文件存在，并跑 `docker compose -f ... -f ... config` 预校验；合并结果再过 awk 断言 app **已脱离 `network_mode: host`**（否则 Windows 下该写法静默无效），未见 8000 的 `published` 则告警；命名管道与 File sharing 授权无法在 bash 侧断言，转 `assemble.ps1` 实测 | 中止 |
| om 交接就绪 | 按**挂载目标**（先剥注释、只看 `- ` 列表项的 `:x` 目标段，grep 全文会被注释里的 `/app/.env` 骗过）校验 `.env` / `docker-compose.yml` / `docker.sock` 三条挂载；检出写死的宿主绝对路径（`/opt`、`/data`、`/home`、`/mnt`、`/srv`）；部署完成后由 `om_handoff_probe` 进容器用标准库跑 `challenge → login → deploy/current`，把后端报的 `docker_image` 与交付包镜像名对账 | **告警不中止**，写入报告（失败只会导致后续远程升级需手动） |

> **已删除的断言**：宿主机 Python / pip 可用性、wheel platform tag 兼容性、`.deb` 可装性、glibc 版本、`git` CLI 与 `.git` 可写性、`scripts/dev_server.sh` 存在。前五项因依赖全部入镜像而失去意义；`.git` 一组检查（即后端 `_check_deploy_permissions("bundle")` 那四项）在 P2 bundle 单通道落地时才需重新加回。
>
> 收尾仍建议让 `assemble` 最后调用 `/monitor/api/deploy/current`，把后端视角的运行环境与权限预检结果回写报告，做到"部署脚本自检"与"运维页自检"用同一份判据。

## 8. 失败与回滚矩阵

| 阶段 | 现象 | 自动处置 | 残留状态 | 人工兜底 |
|---|---|---|---|---|
| S0 | preflight 不过 | 中止，打印失败断言 | **无任何副作用**（S0 只读） | 修环境/换包重跑 |
| S3 | `docker load` 失败 / 镜像名解析不出 | 重试 1 次后中止，保留 tar | 已加载的旧镜像不删（服务不受影响） | 校验包完整性 |
| S4 | 中间件起不来 | 采集容器日志片段入报告 | 中间件容器 `restart: unless-stopped` 自旋 | 看报告，多为卷目录权限/密码不一致 |
| S6 | `.env` 回读校验不一致 | **不阻断**，按后端 `_ENV_MISALIGN_WARN` 语义落告警 | 备份文件在 `.env.bak-<ts>` | 检查 bind mount 与路径 |
| S7 | 服务起不来 | 抓 `compose logs app` 尾部入报告，`docker compose down app` 回干净态 | 容器已停、数据卷保留 | 看报告首行错误 |
| S9 | 健康超时 | 区分两类：**MySQL 连不上**（报 `MYAPS_DB_HOST` 不可达）vs **应用异常**（报 app 日志栈） | 服务保持运行以便远程取证，不自动 down | SSH 或 `docker compose logs` |
| S10 | manifest 写失败 | 仅告警，不影响服务可用 | 服务正常但 om 页无"已部署"标记 | 手工补写 manifest |

**统一原则**：S0 之后任何失败都保留日志与数据卷，绝不自动删除 PG 数据目录；回滚只回退"本次创建的东西"。

## 9. 无人值守触发（把 1 条命令也省掉）

资源到位即自动执行，适合客户现场无我方人员的场景。

Linux（systemd path unit 监听投递标记文件）：

```ini
# /etc/systemd/system/myaps-bootstrap.path
[Path]
PathExistsGlob=/opt/myaps_api/inbox/manifest.in
Unit=myaps-bootstrap.service

# myaps-bootstrap.service: ExecStart=/opt/myaps_api/scripts/bootstrap/assemble.sh --unattended
```

Windows（P0.5 完成后启用）：`schtasks /create /tn MyAPS-Bootstrap /tr "powershell -File C:\opt\myaps_api\scripts\bootstrap\assemble.ps1 -Unattended" /sc minute /mo 2`

**防重复触发（必须）**：S10 把 `inbox/` 改名为 `inbox.done-<ts>/`，并在 `storage/.bootstrap.lock` 落运行锁；`--unattended` 模式下失败即退出、绝不进入交互等待，避免无人值守时脚本挂在 `read` 上。

## 10. 与 om 链路的交接契约

### 10.1 `storage/deploy_manifest.json`

```json
{
  "deployed_at": "2026-12-27T10:30:00+08:00",
  "deploy_mode": "docker",
  "bootstrap_ver": "1.0.0",
  "tenant": "DEMO16",
  "project_json": "dev",
  "image": "gitea.chaoge.xyz/chaoge/myaps-api:74f52b6",
  "image_id": "sha256:...",
  "git_head": "74f52b6",
  "host_deploy_dir": "/opt/myaps_api",
  "host_os": "linux",
  "network_mode": "host",
  "ports": {"app": 8000, "postgres": 5432, "redis": 6379, "uptime_kuma": 3001},
  "middleware": {"redis": "container", "postgres": "container"},
  "checks": {"preflight": "pass", "health": "pass", "deploy_permissions": "pass"}
}
```

### 10.2 om 页所需的最小改动（不改既有升级语义）

- `/deploy/current` 增加 `first_deploy` 字段读取 manifest；`om.html` 在缺失时于「升级／重启」页签顶部提示"未完成首次部署，请使用 bootstrap 包"，避免运维误用
- 装配器复用 `_deploy_progress` 的步骤表机制上报 S0–S10（新增 `_BOOTSTRAP_STEPS`），使 `tail -f logs/app.log` 之外的第三条观察通道可用；离线场景没有页面，故进度同时写 `storage/first_deploy_report.md`

### 10.3 管理员密码

`ADMIN_PASSWORD` 未提供时随机生成，控制台打印一次并落盘 `storage/.first_boot`（权限 600），同时写进报告。避免出现"om 页 401 无限弹登录框"却又无人知道密码的局面。裸进程/无 om 页场景不受影响。

## 11. P1 拉模式（激活码自举）概要

**适用前提**：客户机能出网（或走 VPN/专线）到我方部署服务。

1. 现场只投递镜像 tar（app + redis + postgres）与一条命令：`docker run -e BOOT_SERVER=... -e BOOT_CODE=<一次性激活码> ...`
2. 容器内以 `boot` 入口起一个最小 HTTP 服务，暴露 bootstrap 页（复用 `om.html` 已有的鉴权遮罩、上传组件、进度模态框，不新造 UI）
3. 页面填写 MySQL/PG 连接与租户号 → 提交
4. 中心服务按激活码返回**签名配置包**（`.env` 模板 + `project_files` 租户包 + 目标镜像 tag），签名复用 `docs/hmac_signature_guide.md` 的 HMAC 机制与 `SIGNATURE_MAX_AGE` 时间窗
5. 容器校验签名与租户绑定 → 复用 P0 的 S3–S10 逻辑完成装配 → 自换镜像 → 自重启进入正式态

**安全边界**：激活码一次性、短 TTL、绑定租户与机器指纹（hostname + machine-id/MachineGuid）；bootstrap 端点只读+一个提交口；正式态启动后 `boot` 入口自动关闭。

**附加收益**：客户机部署过程与失败原因全部回传中心，多客户交付可视化。

## 12. 异构环境适配清单（容器化后剩余项）

| 项 | 影响 | 对策 |
|---|---|---|
| aarch64（飞腾/鲲鹏，麒麟/统信常见） | 镜像与基础镜像都**必须按架构构建/导出**，x86 tar 在 arm64 上直接无法运行（或经模拟运行但性能不可接受） | 准备机用 `docker buildx --platform linux/arm64` + `docker save`；`redis`/`postgres`/`uptime-kuma` 三个基础镜像也需 `docker pull --platform linux/arm64` 后再 save；S0 的 platform 断言兜住误用 |
| 国产化 OS 自带 Docker 版本偏旧 | Compose V2 插件（`docker compose`）可能缺失 | S0 断言 `docker compose version`；不可用时降级调 `docker-compose`（与后端 `_get_compose_cmd` 的兼容处理保持同一策略） |
| Docker Desktop on Windows | host 网络不可用、`docker.sock` 挂载不保证、文件共享需授权 | 见 §6.1，归入 P0.5 |
| 客户机时区/locale 非中文 | 容器 TZ 偏移量格式（如 `+8`）在 POSIX 语义下符号相反，日志时区错位 | 强制 `TIMEZONE=Asia/Shanghai`（IANA 格式），S0 断言拒绝偏移量写法（`.env.example` 已标注此约束） |
| app 镜像无 sqlite3 CLI | `setup_monitor_tables.sh` 在客户机不可用 | 不依赖该脚本；监控表由 `core/lifespan.py` 启动时的 `ensure_sqlite_monitor_tables()` 创建（已实现），S8/S9 只做结果校验 |
| 镜像名/tag 与 compose 默认值不一致 | `compose up` 试图联网拉取 → 客户机必失败 | S0 的「镜像名一致性」断言 + S6 把实际镜像名写回 `.env` 的 `DOCKER_IMAGE` |

> 已删去的适配项：glibc 版本、wheel platform tag、`.deb`/`.rpm` 体系差异、embeddable Python 对旧 Windows Server 的支持——这些都源于裸进程路线，在新前提下不再存在。

## 13. 分期实施与验收（按新前提重排）

| 期 | 阶段 | 产出 | 验收用例 |
|---|---|---|---|
| B1 | P0 | `inbox/` 契约 + `manifest.in` 生成 + 准备机一次性产包脚本（`docker buildx` 多架构 + `docker save` ×4） | 能一次产出 amd64 / arm64 两套交付包，含全部 sha256 与镜像 platform 元数据 |
| B2 | P0 | `scripts/bootstrap/assemble.sh`：S0 preflight + S1–S6 | 故意拿错架构包 → S0 拒绝且零副作用；故意占 8000 → 自动改端口并记录；故意给不可达 MySQL → S0 中止 |
| B3 | P0 | S7–S10 + manifest + 报告 | 仅装有 Docker 的干净 Ubuntu 22.04 / 24.04 各跑一次，全程零交互，om 页可读版本号 |
| B4 | P0 | om 页 `first_deploy` 识别 + `_BOOTSTRAP_STEPS` 进度；`.dockerignore` 补排除 `scripts/bootstrap/` | 未首次部署的机器打开 om 页有明确提示；新镜像内不再打进 bootstrap 脚本 |
| B5 | P0 | 无人值守触发（systemd path unit） | 仅 `scp` 交付包到位，15 分钟内服务自动可用 |
| **B6** | **P0.5** | `docker-compose.windows.yml` + `assemble.ps1` + §6.1 四项差异 | Windows Server 2019 + Docker Desktop：**宿主机浏览器能打 8000**（不止 `compose ps` 为 Up）、app 连通两中间件、om 页 tar 升级实测（sock 不通则验证降级提示正确） |
| B7 | P1 | 激活码自举（服务端需另立项目，见 §15） | 断网机器拒绝、过期激活码拒绝、错租户配置包签名校验失败 |
| B8 | P2（可选） | 代码外置挂载 + 放开 `deploy_bundle` 的 docker 分支（重启复用 `_rebuild_container_via_sibling`） | bundle 升级后容器加载新代码并回到 healthy；历史提交保留可回滚 |
| B9 | P2（可选） | 依赖对账（`requirements.txt` vs `/root/.local`）+ om 页版本显示收敛为 git HEAD | 用旧镜像 + 含新依赖的 bundle → 部署结果红字提示「本次需要镜像 tar」 |

**实现进度（2026-12-27）**

明细与待办已移交 [`Bootstrap-Next-Tasks.md`](./Bootstrap-Next-Tasks.md)（真机首跑逐列判据、沙箱桩的 11 处不忠实点、B4 代码落点、实测记录表），本节不再维护进度明细，只留一句结论：

> B1–B3 代码完成（但 B1 未真产过包、B2/B3 只在桩 docker 下跑绿）；B4 未写代码；B5 单元已提供未实机安装；B6 未做（`docker-compose.windows.yml` 不存在、`assemble.ps1` 写操作阶段仍为桩；已按裸机假设实现 host-skel 判定与 override 回退，逻辑过 `selftest/ps1_skel_selftest.ps1`）。验收断言 1、4 已由沙箱 `idempotent` / `portmismatch` 覆盖，2、3、5 必须真机。本批范围不含 arm64。

**排序理由**

1. **B1–B5 不碰现有升级链路**（纯新增脚本 + 一份 manifest），收益确定（消灭 #3/#4/#5 三类人工故障）、风险低 → 先做
2. **B6 单独成期**：只在真有 Windows Docker 客户时启动；若近一年无此类客户可后置，但**禁止**在未做 B6 的情况下把 Linux 装配器直接卖给 Windows 客户（故障形态是"容器全 Up 但页面打不开"，最难自查）
3. **P2 的价值在发布侧时效、版本一致性与可回溯，不在流量**（tar 不到 200MB）→ 触发条件：每月 tar 发布次数偏多、或频繁需当天 hotfix、或客户数上升使重复投递 tar 成为负担时再启动

**关键验收断言（必须全过）**

1. 重跑 `assemble` 两次，第二次全程 skip，服务不重启（幂等）
2. 全流程无任何外部网络访问（拔网线测试）；尤其验证 compose 不会试图联网拉镜像
3. 首次部署完成后，om 页立即能执行一次镜像 tar 升级并成功回到健康态（G4 闭环）；P2 落地后同一断言改用 bundle 验证
4. 人为把 `inbox/images/` 里 tar 截断 → S0 校验和失败中止，不产生任何目录/容器副作用
5. B6 额外：必须从 **Windows 侧** curl `http://localhost:8000/docs` 成功，而非只在容器内 curl

## 14. 风险与待确认决策

| # | 问题 | 影响 | 建议 |
|---|---|---|---|
| ~~Q1~~ | ~~裸进程客户机是否有 Docker~~ | — | **已关闭**：客户机统一有 Docker（仓库副本可选，新包 `host-skel` 已覆盖裸机），中间件全部容器化，S4 分叉消失 |
| ~~Q2~~ | ~~Windows 无 Docker 时的 Redis 发行~~ | — | **已关闭**：Memurai / redis-windows / EDB 二进制 zip 全部不再需要 |
| Q3 | 装配器随机生成的 `THIS_DB_PASSWORD` / `ADMIN_PASSWORD` 如何交回运维 | 全离线 + 无人值守时，密码只存在于客户机本地文件 | 建议写入 `storage/.first_boot`（0600）并在报告中给出路径；若 B5 无人值守，需配一个可离线取值的编码（如打印 QR 码，项目已有 `qrcode` 依赖） |
| Q4 | 客户机 Docker 矩阵：Engine 版本、是否含 compose V2 插件、Windows 是否用 Docker Desktop、是否需要 arm64 | 决定 B1 要产几套交付包、B6 是否提前 | 建议交付前问卷固定三项：OS+架构 / `docker version` / `docker compose version` |
| Q5 | P2 若落地，代码外置的挂载点如何选 | 现有 compose 已把 `logs`、`storage`（还含 `/app/apps/storage`、`/app/apps/data_opt/storage` 两个额外路径）、`.env`、`docker-compose.yml`、`project_files/${PROJECT_DIR}` 挂到 `/app` 子路径；整仓再挂 `/app` 会形成嵌套 bind mount | 要么依赖「更具体路径后挂载」的覆盖顺序（需在 B8 首次实测），要么只挂代码子目录清单（`apps/` `core/` `globalobjects/` `project_files/` `main.py`），后者清单必须与 `.dockerignore` 保持一致，避免又出现 dev.json 那类"以为在镜像里其实没有"的坑 |
| R1 | 挂载 `docker.sock` 等于把宿主机 root 交给 app 容器 | 首次部署自动化会放大这条既有风险的触达面 | 保持现有约束：仅限内网部署、8000 不暴露公网（`docker-compose.yml` 注释已记录该取舍）；Windows 侧若 sock 不可用自然降级（§6.1 #3） |
| R2 | `.env.example` 与现场渲染规则漂移 | 渲染出的 `.env` 缺项 | S6 渲染后跑一次"必填项非空 + 端口/TZ 格式"校验，以 `.env.example` 的 ❗ 标记为单一事实源 |
| R3 | 容器化后镜像不再带 `.git`（`.dockerignore` 已排除） | Docker 客户当前无法使用 bundle 升级（后端对 docker 模式直接 400） | 这是 P2 要解决的问题；未做 P2 前，om 页保留 tar 单一入口即可，不要在前端误开放 bundle 入口 |

## 15. 代码归属：本仓模块还是独立项目

**结论：客户端装配器留在本仓（`scripts/bootstrap/`）；只有 P1 的服务端另立项目。**

| 组件 | 归属 | 理由 |
|---|---|---|
| `assemble.sh` / `assemble.ps1` / `lib/preflight.sh` | **本仓 `scripts/bootstrap/`** | 必填项清单源自 `.env.example` 的 ❗ 标记（单一事实源）；自检判据复用后端 `_detect_runtime_env()` / `_check_deploy_permissions()`；必须与它要部署的那个 tag 同版本演进 |
| `manifest.in` / `deploy_manifest.json` 契约 | **本仓** | 键名与 om 页 `/deploy/current`、后端 `_deploy_progress` 直接耦合 |
| 准备机产包脚本（`docker buildx` / `docker save`） | **本仓 `scripts/bootstrap/prepare/`** | 产物就是本仓镜像，版本/CI 同构；若拆出去会跟 `Dockerfile` 漂移 |
| systemd unit / 计划任务模板 | **本仓** | 随代码走发布 |
| P1 部署中心服务、激活码管理、多客户配置库 | **独立项目** | 有自己的发布节奏、技术栈与安全边界，不应绑 myaps_api 版本 |

关键点：装配器放同仓，它自己也被现有升级链路带走（改代码 → bundle/tar 升级 → 装配器同步更新），不会出现在客户机上装器版本陈旧的运维面；交付物仍然是一个包，仓库数量与交付复杂度无关。若 P1 不做，就不存在第二个项目。
