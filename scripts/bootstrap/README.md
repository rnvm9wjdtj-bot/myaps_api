# scripts/bootstrap —— 首次部署自举

对应方案：[`docs/spec/First-Deploy-Bootstrap-Spec.md`](../../docs/spec/First-Deploy-Bootstrap-Spec.md)　·　剩余任务与实测清单：[`docs/spec/Bootstrap-Next-Tasks.md`](../../docs/spec/Bootstrap-Next-Tasks.md)

## 边界

- **只负责首次部署（冷启动）**；后续升级仍走 om 运维页，既有链路不改（spec §10）。
- 运行前提：客户机**只需 Docker**（必须带 Compose V2 插件，见下「使用方法·二」），运行时/中间件/依赖全部来自 `inbox/images/*.tar`。**不要求仓库工作副本**——宿主必需文件（`docker-compose.yml`、`.env.example`、建表脚本）由交付包 `inbox/host-skel/` 自带，S1 自动补齐到部署根（现场已有同名文件时不覆盖）。
- 因此**不需要** Python、pip wheel、`.deb`/`.rpm`、便携运行时（这些属于已退出交付路径的裸进程方案，见 skill §7/§8）。
- 当前状态：`assemble.sh`（S0–S10）与 `prepare/build_deliverable.sh`（产包）均已实现并过沙箱/本地验证——但验证用的是**桩 docker**，真 daemon 首跑尚未做（差异清单见交接文档 §3）；**只支持 Linux Docker（host 网络）**，非 Linux 包/daemon 由 S0 `_pf_target_os` 直接拦截（Windows 情形已移除）；om 页的 `first_deploy` 进度上报仍待接（spec §13 B4）。

## 使用方法

两侧分工：**准备机**产一个 tar.gz（唯一需要工具链的环节），**客户机**解包后跑一条命令。

### 快速上手：路 A 四步链路（推荐）

> 准备机执行 1–2，再传包给客户机执行 3–4；`<sha>` 换成已推到 GitHub 并跑完 CI 的提交短 sha（镜像 tag 同它）。

```bash
# 1) 准备机：拉取 myaps-api 镜像（工作区切到同一 ref，包内 scripts/bootstrap/ 才与镜像一致）
cd /path/to/myaps_api
git fetch origin && git checkout <sha> && git status --short
docker pull gitea.chaoge.xyz/chaoge/myaps-api:<sha>

# 2) 准备机：路 A 产包（SKIP_BUILD=1 复用上面拉到的镜像；租户有多份 json 时必须显式给 PROJECT_JSON）
TENANT=ZEST ARCH=x86_64 SKIP_BUILD=1 bash scripts/bootstrap/prepare/build_deliverable.sh <sha>
# 生产配置示例：TENANT=JYHDXS PROJECT_JSON=prod ARCH=x86_64 SKIP_BUILD=1 bash scripts/bootstrap/prepare/build_deliverable.sh <sha>
# 产物：dist/myaps-bootstrap-<sha>-ZEST-x86_64.tar.gz

# 3) 客户机：解包到部署目录（裸机建空目录即可；已有仓库则解到仓库根）
scp dist/myaps-bootstrap-<sha>-ZEST-x86_64.tar.gz root@<客户机IP>:/tmp/   # 在准备机执行：先传包
ssh root@<客户机IP>
mkdir -p /opt/myaps_api
tar -xzf /tmp/myaps-bootstrap-<sha>-ZEST-x86_64.tar.gz -C /opt/myaps_api
vi /opt/myaps_api/inbox/boot.env          # 唯一人工输入：填业务库等 5~8 项

# 4) 客户机：真实装配（可先 --plan 干跑看 S0–S10 计划，再真装配）
/opt/myaps_api/scripts/bootstrap/assemble.sh --plan
/opt/myaps_api/scripts/bootstrap/assemble.sh
```

> 客户机前提：`docker compose version` 可跑通（Compose V2 插件）且为 Linux Docker；参数与限制详见下文「路 A」与「客户机首次部署」。

### 一、准备机产包

app 镜像有两条来源，**优先第一条**：

#### 路 A（推荐）：用 CI 已构建的镜像，准备机只负责打包

`ci.yml` 的 `build-artifacts` 会把镜像推到 Gitea registry，tag 就是 commit 短 sha：

```bash
cd /path/to/myaps_api
git fetch origin && git checkout <sha> && git status --short   # 让包内 scripts/bootstrap/ 也与该 ref 一致
docker pull gitea.chaoge.xyz/chaoge/myaps-api:<sha>
TENANT=ZEST ARCH=x86_64 SKIP_BUILD=1 bash scripts/bootstrap/prepare/build_deliverable.sh <sha>
# 交付生产配置时必须多注一个 PROJECT_JSON（不写而租户又有 dev/prod 两份时 P0 直接中止）：
#   TENANT=JYHDXS PROJECT_JSON=prod ARCH=x86_64 SKIP_BUILD=1 bash scripts/bootstrap/prepare/build_deliverable.sh <sha>
```

实测成本：pull **7 秒**；对比本机从零构建的 2~10 分钟。

为什么优先它，两条理由都不是“省时间”这么轻：

1. **版本真相由流水线盖章**。镜像 label `org.opencontainers.image.revision` 是构建时的完整 40 位 sha，而这个 sha 来自 `actions/checkout`，不可能跟代码不符——下面 ⚠ 那条人工约束在这条路上自动成立。
2. **本地 build 会把工作区里“CI 没有”的东西一起封进镜像并交付给客户**。已经踩过：`.env` 长期不在 `.dockerignore` 里（GitHub checkout 根本没这个文件，所以 CI 永远碰不到），在某开发机本地构建一次，交付包就带着真口令了。

redis / postgres / uptime-kuma 不在 CI 里，仍取准备机本地镜像（本地已有则 P2 跳过 pull）；`tenant.tar.gz` 也**只能**在准备机本地打——`project_files/**/dev.json` 既不入库也不入镜像，流水线看不到它。

#### 路 B：准备机自己 build（CI 未跑 / 要验未提交的改动时）

```bash
cd /path/to/myaps_api
# 0) 先让工作区就是目标 ref（最容易被忽略的一步，下面解释）
git checkout 74f52b6 && git status --short          # 必须是干净的

# 1) 先看编排（只打印命令，不落盘）
TENANT=ZEST ARCH=x86_64 DRY_RUN=1 bash scripts/bootstrap/prepare/build_deliverable.sh 74f52b6
# 2) 真产
TENANT=ZEST ARCH=x86_64        bash scripts/bootstrap/prepare/build_deliverable.sh 74f52b6
```

⚠　**传的 ref 只是个标签，脚本不会 `checkout`**：`docker build` 的内容取自当前工作目录，而 `git_head` 直接记你传的这个值。两者不一致时，交付包与 `deploy_manifest.json` 会“诚实地”记下错误的版本号，而镜像里没 `.git`，**事后无法反查**。宁可省略位置参数（默认取 `HEAD` 短 sha）也别手写一个跟工作区对不上的 ref。走【路 A】时这个风险只残留在 `scripts/bootstrap/` 那一半（包内脚本取自工作区），所以 `git checkout` 那步别省。

产物：`dist/myaps-bootstrap-<ver>-<TENANT>-<ARCH>.tar.gz`，内含 `inbox/`（images/*.tar + tenant.tar.gz + boot.env + manifest.in + host-skel/ 宿主骨架）与同版本的 `scripts/bootstrap/`。`host-skel/` 打的是 `docker-compose.yml`、`.env.example`、`scripts/migrate/staging/{setup_staging_tables.sh,staging_tables.sql}`，各自在 manifest `[files]` 登记真 sha256；产包 P0 会先校验这些源文件存在，缺一个就停。

| 变量 | 默认 | 说明 |
| :--- | :--- | :--- |
| `TENANT` | 必填 | 决定 `tenant.tar.gz` 打 `project_files/<TENANT>/` 哪个目录，并作为 `PROJECT_DIR` 写进包内 boot.env |
| `PROJECT_JSON` | `dev` | 交付哪份租户配置：P0 断言 `project_files/<TENANT>/<它>.json` 存在并报告它的 `env` 段能兜底哪几项，同时作为 `PROJECT_JSON` 写进包内 boot.env（两边不会各说一套）。❗ **默认 dev 对已有生产库的租户是危险的**：CHANGDE/HACYXS/JYHDXS 目录下 dev.json 与 prod.json 并存，而两份的 HOST/PORT/USER 常常是同一台 MySQL（实测 JYHDXS 两份只差账套：dev=`hdtest,dev_mes`、prod=`haida1,hdfc,hdso`），漏写时 S0/S3 全部能过，结果是拿测试账套上线。因此**租户目录下有多份 json 而未显式写这个变量时，P0 直接中止并列出候选**（只有一份 json 时省略才合法）；`PROJECT_JSON=dev` 显式写 dev 依然放行，不拿默认值当错值 |
| `ARCH` | `x86_64` | `x86_64`→`linux/amd64`；`aarch64`→`linux/arm64`（走 `buildx --load`） |
| 位置参数 / `GIT_REF` | `git rev-parse --short HEAD` | **仅作镜像 tag 与 manifest 的 `git_head`，不会 checkout**；构建内容 = 当前工作目录。位置参数优先 |
| `VER` | =`GIT_REF` | 交付包版本号（进 manifest `[package].ver` 与包名） |
| `OUT_DIR` | `<项目根>/dist` | 产出目录；`inbox/` 与最终 tar.gz 都落在它下面 |
| `SKIP_BUILD` | `0` | `1`=不构建，复用本机已有镜像（**【路 A】靠它**；换租户/改 boot.env 时也用它） |
| `WITH_KUMA` | `1` | `0`=不投 uptime-kuma 镜像（省 ~200MB），装配器据此跳过该服务 |
| `DRY_RUN` | `0` | `1`=只打印命令、不写任何文件；但 P0 的租户配置校验是纯只读的，干跑照跑（干跑就是要在动手前看见配置缺口） |
| `APP_IMAGE_REPO` / `REDIS_IMAGE` / `POSTGRES_IMAGE` / `KUMA_IMAGE` | 见脚本头 | **改动必须同步 `docker-compose.yml`**，否则 S0 `_pf_image_names` 直接中止 |
| `DOCKER_BUILD_ARGS` | 空 | 追加给 `docker build` 的参数，用于切换国内源（见下） |

**墙内准备机必读（只关【路 B】）**：`Dockerfile` 的 `USE_ALIYUN_MIRROR` 和 `PIP_EXTRA_ARGS` 默认关（保持官方源行为，CI runner 在海外不需要开），而实测直连 `deb.debian.org` 会大量 `Ign:` 重试直到 `Unable to connect` 退出码 100，`files.pythonhosted.org` 则直接读超时。所以国内机器自己 build 时要显式传：

```bash
TENANT=ZEST ARCH=x86_64 \
DOCKER_BUILD_ARGS='--build-arg USE_ALIYUN_MIRROR=true --build-arg PIP_EXTRA_ARGS=-ihttps://mirrors.aliyun.com/pypi/simple/' \
    bash scripts/bootstrap/prepare/build_deliverable.sh
```

（`PIP_EXTRA_ARGS` 含空格时写成 `-i<url>` 一整串，避开未加引号变量的拆分问题。两个 build-arg 在 builder 与运行阶段都生效；`USE_ALIYUN_MIRROR` 需要在每个阶段各自声明一次 `ARG`，因为 ARG 不跨阶段继承。）

依赖：准备机需要 `docker`、`git`、`tar`、`sha256sum`。客户机不需要 Python/jq/yq/nc/lsof/ss，也不需要 git 与仓库工作副本（裸机只有一个空部署目录 + Docker），但**不是零外部命令**：装配器在宿主侧会用到 `tar`、`sha256sum`、`base64`、`df`、`awk`（Ubuntu Server 均自带）；若客户机是极简/国产化最小镜像，缺 `sha256sum` 或 `base64` 会让 S0 校验与 S6 生成口令直接失败。

### 二、客户机首次部署

客户机的硬前提与宿主文件来源：

- **硬前提：`docker compose version` 能跑通（V2 插件形态）**。独立二进制 `docker-compose`（哪怕版本号是 v2.x）不被识别——`_pf_docker_available` 断言的就是 `docker compose version`；降级到 `docker-compose` 是 spec §12 的待做项，尚未实现。先验：`docker compose version`。
- **只支持 Linux Docker**（`_pf_target_os`）：`manifest [target].host_os` 与 daemon 的 `Server.Os` 都必须为 `linux`，任一不是 linux 时 S0 直接中止——裸机客户机没有仓库工作副本，也就没有“换一份脚本重跑”的第二条路，装错机器只能在这里停（Windows Docker 不支持 host 网络，`network_mode: host` 静默无效，本装配器不再支持）；Docker Desktop 跑 Linux 容器时 `Server.Os` 也是 linux，该情形只能从 daemon 厂商串告警（不阻断，但虚拟化网络下 host 网络同样不等价，8000 端口可达性需实测）。
- 宿主必需文件（`docker-compose.yml`、`.env.example`、`scripts/migrate/staging/`）有两条来源，**优先现场**：
  - 有本仓库工作副本（`git clone` / `git bundle`）时直接用现场的，S0 只读校验、S1 不覆盖；
  - **裸机无仓库**时由交付包 `inbox/host-skel/` 提供：S0 改用骨架里的 compose 做镜像名/挂载预检，S1 按 manifest `[files]` 的 `host-skel/` 登记条目逐个补到部署根（已存在的不覆盖）。**“能不能补”看的是 manifest 登记而不是盘上有没有文件**：包内有骨架但 `[files]` 里没登记时，S0 直接中止而不是只告警——否则会得到一个“跑绿但部署根缺 `docker-compose.yml`”的现场（compose 自挂载与 S8 建表脚本都不在）；
  - 旧包（无 `host-skel/`）仍要求仓库工作副本，否则 S0 的 `_pf_host_files` 直接中止并点名缺哪个文件。

```bash
# 1) 解包到部署目录（裸机建空目录即可；有仓库则解到仓库根）
mkdir -p /opt/myaps_api
tar -xzf myaps-bootstrap-74f52b6-ZEST-x86_64.tar.gz -C /opt/myaps_api

# 2) 填唯一的人工输入：5~8 项
vi /opt/myaps_api/inbox/boot.env          # 值不含特殊字符，普通编辑器即可

# 3) 干跑：打印 S0–S10 计划，不做任何写操作
/opt/myaps_api/scripts/bootstrap/assemble.sh --plan

# 4) 真实装配（S0 不通过即中止，除锁目录外不写任何东西）
/opt/myaps_api/scripts/bootstrap/assemble.sh
```

`boot.env` 的填写要点（完整注释见 `inbox.example/boot.env`）：

- **包身份字段不由现场填**：`PROJECT_DIR`、`PROJECT_JSON` 由产包参数 `TENANT` / `PROJECT_JSON` 在 P5 写进包内 boot.env；`dist/inbox/boot.env` 残留上一轮租户值时 P5 直接 die（换租户先删它）。
- **业务库六项＝两来源任一**：`MYAPS_DB_HOST/PORT/USER/PASSWORD/SET/MAIN_DB` 填了赢，**整行留空**则取租户 `<PROJECT_JSON>.json` 的 `env` 段（S0 已从 `tenant.tar.gz` 抽出该 json，S3 的容器复检会把两个来源合并后实测；抽取件 `storage/.tenant_json.env` 含明文口令，S3 用完自动删）。两边都没给 → S0 中止；两边各自给了不同值 → S6 中止不静默覆盖。CHANGDE 的 json 没有 `env` 段，它的六项必须在这里填全。
- **交付后改配置只改 `.env`**（含改数据库口令）：运行期 `.env` 的非空值优先于租户 json；但重跑 assemble 时 S6 拿 boot.env 跟 `.env` 现值撞车会中止报冲突，按现场实际改掉一边再跑。重跑时 S3 探的是 `.env` 现值（日志会标明取值来源）。
- `APP_PORT` 可填；`MYAPS_DB_PASSWORD` 不接受 `CHANGEME` 一类占位值（留空是合法的，占位值不是）。
- **对外端口只认 `APP_PORT`**（S6 写进 `.env` 时改名为 `PORT`，默认 8000）：租户 json 的 `MYAPS_BASE_URL` 是外部系统的 web 地址，与本服务监听端口无关（运行期不读它），现场不要拿它里面的端口号来回填 `APP_PORT`。
- `MYAPS_MAIN_DB` 必须出现在 `MYAPS_DB_SET` 里，但**校验位置取决于值从哪来**：两项都填在 boot.env → S0 就拦；任一项取自租户 json → S0 只看得见键名，改由 S3 容器探针合并后拦（`MAIN_OUT_OF_SET`）。
- **可选**（留空即用 `.env.example` 默认值）：`TRUNON_SCHEDULER`、`TURNON_BINLOG_LISTENER`、`LOG_LEVEL`、
  `COMPOSE_PROJECT_NAME`、`TIMEZONE`、`UPTIME_KUMA_PORT`。透传前提是该键存在于基线配置，否则告警忽略（避免“写了不生效”）。
- **禁止写**（装配器推导/生成，写了告警并忽略）：`HOST_DEPLOY_DIR`、`HOST_LOG_DIR`、`REDIS_HOST`、`THIS_DB_HOST/PORT`、`POSTGRES_PASSWORD`、`THIS_DB_PASSWORD`。
- **值里不要放空格**（装配器读 boot.env 时会剔掉），`#` 只有前面带空白才算行尾注释起点——所以 `Real#Pass==1` 这类口令能完整透传，但 `Real #1` 会被当成“值 + 注释”而变成 `Real`。
- `ADMIN_PASSWORD` 留空则默认 `111111`（六个 1），明文只落 `storage/.first_boot`（600）。

### 三、产物与验收

装配成功后：

| 产物 | 用途 |
| :--- | :--- |
| `.env`（600，写前有 `.env.bak-<ts>`） | 运行配置，S6 渲染 |
| `storage/.first_boot`（600） | 本轮生成或默认的口令明文，**留存后立即删除** |
| `storage/deploy_manifest.json` | 版本真相：镜像名/image_id/git_head/端口/三项 checks |
| `storage/first_deploy_report.md` | 人类可读报告（含“下一步”清单） |
| `inbox.done-<ts>/` | 装配完自动改名，防重复触发 |
| `storage/s9_app_logs.txt` | 仅 S9 失败时产出，取证用 |

人工验收三步：浏览器打开 `http://<本机IP>:8000/monitor/om.html` → 在 om 页确认“当前镜像”与 `deploy_manifest.json` 一致 → 校对监控表数量与定时任务开关（`TRUNON_SCHEDULER` 默认关闭，验收后再开）。

### 四、失败与重跑

- **幂等**：重跑时镜像已存在则跳过 `docker load`、租户校验和一致则跳过解包、`.env` 渲染结果一致则不写、口令一律沿用不轮换。
- **并发护栏**：`storage/.bootstrap.lock` 是 mkdir 原子锁（进入 S0 前获取）。同时触发第二个装配器直接拒绝；持有者进程已消失则自动接管。异常退出时**保留锁现场**，确认无第二个进程后再 `rm -rf storage/.bootstrap.lock`。
- **重复触发**：`inbox/` 已被改名的情况下运行会报“未找到 inbox/manifest.in”而中止，这是设计如此（一次交付包只装配一次）；确需重跑就把 `inbox.done-<ts>/` 改回 `inbox/`。
- **S9 失败分两类**：日志命中业务库关键字 → 判定“业务库问题”，服务保持运行以便取证；不命中 → 判定“应用异常”。两者都把 `docker logs` 尾部存进 `storage/s9_app_logs.txt`，且不自动 down。
- **S10 om 对账不一致只记 warn**，不阻断部署（版本真相仍以 `deploy_manifest.json` 为准）。
- 生命周期：S0–S6 失败时前面的成果保留，修好输入直接重跑即可。

### 五、无人值守（systemd）

```bash
cp scripts/bootstrap/systemd/myaps-bootstrap.{path,service} /etc/systemd/system/
sed -i 's#/opt/myaps_api#<实际部署目录>#' /etc/systemd/system/myaps-bootstrap.*
systemctl daemon-reload && systemctl enable --now myaps-bootstrap.path
```

`inbox/manifest.in` 一出现即触发装配，全部输出落 `logs/first_boot.log`（`TimeoutStartSec=1800`）。
未装 systemd 也可用现有 crond 兜底跑同一条命令。

> `--unattended` 只是给 systemd/CI 的语义标记：装配器本身全程无交互提示（`set -euo pipefail`，失败即退出），加不加行为一致。

### 六、开发自检（不进交付包）

```bash
bash -n scripts/bootstrap/assemble.sh scripts/bootstrap/lib/preflight.sh scripts/bootstrap/prepare/build_deliverable.sh scripts/bootstrap/selftest/sandbox_selftest.sh
bash scripts/bootstrap/selftest/sandbox_selftest.sh run    # 桩 docker + KB 级镜像包，跑完整 S0–S10
```

可用 mode：`run`、`plan`、`portmismatch`、`authfail`、`badpy`、`omwarn`、`s9db`、`s9app`、`rerun`、`idempotent`、`jsonenv`、`nosource`、`pwkeep`、`pwplaceholder`、`setmismatch`、`baremetal`、`skelunreg`、`osmismatch`（含义见脚本头注释）。后五个校业务库配置的双来源：`jsonenv` 验证 boot.env 留空时真值从租户 json 兜过来（含容器探针真跑合并后的连接参数，以及抽取件 600 + S3 后已删），`nosource` 验证两边都没给时 S0 零副作用中止，`pwkeep` 验证现场手改 `.env` 口令后重跑装配不会被盖掉，`pwplaceholder` 验证“留空合法”没把“占位值非法”一并放宽，`setmismatch` 验证只写在 json 里的主账套错配（`MAIN_DB` 不在 `SET` 内）会被 S3 合并后拦住——这条壳侧确实看不到。另外凡填了 boot.env 的模式都顺带校口令里的 `#` 与 `==` 能原样透传进 `.env`（`_boot_get` 只剥空白引出的行尾注释）。`baremetal` 验证裸机装配：部署根不放任何仓库文件，S0 用骨架 compose 预检并对 host-skel 条目做真实 sha256 校验，S1 补齐 4 个宿主文件后跑完 S0→S10，且补齐件与包内骨架逐字节一致；`run` 反向断言仓库文件在位时 S1 不动用骨架；`skelunreg` 断言包内有骨架但 manifest 漏登记那一项时必须 S0 硬中止（只告警会得到“跑绿但部署根缺 compose”的现场）且零副作用。产物落 `.bs_sandbox/`，不碰宿主。

## S0 自检实现状态

| 断言 | 状态 |
| :--- | :--- |
| `_pf_docker_available` | ✅ CLI + daemon + Compose V2（断言 `docker compose version`；**不识别 standalone `docker-compose`**，缺插件即中止） |
| `_pf_arch_match` | ✅ manifest `[target].arch` / `[image].platform` / **不 load 直接读 tar 内 config** 三路交叉；daemon 与 uname 不等价时报模拟层 |
| `_pf_checksums` | ✅ sha256 双向（漏登记告警、占位值告警、不符中止）；反向检查覆盖 `images/*.tar` 与 `inbox/host-skel/` 下全部骨架文件（未登记告警） |
| `_pf_target_os` | ✅ 只支持 Linux Docker：`manifest [target].host_os` 与 daemon `Server.Os` 任一不是 linux 即中止（未声明/探不到则告警跳过）；daemon 厂商串含 Docker Desktop 时仅告警（Linux 容器模式下 host 网络同样不等价）——沙箱模式 `osmismatch` 守这条 |
| `_pf_host_files` | ✅ 宿主必需文件只读判定：部署根有则用现场，否则要求该项**已登记在 manifest `[files]`（`host-skel/…`）且包内确有其件**（`docker-compose.yml`、`.env.example`（无 `.env` 时）、`scripts/migrate/staging/{setup_staging_tables.sh,staging_tables.sql}`）；包内没这个文件或“有文件但未登记”都中止（文案分两种成因），S1 才落盘 |
| `_pf_image_names` | ✅ compose ↔ manifest 双向，强约束限于 S7 启动集合（裸机时 compose 取自骨架） |
| `_pf_ports` | ✅ 纯 `/proc/net/tcp{,6}` 探测；redis/postgres 在 host 网络下无改端口通道→端口声明与实际绑定不一致即中止；APP_PORT 被占→算好备选写入 `PROPOSED_APP_PORT` 供 S6 |
| `_pf_resources` | ✅ `df -P` + `/proc/meminfo`（磁盘 ≥6GB、可用内存 ≥2GB，均可由 `PF_MIN_DISK_GB` / `PF_MIN_MEM_MB` 覆盖）+ 包体积粗校验 |
| `_pf_mysql_reach` | ✅ 双来源定值（boot.env 填了用 boot.env，留空问租户 json，两边都没给即中止）+ 字符集 + 主账套∈账套列表 + 纯 bash `/dev/tcp` 端口探测（地址来自 json 时跳过探测，交 S3） |
| `pf_mysql_container_probe` | ✅ S3 后调用（认证 + 账套库存在；`.env` 优先取数 + json 只读挂载，容器内合并；实测生效值回吐给 S10 报告） |
| `_pf_permission` | ✅ 部署目录 / 已存 `logs/`、`storage/` / 已存 `.env` 可写 + compose 可读；docker 组成员仅告警（rootless 路径不同） |
| `_pf_om_handoff` | ✅ 按挂载**目标**（非 grep 全文，注释里的 `/app/.env` 不算）查三条 om 依赖挂载 + 写死宿主路径；`om_handoff_probe` 供 S9/S10 进容器跑 challenge→login→current 与镜像名对账 |

> S0 已实现项全部只读，且都不依赖 `jq` / `yq` / `nc` / `telnet` / `lsof` / `ss`（客户机只需 Docker，裸机连 git 都没有，这些一个都没有）。但会用到 coreutils 类命令（`tar`/`sha256sum`/`base64`/`df`/`awk`），见上「依赖」。

## S1–S10 实现状态

| 步 | 状态 | 关键实现点 |
| :--- | :--- | :--- |
| S1 | ✅ | `mkdir -p` 幂等；`HOST_DEPLOY_DIR` 由脚本自身路径推导；无仓库时按 manifest 的 `host-skel/` 条目把宿主文件补到部署根（不覆盖已有文件、拒绝非法键名、未登记不补），随后 compose 路径切回部署根 |
| S2 | ✅ | 固定 Linux host 网络：`HOST_OS=linux`、`OVERRIDES=-f docker-compose.yml`、`REDIS_HOST`/`PG_HOST=localhost`（非 linux 已在 S0 中止） |
| S3 | ✅ | 先读 tar 内 `RepoTags` 判存在再 `docker load`（同 tag 不重导）；平台断言 + 紧接 `pf_mysql_container_probe` 认证级复检 |
| S4 | ✅ | `compose up -d redis postgres` + `_wait_healthy`（无 healthcheck 的服务按 running 放行）；uptime-kuma 按包内镜像有无取舍 |
| S5 | ✅ | 兼容包内带/不带 `project_files/` 顶层目录；`storage/.tenant_checksum` 做幂等；用 app 镜像跑 `compile()` 扫描（不落 `__pycache__`） |
| S6 | ✅ | 先渲染临时件→`cmp -s` 一致则不写；写前 `.env.bak-<ts>`；口令已有非占位值则沿用（绝不轮换）；`MYAPS_DB_*` 六项走双来源：boot.env 填了才写、留空则显式置空交租户 json 兜底、与已有 `.env` 现值冲突则中止（不静默盖掉现场改动）；未逐项列出的键按基线存在性透传，否则告警忽略；回读逐项比对 |
| S7 | ✅ | `compose up -d app`；失败即打印日志尾部并中止，S0–S6 成果保留 |
| S8 | ✅ | 复用 `scripts/migrate/staging/setup_staging_tables.sh -d <db> -c <容器ID>`（不重发一份 SQL）；幂等靠 `CREATE TABLE IF NOT EXISTS` |
| S9 | ✅ | 容器内标准库探 `/monitor/api/health` + `/docs`（不依赖宿主 curl）；超时后存 `storage/s9_app_logs.txt` 并按日志关键字分“业务库问题 / 应用异常” |
| S10 | ✅ | `om_handoff_probe` 真对账（不一致仅记 warn）；写 `storage/deploy_manifest.json` + `first_deploy_report.md`；`inbox/` → `inbox.done-<ts>/` 防重复触发 |

验证方式：`bash scripts/bootstrap/selftest/sandbox_selftest.sh <mode>`（桩 `docker` + KB 级镜像包，不碰宿主，产物落 `.bs_sandbox/`）。
可用 mode：`run`（全链路）、`portmismatch`（S0 拦截端口声明≠绑定，零副作用）、`rerun`（inbox 已改名 → 拒绝重复触发）、
`idempotent`（回绕 inbox → 各项跳过）、`authfail`（S3 认证级复检中止）、`badpy`（S5 语法校验中止）、
`s9db` / `s9app`（S9 两条失败分类）、`omwarn`（S10 对账降级为 warn）、
`baremetal`（裸机无仓库：S1 从 host-skel 补齐宿主文件后跑完 S0→S10）、`skelunreg`（骨架在包内但未登记 manifest → S0 中止）、`osmismatch`（非 Linux daemon：`Server.Os=windows` → S0 中止，本装配器只支持 Linux Docker）。

## 目录

| 路径 | 说明 |
| :--- | :--- |
| `assemble.sh` | Linux Docker 装配器（状态机 S0–S10） |
| `lib/preflight.sh` | S0 自检断言集 + 解析助手（compose/manifest/boot.env）、TCP 探测、容器级复检 |
| `inbox.example/` | 交付包契约样例：`manifest.in`、`boot.env` |
| `selftest/sandbox_selftest.sh` | S0–S10 隔离沙箱自检（桩 docker，不碰宿主；不进交付包） |
| `systemd/` | Linux 无人值守触发单元（spec §9） |
| `prepare/build_deliverable.sh` | 中心准备机产包（唯一需要外网的一环，spec §4.3）：`TENANT=ZEST ARCH=x86_64 ./build_deliverable.sh [git-ref]`，可用 `DRY_RUN=1` 只看命令 |

## 客户机上的 inbox 布局

解包到 `/opt/myaps_api/inbox/`（约定路径，可改），装配器据此取资源：

```
inbox/
├── images/    app / redis / postgres / uptime-kuma 四个 tar
├── host-skel/ 宿主骨架：docker-compose.yml / .env.example / scripts/migrate/staging/（裸机时 S1 补齐）
├── tenant.tar.gz   project_files/<TENANT>/
├── boot.env        人工输入（5~8 项）
└── manifest.in     版本、sha256、目标架构（含 host-skel 条目）
```

## 不打进镜像

本目录只在宿主/客户机文件系统上使用，已在 `.dockerignore` 中排除（容器内不需要装配器）。
`prepare/` 的产物写入 `dist/`，属生成物，已加入 `.gitignore`。
