#!/usr/bin/env bash
# ============================================================
# MyAPS API 首次部署装配器
# 方案：docs/spec/First-Deploy-Bootstrap-Spec.md §6（状态机 S0–S10）
# 前提：客户机只需 Docker（带 Compose V2 插件）；有仓库工作副本时用现场的宿主文件，
#       裸机无仓库时 S1 从交付包 inbox/host-skel 补齐（docker-compose.yml / .env.example / 建表脚本）；
#       运行时/中间件/依赖全部来自 inbox/images/*.tar
#
# 当前状态：S0–S10 已全部实现，已过隔离沙箱验证（桩 daemon + KB 级镜像包）；
# 真机首次运行仍需人工守看 S4/S7/S9（镜像 healthcheck 与建表 SQL 的真实反馈）。
#
# 执行序与 spec 表格序号不完全一致：S6（渲染 .env）必须先于 S4（起中间件），
# 因为 compose 的 postgres 块靠 env_file 插值且 POSTGRES_PASSWORD 只在首次 initdb 时生效。
# 详见 spec §6 末尾说明。
#
# 用法：
#   ./assemble.sh --plan         # 只打印执行计划，不做任何动作
#   ./assemble.sh                # 执行装配（S0 不通过即中止，除锁目录外不写任何东西）
#   ./assemble.sh --unattended   # 无人值守语义标记（systemd/CI 用）；装配器本身全程无交互提示
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 装配器位于 scripts/bootstrap/，项目根为上两级
APP_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# HOST_DEPLOY_DIR 一律由脚本自身路径推导，禁止人工填写（spec §5，消灭「数据丢失」类故障）
HOST_DEPLOY_DIR="${APP_ROOT}"

INBOX_DIR="${APP_ROOT}/inbox"
STORAGE_DIR="${APP_ROOT}/storage"
MANIFEST_IN="${INBOX_DIR}/manifest.in"
ENV_FILE="${APP_ROOT}/.env"
REPORT_FILE="${STORAGE_DIR}/first_deploy_report.md"
DEPLOY_MANIFEST="${STORAGE_DIR}/deploy_manifest.json"
LOCK_FILE="${STORAGE_DIR}/.bootstrap.lock"

# 解析助手与 S0 断言集（_boot_get / _manifest_* / _container_name / preflight_all ...）
# 无论 run 还是 plan 都要可用，S5/S6 也依赖这些解析函数
# shellcheck source=lib/preflight.sh
. "${SCRIPT_DIR}/lib/preflight.sh"

RUN_MODE="run"      # run | plan
UNATTENDED=0
# S9 健康窗口（秒）。spec §6 要求 ≥120s（对齐 om 页 pollHealth 的 60×2s），
# 留个变量是为了沙箱/演示机能快速跑完失败分支，生产不应调低
BOOT_HEALTH_WAIT="${BOOT_HEALTH_WAIT:-120}"
# S3/S5/S6 产出的共享状态（S4/S7–S10 与报告都读这几个）
APP_IMAGE=""
APP_IMAGE_ID=""
GEN_SECRETS=""      # 本轮随机生成的 .env 键，只记名字不记值
ENV_TMP=""          # S6 的渲染临时件
REDIS_HOST=""
PG_HOST=""
OVERRIDES=""
PROPOSED_APP_PORT=""
_RENDER_KEYS=()
_RENDER_VALS=()
for arg in "$@"; do
    case "${arg}" in
        --plan) RUN_MODE="plan" ;;
        --unattended) UNATTENDED=1 ;;
        -h|--help) grep -E '^#( |$)' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "未知参数：${arg}（--plan / --unattended）" >&2; exit 2 ;;
    esac
done

log()  { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
die()  { printf '\033[0;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# 写操作前的模式闸门：plan 下任何会落盘的动作都必须先过这里
_step_plan() {
    if [ "${RUN_MODE}" = "plan" ]; then
        log "$1(plan) $2"
        return 0
    fi
    return 1
}

# ------------------------------------------------------------
# 并发护栏：systemd path 单元与人工 ssh 很容易同时触发，.env 被两边写是最难查的现场
# 用 mkdir 做原子锁（不依赖 flock/util-linux，国产化最小镜像里也可能没有）
# ------------------------------------------------------------
acquire_lock() {
    mkdir -p "${STORAGE_DIR}"
    if mkdir "${LOCK_FILE}" 2>/dev/null; then
        printf '%s\n' "$$" > "${LOCK_FILE}/pid"
        return 0
    fi
    local holder; holder="$(cat "${LOCK_FILE}/pid" 2>/dev/null || echo '?')"
    # 持有者进程已不在 → 上次异常退出留的死锁，接管并继续
    if [ -n "${holder}" ] && [ "${holder}" != "?" ] && ! kill -0 "${holder}" 2>/dev/null; then
        printf '%s\n' "$$" > "${LOCK_FILE}/pid"
        log "接管上次崩溃留下的装配锁（原 pid=${holder} 已不存在）"
        return 0
    fi
    die "已有装配器在运行（pid=${holder}，锁目录 ${LOCK_FILE}）——拒绝并发写 .env；确认对方已死则删该目录重试"
}

release_lock() {
    rm -rf "${LOCK_FILE}" 2>/dev/null || true
}

on_exit() {
    local rc=$?
    [ -n "${ENV_TMP}" ] && rm -f "${ENV_TMP}" 2>/dev/null || true
    # 租户 json 抽取件带明文口令：S3 用完会删，但 S0～S3 之间就 die 的话没人删，这里兜底
    [ -n "${TENANT_JSON_EXTRACT:-}" ] && rm -f "${TENANT_JSON_EXTRACT}" 2>/dev/null || true
    # 锁只在正常走完时释放；异常退出保留现场供人工确认没有第二个装配器在跑
    if [ "${rc}" -eq 0 ]; then release_lock; fi
    return "${rc}"
}
trap on_exit EXIT

# ------------------------------------------------------------
# 通用小工具
# ------------------------------------------------------------

# 随机口令：只用字母数字，避开 dotenv/compose 对特殊字符的再解析差异
_gen_secret() {
    local n="${1:-24}" s=""
    s="$(dd if=/dev/urandom bs=96 count=1 2>/dev/null | base64 2>/dev/null | tr -dc 'A-Za-z0-9' | cut -c1-${n})"
    [ "${#s}" -ge "${n}" ] || die "无法生成随机口令（/dev/urandom 或 base64 不可用）"
    printf '%s' "${s}"
}

# 从 docker-save tar 里读 RepoTags（不 load 就知道包内镜像叫什么）
_tar_repotags() {
    local t="$1"
    [ -f "${t}" ] || return 1
    tar -xOf "${t}" manifest.json 2>/dev/null \
        | grep -o '"RepoTags"[[:space:]]*:[[:space:]]*\[[^]]*\]' \
        | head -1 | sed 's/.*\[//; s/\].*//; s/"//g' | tr ',' '\n' | sed 's/^[[:space:]]*//'
}

# 裸机（无仓库工作副本）补齐：按 manifest [files] 里 host-skel/ 登记的条目把宿主必需文件落到部署根。
# 部署根已存在的文件一律不覆盖（仓库工作副本/现场文件优先）；未登记的骨架文件不补（防夹带，S0 已告警）
_materialize_host_skel() {
    local skel="${INBOX_DIR}/host-skel" rel src dst n=0
    if [ ! -d "${skel}" ]; then return 0; fi
    while IFS= read -r rel; do
        [ -n "${rel}" ] || continue
        case "${rel}" in
            /*) log "S1 告警：host-skel 键名为绝对路径，跳过：${rel}"; continue ;;
        esac
        case "/${rel}/" in
            */../*) log "S1 告警：host-skel 键名含 .. 路径段，跳过：${rel}"; continue ;;
        esac
        if ! [[ "${rel}" =~ ^[A-Za-z0-9_./-]+$ ]]; then
            log "S1 告警：host-skel 键名含非法字符，跳过：${rel}"; continue
        fi
        src="${skel}/${rel}"
        dst="${APP_ROOT}/${rel}"
        if [ ! -f "${src}" ]; then continue; fi
        if [ -e "${dst}" ]; then continue; fi
        mkdir -p "$(dirname "${dst}")" || die "S1 创建目录失败：$(dirname "${dst}")"
        cp "${src}" "${dst}" || die "S1 补齐宿主文件失败：${rel}"
        n=$((n + 1))
    done < <(_manifest_section files | awk -F'\t' '$1 ~ /^host-skel\// { sub(/^host-skel\//, "", $1); print $1 }')
    if [ "${n}" -gt 0 ]; then
        log "S1 已从 inbox/host-skel 补齐 ${n} 个宿主文件（客户机无仓库工作副本）"
    fi
    return 0
}

# ------------------------------------------------------------
# S1 解包定位（已实现：目录创建与宿主文件补齐都是幂等的，重跑安全）
# ------------------------------------------------------------
s1_layout() {
    _step_plan "S1" "创建 logs/ storage/ volumes/{redis,postgres,uptime-kuma}；无仓库工作副本时从 inbox/host-skel 补齐宿主文件" && return 0
    mkdir -p "${APP_ROOT}/logs" "${STORAGE_DIR}" \
             "${APP_ROOT}/volumes/redis" "${APP_ROOT}/volumes/postgres" "${APP_ROOT}/volumes/uptime-kuma"
    _materialize_host_skel
    # S0 阶段裸机的 compose 取自骨架；补齐后切回部署根：后续解析（_container_name 等）以部署根为准，
    # 也避免 S10 把 inbox 改名后仍引用骨架路径
    if [ "${COMPOSE_FILE}" = "${HOST_SKEL_DIR}/docker-compose.yml" ] && [ -f "${APP_ROOT}/docker-compose.yml" ]; then
        COMPOSE_FILE="${APP_ROOT}/docker-compose.yml"
    fi
    log "S1 部署根目录：${HOST_DEPLOY_DIR}"
}

# ------------------------------------------------------------
# S2 网络模式固定（只读探测）
# 本装配器只支持 Linux Docker（host 网络）：localhost 指宿主机，中间件地址固定 localhost；
# 包/daemon 非 linux 的情况已在 S0 的 _pf_target_os 直接中止
# ------------------------------------------------------------
s2_network_mode() {
    command -v docker >/dev/null 2>&1 || die "客户机未提供 docker CLI"
    local server_os
    # || true：docker daemon 不可用时不能让 set -e 静默退出（S0 已有明确断言）
    server_os="$(docker info --format '{{.Server.Os}}' 2>/dev/null | tr -d '[:space:]' || true)"
    [ -n "${server_os}" ] || server_os="unknown"
    HOST_OS="linux"
    OVERRIDES="-f docker-compose.yml"
    REDIS_HOST="localhost"; PG_HOST="localhost"
    log "S2 Server.Os=${server_os} → HOST_OS=${HOST_OS}，中间件地址=${REDIS_HOST}/${PG_HOST}，compose 参数：${OVERRIDES}"
}

s0_preflight() {
    if [ "${RUN_MODE}" = "plan" ]; then
        log "S0(plan) 执行 §7 全部自检断言（只读）"
        return 0
    fi
    preflight_all || die "S0 preflight 未通过，已中止（无任何副作用）"
}

# ------------------------------------------------------------
# .env 写入原语（全脚本只允许这一处改 .env，避免多处写相互覆盖）
# ------------------------------------------------------------

# 注：判定“值是不是占位值”的 `_env_is_placeholder` 在 lib/preflight.sh（S0 与 S6 共用一份，
# 分两处写会漂成一边放行一边拦），本脚本直接调用它。
#
# 渲染目标固定用临时文件 ENV_TMP，定稿后才一次性替掉真 .env
_env_set() {
    local k="$1" v="$2" esc
    [[ "${k}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "内部错误：非法 .env 键名 ${k}"
    esc="$(printf '%s' "${v}" | sed 's/[\\|&]/\\&/g')"
    if grep -Eq "^[[:space:]]*${k}[[:space:]]*=" "${ENV_TMP}"; then
        sed -i "s|^[[:space:]]*${k}[[:space:]]*=.*|${k}=${esc}|" "${ENV_TMP}"
    elif grep -Eq "^[[:space:]]*#[[:space:]]*${k}[[:space:]]*=" "${ENV_TMP}"; then
        # 示例里的注释占位行就地取消注释，保持原有分组位置，不往尾部堆重复键
        sed -i "s|^[[:space:]]*#[[:space:]]*${k}[[:space:]]*=.*|${k}=${esc}|" "${ENV_TMP}"
    else
        printf '%s=%s\n' "${k}" "${v}" >> "${ENV_TMP}"
    fi
    _RENDER_KEYS+=("${k}"); _RENDER_VALS+=("${v}")
}

# 业务库配置项的写入策略（spec §5 配置模型）：boot.env 填了才覆盖，留空分两种情况处理
#   已有 .env 且现值是真值 → 保留（交付后调库配置走的是改 .env，不能被 boot.env 盖回去）
#   否则（首次渲染，现值还是 .env.example 的 localhost/root/db1,db2,db3）→ 显式置空
# 置空是让 core/settings.py 落到租户 json 的唯一信号：留着基线值是“配了个错的”，写空串才是“没配”
_env_boot_write() {
    local k="$1" v="$2" cur
    cur="$(grep -E "^[[:space:]]*${k}[[:space:]]*=" "${ENV_TMP}" | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true)"
    if [ -n "${v}" ]; then
        # 冲突：两边各有一个不同的真值。静默拿 boot.env 盖掉 .env 会让现场改动消失且无人知晓，
        # 所以停下来让人对齐（不回显值，口令类键同样适用）
        if [ "${env_was_existing}" = "1" ] && ! _env_is_placeholder "${cur}" && [ "${cur}" != "${v}" ]; then
            die "S6 ${k} 冲突：.env 现值与 boot.env 不一致（两边都是真值）——请按现场实际改掉一边再重跑"
        fi
        _env_set "${k}" "${v}"
        return 0
    fi
    if [ "${env_was_existing}" = "1" ] && ! _env_is_placeholder "${cur}"; then
        log "S6 ${k} 保留 .env 现值（boot.env 留空，交付后的现场改动优先）"
        return 0
    fi
    _env_set "${k}" ""
    log "S6 ${k} 已置空：运行期由租户 json 的 env 段兜底"
    return 0
}

# 随机口令：现值可用就保留（THIS_DB_PASSWORD 一旦 initdb 就再也换不掉），缺失或占位才生成
_env_ensure_secret() {
    local k="$1" n="${2:-24}" cur=""
    cur="$(grep -E "^[[:space:]]*${k}[[:space:]]*=" "${ENV_TMP}" | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true)"
    if ! _env_is_placeholder "${cur}"; then
        _env_set "${k}" "${cur}"
        # 不轮换的理由分两类，报告里得说清：库里是 initdb 锁死，om 页是用户已拿去登录
        local why="存量配置依赖它"
        [ "${k}" = "THIS_DB_PASSWORD" ] && why="首次 initdb 已写入数据卷，换值即连不上"
        log "S6 ${k} 沿用现有值（不轮换，${why}）"
        return 0
    fi
    cur="$(_gen_secret "${n}")"
    GEN_SECRETS="${GEN_SECRETS} ${k}"
    _env_set "${k}" "${cur}"
    # 明文只落 storage/.first_boot（600）；.env 本身也是 600，不进日志
    _first_boot_put "${k}" "${cur}"
}

_first_boot_put() {
    local fb="${STORAGE_DIR}/.first_boot" k="$1" v="$2"
    ( umask 077; touch "${fb}" ) || die "S6 无法创建 ${fb}"
    grep -v "^${k}=" "${fb}" > "${fb}.t" 2>/dev/null || true
    printf '%s=%s\n' "${k}" "${v}" >> "${fb}.t"
    mv "${fb}.t" "${fb}" || die "S6 写入 ${fb} 失败"
    chmod 600 "${fb}" 2>/dev/null || true
}

# 管理员密码：留空或仍是示例占位时默认 111111（六个 1），已有真值沿用不轮换
_env_default_admin_password() {
    local k="ADMIN_PASSWORD" cur=""
    cur="$(grep -E "^[[:space:]]*${k}[[:space:]]*=" "${ENV_TMP}" | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true)"
    if ! _env_is_placeholder "${cur}"; then
        _env_set "${k}" "${cur}"
        log "S6 ${k} 沿用现有值（不轮换，存量配置依赖它）"
        return 0
    fi
    _env_set "${k}" "111111"
    _first_boot_put "${k}" "111111"
    log "S6 ${k} 留空，使用默认值（明文见 ${STORAGE_DIR}/.first_boot）"
}

# ------------------------------------------------------------
# S3 加载离线镜像（已实现）
# 幂等判据是“目标 tag 已在本地”，不是一律重跑 docker load；同 tag 重导会移动 image ID，
# 反而让 om 页的当前镜像展示与刚加载的不一致
# ------------------------------------------------------------
s3_load_images() {
    _step_plan "S3" "docker load inbox/images/*.tar → 比对 RepoTags 与镜像平台" && return 0

    local t refs ref need out loaded=0 skipped=0
    for t in "${INBOX_DIR}"/images/*.tar; do
        [ -f "${t}" ] || continue
        refs="$(_tar_repotags "${t}" || true)"
        [ -n "${refs}" ] || die "S3 无法从 $(basename "${t}") 读出 RepoTags——不是 docker save 产物或包内布局已变"

        need=0
        while IFS= read -r ref; do
            [ -n "${ref}" ] || continue
            docker image inspect "${ref}" >/dev/null 2>&1 || need=1
        done <<< "${refs}"

        if [ "${need}" -eq 0 ]; then
            log "S3 跳过 $(basename "${t}")：$(printf '%s' "${refs}" | tr '\n' ' ') 已在本地"
            skipped=$((skipped + 1))
            continue
        fi

        out="$(docker load -i "${t}" 2>/dev/null)" || die "S3 docker load 失败：$(basename "${t}")（tar 可能传输中断，回看 S0 的 sha256 告警）"
        loaded=$((loaded + 1))
        # 与后端 deploy_docker_tar 同一规则：以 docker load 的 stdout 为准
        while IFS= read -r ref; do
            [ -n "${ref}" ] || continue
            printf '%s\n' "${out}" | grep -qF "${ref}" \
                || log "S3 注意：$(basename "${t}") 的 ${ref} 未出现在 docker load 输出里（包内 tag 与 manifest 不同源）"
        done <<< "${refs}"
    done
    [ $((loaded + skipped)) -gt 0 ] || die "S3 ${INBOX_DIR}/images/ 下没有可加载的 .tar"

    APP_IMAGE="$(_manifest_get image app || true)"
    [ -n "${APP_IMAGE}" ] || die "S3 manifest.in 缺 [image].app，无法确定要启动哪个镜像"
    docker image inspect "${APP_IMAGE}" >/dev/null 2>&1 \
        || die "S3 加载后仍看不到 app 镜像 ${APP_IMAGE}——交付包内的 tag 与 manifest 不一致，重出包"
    APP_IMAGE_ID="$(docker image inspect -f '{{.Id}}' "${APP_IMAGE}" 2>/dev/null || true)"

    # 镜像元数据声明的平台：S0 只校了 tar 内 config，这里验证 load 后的结论（两边不一致就是包内容有问题）
    local plat
    plat="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "${APP_IMAGE}" 2>/dev/null || true)"
    case "${plat}" in
        ""|unknown/unknown) log "S3 镜像未声明 os/arch（旧镜像常见），平台核对交给运行期" ;;
        linux/*) [ "${plat}" = "linux/$(_host_arch)" ] || die "S3 app 镜像平台 ${plat} 与本机 linux/$(_host_arch) 不符" ;;
        *) die "S3 app 镜像平台是 ${plat}，本装配器只支持 linux" ;;
    esac
    log "S3 镜像就绪：${APP_IMAGE}（新加载 ${loaded} 个 / 已存在跳过 ${skipped} 个，ID=${APP_IMAGE_ID:0:19}）"

    # 认证级复检：S0 只做到端口级，“密码写错”与“账套库不存在”必须此刻拦住，否则 S7 起完才报错
    local prc=0
    pf_mysql_container_probe "${APP_IMAGE}" || prc=$?
    # 租户 json 抽取件只服务于 S0/S3 的兜底校验，运行期用不到（应用读的是挂载的 project_files/），
    # 留着它就等于把明文业务库口令常驻在挂进容器的 storage/ 目录里
    if [ -n "${TENANT_JSON_EXTRACT:-}" ] && [ -f "${TENANT_JSON_EXTRACT}" ]; then
        rm -f "${TENANT_JSON_EXTRACT}" 2>/dev/null || true
        log "S3 已清理租户配置抽取件 $(basename "${TENANT_JSON_EXTRACT}")（含明文口令，不驻留 storage/）"
    fi
    case "${prc}" in
        0) log "S3 业务库 TCP+认证+账套 三级复检通过" ;;
        2) die "S3 业务库复检未通过，已中止（尚未启动任何服务，无残留）——按上方探针的取值来源与错误行定位，MAIN_OUT_OF_SET/AUTH_FAIL/DB_MISSING 各有不同成因" ;;
        *) log "S3 容器级复检条件不足（镜像不可用或前置条件不足），由 S9 健康失败分类兜底" ;;
    esac
}

# ------------------------------------------------------------
# S5 租户配置装配（已实现）
# 必须解到宿主机：镜像内没有 dev.json（.dockerignore 排除了 project_files/**/dev.json）
# ------------------------------------------------------------
s5_tenant_config() {
    _step_plan "S5" "解包 tenant.tar.gz 到 project_files/ 并做语法校验" && return 0

    local pkg="${INBOX_DIR}/tenant.tar.gz"
    [ -f "${pkg}" ] || die "S5 缺少 ${pkg}——没租户配置则 PROJECT_DIR 指向空目录，应用启动直接报错"

    local pdir; pdir="$(_boot_get PROJECT_DIR || true)"
    [ -n "${pdir}" ] || die "S5 boot.env 缺 PROJECT_DIR"
    [[ "${pdir}" =~ ^[A-Za-z0-9_-]+$ ]] || die "S5 PROJECT_DIR 含非法字符：${pdir}"

    local top; top="$(tar -tzf "${pkg}" 2>/dev/null | head -1 || true)"
    [ -n "${top}" ] || die "S5 tenant.tar.gz 读不出目录项（包损坏或不是 gzip tar）"

    # 摘要 = 包内文件清单的哈希，用于“同一份包重跑不重解”
    local newsum; newsum="$(tar -tzf "${pkg}" | LC_ALL=C sort | sha256sum | cut -d' ' -f1)" || die "S5 列出 tenant.tar.gz 内容失败"
    local sumf="${STORAGE_DIR}/.tenant_checksum"
    if [ -d "${APP_ROOT}/project_files/${pdir}" ] && [ -f "${sumf}" ] \
       && [ "$(cut -d' ' -f1 "${sumf}" 2>/dev/null)" = "${newsum}" ]; then
        log "S5 跳过：project_files/${pdir} 已由同一份 tenant.tar.gz 解出"
        return 0
    fi

    mkdir -p "${APP_ROOT}/project_files"
    # sudo 下新建目录属主是 root，而 tar 以 root 身份解包会保留包内原属主：目录不归位的话，
    # 非 root 用户既清不掉根下残留也改不了目录名（碰过的坑：必须提权才能收拾的属主死角）
    # 只归位目录、不递归改子文件：dev.json 含明文口令，子文件权限保持收紧
    if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
        chown "$(id -u "${SUDO_USER}")":"$(id -g "${SUDO_USER}")" "${APP_ROOT}/project_files" 2>/dev/null || true
    fi
    # 兼容两种打包形态：`project_files/ZEST/...` 与 `ZEST/...`（build_deliverable.sh P4 用的是 `-C project_files "${TENANT}"`，产出后者）
    # 剥层数必须按“剥掉到 project_files 为止”算：裸租户名形态的顶层就是租户目录，
    # 这里再加 --strip-components=1 剥掉的就是租户名本身 → 文件平铺进 project_files/ 根，
    # 下面的目录断言必然失败（表现为“包内目录名与 PROJECT_DIR 不一致”，与真因无关）
    case "${top}" in
        project_files/*) tar -xzf "${pkg}" -C "${APP_ROOT}" || die "S5 解包失败" ;;
        *)               tar -xzf "${pkg}" -C "${APP_ROOT}/project_files" || die "S5 解包失败" ;;
    esac
    if [ ! -d "${APP_ROOT}/project_files/${pdir}" ]; then
        # 根下已有平铺文件 = 剥层剥错（解包分支与包内形态不匹配）；根下空 = 租户名与 PROJECT_DIR 真不一致
        local flat
        flat="$(find "${APP_ROOT}/project_files" -maxdepth 1 -type f 2>/dev/null | head -3 | tr '\n' ' ' || true)"
        flat="${flat% }"
        if [ -n "${flat}" ]; then
            die "S5 解包异常：文件被平铺进 project_files/ 根（${flat}），租户目录 ${pdir} 未生成——解包剥层与包内形态不匹配（包内 top=${top}）"
        fi
        die "S5 解包后仍找不到 project_files/${pdir}——包内目录名与 boot.env 的 PROJECT_DIR 不一致（包内 top=${top}）"
    fi

    local pj; pj="$(_boot_get PROJECT_JSON || true)"; pj="${pj:-dev}"
    [[ "${pj}" =~ ^[A-Za-z0-9_-]+$ ]] || die "S5 PROJECT_JSON 含非法字符：${pj}"
    [ -f "${APP_ROOT}/project_files/${pdir}/${pj}.json" ] \
        || die "S5 租户包缺 ${pdir}/${pj}.json（boot.env 的 PROJECT_JSON 或包内容有一个不对）"

    # 租户目录里的 client.py / remind.py 是手写代码，语法错会拖到运行时才爆——用 app 镜像自带的 python 先扫一遍
    # 容器内只读挂载 + compile() 不落盘，不往租户目录写 __pycache__
    if [ -n "${APP_IMAGE}" ] && docker image inspect "${APP_IMAGE}" >/dev/null 2>&1; then
        docker run --rm -v "${APP_ROOT}/project_files:/app/project_files:ro" -w /app "${APP_IMAGE}" python -c \
'import pathlib, sys
root = pathlib.Path(sys.argv[1])
bad, n = [], 0
for p in sorted(root.rglob("*.py")):
    n += 1
    try:
        compile(p.read_text(encoding="utf-8"), str(p), "exec")
    except SyntaxError as e:
        bad.append("%s: %s" % (p, e))
    except Exception as e:
        bad.append("%s: 读不了(%s)" % (p, type(e).__name__))
print("py_files=%d bad=%d" % (n, len(bad)))
for b in bad:
    print(b)
sys.exit(1 if bad else 0)' "project_files/${pdir}" \
            || die "S5 租户脚本校验未通过（见上方 py 清单），修完重新打 tenant.tar.gz"
        log "S5 租户脚本语法校验通过（镜像内 python）"
    else
        log "S5 告警：app 镜像不可用，跳过租户脚本语法校验"
    fi

    ( umask 077; printf '%s\n' "${newsum}" > "${sumf}" ) || die "S5 无法写 ${sumf}"
    log "S5 租户装配完成：project_files/${pdir}（配置 ${pj}.json）"
}

# ------------------------------------------------------------
# S6 渲染 .env（已实现）
# 先渲染到临时文件再比对：内容一致就不写，避免每次重跑都动 mtime 触发容器重建
# ------------------------------------------------------------
s6_render_env() {
    _step_plan "S6" "由 .env.example + boot.env + S3 产物渲染 .env（已存在则先备份再增量更新）" && return 0

    local pdir; pdir="$(_boot_get PROJECT_DIR || true)"
    [ -n "${pdir}" ] || die "S6 boot.env 缺 PROJECT_DIR"

    # 口令：示例占位值必须此刻拦住（等 S7 起来才报连不上就晚了），但留空是合法的——
    # 留空的语义是“由租户 json 的 env 段提供”，S0 已断言 boot.env 与 json 至少有一处给了口令
    local dbpw; dbpw="$(_boot_get MYAPS_DB_PASSWORD || true)"
    if [ -n "${dbpw}" ] && _env_is_placeholder "${dbpw}"; then
        die "S6 boot.env 的 MYAPS_DB_PASSWORD 仍是示例占位值——口令只能人工提供（想交给租户 json 就整行留空）"
    fi
    local dbhost dbport dbuser
    dbhost="$( _boot_get MYAPS_DB_HOST || true)"; dbport="$( _boot_get MYAPS_DB_PORT || true)"
    dbuser="$( _boot_get MYAPS_DB_USER || true)"
    [ -z "${dbuser}" ] || [[ "${dbuser}" =~ ^[A-Za-z0-9_$-]+$ ]] || die "S6 MYAPS_DB_USER 含非法字符：${dbuser}"

    local base="${ENV_FILE}" env_was_existing=0
    [ -f "${base}" ] || base="${APP_ROOT}/.env.example"
    [ -f "${base}" ] || die "S6 既没有 ${ENV_FILE} 也没有 ${APP_ROOT}/.env.example"
    # 已存在的 .env 代发现场可能已经手工改过配置；首次渲染（基线是 .env.example）不算
    [ -f "${ENV_FILE}" ] && env_was_existing=1

    ENV_TMP="$(mktemp "${STORAGE_DIR}/.env.render.XXXXXX")" || die "S6 无法在 ${STORAGE_DIR} 建临时文件"
    chmod 600 "${ENV_TMP}" 2>/dev/null || true
    cp "${base}" "${ENV_TMP}" || die "S6 拷贝基线配置失败"
    _RENDER_KEYS=(); _RENDER_VALS=()

    # 1）推导项：由装配器给定，人工在 boot.env 里写了也不算（spec §5）
    _env_set HOST_DEPLOY_DIR "${HOST_DEPLOY_DIR}"
    _env_set REDIS_HOST "${REDIS_HOST}"
    _env_set THIS_DB_HOST "${PG_HOST}"
    # 容器实际就绑这两个端口（host 网络无改端口通道），S0 已断言 boot.env 声明一致
    _env_set REDIS_PORT "${_PF_REDIS_BIND}"
    _env_set THIS_DB_PORT "${_PF_PG_BIND}"

    # 2）租户与对外端口
    _env_set PROJECT_DIR "${pdir}"
    local pj; pj="$(_boot_get PROJECT_JSON || true)"; pj="${pj:-dev}"
    _env_set PROJECT_JSON "${pj}"
    local app_port="${PROPOSED_APP_PORT:-$(_boot_get APP_PORT || true)}"; app_port="${app_port:-8000}"
    [[ "${app_port}" =~ ^[0-9]{1,5}$ ]] || die "S6 APP_PORT 不是数字：${app_port}"
    _env_set PORT "${app_port}"
    [ -n "${PROPOSED_APP_PORT:-}" ] && log "S6 APP_PORT 8000 被占，采用 S0 备选 ${PROPOSED_APP_PORT}（需记入报告）"

    # 3）外部业务库：boot.env 填了才覆盖，留空则保留 .env 现值或置空让租户 json 兜底
    local dbset maindb
    dbset="$( _boot_get MYAPS_DB_SET || true)"; maindb="$( _boot_get MYAPS_MAIN_DB || true)"
    _env_boot_write MYAPS_DB_HOST     "${dbhost}"
    _env_boot_write MYAPS_DB_PORT     "${dbport}"
    _env_boot_write MYAPS_DB_USER     "${dbuser}"
    _env_boot_write MYAPS_DB_PASSWORD "${dbpw}"
    _env_boot_write MYAPS_DB_SET      "${dbset}"
    _env_boot_write MYAPS_MAIN_DB     "${maindb}"

    # 4）镜像锁定到 S3 解析出的实际 tag，om 页的“当前镜像”才能与交付包对得上
    _env_set DOCKER_IMAGE "${APP_IMAGE}"

    # 5）可选与生成项
    local tz; tz="$(_boot_get TIMEZONE || true)"
    [ -n "${tz}" ] && _env_set TIMEZONE "${tz}"
    local cpn acn ukp
    cpn="$( _boot_get COMPOSE_PROJECT_NAME || true)"; [ -n "${cpn}" ] && _env_set COMPOSE_PROJECT_NAME "${cpn}"
    acn="$( _boot_get APP_CONTAINER_NAME || true)";   [ -n "${acn}" ] && _env_set APP_CONTAINER_NAME "${acn}"
    ukp="$( _boot_get UPTIME_KUMA_PORT || true)";     [ -n "${ukp}" ] && _env_set UPTIME_KUMA_PORT "${ukp}"
    _env_ensure_secret THIS_DB_PASSWORD 24
    _env_default_admin_password

    # 6）透传：上面未逐项列出的 boot.env 键（如 TRUNON_SCHEDULER / LOG_LEVEL / THIS_DB_NAME）
    # 只允许覆盖基线里已存在的键，否则“写了不生效”比“拒收”更难排查
    local bk banned="HOST_DEPLOY_DIR HOST_LOG_DIR REDIS_HOST THIS_DB_HOST THIS_DB_PORT REDIS_PORT POSTGRES_PASSWORD THIS_DB_PASSWORD PORT APP_PORT DOCKER_IMAGE PROJECT_DIR PROJECT_JSON MYAPS_DB_HOST MYAPS_DB_PORT MYAPS_DB_USER MYAPS_DB_PASSWORD MYAPS_DB_SET MYAPS_MAIN_DB UPTIME_KUMA_PORT TIMEZONE COMPOSE_PROJECT_NAME APP_CONTAINER_NAME ADMIN_PASSWORD"
    while IFS= read -r bk; do
        [ -n "${bk}" ] || continue
        case " ${banned} " in *" ${bk} "*) continue ;; esac
        local bv; bv="$( _boot_get "${bk}" || true)"; [ -n "${bv}" ] || continue
        if ! grep -Eq "^[[:space:]]*#?[[:space:]]*${bk}[[:space:]]*=" "${ENV_TMP}"; then
            log "S6 忽略 boot.env 的 ${bk}：基线配置里没有这个键，写了也不生效（新增配置项请先补 .env.example）"
            continue
        fi
        _env_set "${bk}" "${bv}"
    done < <(_boot_keys || true)

    # 幂等：与现有 .env 逐字节一致则到此为止
    if [ -f "${ENV_FILE}" ] && cmp -s "${ENV_TMP}" "${ENV_FILE}"; then
        rm -f "${ENV_TMP}"; ENV_TMP=""
        log "S6 .env 与目标内容一致，不写（重跑零副作用）"
        return 0
    fi

    if [ -f "${ENV_FILE}" ]; then
        local ts; ts="$(date +%Y%m%d%H%M%S)"
        cp -p "${ENV_FILE}" "${ENV_FILE}.bak-${ts}" || die "S6 备份 .env 失败"
        log "S6 旧 .env 已备份为 .env.bak-${ts}"
    fi
    ( umask 077; cat "${ENV_TMP}" > "${ENV_FILE}" ) || die "S6 写入 ${ENV_FILE} 失败"
    rm -f "${ENV_TMP}"; ENV_TMP=""
    chmod 600 "${ENV_FILE}" 2>/dev/null || true

    # 回读校验（对齐后端 _set_env_docker_image 的回读+告警语义）：不一致只告警，不推翻已写好的配置
    local i got bad=""
    for i in "${!_RENDER_KEYS[@]}"; do
        got="$(grep -E "^[[:space:]]*${_RENDER_KEYS[$i]}[[:space:]]*=" "${ENV_FILE}" | tail -1 | cut -d= -f2- || true)"
        [ "${got}" = "${_RENDER_VALS[$i]}" ] || bad="${bad} ${_RENDER_KEYS[$i]}"
    done
    if [ -n "${bad}" ]; then
        log "S6 告警：回读不一致（bind mount 未生效或文件被并发改写）：${bad}"
    else
        log "S6 .env 渲染完成并回读一致（共 ${#_RENDER_KEYS[@]} 项，权限 600）"
    fi

    # spec §10.3：随机生成的口令只打印一次。重定向到日志时不打印（systemd 单位会把 stdout 落盘），
    # 只能从 600 的 .first_boot 取
    if [ -n "${GEN_SECRETS}" ]; then
        local k
        for k in ${GEN_SECRETS}; do
            if [ -t 1 ]; then
                log "S6 已生成 ${k}=$(grep -E "^${k}=" "${STORAGE_DIR}/.first_boot" | tail -1 | cut -d= -f2- || true)"
            else
                log "S6 已生成 ${k}（值见 ${STORAGE_DIR}/.first_boot，非终端输出不落日志）"
            fi
        done
        log "S6 请立即留存 ${STORAGE_DIR}/.first_boot 然后删除该文件"
    fi
}

# ------------------------------------------------------------
# compose / 容器小助手
# 必须 cd 到项目根：compose 靠 cwd 定位 .env 做插值，而插值错一个变量就是挂错目录
# ------------------------------------------------------------
_compose() {
    ( cd "${APP_ROOT}" && docker compose ${OVERRIDES} "$@" )
}

# 读最终 .env 的某个值（只给非口令项用）
_env_val() {
    [ -f "${ENV_FILE}" ] || return 1
    grep -E "^[[:space:]]*$1[[:space:]]*=" "${ENV_FILE}" | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true
}

_cid_of() {
    local id; id="$(_compose ps -q "${1}" 2>/dev/null | head -1 || true)"
    printf '%s' "${id}"
}

# 等容器进入 healthy；compose 未定 healthcheck 的服务只要 running 就放行
_wait_healthy() {   # $1=服务名 $2=最长秒 $3=步骤标签
    local svc="$1" limit="$2" tag="${3:-S4}" waited=0 cid st=""
    while [ "${waited}" -lt "${limit}" ]; do
        cid="$( _cid_of "${svc}" )"
        if [ -n "${cid}" ]; then
            st="$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}nohc{{end}}' "${cid}" 2>/dev/null || echo 'missing nohc')"
            case "${st}" in
                *" healthy")   log "${tag} ${svc} healthy（${waited}s）"; return 0 ;;
                "running nohc") log "${tag} ${svc} running（该服务无 healthcheck，按 running 放行）"; return 0 ;;
                "exited "*|"dead "*|"missing "*) log "${tag} ${svc} 状态异常：${st}"; return 1 ;;
            esac
        fi
        sleep 5; waited=$((waited + 5))
    done
    log "${tag} ${svc} 在 ${limit}s 内未达 healthy（最后状态：${st:-无容器}）"
    return 1
}

# ------------------------------------------------------------
# S4 起中间件
# ------------------------------------------------------------
s4_start_middleware() {
    _step_plan "S4" "compose up -d redis postgres 并等 healthcheck（uptime-kuma 看包内是否有镜像）" && return 0

    local svc kuma_img
    for svc in redis postgres; do
        _compose up -d "${svc}" \
            || die "S4 启动 ${svc} 失败——离线机报 pull/no such image 就是镜像名不匹配，回看 S0/S3 输出"
    done
    _wait_healthy redis 90 "S4"    || die "S4 redis 未达 healthy：docker compose logs redis"
    _wait_healthy postgres 180 "S4" || die "S4 postgres 未达 healthy（多为 THIS_DB_* 不一致或卷目录权限）：docker compose logs postgres"

    # uptime-kuma 不在 app 的 depends_on 闭包里，包内可以不带它的 tar（spec §4.4）
    kuma_img="$( _manifest_get image uptime_kuma || true )"
    if [ -n "${kuma_img}" ] && docker image inspect "${kuma_img}" >/dev/null 2>&1; then
        _compose up -d uptime-kuma || log "S4 告警：uptime-kuma 起不来（监控面板属可选服务，不阻断）"
    else
        log "S4 跳过 uptime-kuma：交付包未含 ${kuma_img:-该镜像}"
    fi
}

# ------------------------------------------------------------
# S7 起 app
# ------------------------------------------------------------
s7_start_app() {
    _step_plan "S7" "compose up -d app" && return 0
    [ -n "${APP_IMAGE}" ] || die "S7 APP_IMAGE 未确定——S3 没跑成？"

    _compose up -d app || {
        _compose logs --tail 40 app 2>&1 | tail -40 || true
        die "S7 app 启动失败（日志见上）——S0–S6 成果保留，修好可直接重跑"
    }
    _wait_healthy app 180 "S7" || {
        _compose logs --tail 60 app 2>&1 | tail -60 || true
        die "S7 app 未达 healthy（启动窗口内未就绪），由 S9 进一步分类或人工看日志"
    }
}

# ------------------------------------------------------------
# S8 建 PG 缓冲表
# 复用现有脚本而不重发一份 SQL：两处定义早晚会漂移，而建表 SQL 已与 model_diff.py 对齐
# ------------------------------------------------------------
s8_init_tables() {
    _step_plan "S8" "容器内 psql 建缓冲表（走 scripts/migrate/staging/setup_staging_tables.sh）" && return 0

    local script="${APP_ROOT}/scripts/migrate/staging/setup_staging_tables.sh"
    local sqlfile="${APP_ROOT}/scripts/migrate/staging/staging_tables.sql"
    { [ -f "${script}" ] && [ -f "${sqlfile}" ]; } \
        || die "S8 建表脚本或 SQL 缺失（应在仓库 scripts/migrate/staging/ 或交付包 inbox/host-skel/ 中）"

    local dbname pgid out
    dbname="$( _env_val THIS_DB_NAME || true )"; dbname="${dbname:-appsmith}"
    pgid="$( _cid_of postgres )"
    [ -n "${pgid}" ] || die "S8 找不到 postgres 容器（S4 未成功？）"

    # 幂等靠 SQL 自身的 CREATE TABLE IF NOT EXISTS，重跑不会擦数据
    out="$(bash "${script}" -d "${dbname}" -c "${pgid}" 2>&1)" || {
        printf '%s\n' "${out}" | tail -20
        die "S8 建表失败（库=${dbname}）——多为 THIS_DB_USER/NAME 与 initdb 时不一致"
    }
    log "S8 缓冲表就绪：db=${dbname}（监控表由应用启动时自行创建，S9 后校对）"
}

# ------------------------------------------------------------
# S9 健康等待
# 不在宿主 curl：客户机不保证有 curl/wget，改容器内标准库 urllib（镜像里必有 python）
# ------------------------------------------------------------
app_health_probe() {
    local cid; cid="$( _cid_of app )"
    [ -n "${cid}" ] || { printf 'NOCID'; return 1; }
    docker exec -i "${cid}" python - <<'PY' 2>/dev/null
import os, urllib.request

port = os.environ.get("PORT") or "8000"
for path in ("/monitor/api/health", "/docs"):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%s%s" % (port, path), timeout=5) as r:
            if r.status != 200:
                print("HTTP%s@%s" % (r.status, path))
                raise SystemExit(1)
    except SystemExit:
        raise
    except Exception as exc:
        print(type(exc).__name__)
        raise SystemExit(1)
print("200")
PY
}

s9_wait_health() {
    _step_plan "S9" "容器内轮询 /monitor/api/health 与 /docs（窗口 ${BOOT_HEALTH_WAIT}s）" && return 0

    local limit="${BOOT_HEALTH_WAIT}" step=5 waited=0 code="" logf="${STORAGE_DIR}/s9_app_logs.txt"
    while [ "${waited}" -lt "${limit}" ]; do
        code="$(app_health_probe || true)"; code="${code:-FAIL}"
        if [ "${code}" = "200" ]; then
            log "S9 app 健康（等待 ${waited}s）"
            return 0
        fi
        sleep "${step}"; waited=$((waited + step))
    done

    # 失败分两类（spec §8）：库连不上 vs 应用异常——报告里一句“启动失败”对现场没有任何帮助
    _compose logs --tail 200 app > "${logf}" 2>&1 || true
    local dbhost; dbhost="$( _env_val MYAPS_DB_HOST || true )"
    if grep -qE "Can't connect|Access denied|Unknown database|getaddrinfo failed|Connection refused|OperationalError" "${logf}" 2>/dev/null; then
        die "S9 判定为业务库问题（MYAPS_DB_HOST=${dbhost:-未设}）：日志已存 storage/s9_app_logs.txt，服务保持运行以便取证"
    fi
    die "S9 判定为应用异常：日志已存 storage/s9_app_logs.txt（看首行错误），服务保持运行不自动 down"
}

# ------------------------------------------------------------
# S10 交接：写 manifest + 报告，inbox 改名防重复触发
# ------------------------------------------------------------
s10_handoff() {
    _step_plan "S10" "写 deploy_manifest.json + first_deploy_report.md，inbox → inbox.done-<ts>" && return 0

    local ts handoff="pass" k
    # 容器已在跑，现在能把 om 视角的判定真拉回部署报告（S0 只能查静态挂载）
    om_handoff_probe || handoff="warn"

    local pdir pj port kuma appcid
    pdir="$( _env_val PROJECT_DIR || true )"; pj="$( _env_val PROJECT_JSON || true )"; pj="${pj:-dev}"
    port="$( _env_val PORT || true)"; port="${port:-8000}"
    kuma="$( _env_val UPTIME_KUMA_PORT || true)"; kuma="${kuma:-3001}"
    appcid="$( _cid_of app )"

    printf '{\n  "deployed_at": "%s",\n  "deploy_mode": "docker",\n  "bootstrap_ver": "%s",\n  "tenant": "%s",\n  "project_json": "%s",\n  "image": "%s",\n  "image_id": "%s",\n  "git_head": "%s",\n  "host_deploy_dir": "%s",\n  "host_os": "%s",\n  "network_mode": "%s",\n  "ports": {"app": %s, "postgres": %s, "redis": %s, "uptime_kuma": %s},\n  "middleware": {"redis": "container", "postgres": "container"},\n  "checks": {"preflight": "pass", "health": "pass", "om_handoff": "%s"}\n}\n' \
        "$(date -Iseconds 2>/dev/null || date)" \
        "$( _manifest_get package ver || true )" \
        "${pdir}" "${pj}" "${APP_IMAGE}" "${APP_IMAGE_ID}" \
        "$( _manifest_get package git_head || true )" \
        "${HOST_DEPLOY_DIR}" "${HOST_OS}" \
        "host" \
        "${port}" "${_PF_PG_BIND}" "${_PF_REDIS_BIND}" "${kuma}" \
        "${handoff}" > "${DEPLOY_MANIFEST}" || die "S10 写 ${DEPLOY_MANIFEST} 失败"
    chmod 600 "${DEPLOY_MANIFEST}" 2>/dev/null || true
    log "S10 已写 ${DEPLOY_MANIFEST}"

    write_report "${handoff}" "${port}" "${kuma}" "${appcid}"

    # 改名而不是删：重复触发会拿旧包重新覆盖 .env，这是事后最难解释的一种“莫名回退”
    local done_dir="${APP_ROOT}/inbox.done-$(date +%Y%m%d%H%M%S)"
    mv "${INBOX_DIR}" "${done_dir}" || die "S10 inbox 改名失败"
    log "S10 ${INBOX_DIR} → $(basename "${done_dir}")（避免 path 单元重复触发）"
    for k in ${GEN_SECRETS}; do log "S10 提醒：${k} 已随机生成，详见 storage/.first_boot"; done
}

write_report() {
    local handoff="$1" port="$2" kuma="$3" appcid="$4"
    local fb="${STORAGE_DIR}/.first_boot"
    # .env 里被显式置空的业务库项，真值在租户 json；不标出来读报告会以为根本没配业务库
    local dbnote=""
    if [ -z "$(_env_val MYAPS_DB_HOST || true)" ] || [ -z "$(_env_val MYAPS_DB_PASSWORD || true)" ]; then
        dbnote="（.env 留空项取自租户 json 的 env 段）"
    fi
    # 留空的那几项拿 S3 探针实测到的生效值填回报告，否则交付完自己看不出连的是哪台库
    local dbh dbp dbs dbm
    dbh="$(_env_val MYAPS_DB_HOST || true)"; dbp="$(_env_val MYAPS_DB_PORT || true)"
    dbs="$(_env_val MYAPS_DB_SET || true)"; dbm="$(_env_val MYAPS_MAIN_DB || true)"
    if [ -z "${dbh}" ] && [ -n "${_PF_DB_EFF_HOST:-}" ]; then
        dbh="${_PF_DB_EFF_HOST}"; dbp="${_PF_DB_EFF_PORT}"
        dbs="${_PF_DB_EFF_ACCOUNTS}"; dbm="${_PF_DB_EFF_MAIN:-${dbs%%,*}}"
    fi
    {
        printf '# MyAPS API 首次部署报告\n\n'
        printf -- '- 时间：%s\n' "$(date -Iseconds 2>/dev/null || date)"
        printf -- '- 交付包：%s（ver=%s built=%s）\n' "$(basename "${INBOX_DIR}")" "$( _manifest_get package ver || true )" "$( _manifest_get package built_at || true )"
        printf -- '- 镜像：%s（%s）\n' "${APP_IMAGE}" "${APP_IMAGE_ID:0:19}"
        printf -- '- 租户：%s / %s.json\n' "$(_env_val PROJECT_DIR || true)" "$(_env_val PROJECT_JSON || true)"
        printf -- '- 网络：%s，app=%s，uptime-kuma=%s，redis=%s，postgres=%s\n' \
            "host" "${port}" "${kuma}" "${_PF_REDIS_BIND}" "${_PF_PG_BIND}"
        printf -- '- 业务库：%s:%s 账套=%s 主账套=%s%s\n' "${dbh}" "${dbp}" "${dbs}" "${dbm}" "${dbnote}"
        printf -- '- 自检：preflight 全部通过；om 交接对账=%s\n' "${handoff}"
        printf -- '- app 容器：%s\n' "${appcid:-未知}"
        if [ -f "${fb}" ]; then
            printf -- '- 首启口令（请立即留存后删除 %s）：%s\n' "${fb}" "$(cut -d= -f1 "${fb}" | tr '\n' ' ')"
        fi
        printf -- '- 遗留：PROPOSED_APP_PORT=%s\n' "${PROPOSED_APP_PORT:-无}"
        printf '\n## 下一步\n\n1. 浏览器打开 http://<本机IP>:%s/monitor/om.html 验证运维页\n2. 在 om 页确认“当前镜像”与本报告一致\n3. 校对监控表数量与定时任务开关（TRUNON_SCHEDULER 默认 false）\n' "${port}"
    } > "${REPORT_FILE}" 2>/dev/null || { log "S10 告警：写部署报告失败（不影响服务）"; return 0; }
    log "S10 部署报告：${REPORT_FILE}"
}

# ------------------------------------------------------------
# 现场赋权命令：只打印不执行（放宽 .env / project_files 等敏感文件的权限属现场决策）
# 目标用户优先取 SUDO_USER（sudo 调用装配器时的登录用户），否则取当前用户
# ------------------------------------------------------------
print_perm_commands() {
    local user="${SUDO_USER:-}" group
    if [ -z "${user}" ] || [ "${user}" = "root" ] || ! id -u "${user}" >/dev/null 2>&1; then
        user="$(id -un 2>/dev/null || echo root)"
    fi
    group="$(id -gn "${user}" 2>/dev/null || echo "${user}")"

    printf '\n'
    printf '现场赋权命令（按需复制执行；脚本只打印不执行）：\n'
    printf '  cd %q\n' "${APP_ROOT}"
    printf '  # 完全权限：.env、docker-compose.yml、project_files（含所有子目录与子文件）\n'
    printf '  sudo chown -R %s:%s .env docker-compose.yml project_files\n' "${user}" "${group}"
    printf '  sudo chmod -R u+rwX project_files\n'
    printf '  sudo chmod u+rw .env docker-compose.yml\n'
    printf '  # 读权限：logs、storage（含所有子文件）\n'
    printf '  sudo chmod -R a+rX logs storage\n'
}

main() {
    if [ ! -f "${MANIFEST_IN}" ]; then
        # S10 正常结束会把 inbox 改名为 inbox.done-<时间戳>（防 systemd path 单元重复触发）；
        # 直接重跑只会报缺 manifest，看不出“上次已装完、需要先把归档改回 inbox”这层原因
        local done_dir=""
        if [ ! -d "${INBOX_DIR}" ] || [ -z "$(ls -A "${INBOX_DIR}" 2>/dev/null || true)" ]; then
            done_dir="$(find "${APP_ROOT}" -maxdepth 1 -type d -name 'inbox.done-*' 2>/dev/null | sort | tail -1 || true)"
        fi
        if [ -n "${done_dir}" ]; then
            die "未找到 ${MANIFEST_IN}——inbox/ 不存在或为空，且发现上次归档 $(basename "${done_dir}")；重跑前先恢复：mv \"${done_dir}\" \"${INBOX_DIR}\""
        fi
        die "未找到 ${MANIFEST_IN} —— 请先投递 bootstrap 交付包（spec §4.1）"
    fi
    [ "${RUN_MODE}" = plan ] && log "plan 模式：以下动作均不执行"

    [ "${RUN_MODE}" = plan ] || acquire_lock
    # 执行序≡依赖序：S6 先于 S4，否则 postgres 的 env_file 插值会失败，
    # 且随机生成的 THIS_DB_PASSWORD 会晚于首次 initdb，导致口令与数据卷永久错配
    s0_preflight
    s1_layout
    s2_network_mode
    s3_load_images
    s5_tenant_config
    s6_render_env
    s4_start_middleware
    s7_start_app
    s8_init_tables
    s9_wait_health
    s10_handoff
    if [ "${RUN_MODE}" = "plan" ]; then
        log "plan 模式结束：以上为计划步骤，未执行任何写操作"
    else
        release_lock
        log "装配完成，后续升级走 om 页（spec §10）"
        print_perm_commands
    fi
}

main "$@"
