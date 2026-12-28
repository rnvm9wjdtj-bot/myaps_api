# bootstrap 剩余任务交接（截至 2026-12-27）

> 读者：换到新环境继续做这件事的人/Agent。
> 契约文档是 [`First-Deploy-Bootstrap-Spec.md`](./First-Deploy-Bootstrap-Spec.md)（下称 spec），本文只写**接下来做什么、怎么判定做完**，不重复契约定义。
> 操作手册见 [`scripts/bootstrap/README.md`](../../scripts/bootstrap/README.md)。
> 范围：**只验 x86_64**，arm64 相关一律不在本批任务内（见 §7）。

---

## 0. 接手第一步：确认代码到位（重要）

约定：Agent 不擅自 commit。截至本文写下之时，bootstrap 的全部改动**已进 git index（暂存）但未 commit**：

```
M  .dockerignore                     # 排除 scripts/bootstrap/ 不进镜像
M  .gitignore                        # 追加 /inbox.done-*/ /.bs_sandbox/ /dist/
A  scripts/bootstrap/…（全部新文件）
AM docs/spec/First-Deploy-Bootstrap-Spec.md   # ← 暂存后又改过
AM scripts/bootstrap/README.md                # ← 暂存后又改过（使用方法章节是后加的）
?? docs/spec/Bootstrap-Next-Tasks.md          # ← 本文，尚未暂存
```

⚠　**换环境前必看**：`AM` 意味着 index 里的是**旧版本**（README 没有「使用方法」章节、spec 的 §13 还是旧进度表）。如果靠 `git stash` / `git commit` 同步，会丢这批后续修改；新环境若靠拷贝工作区文件则无此问题。请确保把**工作区当前内容**带走，并补 `git add`（本文 + 两个 `AM` 文件）。

预期涉及的文件清单（共 13 个）：

```
.dockerignore  .gitignore
docs/spec/First-Deploy-Bootstrap-Spec.md
docs/spec/Bootstrap-Next-Tasks.md
scripts/bootstrap/README.md
scripts/bootstrap/assemble.sh
scripts/bootstrap/assemble.ps1             # 仍是桩，故意保留
scripts/bootstrap/inbox.example/boot.env
scripts/bootstrap/inbox.example/manifest.in
scripts/bootstrap/lib/preflight.sh
scripts/bootstrap/prepare/build_deliverable.sh
scripts/bootstrap/selftest/sandbox_selftest.sh
scripts/bootstrap/systemd/myaps-bootstrap.path
scripts/bootstrap/systemd/myaps-bootstrap.service
```

### 0.1 ⚠ 租配文件不在仓库里（必须手工带走）

`.gitignore` 有意排除租户配置（第 92–94 行）：`project_files/**/dev.json`、`project_files/**/prod.json`、`project_files/**/remind.py`。以 ZEST 为例，git 里**只有 `client.py`**：

| 文件 | 在仓库？ | 缺失后果 |
| :--- | :--- | :--- |
| `project_files/<TENANT>/client.py` | ✅ | — |
| `project_files/<TENANT>/<PROJECT_JSON>.json`（如 `dev.json`） | ❌ 被忽略 | 产出的 `tenant.tar.gz` 里没有它 → S5 解包后缺租户配置，app 启动失败或行为错；compose 又是把宿主 `project_files/${PROJECT_DIR}` 直挂进容器的，没有镜像内置兜底 |
| `project_files/<TENANT>/remind.py` | ❌ 被忽略 | 告警配置缺失（S5 的 `compileall` 也扫不到东西，校验形同虚设） |

→ 新环境靠 `git clone` **拿不到这两份文件**：要么 `scp` 过来，要么选一个你确定能拿到完整租户目录的租户做实测。
→ **不要为了交接把 `dev.json` 移出 gitignore 入库**：那是项目既有纪律（可能含客户连接信息），改用手工同步。

### 0.2 基线自检

到新环境后先跑一次自检，证明代码完整且逻辑未变（**这条命令是本文所有后续结论的基线**）：

```bash
cd <项目根>
bash -n scripts/bootstrap/assemble.sh scripts/bootstrap/lib/preflight.sh \
        scripts/bootstrap/prepare/build_deliverable.sh scripts/bootstrap/selftest/sandbox_selftest.sh
bash scripts/bootstrap/selftest/sandbox_selftest.sh run     # 期望末尾 assemble rc=0
```

沙箱首行还会打印 `容器名解析: myaps_api ✓`（解析层回归，见 §3 的由来）。跑完产物在 `.bs_sandbox/`，可直接 `rm -rf`（KB～MB 级，无删除风险）。

---

## 1. 现状一句话

| 期 | 内容 | 状态 |
| :--- | :--- | :--- |
| B1 | `prepare/build_deliverable.sh` 产包 | 代码完成。**x86_64 真产包未跑过**（只用 KB 级假镜像跑通了 P0–P6 与 S0 对接） |
| B2/B3 | `assemble.sh` S0–S10 | 代码完成。**只在桩 docker 下跑绿**，真 daemon 一次没跑 |
| B4 | om 页 `first_deploy` 识别 + 进度上报 | **未写代码**（`grep -rn "first_deploy\|_BOOTSTRAP_STEPS" static/monitor/ apps/` 零命中）。镜像排除项已完成 |
| B5 | systemd path/timer 实机安装 | 单元文件已提供，**未装过** |
| T2 | 沙箱桩保真度 | 存在 11 处"桩比现实宽松"，见 §3 |

一句话结论：**主体实施完成，但"能用"这件事目前只有桩级证据。** 优先级严格是 T1 > T2 > T3 > T4 > T5。

---

## 2. T1：真机首跑（最高优先）

目的不是"部署成功"，而是**把桩掩护掉的分支第一次真跑**。允许失败，失败信息比成功更有价值。

### 2.1 环境清单

准备机（需外网与工具链；**本开发机实测可行**，结论见 §2.2.1）：

- docker（含 compose v2 插件）、git、tar、sha256sum；磁盘余量 ≥ 15GB（真 app 镜像 + 4 个 tar + 交付包会到 GB 级）。
- 本机已能 `docker build` 本仓 `Dockerfile`（若近期改过 `requirements.txt`，先确认镜像能构建）。

目标机（模拟客户机）：

- 干净 Ubuntu 22.04 或 24.04，**只装 Docker**（新包已自带 `inbox/host-skel/`，不需要 git 与仓库工作副本；旧包才需要）。刻意不要装 `jq` / `yq` / `nc` / `lsof` / `ss` / `curl`——装配器全都不依赖，装了会掩盖真实故障面。
- 但“只装 Docker”**不等于零外部命令**：装配器在宿主侧实际会调 `tar`、`sha256sum`、`base64`、`df`、`awk`、`dd`。真机首跑前先确认：`command -v tar sha256sum base64 df awk`。若客户机是极简/国产化最小镜像，缺 `sha256sum` 会让 S0 `_pf_checksums` 失败、缺 `base64` 会让 S6 `_gen_secret` 失败（这两处都不在沙箱里验证过，见 §3 第 11 条）。
- 仓库工作副本（`git clone` 或离线 `git bundle`）**不再是硬前提**：新包 `inbox/host-skel/` 自带 `docker-compose.yml`、`.env.example`、`scripts/migrate/staging/`，S1 自动补齐到部署根（裸机可直装）；有仓库副本时现场文件优先、骨架不覆盖。旧包（无 `host-skel/`）仍必须准备仓库副本，否则 S0 的 `_pf_host_files` 中止。
- **硬前提：`docker compose version` 能跑通（V2 插件形态）**。独立二进制 `docker-compose`（哪怕版本号是 v2.x）**不被接受**：`_pf_docker_available` 断言的就是 `docker compose version`，缺它 S0 直接中止。降级到 `docker-compose` 是 spec §12 的待做项，尚未实现。开工前先验：`docker compose version`。
- 一个**真实可达的业务 MySQL**：需要真实账号、真实账套库（至少 2 个，如 `a01,a02`）、字符集 utf8mb4。S0 的 `_pf_mysql_reach` 与 S3 的 `pf_mysql_container_probe` 是两种强度（端口级 vs 认证级），必须真库才能触发。
- 已知占用情况：`docker ps` / `docker compose ls` 先看 6379、5432、8000、3001 有没有被别的服务占——这是最可能第一次中止的点（`_pf_ports` 的"声明≠绑定"分支）。

### 2.2 产真包

app 镜像有两条来源，**优先 A**（详见 README「一、准备机产包」）：

#### 路 A：拉 CI 已构建的镜像 + `SKIP_BUILD=1`（默认选这条）

```bash
cd <项目根>
git fetch origin && git checkout <git-ref> && git status --short
docker pull gitea.chaoge.xyz/chaoge/myaps-api:<git-ref>
docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' \
    gitea.chaoge.xyz/chaoge/myaps-api:<git-ref>        # 必须是完整 40 位 sha，且前缀 == <git-ref>

TENANT=<真实租户> ARCH=x86_64 SKIP_BUILD=1 \
    bash scripts/bootstrap/prepare/build_deliverable.sh <git-ref>
```

为什么默认走这条（都不是“省时间”这么轻）：

- **版本真相由流水线盖章**。label `org.opencontainers.image.revision` 是 `actions/checkout` 时的完整 commit，不可能跟代码不符；下面那条“只能在产包前守、产完再也发现不了”的人工约束在这条路上自动成立。
- **本地 build 会把“CI 工作区里没有”的东西封进交付包**。已实际踩过：`.env` 长期不在 `.dockerignore` 里，而 GitHub checkout 本身就没这个文件——所以 CI 产包永远不会中雷，开发机本地 build 一次就把真口令交给客户了（同类还包括各类 IDE 目录与 `__pycache__`）。
- 实测成本：pull **7 秒** vs 本机从零构建 2~10 分钟。
- 仍然只能在准备机本地做的事：`tenant.tar.gz`（`dev.json` 不入库不入镜像，流水线看不到）与 redis/postgres/uptime-kuma 三个公共镜像（不在 CI 里）。

##### 路 A′：retag 上一个 CI 镜像（不等流水线的例外通道）

当新提交改的文件**全部落在 `.dockerignore` 的排除范围内**（典型：`scripts/bootstrap/**`、`docs/**`、`.github/**`），镜像内容与上一个 CI 镜像逐字节相同，就没必要等 CI 跑完：

```bash
NEW=$(git rev-parse --short HEAD)          # 前提：工作区已提交且干净
docker tag gitea.chaoge.xyz/chaoge/myaps-api:<旧ref> gitea.chaoge.xyz/chaoge/myaps-api:$NEW
TENANT=<真实租户> ARCH=x86_64 SKIP_BUILD=1 bash scripts/bootstrap/prepare/build_deliverable.sh $NEW
```

两个必须做的动作，缺一就退化成“骗人的 git_head”：

1. **先证明改动真的进不了镜像**，不能靠肉眼判断：`docker run --rm --entrypoint sh <旧镜像> -c 'ls -d /app/<改动路径>'` 要报不存在（实例：`e58be0d` 改 `scripts/bootstrap/prepare/build_deliverable.sh` 与 `docs/`，两者均 OUT）。
2. **接受并记录 label 与 tag 不一致**：retag 不重写镜像内容，所以 `org.opencontainers.image.revision` 仍是**旧** commit。上面那条“前缀 == `<git-ref>`”判据在路 A′ 下**故意不成立**，别把它当失败；真正的等价证据是镜像 config 摘要没变（包内 `images/*.tar` 的 `index.json` digest 与旧镜像 `Id` 相同），以及包内 `scripts/bootstrap/` 与 `$NEW` 的工作区一致（`tar -xzf … -O` 回读比对）。

反过来，只要改动里有**任何一个进镜像的文件**（应用代码、`requirements.txt`、`static/`、被 `COPY` 的配置），retag 就是错的，必须等 CI 产出新 ref 再产包（教训实例见 §2.2.1 里复用 `b29af42` 等于交付旧前端）。

#### 路 B：准备机自己 build（CI 未跑 / 要验未提交的改动）

```bash
cd <项目根>
# 0) 让工作区 == 目标 ref（脚本不会替你 checkout）
git checkout <git-ref> && git status --short      # 必须是干净的

TENANT=<真实租户，如 ZEST> ARCH=x86_64 DRY_RUN=1 bash scripts/bootstrap/prepare/build_deliverable.sh <git-ref>   # 先看
TENANT=<真实租户>        ARCH=x86_64        bash scripts/bootstrap/prepare/build_deliverable.sh <git-ref>
```

判据（全在脚本日志里）：

- **先校 `git rev-parse --short HEAD` 等于你传的 ref，且工作区干净**。`build_deliverable.sh` 只把 ref 当标签用（镜像 tag + manifest `[package].git_head`），`step_build_image` 里的 `docker build .` 取的是**当前工作目录**，不会 checkout；【路 A】下 `SKIP_BUILD=1` 只躲开了镜像那一半，包内 `scripts/bootstrap/` 仍取自工作区，所以 `git checkout` 那步两条路都不能省。两者不符 → `deploy_manifest.json` 的 `git_head` 就是骗人的，而镜像内没有 `.git`（`.dockerignore` 已排除），**事后无法反查**。这条只能在产包前守，产完就再也发现不了。
- 先看租户目录内容完整：`ls project_files/<TENANT>/` 必须有 `<PROJECT_JSON>.json`（boot.env 里 `PROJECT_JSON` 指向它）与 `remind.py`。缺了它**P4 依然能打出一个“看起来正常”的 `tenant.tar.gz`**（打包命令不报错），到客户机 S5/S7 才暴露——这是最坑人的失败形态（成因见 §0.1）。
- `P3` 每个 tar 的 `_tarname` 与 manifest `[files]` 键一一对应（形如 `images/myaps-api-<ref>.tar=sha256:...`）。
- `P5 校验和样例：images/xxx.tar=sha256:<真值>`——若显示"未写出（images/ 为空？）"说明 P3 没产成。
- 产出 `dist/myaps-bootstrap-<ver>-<TENANT>-x86_64.tar.gz`。

📌 **DRY_RUN 的打印不能用来判断离线可行性**：`step_pull_deps` 里“本地已有则跳过”的条件带 `[ "${DRY_RUN}" != "1" ]`，所以演练时无条件列出 `docker pull redis:7-alpine`；真跑时若本地已有，会打印 `P2 redis:7-alpine 已在本地，跳过 pull`。别把演练输出当成“这次会失败”。

#### 2.2.1 本开发机的实测结论（2026-12-27，下次别再重新探一遍）

结论：**可以从零真产包**（有 registry mirror，P1 构建可成）；但本机**不能当客户机做装配实测**（缺 compose V2 插件）。

| 探测项 | 结果 |
| :--- | :--- |
| `uname -m` / daemon `Architecture` | 均 `x86_64` → 产 amd64 无交叉问题 |
| 外网 | ✅ 但**只能走国内镜像**。`deb.debian.org`/`files.pythonhosted.org` 名义上 443 可达（宿主 `/dev/tcp` 探活通过），实际 apt 拉包会 151 次 `Ign:` 重试后 `Unable to connect ... 退出码 100`，pip 则 `Read timed out`。Docker Hub 走 daemon 配置的 registry mirror `https://docker.1panel.live/`，pull 正常。⚠️ **别用 `docker manifest inspect` 判能否联网**——它不走 mirror，超时不等于拉不下来 |
| 构建可行姿势 | ✅ 已验证：`DOCKER_BUILD_ARGS='--build-arg USE_ALIYUN_MIRROR=true --build-arg PIP_EXTRA_ARGS=-ihttps://mirrors.aliyun.com/pypi/simple/'`。aliyun apt 装 55 个包只用 55s（官方源 25min 未完成），aliyun PyPI 可用。不开关时 P1 在墙内必定失败 |
| 可用内存 | ✅ 实测约 1.6~1.8GB available（不是早期记的 0.8GB），pip install 已真跑过一轮未 OOM |
| 磁盘 | ✅ 约 21GB 可用（包约 1.2GB） |
| `docker compose` V2 插件 | ❌ 未装（只有 standalone `/usr/local/bin/docker-compose`）→ 按 §2.1 的硬前提，**本机跑 `assemble.sh` 会在 S0 中止** |
| 本地镜像 | ✅ app `gitea.chaoge.xyz/chaoge/myaps-api:183118b`（833MB）、`:b29af42`（757MB，即 `origin/master`）、`redis:7-alpine`、`postgres:16-alpine`、`python:3.12-slim`、`uptime-kuma:1.23.13`，均 `linux/amd64` |

**已知的本机产包坑（真跑一次才暴露）**：仓库根下的 `volumes/postgres/` 是 postgres initdb 后的 `drwx------ uid=70`，而 **docker build 的 context 由 CLI 客户端进程（当前普通用户）打包**，`.dockerignore` 若没排除 `volumes/`，`docker build` 会在 `checking context` 阶段直接 `can't stat '/data/opt/myaps_api/volumes/postgres'` 失败。这跟 rootless 无关（本机 `Docker Root Dir=/var/lib/docker`）。已修：`.dockerignore` 现排除 `volumes/`、`dist/`、`/pkg/`、`storage/dead_letter/`、`storage/event_buffer/`。**以后新增宿主侧运行期目录都要同步登记 `.dockerignore`**，否则准备机换个租户/换台机器就产不出包。

产包命令（本机已验证可用，不 SKIP_BUILD）：

```bash
TENANT=ZEST ARCH=x86_64 OUT_DIR=<项目根> \
DOCKER_BUILD_ARGS='--build-arg USE_ALIYUN_MIRROR=true --build-arg PIP_EXTRA_ARGS=-ihttps://mirrors.aliyun.com/pypi/simple/' \
    bash scripts/bootstrap/prepare/build_deliverable.sh <git-ref>
```

- `SKIP_BUILD=1 WITH_KUMA=0` 那条降级路径仍然合法（换租户/改 boot.env 时复用镜像，秒级出包），但**它只会产出 `b29af42` 那个旧镜像**——`git diff b29af42 HEAD` 里有 `static/lib/i18n/*.js`、`static/monitor/history-logs.html` 这类进镜像的文件，要测最新代码就必须真构建。
- `WITH_KUMA=0` 合法：compose 里 `app` 的 `depends_on` 只有 `redis postgres`，所以 S0 `_pf_image_names` 对集合外的 uptime-kuma 只告警，S4 按 manifest 有无决定起不起。
- 真正的装配（T1）必须在**装了 compose V2 插件**的目标机/客户机上进行，本机只能负责产包与取证。

⚠️ **不要在这台机器上生成你删不掉的东西**：文件工具无法删除 >10MiB 的文件，`dist/` 下的真包是 GB 级，一旦产错只能人工清理。产完请立刻记录 tar 的完整路径。

### 2.3 装配

```bash
tar -xzf myaps-bootstrap-<ver>-<TENANT>-x86_64.tar.gz -C /opt/myaps_api
vi /opt/myaps_api/inbox/boot.env                          # 业务库六项可整行留空（走租户 json），见 README
/opt/myaps_api/scripts/bootstrap/assemble.sh --plan       # 干跑，确认计划无异常再进下一步
/opt/myaps_api/scripts/bootstrap/assemble.sh              # 真实装配，守看全程输出
```

逐步的真实判据（桩里全部被跳过，这里是第一次真验）：

| 步 | 第一次真跑什么 | 看到什么算过 | 失败要留什么 |
| :--- | :--- | :--- | :--- |
| S0 | `/proc/net/tcp` 真端口、真 sha256、真 tar 内 platform | 全 ✓；端口被占时**明确中止且零副作用** | 完整 stdout；`inbox/` 未被改名 |
| S3 | `docker load` 真镜像 + 镜像内 python 连真 MySQL | `Loaded image:` 后接认证级 `OK host:port accounts=… main=…`（这行就是两个来源合并后的生效值） | MySQL 报错原文（认证失败/库不存在/超时是三种类） |
| S4 | 真 healthcheck：redis `ping`、postgres `pg_isready`；postgres **首次 initdb** | `redis healthy`、`postgres healthy` | `docker compose logs postgres`；**特别注意** `THIS_DB_PASSWORD` 只在首次 initdb 生效，若 initdb 失败过又改了值，数据卷里的口令不可补救 |
| S5 | 镜像内 `compile()` 扫租户脚本 | 无语法错、`.tenant_checksum` 落盘 | 出错文件名与行 |
| S6 | 真写 `.env` | `.env` 600、有 `.env.bak-<ts>`、口令已生成 | 不要贴出明文口令，只贴键名 |
| S7 | `compose up -d app` 真起容器 | 容器起来且没 restart-loop | `docker logs` 尾部（装配器失败时已自动打印） |
| S8 | 真跑 `scripts/migrate/staging/setup_staging_tables.sh` | 建表数与 `staging_tables.sql` 里 `CREATE TABLE` 条数一致 | 该脚本的原始输出（它自己会打印库名与表名） |
| S9 | 容器内标准库打 `/monitor/api/health` + `/docs` | `S9 health 200` | `storage/s9_app_logs.txt`（装配器已存） |
| S10 | om `challenge → login(HMAC) → /deploy/current` 真链路 | `checks.om_handoff=pass`；`deploy_manifest.json` 里 image 与 `.env` 的 `DOCKER_IMAGE` 一致 | 若 `warn`，贴 `PROBE_FAIL` 后面的原因（`401` / `URLError` / 镜像名不等是三类） |

业务库双来源（§5）在真机上还要各拿一次证据。沙箱已经把合并链路真跑了（`jsonenv`/`pwkeep`/`setmismatch` 三个模式会按 docker 参数真翻译、用 stubpy 的 aiomysql 桩真跑探针里的 python），但**仍未覆盖真镜像/真 MySQL**：

- boot.env 填全（如 CHANGDE）：S0 直接做端口探测，S3 报 `OK` 的 host 应等于 boot.env 的值。
- boot.env 留空（如 JYHDXS 交付 dev.json）：S0 应只出 warn 不出 fail，S6 应逐项打“已置空”，`.env` 里该六行为空，而 S3 的 `OK` 行与 S10 报告的业务库行**必须有值**（来自租户 json）。报告空了就是合并链断了。
- 两项都只给在 json 里时，S0 报不出“账套配置自洽”（它拿不到值），必须看到 S3 的取值来源行与 `OK … main=` 行；真机上故意把 `MYAPS_MAIN_DB` 改到账套集外跑一次，应停在 S3 而不是起完容器才发现。
- 真机跑完记得 `ls storage/.tenant_json.env` 应该是“没有这个文件”（S3 已清）；残留说明装配器中途异常退出过，里面的明文口令要当泄露处理。

### 2.4 收尾

```bash
cat /opt/myaps_api/storage/deploy_manifest.json           # 三真相：镜像名/image_id/git_head
cat /opt/myaps_api/storage/first_deploy_report.md
ls -d /opt/myaps_api/inbox.done-*                          # 已改名=不可重复触发
# 口令取完即删：
cat /opt/myaps_api/storage/.first_boot && rm -f /opt/myaps_api/storage/.first_boot
```

结果请写进本文 §9 的「实测记录」表，**不要只写"成功"**——失败分支的原文才是下批任务的输入。

---

## 3. T2：沙箱桩的不忠实点（决定"绿"的可信度）

沙箱的桩 `docker` 比现实宽松，以下逐条**要么改桩收紧、要么在真机覆盖**。第 1 条已经造成过一次真实 bug。

1. **`inspect` 不看容器是否存在**，任何名字一律返回 `running`/`healthy`/`true`。
   → 后果：`_wait_healthy`、`om_handoff_probe` 的容器存在性判定从未被测。已发现的真实 bug：`_container_name()` 用 `grep -m1 container_name docker-compose.yml`，命中的是 redis 的 `myaps_redis`（app 的在第 76 行），于是 S10 一直在探错容器，桩恒真把它掩护住了。已修成按服务块取（新增 `_compose_svc_value`）并加了回归断言。
   → 待办：让桩只对 `CSTATE` 里登记过的服务名返回 running，其余 `exit 1`（模拟 "No such object"）。
2. **`compose up` 基本不失败**（除非 `BS_DOWN=<svc>`），也不产生真容器；`compose ps -q` 回吐自造 ID。
   → 待办：桩应能模拟"镜像不在本地 → 尝试联网拉取 → 离线失败"这一**最真实的客户故障形态**（对应验收断言 2）。
3. **`compose logs` 返回假文本**（或 `BS_LOG` 文件），关键字分类逻辑只按预设字符串命中。
4. **`docker exec psql/createdb` 一律成功**，且不校验口令、不解析 SQL、表名清单写死。
   → S8 的真实结果（权限、库名、SQL 语法、`-tAc` 输出格式）**完全未验证**，这是 S8 最大的未知。
5. **`docker exec python` 探针按 heredoc 内容分派**，只认两条；真实返回体的 JSON 结构没有模拟（S10 对账靠解析 `mode=docker` 之类的行，真机是 JSON）。
   → 待办：桩改成吐真 JSON，验证探针里的解析代码。
6. **`docker run --entrypoint` 的 MySQL 探针**：`authfail` 依旧是把 stdout 糊成失败；但 `jsonenv` / `pwkeep` 模式下桩已改为**真翻译 docker 参数**（`--env-file` / `--env` / `-v` 映射到宿主抽取件）并用 `bin/stubpy/aiomysql.py` 桩掉驱动真跑探针里的 python——所以 `.env 非空值 > 租户 json` 的合并语义、`NO_HOST`/`NO_PASSWORD`/`DB_MISSING` 三条失败分类都是实测的（库清单由 `BS_FAKE_DBS` 声明，不是恒过）。
   → 仍未覆盖：超时、字符集不符、真实认证报错原文；且除这两个模式外其余模式仍是直接返回 `OK ... accounts=a01,a02`（无 `main=` 字段，顺带测到了缺字段时的兼容分支）。
7. **S5 的 `compileall` 用宿主 `python3` 代替镜像内 python**，版本可能与镜像不一致 → 租户脚本的语法校验结果不可信。
8. **`docker image inspect` 的 `{{.Id}}` 写死**假 sha256，`deploy_manifest.json` 里的 `image_id` 从未验证过真值格式（128 位 hex）。
9. **端口可被 `PF_REDIS_BIND` / `PF_PG_BIND` 覆盖**（沙箱必需），真机上必须走默认 6379/5432，此时"boot.env 声明端口 ≠ 容器实际绑定"才第一次有机会触发（`portmismatch` 模式只测了 S0 判定，没测真绑定）。
10. **`docker info` 恒返回 `Server.Os=linux` / `Architecture=x86_64`**，S2 的分支与 Windows override 路径在沙箱里不可达（与 §7 的 B6 后置一致，暂不处理）。
11. **沙箱跑在完整开发机上，所以宿主侧的 `tar` / `sha256sum` / `base64` / `df` / `awk` / `dd` 仍是被依赖的**——它们的存在性从未在纯净系统上验证过。→ 待办：真机首跑前按 §2.1 的命令先校一遍（S0 本身不会告诉你“缺 sha256sum”，而是在 `_pf_checksums` 里报一个看起来像摘要不符的错）。

> 改桩纪律：任何新桩分支都必须**只用 KB 级数据**，别在仓库里留下删不掉的大文件。

---

## 4. T3：B4 —— om 页识别"未经首次部署"（唯一还欠的 P0 代码）

目标验收用例（spec §13 B4）：**未首次部署的机器，打开 om 页有明确提示**，而不是一个静默可用的页面。

### 4.1 后端落点

文件：`apps/common/monitor/routers.py`

- 在 `deploy_current()`（约 L3267）的返回 `data` 里增加一段 `bootstrap` 信息。数据源：`BASE_DIR / "storage" / "deploy_manifest.json"`
  （容器内路径 `/app/storage` **已由 compose 挂载**，见 `docker-compose.yml` 的 app volumes，因此无需新增挂载）。
- 判定：
  - 文件不存在 → `bootstrap: {"first_deploy_via_assembler": false}`，并给出 `reason`（区分「从未装配」与「装配器版本过旧未写 manifest」——后者看 `storage/.bootstrap.lock` 或 `.first_boot` 是否存在）。
  - 存在 → 解析出 `tenant`、`image`、`git_head`、`deployed_at`、`bootstrap_ver` 直接回给前端（Pydantic 不强约束，缺键给 `null`）。
- **纪律**：解析失败绝不能 500。这个接口是 om 页主链路，读不到就退化成 `first_deploy_via_assembler: false` + 一句 `error`。用 `try/except Exception` 包住，内部 `logger.fail` 一次即可，不要重复记录。
- 若要新增路径参数路由，必须接 `_reject_if_invalid_business_key`（见 AGENTS.md）；本任务预计不涉及。

### 4.2 进度上报（`_BOOTSTRAP_STEPS`）

当前**装配器完全不写进度文件**（`grep -n "progress" scripts/bootstrap/assemble.sh` 零命中），所以这是一条需要双边约定新契约的活：

1. 装配器侧：`assemble.sh` 每步开始/结束时把状态追加写 `storage/.bootstrap_progress`（建议 `key=value` 行式：`step=S4`、`state=running|done|failed`、`ts=`、`msg=`）。写入必须 `umask 077`，且**失败不阻断装配**（照 S10 写报告的写法：`|| { log "S? 告警：写进度失败（不影响部署）"; }`）。
2. 后端侧：读该文件，返回 `steps: [{step,state,ts,msg}]`，缺文件返回空数组。
3. 前端侧：`static/monitor/om.html` 的 `loadDeployInfo()`（约 L1019）消费，未首次部署时提示"请投递 bootstrap 交付包并执行 `scripts/bootstrap/assemble.sh`"，装配进行中时展示步骤进度。

> 决策点（做之前先定，别中途改）：进度文件用**行式 key=value** 还是 JSON。建议行式——装配器侧已有纯 bash 写 JSON 的负担（`deploy_manifest.json` 是唯一一处），再加一份会让 S10 的转义风险翻倍；且行式在"装配中途被 kill"时仍可读。

### 4.3 安全边界（别顺手做）

- **不要**在 om 页新增"远程触发首次部署"的入口。首次部署是宿主侧行为（systemd path / ssh），前端只做展示。
- om 页的 `permission_ok` 语义不要改动，它服务的是既有升级链路。

---

## 5. T4：B5 —— systemd 无人值守实机安装

```bash
cp scripts/bootstrap/systemd/myaps-bootstrap.{path,service} /etc/systemd/system/
sed -i 's#/opt/myaps_api#<实际部署目录>#' /etc/systemd/system/myaps-bootstrap.*
systemctl daemon-reload && systemctl enable --now myaps-bootstrap.path
journalctl -u myaps-bootstrap.service -f
```

判据与注意：

- 只 `scp` 交付包（解包出 `inbox/manifest.in`），**不手工执行任何命令**，服务应在 `TimeoutStartSec=1800` 内自动可用（spec B5 验收）。
- 输出落 `logs/first_boot.log`（unit 里是 `append:`，确认目录已存在，否则 `StandardOutput=append:` 会静默丢弃）。
- 与客户机已有的 `myaps_app.service`（若用 systemd 托管 app 容器）互斥：unit 注释已写明处理方式——装配成功写 `deploy_manifest.json` 后再由运维 enable `myaps_app.service`。**实测时要确认没有两个 unit 抢 `compose up`**（会撞 `.bootstrap.lock` 之外还撞端口）。
- 失败重试：需要"每 10 分钟重试直到成功"就另建 `.timer` 指向 `myaps-bootstrap.service`（本批只提供文件，未包含 timer，按需补）。
- 未装 systemd 的机器：用现有 crond 跑同一条 `assemble.sh --unattended`。

> `--unattended` 只是语义标记，装配器本身全程无交互提示（`set -euo pipefail`，失败即退出）。别指望它有什么额外行为，也别为了"配得上这个名字"去加交互。

---

## 6. T5：三条只能在真机过的验收断言

spec §13「关键验收断言」中 1、4 已由沙箱 `idempotent` / `portmismatch` 覆盖，剩下三条：

2. **拔网线**：`assemble.sh` 全程零外部网络。重点看 compose 会不会试图联网拉镜像（镜像名与 manifest 不一致时它**会** pull，这正是要抓的故障）。取证：`docker events` 或 S0 的 `✓` 序列里没有任何 pull 尝试。
3. **om 升级闭环（G4）**：首次部署完成后，立刻在 om 页用镜像 tar 执行一次升级并成功回到 healthy。这条同时验证 S10 的挂载前提检查（`/app/.env`、`/app/docker-compose.yml`、`/var/run/docker.sock` 三条按**挂载目标**判定）是否真的成立。
5. （若将来做 B6 才有）Windows 侧浏览器能打 `http://<ip>:8000/docs`，不止 `compose ps` 为 Up。

补充人工验收三步（README「三、产物与验收」）：浏览器开 `http://<本机IP>:8000/monitor/om.html` → om 页"当前镜像"与 `deploy_manifest.json` 一致 → 校对监控表数量与 `TRUNON_SCHEDULER`（默认关，验收后再开）。

---

## 7. 本批明确不做

| 项 | 处理 |
| :--- | :--- |
| **arm64 / aarch64 实机产包与部署** | 按本批指示排除。代码里的 `ARCH=aarch64` → `linux/arm64` 分支（buildx + `_assert_platform`）**保留不删**，它不产生维护成本，删了反而要重写；只是不列入待办，也**不要向客户交付 arm 包** |
| **B6 Windows**（`docker-compose.windows.yml` + `assemble.ps1`） | 后置。现状：`docker-compose.windows.yml` **文件不存在**，`assemble.ps1` 的 S1–S10 仍是注释 + `Stop-Step` 抛出（已按“Windows 裸机也没 git”补上 host-skel 判定与 override 回退，见 §9 本轮行）。**spec §13 排序理由 2 的禁令仍然有效**：未做 B6 不得把 Linux 装配器卖给 Windows 客户（故障形态"容器全 Up 但页面打不开"最难自查）——现在这条不再只靠纪律：`_pf_target_os` 在 S0 就比 `manifest [target].host_os` 与 daemon `Server.Os`，错配直接中止 |
| B7 激活码（P1） | 需另立项目，见 spec §15 |
| B8/B9（P2） | 触发条件未到（发布频次/hotfix/客户数），见 spec §13 排序理由 3 |
| `pf_mysql_container_probe` 的 Windows 分支 | 随 B6 一起 |

---

## 8. 现场坑（已踩过，别重复）

**bash 侧**

- `set -euo pipefail` + `... | head -1` → SIGPIPE 让退出码变 141，把上游"成功"变成"失败"。需要截断时先存变量再截。
- 命令替换失败在 `set -e` 下**静默终止脚本**（看不到错误行）。所有 preflight 断言的调用约定是 `f || rc=$?` 接单；`_pf_fail` 返回 2，若被函数尾部 `return 0` 吞掉就变成通过——新增断言务必检查这条。
- 桩脚本里 `[ -t 0 ] && cat` 会在 stdin 是终端时**挂死整个自检**；只有 `docker exec -i` 才该消费 stdin。
- `.env` 渲染的幂等写法固定为：渲染到临时件 → `cmp -s` 一致就不写 → 写前 `cp -p` 备份 → `umask 077` 落盘 → 逐项回读。口令**只沿用不轮换**（`THIS_DB_PASSWORD` 首次 initdb 已写进数据卷，换值即连不上）。
- `case` 的模式串要匹配**整个字符串**：`*"accounts=")` 是“以 accounts= 结尾”而不是“含 accounts=”。给探针输出行加个尾部字段（`main=`）就能让它静默失配；想“含有”必须写尾部 `*`。
- “显式置空”不能用 `case "$line" in *=)` 判（“行尾是 =”）：`MYAPS_DB_PASSWORD=ab==` 这种 base64 填充值会被当成没填。正确写法是判**等号后是否为空**：`[ -z "${line#*=}" ]`（`#*=` 剔最短匹配，只吃到第一个 `=`）。
- 剥行尾注释别写 `${val%%#*}`：那会把 `ab#cd` 这类口令静默截成 `ab`，而下一个写件（.env）拿的就是这个残值。只剔空白引出的注释：`sed 's/[[:space:]]#.*$//'`（模板里 `KEY=    # 说明` 那种仍算留空）。
- 双来源下“壳侧只看键名、值交给容器内合并”是有代价的：**任何需要真值的断言都不能留在壳侧**。踩过的一例：`MYAPS_MAIN_DB ∈ MYAPS_DB_SET` 在 boot.env 留空时整块跳过（变量本来就是空），而探针原先又是 `dbs.append(main_db)` 把错配静默规范化——两边都放行。现推到 S3 合并后判（`MAIN_OUT_OF_SET`）。新增这类断言时先问一句“值在哪个阶段才同时可得”。
- 占位值词表（`CHANGEME`/`your_password`/…）全仓只留 `lib/preflight.sh` 的 `_env_is_placeholder` 一份：S0 与 S6 各写一份时一边走“留空合法”一边又把 `CHANGE_ME` 忘了，现场看到的就是两条矛盾的结论。
- heredoc 嵌进命令替换（`x="$(cmd - <<'PY' … PY\n)"`）时，收尾括号必须**单独占一行且不能漏**，否则整段 python 变成字面量；`bash -n` 能拦住，但只有真跑到那一步才知道输出对不对——所以给回传值加一条“字段非空”的有声断言。
- 同一句 `local a="x" b="${a}/y"` 里 `b` 拿到的是 unbound 的 `a`（bash 先声明后赋值），`set -u` 下直接报错、`set +u` 下静默变空串。有依赖的赋值分行写。
- 只为中间某一步存在的**明文临时件**（如 S0/S3 用的 `storage/.tenant_json.env`）不能留在挂进容器的目录里：`storage/` 是 bind-mount 到 `/app/storage` 的，跑完不删等于把明文业务库口令常驻。做法：用完那步立即删 + `on_exit` 兜底（S0→S3 之间就中止时没人删）。

**仓库/工具侧**

- `.gitignore` 里的 `tests/` 无前导斜杠，**匹配任意层级**——所以自检目录叫 `selftest/`（曾经放在 `scripts/bootstrap/tests/` 导致新文件在 `git status` 里根本看不见）。
- 文件工具无法删除 >10MiB 文件：测试夹具必须 KB 级（镜像 tar 用 `docker save` 形态的元数据壳，见 selftest 的 `mk_image_tar`）。真机产包会产 GB 级文件，动手前先想清楚放哪。
- Agent 不得自行 `git add` / `git commit`。

**镜像内容侧（`.dockerignore`，2026-12-28 实测）**

- `.dockerignore` **不支持行尾注释**：`scripts/*.ps1    # 说明` 会把 `#` 及以后当成模式的一部分，整条规则**静默失效**（不是报错）。历史上 L79-84 六条全这样，所以 `nssm.exe`/`*.ps1`/`*.bat` 一直在正式镜像里。注释必须单占一行。
- `*` **不跨 `/`**：`__pycache__/` 与 `*.py[cod]` 只挡仓库根一层，嵌套的 `apps/`、`core/` 下的 `__pycache__`（实测 145 个条目）照旧进镜像；跨层得写 `**/__pycache__`。
- **CI 绿灯不代表 `.dockerignore` 对**：被 `.gitignore` 排除的文件（`.env`、`project_files/**/prod.json`、`dev.json`、`remind.py`）根本不在 GitHub checkout 里，所以排除规则写漏了 CI 也永远不会暴露——只在开发机本地 build 时暴露。**交付镜像一律优先用 CI 产物（§2.2 路 A）**，本地 build 只当调试用。
- 租户配置是宿主目录 bind-mount 进 `/app/project_files/${PROJECT_DIR}` 的，**只挂当前租户**；镜像里多带的其他租户配置既是死重又是跨租户泄露面。

**设计侧（改动前必读）**

- **执行序 ≠ spec 表格序**：`S0→S1→S2→S3→S5→S6→S4→S7→S8→S9→S10`。S6 必须先于 S4——postgres 块靠 `env_file` 插值，且 `POSTGRES_PASSWORD`/`THIS_DB_PASSWORD` 只在首次 initdb 生效，晚一步就是不可补救的口令/数据卷错配。
- host 网络下 redis 固定 6379、postgres 官方镜像不支持改端口：boot.env 的 `REDIS_PORT`/`THIS_DB_PORT` 只决定 app 连哪，**声明与实际绑定不一致必须中止**，不能静默改。
- **本服务的对外端口只有一个：`.env` 的 `PORT`**（boot.env 里叫 `APP_PORT`，S6 写 `.env` 时改名，默认 8000），compose 用它拼 `GUNICORN_BIND` 与 healthcheck。**租户 json 的 `MYAPS_BASE_URL` 与本服务端口无关**——它是某个外部系统的 web 地址（需求侧 2026-12-28 确认），且全仓只有 `core/settings.py:33` 一处赋值、无任何使用方（死配置，所以既不会进 `.env` 也不影响运行）。别拿它反推端口：多家租户的 json 里都写着 `:8092`，看到它就当存在第二个 web 服务即可。
- `manifest.in` 的 `[files]` 键**相对 inbox/**（`images/xxx.tar`），S0 `_pf_checksums` 用 `${INBOX_DIR}/${rel}` 拼接；写漏前缀表现为"校验和样例：未写出"。
- **boot.env 不登记 sha256**：现场必须改它，登记了会在 S0 被当篡改而中止。
- **`dist/inbox` 是准备机的跨租户暂存区**：产包脚本对 boot.env 是“缺了才放模板”，所以换 `TENANT` 重产时旧 boot.env 会原样进包。模板里的 `MYAPS_DB_*` 到双来源轮已改成全留空，但**一旦上一轮是手工填过的**（如 CHANGDE 这类 json 无 `env` 段的租户），那些真值就会跟到新包里。现 P5 只守得住身份字段（`PROJECT_DIR`/`PROJECT_JSON` 与本次参数不符直接 die），`MYAPS_DB_*` 仍要人工核对；换租户最稳的做法是先删 `${OUT_DIR}/inbox/boot.env` 再产。
- boot.env 的键必须是 `.env.example` 的子集（S6 透传按基线存在性过滤，不在基线的告警忽略）；新增配置项先补 `.env.example`。
- **`PROJECT_JSON` 默认 dev 是一个会“报绿”的错值**：CHANGDE/HACYXS/JYHDXS 都有 dev.json 与 prod.json，而两份只差账套列表（host/port/user 同一台库，实测 JYHDXS dev=`hdtest,dev_mes`、prod=`haida1,hdfc,hdso`）——漏写时 S0 的 TCP 探测与 S3 的认证级复检全部能过，部署完成但连着测试账套，所以装配期探不出来。现在 `check_tenant_config` 在“未显式给 PROJECT_JSON 且目录下 `*.json` ≥ 2 份”时直接 die 并列出候选（用 `PJ_EXPLICIT` 区分“没给”与“给的就是 dev”，后者仍放行）；新增类似默认值时先问“填错了下游能不能探出来”，探不出来的就必须产包侧断言。
- om 重建纪律：容器内只允许 `docker compose up -d --no-deps app`，禁止全量 `up -d`（会联动重建中间件）。
- 产包传的 git ref **只是标签，不会 checkout**（细节见 §2.2）：版本溯源一旦写错不可事后发现。
- **裸机能不能补的判据是“manifest 登记”，不是“盘上有同名文件”**：S1 的 `_materialize_host_skel` 只遍历 manifest `[files]` 里登记过的 `host-skel/` 条目，所以 `_pf_host_files` 如果只判 `inbox/host-skel/` 下文件存在，包就会在“骨架齐全但 P5 未回填”的情形下一路 warn 到 rc=0，而部署根始终缺 `docker-compose.yml`（compose 自身要挂进 app 容器供 om 页回读）——S10 又把 inbox 改名成 `inbox.done-*`，骨架那份也找不回来。现已改为：**部署根缺 + （包内无该件 或 未登记）→ S0 fail**（两种成因文案不同），沙箱 `skelunreg` 模式守这条。同 §8 上一条判据：会报绿的静默降级必须在生成侧或 S0 硬失败。
- **`_pf_windows` 的 compose 预检固定带 `--project-directory "${APP_ROOT}"`**：compose 默认拿第一个 `-f` 所在目录当 base dir，裸机时那是 `inbox/host-skel`，`env_file: .env` 会被解成 `inbox/host-skel/.env` 而凭空多一种失败形状；补上该参数后 S0 的解析基准与 S1 补齐后真正 `up` 时一致。注意这条只做到参数级：本机无 Compose V2 插件、Linux 沙箱的 `_server_os` 也不是 windows，所以 windows 分支仍属 B6 未经实机验证（`env_file: - .env` 无 `required: false`，首次部署 S0 时 `.env` 尚未生成，这个先有性问题本轮未动）。
- **宿主骨架清单是五处同源**：`build_deliverable.sh` 的 `HOST_SKEL_FILES` 数组（P0 断源 + P4.5 打包 + P5 登记）、`inbox.example/manifest.in` 的 `host-skel/` 条目、`lib/preflight.sh` 里 `_pf_host_files` 的 `required` 清单、`selftest/sandbox_selftest.sh` 里 baremetal/skelunreg 的 sha 回填循环（兼 baremetal 断言的比对清单）、`assemble.ps1` 的 `$HostRequired`（Windows 裸机同一套前提）。新增一个宿主依赖文件漏改任一处的后果：包里有但不登记（S0 中止）、登记了但没打包（S0 报“manifest 登记了但 inbox 里不存在”）、只改 bash 侧没改 ps1 侧（Windows 裸机照旧假设客户机有仓库）、或沙箱测不到它。
- **PowerShell 把中文弯引号当字符串定界符**：在双引号串里写 `“跑绿却缺件”` 会让解析器在 `“` 处提前结束字符串，报 `Unexpected token …`（本轮首次在容器里跑 `assemble.ps1` 就是这么挂的）。ps1 的字符串里要引用概念一律用 `「」`；bash 侧没这个毛病，所以同一句文案从 sh 拷到 ps1 时必须换引号。
- **PowerShell 函数调用里逗号是数组运算符不是参数分隔符**：`Ok($cond, '描述')` 会把整个 `(cond, '描述')` 当**一个**数组塞给第一个参数，于是 `$desc` 永远为空——断言输出只剩一个 `❌` / `✓` 而看不出是哪条、测了什么。本轮自建的 22 条断言头一遍就是这么跑的（看起来“全失败”其实根本没读到 desc）。写法必为 `Ok (<cond>) '<desc>'`（空格分隔），最好用 `param()` 具名参数声明。

### 8.1 仓库内现有明文凭据（2026-12-28 扫描，待人工决策）

扫的是 `git ls-files` 的 tracked 文本文件，已排除库代码误报（swagger/xlsx  bundle、`os.environ.get("ADMIN_PASSWORD")` 这种变量名）与占位值。以下四处是**真硬编码字面量**，它们不在 `.dockerignore` 管辖范围内（文件本身入库），所以必须单独处理。

> 处置口径：**不要把“轮换口令”列为待办**。这些凭据指向的外部库/接口在服务商侧受 **IP 白名单**约束，离开可信网络拿到值也连不上，所以轮换收益低、而断连面（要同步改所有使用方）很大。下面的处理建议只针对“降低扩散”：把值移出仓库、清掉历史里的附带副本。

| 位置 | 内容 | 处理建议 |
| :--- | :--- | :--- |
| `apps/data_opt/components/kingdee_k3.py:84` | `PASSWORD = "88…88"`（8 位）——写在业务代码里的金蝶 K3 默认口令 | 改成从 `PROJECT_JSON_FILE`/环境变量读；得先确认没有部署依赖这个默认值 |
| `project_files/WXZJJX/auth_sign.py:153` | `access_key = "2E…83"`（32 位）——**入库的租户密钥**，每个镜像都带着 | 外提到不入库的配置 |
| `project_files/ZONE/_keytools.ipynb:287` | 一条 517 字的畅捷通 JWT（`iss=chanjet`）连同 refresh_token 被存进 notebook 输出 | 清输出或直接 untrack（它只是调试工具，无代码引用） |
| `apps/data_opt/utils/bomchecker.py:936` | 已注释掉但 `app_key='60…5a'` 字面量仍在源码 | 删掉 |

`project_files/ZONE/cache.json`：它是个 `env` 快照 dump（`THIS_DB_HOST` 的值是字符串 `'None'`，真当 `PROJECT_JSON` 用会连不上库），已加入 `.gitignore` 与 `.dockerignore`，并已在 `fb0cb55` 以 `git rm --cached` 下库（磁盘上那份保留，不在镜像里也不入库）。

剩下的只是历史维度：untrack 不抹旧账，**历史 commit 与 `bd77a6b` 及更早的已发布镜像里仍读得到它**（所以 `myaps-bootstrap-bd77a6b-*.tar.gz` 判定为**不可交付**，用 `fb0cb55` 重产的那份）。彻底清历史需要 `filter-repo` + force push，那是单独一次授权；而 IP 白名单已限制实际可连范围，所以这一步按“按需”而不是“必须”。

---

### 8.2 pwsh 容器夹具的两个环境坑

- 把 `scripts/bootstrap` 单独挂成 `/w` 时，`assemble.ps1` 推导 `AppRoot` 会上溯三级：`/w` → `/` → **空串**，`Split-Path -Parent ""` 直接抛 `Cannot bind argument to parameter 'Path'`（表面看像是点源失败，其实是被测脚本的路径推导撞上了容器挂载布局）。跑 ps1 自检要**挂仓库根**（`-v $PWD:/w:ro`）。
- “只加载函数”的守卫（`MYAPS_PS1_LIB_ONLY`）必须放在**函数定义之后、执行流之前**——放在文件最前面会连函数一起挡掉（实测：自检报“未导出函数”）。上层脚本取自身目录优先用 `$PSScriptRoot`（本轮实测点源时它可靠）；旧写法 `$MyInvocation.MyCommand.Path` 只当兼容分支留着，它在被点源时不保证有值（本轮没能单独构造出那个场景，所以这句算写法约定而不是实测结论）。

---

## 9. 实测记录（做完就填，别另开文件）

| 任务 | 日期 | 机器/OS | 结果 | 失败原文位置 |
| :--- | :--- | :--- | :--- | :--- |
| T0 准备机产包 | 2026-12-27 | 本开发机 Ubuntu 24.04 / docker 29.x（**containerd 镜像存储**） | ✅ 产出 `myaps-bootstrap-a361828-ZEST-x86_64.tar.gz`（448M，4 个 image tar 均 `linux/amd64`，manifest `[files]` 与 tar 名一一对应，校验和为真值）；镜像内 `import main` 通过、含 `static/lib/i18n/*` 与最新 `history-logs.html` | — |
| ↳ 附带结论 | 同上 | 同上 | ⚠️ **containerd 存储下 `docker save` 出的是 OCI 布局（`blobs/sha256/…`）而非传统 `<id>.json`**，但顶层仍有 `manifest.json`，`_tar_osarch` 取 `Config` 字段拼路径的写法兼容（实测 4 个真 tar 全部正确解出 `linux/amd64`）。而包体积只有 `docker images` 的约 1/4（app 833MB→tar 184M），**别拿 tar 体积反推镜像大小** | — |
| 沙箱全模式回归（配置模型轮） | 2026-12-28 | 本开发机 Ubuntu 24.04（`sandbox_selftest.sh`，桩 docker，不碰宿主） | ✅ 14 模式全绿，`❌` 断言计数全 0。放行类 rc=0：`run`/`plan`/`omwarn`/`idempotent`/`jsonenv`/`pwkeep`；拦截类 rc=1：`portmismatch`/`authfail`/`badpy`/`s9db`/`s9app`/`rerun`/`nosource`/`pwplaceholder`。双来源关键实测：`jsonenv` 的 S6 六行「MYAPS_DB_* 已置空：运行期由租户 json 的 env 段兜底」+ 容器探针实收 `host=127.0.0.1 port=8001 user=jsonuser password=JsonTenantPw`（`.tenant_json.env` 权限 600）+ 报告写成生效值 `- 业务库：127.0.0.1:8001 账套=jacct1,jacct2 主账套=jacct1（.env 留空项取自租户 json 的 env 段）`；`pwkeep` 首遍后手改 `.env` 口令再回绕 inbox 重跑，S6 报「保留 .env 现值」且探针实收 `password=SiteChangedPw` 而 host/user 仍来自 json —— 即“改口令只改 .env”成立；`nosource` 与 `pwplaceholder` 均 S0 中止且零副作用（未生成 .env），前者原文 `boot.env 的 MYAPS_DB_HOST/PORT 留空，且租户 json（project_files/ZEST/dev.json）的 env 段里也没有——业务库地址得有一个来源`，后者 `boot.env 的 MYAPS_DB_PASSWORD 仍是示例占位值（不回显口令）` | 本节 §2.3、`scripts/bootstrap/README.md` 六 |
| ↳ 产包侧落盘验证（配置模型轮） | 同上 | 同上（临时夹具：把 `build_deliverable.sh` 的 `main "$@"` 打桩成 `:` 后 source，`OUT_DIR=/tmp/bdtest` 真写文件） | ✅ P0/P4/P5 真实产物核对：`boot.env` 写入 `PROJECT_DIR=JYHDXS`、`PROJECT_JSON=dev`，业务库六项保持留空，`manifest.in` 的 sha256 为真值；`dist/inbox/boot.env` 残留上一轮 `PROJECT_DIR=ZEST` 或 `PROJECT_JSON=prod` 时 P5 均 die（非法值退出码 2、缺 json 退出码 1）。夹具与 `/tmp/bdtest` 验证后已删 | — |
| 代码复查后的修复验证 | 同上（同日第二轮） | 同上 | ✅ 15 模式全绿（新增 `setmismatch`），`❌` 计数全 0。逐条实测：双来源下主账套错配已拦得住——探针输出 `MAIN_OUT_OF_SET main=jacct9 不在 set=jacct1,jacct2 内` → S3 中止且零副作用（修前：`dbs.append(main_db)` 把错配吃了）；`_boot_get` 不再截 `#`——boot.env 写 `Real#Pass==1` 后 `.env` 行原样保留（grep 实测），夹具 `Json#Pw==` 也完整落到探针实收；抽取件不再驻留——S0 日志有「已抽出 … 权限 600」、跑完 `storage/.tenant_json.env` 已不存在（jsonenv/setmismatch 两模式都断言）；探针报出取值来源（首次 `inbox/boot.env`、重跑 `.env`）；占位值词表已归一到 `_env_is_placeholder` 一份 | — |
| 路 A 真机产包（首个非 ZEST 租户） | 2026-12-28 | 本开发机 Ubuntu 24.04（`TENANT=JYHDXS PROJECT_JSON=prod SKIP_BUILD=1`，镜像 `ac19b81` 由 CI 产出） | ✅ 产出 `dist/myaps-bootstrap-ac19b81-JYHDXS-x86_64.tar.gz`（454,534,204 字节，434M，sha256 前缀 `0303dc6630b8`；共重产三次，分别为了带上端口说明、`PROJECT_JSON` 硬闸后的脚本与 README；三次 `tenant.tar.gz` 的 sha256 始终为 `2d2698728d4e…`，可证 P4 打包是确定性的）。溯源：`org.opencontainers.image.revision=ac19b81fb9acd6388fbbc41e1503e284d1867067` 与 `git rev-parse HEAD` 逐字符相等，`linux/amd64`。包内 `tenant.tar.gz` 为 `JYHDXS/{client.py,dev.json,prod.json,remind.py,sap_timeout_investigation.md}`（无 `__pycache__`）；`boot.env` 身份字段 `PROJECT_DIR=JYHDXS`/`PROJECT_JSON=prod`、业务库六项全留空（P0 报 `prod.json 的 env 段已提供：HOST PORT USER PASSWORD SET MAIN_DB`）；`manifest.in` 五条 sha256 从包内实际解出复算一致（app tar `d396593b2d58…`、tenant `2d2698728d4e…`）；包内 `scripts/bootstrap/`（已剔 selftest）的 `assemble.sh` 与 `lib/preflight.sh` 跟仓库版本逐字节一致且含 `MAIN_OUT_OF_SET`。镜像卫生：`.env`/`ZONE/cache.json`/`run.ps1`/`nssm.exe`/`scripts/bootstrap` 全部 absent，`__pycache__` 计数 0，CI 断言的 5 文件全在，但 `WXZJJX/auth_sign.py` 仍随镜像交付（见 §8.1） | — |
| ↳ 附带结论（双来源首落地） | 同上 | 同上 | ⚠️ 交付包第一次真正走「六项全交给租户 json」这条路，S0 侧只会出 warn 不出 fail，判据全压在 S3（真机必查 `MAIN_OUT_OF_SET`/`AUTH_FAIL`/`DB_MISSING`）。另实测包内 `boot.env` 的取值行为：`TRUNON_SCHEDULER=`/`TURNON_BINLOG_LISTENER=`/`LOG_LEVEL=` 三行带行尾注释，`_boot_get` 仍判为空 → S6 不透传（保留 `.env.example` 默认），六项 `MYAPS_DB_*` 也全部判为显式置空。**已知残留隐患**：S3 探针那段「显式置空」用的是 `[ -z "${line#*=}" ]`，若现场把注释直接写在六项行尾（`MYAPS_DB_HOST=   # 目标库`），该行会被当成有值原样写进 `--env-file`，而 docker 不剥行内注释 → 探针拿到的 host 是注释文本。模板那六行没有行尾注释，暂不改代码，现场填写时别往那六行加注释。`APP_PORT` 维持 8000 不变（需求侧同日确认：`MYAPS_BASE_URL` 是外部系统的 web 地址，本服务以 `PORT` 默认 8000 为准） | — |
| PROJECT_JSON 默认值硬闸 | 同上（同日第三轮） | 同上（`DRY_RUN=1 SKIP_BUILD=1` 干跑即命中 P0，不写文件） | ✅ 九个组合逐一实测：`TENANT=JYHDXS` 与 `TENANT=CHANGDE` 均 rc=1 停下，原文 `project_files/JYHDXS 下有 2 份租户配置（dev prod）而未显式指定 PROJECT_JSON：默认只会取 dev…`；`TENANT=ZONE` 先碰上更准的那条 `下没有 dev.json`（断言顺序正确）；`JYHDXS + PROJECT_JSON=prod`/`=dev` 都 rc=0 并各自报出该文件的 env 段（证明“没给”与“给的就是 dev”已被 `PJ_EXPLICIT` 区分开）；`ZEST`/`SMSSGTC` 单份 json 的仍 rc=0（省略合法）。`bash -n` 通过。`PJ_EXPLICIT` 刻意写成 if/then 而不是一行 `[ -n … ] && PJ_EXPLICIT=1`：本脚本 `set -e`，条件不成立会让脚本在未进入 P0 前就退出（属 §8 “命令替换失败静默终止”的同族）；空值 `PROJECT_JSON=` 实测也算“没给”（ZEST 仍跑完全流 rc=0、JYHDXS 仍被拦 rc=1），这同时证明了 if/then 写法不会被 `set -e` 提前掉出 | — |
| 路 A 产包（JYHDXS + **dev** 配置） | 同上（同日第四轮） | 同上（`TENANT=JYHDXS PROJECT_JSON=dev SKIP_BUILD=1`，镜像 `3a83c87` 由 CI 产出） | ✅ 产出 `dist/myaps-bootstrap-3a83c87-JYHDXS-x86_64.tar.gz`（454,535,940 字节，sha256 前缀 `5f1cbf52a073`）。溯源：revision `3a83c8779ae02f1e9a1eb717ded7cc2cda036872` == `git rev-parse HEAD`，`linux/amd64`，`__pycache__` 计数 0，`.env`/`cache.json`/`scripts/bootstrap` 全 absent，CI 断言 5 文件全在。包内 `boot.env`：`PROJECT_DIR=JYHDXS`/`PROJECT_JSON=dev`/六项留空；`manifest.in` 的 `git_head`/`app`/两条实测 sha 全对（app tar `645a824ba915…`、tenant 仍 `2d2698728d4e…`）；P0 prune 已自动清掉上一轮的 `myaps-api-ac19b81.tar`（包里只剩四个 tar）；包内 `scripts/bootstrap/` 四件与仓库逐字节一致（含新闸 `PJ_EXPLICIT`）。❗ 本包有意识选 dev：生效账套是 `hdtest,dev_mes`/`main=hdtest`（不是 prod 的 `haida1,hdfc,hdso`），host/port/user 与生产同一台库，所以 S3 会绿——**验收时别把“连上了”当“连对了”**，得看 `OK … accounts=` 那一行。前置动作：删 `dist/inbox/boot.env`（残留 `PROJECT_JSON=prod`，P5 会 die；删前先 `diff` 确认除身份字段外无人工填写） | — |
| 方案 C：交付包自带 host-skel（裸机装配） | 2026-12-28 | 本开发机 macOS（OrbStack docker 29.4.0）→ 容器 `gitea.chaoge.xyz/chaoge/myaps-api:93564b1`（linux/amd64，GNU bash 5.2 / sed 4.9 / sha256sum；docker 桩）。macOS 原生无 GNU `sed -i` / `stat -c` / `/proc`，沙箱不能在宿主直跑，故将仓库脚本拷进容器跑 | ✅ 16 模式全绿（新增 `baremetal`），`❌` 断言计数全 0，各模式 `assemble rc=` 与上轮基线逐项一致（放行类 rc=0：`run`/`plan`/`omwarn`/`jsonenv`/`baremetal`，`idempotent`/`pwkeep` 两遍均 0；拦截类 rc=1：`portmismatch`/`authfail`/`badpy`/`s9db`/`s9app`/`nosource`/`pwplaceholder`/`setmismatch`，`rerun` 0→1）。`baremetal` 实测：部署根无任何仓库文件 → S0 报「宿主仓库文件 4 项缺失，S1 将从 inbox/host-skel 补齐：docker-compose.yml scripts/migrate/staging/setup_staging_tables.sh scripts/migrate/staging/staging_tables.sql .env.example」且 4 条 `host-skel/...：sha256 相符`（S0 对 host-skel 做真实摘要校验）→ S1「已从 inbox/host-skel 补齐 4 个宿主文件」→ S2 compose 切回部署根 → S3/S8/S10 全链通过（om 交接对账 pass、deploy_manifest.json 落盘）；部署根补齐件与 `inbox.done-*/host-skel/` `cmp` 逐字节一致（含嵌套 `scripts/migrate/staging/`）。`run` 反向断言「仓库文件在位时未动用 host-skel 骨架」通过 | — |
| ↳ 产包侧落盘 + 边界单测（方案 C） | 同上 | 同上（容器内夹具：`main "$@"` 打桩成 `:` 后 source，`TENANT=ZEST OUT_DIR=/fixture/dist GIT_REF=testref` 真写文件） | ✅ P0 报「宿主骨架源文件齐全：…（4 个）」，P4.5 打包 4 文件 → `inbox/host-skel/`，`manifest.in` 写出 4 条 `host-skel/...=sha256:<真值>`（复算一致）、骨架与源逐字节一致、`boot.env` 身份字段 `PROJECT_DIR=ZEST`/`PROJECT_JSON=dev`；删源 `docker-compose.yml` 后 `check_host_skel_src` rc=1 中止（原文 `宿主骨架源文件不存在：/fixture/docker-compose.yml（裸机客户机装配依赖它补齐）`）。`_materialize_host_skel` 边界单测：现场 `docker-compose.yml` 不被覆盖、缺失的 `.env.example` 从骨架补齐、manifest 里 `host-skel/../../evil` 与 `host-skel//tmp/evil2` 两条均告警「跳过」且不落盘（`/tmp/evil2` 不存在、穿越源未被改动）。`bash -n` 四脚本全过 | — |
| G1/G3 修复（方案 C 复查后） | 2026-12-28 | 本开发机 Ubuntu 24.04（沙箱可原生跑，无需容器；awk 对照用 gawk/mawk/busybox 三家） | ✅ **G1**：`_pf_host_files` 的“能补”判据从“包内有文件”改为“已登记 manifest `[files]` + 包内确有其件”（grep 用 `-Fxc` 整行匹配，实测 `host-skel/docker-compose.yml` 不会被 `host-skel/docker-compose.windows.yml` 吃掉），两种成因文案分开；新增沙箱模式 `skelunreg`（删掉 `host-skel/docker-compose.yml=` 那行）实测：修前该包 rc=0、S1 只补 3 件、跑完 inbox 改名后部署根永远没有 compose；修后原文 `宿主文件缺失：部署根没有 docker-compose.yml，包内 inbox/host-skel/docker-compose.yml 在位但未登记进 manifest [files]——S1 只补登记过的条目…` → `S0 preflight 未通过，已中止（无任何副作用）`、`assemble rc=1`，5 条断言全 ✓（部署根未被写、无 `.env`、inbox 未改名）。**G3**：`_pf_windows` 的 config 调用改为 `docker compose --project-directory "${APP_ROOT}" -f … -f … config`，桩 docker 记录参数实测得到 `compose --project-directory <root> -f <root>/inbox/host-skel/docker-compose.yml -f <root>/inbox/host-skel/docker-compose.windows.yml config`（仅参数级：本机无 Compose V2 插件，windows 分支整体仍是 B6 未实机验证）。**回归**：17 模式全绿（`run`…`setmismatch`/`baremetal`/`skelunreg`），`❌` 计数全 0，各模式 `assemble rc=` 与上轮逐项一致（放行 0：`run`/`plan`/`omwarn`/`jsonenv`/`baremetal`，`idempotent`/`pwkeep` 两遍 0，`rerun` 0→1；拦截 1：`portmismatch`/`authfail`/`badpy`/`s9db`/`s9app`/`nosource`/`pwplaceholder`/`setmismatch`/`skelunreg`）；`bash -n` 四脚本全过。本次未改产包侧与 `assemble.sh`（仅 preflight.sh + selftest + 文档） | — |
| Windows 裸机加固（默认客户机没 git） | 2026-12-28 | 本开发机 Ubuntu 24.04（bash 侧原生跑；ps1 侧用容器 `mcr.microsoft.com/powershell:7.4-alpine-3.20`，digest `c2bee73a…`） | ✅ **ps1 侧**：`assemble.ps1` 新增 `Get-ManifestFileKey`/`Test-HostSkeleton`/`Resolve-HostSkeleton`/`Resolve-ComposeOverride` 四个函数与 `$HostRequired` 清单，S0 接入只读判定与 override 回退（现场优先、缺则 `inbox/host-skel`），前提文案从“只有 Docker + git”改为“只需 Docker”。`selftest/ps1_skel_selftest.ps1` 在容器内真跑 **22 条断言全 ✓**：裸机判为待补齐 4 项且判定不写盘、有仓库副本时只算 3 项、骨架未登记→文案含「未登记进 manifest」、包内无骨架→文案含「旧包需客户机备有仓库工作副本」、补齐 3 件含嵌套目录、现场 `onsite:` 文件不被覆盖、`host-skel/../../evil_parent` 与 `host-skel//tmp/evil_abs` 两键均跳过且部署根外无落盘、override 三级回退。端到端又用一个带 `docker` 桩的夹具目录跑 `assemble.ps1 -Plan`：输出 `✓ 宿主仓库文件 4 项缺失，S1 将从 inbox/host-skel 补齐…` + `· override：/fix/inbox/host-skel/docker-compose.windows.yml` 后停在 `Stop-Step 'S0'`（`ps1 rc=1`，部署根仍只有 `bin/inbox/scripts`）——写操作依旧被拦；删掉包里 `docker-compose.windows.yml` → `缺少 docker-compose.windows.yml（部署根与 inbox/host-skel/ 都没有）`；删 manifest 那行登记 → 同样中止。**bash 侧**：新增 `_pf_target_os`（插在 `_pf_arch_match` 后）+ 沙箱模式 `osmismatch`（桩支持 `BS_SERVER_OS`），实测 `✗ 交付包目标系统 host_os=linux 与 docker daemon 的 Server.Os=windows 不一致…` → `S0 中止于 _pf_target_os（前面 2 项已通过）`、`assemble rc=1`、零副作用（未生成 `.env`、inbox 未改名）；`BS_SERVER_VENDOR="Docker Desktop" run` 得到 `! daemon 跑在 Docker Desktop…` 告警且 `rc=0`；`run` 正常路径输出 `✓ 目标系统匹配：host_os=linux = Server.Os=linux`。**回归**：18 模式全绿（新增 `osmismatch`），`❌` 计数全 0，各模式 `assemble rc=` 与上轮逐项一致（放行 0：`run`/`plan`/`omwarn`/`jsonenv`/`baremetal`；`idempotent`/`pwkeep` 两遍 0；`rerun` 0→1；拦截 1：`portmismatch`/`authfail`/`badpy`/`s9db`/`s9app`/`nosource`/`pwplaceholder`/`setmismatch`/`skelunreg`/`osmismatch`）；`bash -n` 全过。未验：真 Windows 主机上的 pwsh（盘符路径/权限/编码）、`Resolve-HostSkeleton` 尚未被 S1 调用（写操作阶段仍未实现）、`docker compose config` 仍无真插件可用 | — |
| T1 真机首跑 | | | | |
| T2 桩收紧（逐条） | | | | |
| T3 B4 om 识别 | | | | |
| T4 systemd | | | | |
| T5-2 拔网线 | | | | |
| T5-3 om 升级闭环 | | | | |
