#!/usr/bin/env bash
# ============================================================
# 中心准备机产包脚本 —— 唯一有外网/有工具链的一环
# 方案：docs/spec/First-Deploy-Bootstrap-Spec.md §4.3、§4.4
# 产物：dist/myaps-bootstrap-<ver>-<TENANT>.tar.gz
#       内含 inbox/（images/*.tar + tenant.tar.gz + boot.env + manifest.in + host-skel/）与 scripts/bootstrap/
#       host-skel/ 是宿主骨架（docker-compose.yml / .env.example / 建表脚本）：裸机无仓库时由 S1 补齐
#
# 用法：
#   TENANT=ZEST ARCH=x86_64 ./build_deliverable.sh [git-ref]        # 完整产包
#   TENANT=ZEST DRY_RUN=1 ./build_deliverable.sh 74f52b6            # 只打印将要执行的命令
#   SKIP_BUILD=1 ./build_deliverable.sh 74f52b6                     # 复用已构建镜像，只重出包
#   TENANT=WXZJJX PROJECT_JSON=prod ./build_deliverable.sh          # 指定交付 prod 配置
#
# 产包侧的 TENANT / PROJECT_JSON 会写进包内 boot.env 的同名项（身份字段），不再取模板默认值
#
# 依赖（仅准备机需要，客户机不需要）：docker、git、tar、sha256sum
#
# 为什么值得脚本化：手工产包最常见的两个事故是「镜像 tag 与 compose 不一致」
# 和「tar 传错了机器」。前者在客户机上是 compose 联网 pull 失败（离线机直接卡死），
# 后者是 docker load 成功但起不来。两边都在这里断言掉。
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 本脚本位于 scripts/bootstrap/prepare/，项目根为上三级（注意与 assemble.sh 的二级不同）
APP_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
cd "${APP_ROOT}"

TENANT="${TENANT:?必须指定 TENANT（如 ZEST/WXZJJX），它决定 tenant.tar.gz 里装哪个目录}"
# 字符集与 assemble.sh S5 对 PROJECT_DIR 的校验同源；这里还要多挡一层：TENANT 会被写进 boot.env
[[ "${TENANT}" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "TENANT 含非法字符：${TENANT}" >&2; exit 2; }
PJ="${PROJECT_JSON:-dev}"                 # 交付时指定的租户配置名，与 boot.env 的 PROJECT_JSON 同源
# 记一下是不是显式给的：多份 json 的租户吃默认 dev 会静默交付测试账套，下面 P0 要靠这个变量拦。
# 写成就一行的 `[ -n "${PROJECT_JSON:-}" ] && PJ_EXPLICIT=1` 在本脚本（set -e）下会让条件不成立时直接退出
if [ -n "${PROJECT_JSON:-}" ]; then PJ_EXPLICIT=1; else PJ_EXPLICIT=0; fi
[[ "${PJ}" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "PROJECT_JSON 含非法字符：${PJ}" >&2; exit 2; }
ARCH="${ARCH:-x86_64}"                       # x86_64 | aarch64
GIT_REF="${1:-${GIT_REF:-$(git rev-parse --short HEAD)}}"   # 位置参数优先，也允许环境变量覆盖（测试/手工复跑）
OUT_DIR="${OUT_DIR:-${APP_ROOT}/dist}"
VER="${VER:-${GIT_REF}}"                     # 交付包版本号，默认跟 git ref
DRY_RUN="${DRY_RUN:-0}"
SKIP_BUILD="${SKIP_BUILD:-0}"
WITH_KUMA="${WITH_KUMA:-1}"                  # 0 则不投递监控面板（客户不装则省 ~200MB）
# 追加给 docker build 的参数（准备机在墙内时 apt/PyPI 走官方源会卡死，见 README「准备机产包」）
DOCKER_BUILD_ARGS="${DOCKER_BUILD_ARGS:-}"

# 镜像名必须与 compose 里的写法完全一致，改这里要同步改 docker-compose.yml
APP_IMAGE_REPO="${APP_IMAGE_REPO:-gitea.chaoge.xyz/chaoge/myaps-api}"
APP_IMAGE="${APP_IMAGE_REPO}:${GIT_REF}"
REDIS_IMAGE="${REDIS_IMAGE:-redis:7-alpine}"
POSTGRES_IMAGE="${POSTGRES_IMAGE:-postgres:16-alpine}"
KUMA_IMAGE="${KUMA_IMAGE:-louislam/uptime-kuma:1.23.13}"

HOST_OS="${HOST_OS:-linux}"                  # windows 客户仍需单独的 override 检查（spec §6.1）

case "${ARCH}" in
    x86_64)  PLATFORM="linux/amd64" ;;
    aarch64) PLATFORM="linux/arm64" ;;       # 需 buildx / QEMU，见 spec §12
    *) echo "不支持的 ARCH：${ARCH}（仅 x86_64 / aarch64）" >&2; exit 2 ;;
esac

INBOX="${OUT_DIR}/inbox"
IMAGES_DIR="${INBOX}/images"
MANIFEST="${INBOX}/manifest.in"
TENANT_PKG="${INBOX}/tenant.tar.gz"
BOOT_ENV_TPL="${APP_ROOT}/scripts/bootstrap/inbox.example/boot.env"
MANIFEST_TPL="${APP_ROOT}/scripts/bootstrap/inbox.example/manifest.in"
OUT_TARBALL="${OUT_DIR}/myaps-bootstrap-${VER}-${TENANT}-${ARCH}.tar.gz"

# 宿主骨架（inbox/host-skel/）：装配器在宿主机上真正依赖的仓库文件（spec §4.1/§6 S1）
# 裸机（无仓库工作副本）时由 S1 从这里补齐；docker-compose.windows.yml 仓库暂无（B6 未做），存在才带
HOST_SKEL_DIR="${INBOX}/host-skel"
HOST_SKEL_FILES=(docker-compose.yml .env.example scripts/migrate/staging/setup_staging_tables.sh scripts/migrate/staging/staging_tables.sql)
if [ -f "${APP_ROOT}/docker-compose.windows.yml" ]; then
    HOST_SKEL_FILES+=(docker-compose.windows.yml)
fi

log()  { printf '[build] %s\n' "$*"; }
die()  { printf '\033[0;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
run()  { if [ "${DRY_RUN}" = "1" ]; then printf '       $ %s\n' "$*"; else "$@"; fi; }

# 镜像引用 → tar 文件名（与 spec §4.1 的命名一致：去注册表前缀，: 换 -）
_tarname() {
    local ref="$1" base
    base="${ref##*/}"                        # gitea.../chaoge/myaps-api:74f52b6 → myaps-api:74f52b6
    printf '%s.tar' "$(printf '%s' "${base}" | tr ':' '-')"
}

# 镜像平台核对：aarch64 包在 x86 机上构建最容易漏这一步（load 得动但起不来）
_assert_platform() {
    local ref="$1" want="$2" got
    [ "${DRY_RUN}" = "1" ] && return 0
    got="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "${ref}" 2>/dev/null || echo unknown/unknown)"
    case "${got}" in
        "${want}") return 0 ;;
        unknown/unknown) log "警告：${ref} 未声明平台，交叉架构无法核对（旧镜像常见）" ;;
        *) die "${ref} 实际平台 ${got} ≠ 目标 ${want}（构建/pull 时没带 --platform，或 buildx 忘了 --load）" ;;
    esac
}

# ------------------------------------------------------------
# P0 清理上次产包的残留
# dist/inbox 里的旧 tar 不会被本次覆写（镜像名不同），不清就会被一起打包，
# 而 S0 的反向检查只能告警“有未登记的 tar”，拦不住“包体积翻倍”
# ------------------------------------------------------------
step_prune() {
    [ "${DRY_RUN}" = "1" ] && return 0
    [ -d "${IMAGES_DIR}" ] || return 0
    local want="${IMAGES_DIR}/$(_tarname "${APP_IMAGE}") ${IMAGES_DIR}/$(_tarname "${REDIS_IMAGE}") ${IMAGES_DIR}/$(_tarname "${POSTGRES_IMAGE}")"
    [ "${WITH_KUMA}" = "1" ] && want="${want} ${IMAGES_DIR}/$(_tarname "${KUMA_IMAGE}")"
    local f kept=0
    for f in "${IMAGES_DIR}"/*.tar; do
        [ -f "${f}" ] || continue
        case " ${want} " in *" ${f} "*) continue ;; esac
        rm -f "${f}" && kept=$((kept + 1))
    done
    [ "${kept}" -gt 0 ] && log "P0 清理上次残留的 ${kept} 个镜像 tar（架构/版本变更）"
    return 0
}

# ------------------------------------------------------------
# P1 构建 app 镜像
# ------------------------------------------------------------
step_build_image() {
    if [ "${SKIP_BUILD}" = "1" ] && docker image inspect "${APP_IMAGE}" >/dev/null 2>&1; then
        log "P1 跳过构建：${APP_IMAGE} 已存在（SKIP_BUILD=1）"
        _assert_platform "${APP_IMAGE}" "${PLATFORM}"
        return 0
    fi
    if [ "${ARCH}" = "aarch64" ]; then
        # buildx 交叉构建必须 --load，否则镜像只留在 build cache 里，docker save 拿不到
        # shellcheck disable=SC2086  # DOCKER_BUILD_ARGS 是按空格拆分的参数列表，不能整体加引号
        run docker buildx build --platform "${PLATFORM}" --load ${DOCKER_BUILD_ARGS} -t "${APP_IMAGE}" .
    else
        # shellcheck disable=SC2086
        run docker build --platform "${PLATFORM}" ${DOCKER_BUILD_ARGS} -t "${APP_IMAGE}" .
    fi
    _assert_platform "${APP_IMAGE}" "${PLATFORM}"
}

# ------------------------------------------------------------
# P2 准备中间件镜像（本地没有才 pull）
# ------------------------------------------------------------
step_pull_deps() {
    local imgs="${REDIS_IMAGE} ${POSTGRES_IMAGE}"
    [ "${WITH_KUMA}" = "1" ] && imgs="${imgs} ${KUMA_IMAGE}"
    local ref
    for ref in ${imgs}; do
        if [ "${DRY_RUN}" != "1" ] && docker image inspect "${ref}" >/dev/null 2>&1; then
            log "P2 ${ref} 已在本地，跳过 pull"
        else
            run docker pull --platform "${PLATFORM}" "${ref}"
        fi
        _assert_platform "${ref}" "${PLATFORM}"
    done
}

# ------------------------------------------------------------
# P3 导出镜像 tar（每镜像一个文件，客户机可只投部分）
# ------------------------------------------------------------
step_save_images() {
    run mkdir -p "${IMAGES_DIR}"
    local want="${APP_IMAGE} ${REDIS_IMAGE} ${POSTGRES_IMAGE}"
    [ "${WITH_KUMA}" = "1" ] && want="${want} ${KUMA_IMAGE}"
    local ref tn
    for ref in ${want}; do
        tn="${IMAGES_DIR}/$(_tarname "${ref}")"
        if [ -s "${tn}" ] && [ "${DRY_RUN}" != "1" ]; then
            log "P3 复用已导出的 $(basename "${tn}")（如需重导请删该文件）"
            continue
        fi
        run docker save -o "${tn}" "${ref}"
        [ "${DRY_RUN}" = "1" ] || log "P3 导出 $(basename "${tn}")（$(du -h "${tn}" | cut -f1)）"
    done
}

# ------------------------------------------------------------
# P0 租户配置前置校验（纯只读，必须跑在 docker build 之前）
# 以前只数“目录里有没有 json”，不知道要交付哪一个：指定 prod 而包里只有 dev.json 时
# 产包一路绿灯，到客户机 S5 才炸——这种失败得前移到产包侧，而且不能等到镜像建完才说
# ------------------------------------------------------------
check_tenant_config() {
    local src="project_files/${TENANT}"
    # 分两行写：同一句 local 里多个赋值是“先全部声明再取值”，把 jf 开在后面会拿到 unbound 的 src
    local jf="${src}/${PJ}.json"
    [ -d "${src}" ] || die "租户目录不存在：${src}"
    [ -f "${jf}" ] || die "${src} 下没有 ${PJ}.json（交付包将指定 PROJECT_JSON=${PJ}）"
    # 多份配置时不允许默默吃默认值：dev/prod 往往只差账套名而 host/port/user 是同一台库，
    # 漏写 PROJECT_JSON 产出的包在客户机上 S0 的 TCP 探测与 S3 的认证级复检全部能过，
    # 部署“成功”但连着测试账套——这条只能卡在产包第一步
    if [ "${PJ_EXPLICIT}" != "1" ]; then
        local cf cands="" n=0
        for cf in "${src}"/*.json; do
            [ -f "${cf}" ] || continue
            cands="${cands:+${cands} }$(basename "${cf}" .json)"; n=$((n + 1))
        done
        [ "${n}" -le 1 ] || die "${src} 下有 ${n} 份租户配置（${cands}）而未显式指定 PROJECT_JSON：默认只会取 dev，而它与 prod 常只差账套列表（host/port 同一台库，装配期探不出差别）。请写 PROJECT_JSON=<其中之一>，确实只有一份时才省略"
    fi
    # 报告 json 的 env 段已提供哪些业务库项：boot.env 对应项就可以留空（只查键名，不解析值）
    local k has="" short
    for k in MYAPS_DB_HOST MYAPS_DB_PORT MYAPS_DB_USER MYAPS_DB_PASSWORD MYAPS_DB_SET MYAPS_MAIN_DB; do
        if grep -qE "\"${k}\"[[:space:]]*:[[:space:]]*(\"[^\"]+\"|[0-9]+)" "${jf}"; then
            # MYAPS_MAIN_DB 不带 MYAPS_DB_ 前缀，别把前缀残留打进报告
            [ "${k}" = "MYAPS_MAIN_DB" ] && short=MAIN_DB || short="${k#MYAPS_DB_}"
            has="${has:+${has} }${short}"
        fi
    done
    log "P0 ${PJ}.json 的 env 段已提供：${has:-无}"
    [ -n "${has}" ] || log "P0 该租户 json 无业务库配置（如 CHANGDE）：boot.env 的 MYAPS_DB_* 必须填全套"
    PJ_ENV_KEYS="${has}"
}

# ------------------------------------------------------------
# P0 宿主骨架源文件前置校验（纯只读，同样跑在 docker build 之前）
# 骨架缺件要到客户机 S1 才暴露（裸机装配直接断在建表/起容器前），这里前移失败
# ------------------------------------------------------------
check_host_skel_src() {
    local rel
    for rel in "${HOST_SKEL_FILES[@]}"; do
        [ -f "${APP_ROOT}/${rel}" ] || die "宿主骨架源文件不存在：${APP_ROOT}/${rel}（裸机客户机装配依赖它补齐）"
    done
    log "P0 宿主骨架源文件齐全：${HOST_SKEL_FILES[*]}（${#HOST_SKEL_FILES[@]} 个）"
}

# ------------------------------------------------------------
# P4 打包租户配置
# 只装 project_files/<TENANT>：其他租户的目录进包等于泄露别客户数据
# ------------------------------------------------------------
step_pack_tenant() {
    local src="project_files/${TENANT}"
    # dev.json 必须进包：.dockerignore 把它排除在镜像外，客户机只能从宿主机挂载拿
    # 但编译缓存不能进包：工作区的 __pycache__ 是本地跑出来的 .pyc，跟源码版本无关地跟着交付物走
    # （tar 的 --exclude 默认 no-anchored，`__pycache__` 能命中任意层级的该目录，命中即整目录跳过）
    run tar -czf "${TENANT_PKG}" --exclude='__pycache__' --exclude='*.py[co]' -C project_files "${TENANT}"
    log "P4 租户包：${src} → $(basename "${TENANT_PKG}")"
}

# ------------------------------------------------------------
# P4.5 打包宿主骨架（inbox/host-skel/）
# 让没有仓库工作副本的裸机客户机也能完成 S1 补齐；只装装配器依赖的宿主文件，其余仓库代码不进包
# ------------------------------------------------------------
step_pack_host_skel() {
    if [ "${DRY_RUN}" = "1" ]; then
        log "P4.5 (dry-run) 将打包宿主骨架 ${#HOST_SKEL_FILES[@]} 个文件 → inbox/host-skel/"
        return 0
    fi
    rm -rf "${HOST_SKEL_DIR}"
    local rel
    for rel in "${HOST_SKEL_FILES[@]}"; do
        mkdir -p "${HOST_SKEL_DIR}/$(dirname "${rel}")"
        cp "${APP_ROOT}/${rel}" "${HOST_SKEL_DIR}/${rel}"
    done
    log "P4.5 宿主骨架：${#HOST_SKEL_FILES[@]} 个文件 → inbox/host-skel/（裸机无仓库时由 S1 补齐）"
}

# ------------------------------------------------------------
# P5 生成 manifest.in
# 模板里的 sha256 占位值（全 0）会被 S0 当作未校验处理，所以这里必须算真值
# ------------------------------------------------------------
step_write_manifest() {
    [ -f "${MANIFEST_TPL}" ] || die "缺少 manifest 模板：${MANIFEST_TPL}"
    if [ "${DRY_RUN}" = "1" ]; then
        log "P5 (dry-run) 将生成 ${MANIFEST}（sha256 正式产包时计算）"
        [ -f "${INBOX}/boot.env" ] || log "P5 (dry-run) 将放置 boot.env 模板（PROJECT_DIR/PROJECT_JSON 由本次产包参数注入，业务库六项可留空走租户 json）"
        return 0
    fi
    local built_at; built_at="$(date +%Y%m%dT%H%M)"
    local f line rel

    {
        printf '[package]\n'
        printf 'ver=%s\n' "${VER}"
        printf 'built_at=%s\n' "${built_at}"
        printf 'builder=prepare/build_deliverable.sh\n'
        printf 'git_head=%s\n' "${GIT_REF}"
        printf '\n[target]\narch=%s\nhost_os=%s\n' "${ARCH}" "${HOST_OS}"
        printf '\n[image]\n'
        printf 'app=%s\nplatform=%s\n' "${APP_IMAGE}" "${PLATFORM}"
        printf 'redis=%s\npostgres=%s\n' "${REDIS_IMAGE}" "${POSTGRES_IMAGE}"
        [ "${WITH_KUMA}" = "1" ] && printf 'uptime_kuma=%s\n' "${KUMA_IMAGE}"
        printf '\n[files]\n'
        # 键相对 inbox/，与 S0 `_pf_checksums` 的拼接方式一致（images/xxx.tar）
        # boot.env 不登记：现场必须改它，登记了反而会在 S0 被当作篡改而中止
        for f in "${IMAGES_DIR}"/*.tar; do
            [ -f "${f}" ] || continue
            printf 'images/%s=sha256:%s\n' "$(basename "${f}")" "$(sha256sum "${f}" | cut -d' ' -f1)"
        done
        if [ -f "${TENANT_PKG}" ]; then
            printf 'tenant.tar.gz=sha256:%s\n' "$(sha256sum "${TENANT_PKG}" | cut -d' ' -f1)"
        fi
        # 宿主骨架逐个登记真值：S0 校验 + 反向检出未登记文件；S1 只补登记过的条目
        for rel in "${HOST_SKEL_FILES[@]}"; do
            printf 'host-skel/%s=sha256:%s\n' "${rel}" "$(sha256sum "${HOST_SKEL_DIR}/${rel}" | cut -d' ' -f1)"
        done
    } > "${MANIFEST}"

    # boot.env 随包下发，现场只改 5~8 项（缺了它装配器会在 S6 停住）
    # 先记一下 boot.env 是不是本次刚放下来的：模板自带示例租户值，刚放的不能算跨租户残留
    local pre_existing=0
    [ -f "${INBOX}/boot.env" ] && pre_existing=1
    if [ -f "${BOOT_ENV_TPL}" ] && [ "${pre_existing}" = "0" ]; then
        run cp "${BOOT_ENV_TPL}" "${INBOX}/boot.env"
        log "P5 已放置 boot.env 模板（业务库六项可整行留空，具体见下方可留空项提示）"
    fi
    # 包级身份字段只能由产包参数派生（PROJECT_DIR 必须与 tenant.tar.gz 里的目录名一致），
    # 不能听模板默认值，也不能沿用上一次产包留下的值
    if [ -f "${INBOX}/boot.env" ]; then
        local idpair idk want
        for idpair in "PROJECT_DIR=${TENANT}" "PROJECT_JSON=${PJ}"; do
            idk="${idpair%%=*}"; want="${idpair#*=}"
            local idv
            idv="$(grep -E "^[[:space:]]*${idk}[[:space:]]*=" "${INBOX}/boot.env" | tail -1 | cut -d= -f2- || true)"
            # 放置逻辑是「缺了才放」而 dist/inbox 是准备机的跨租户暂存区：换 TENANT 重产时旧 boot.env
            # 会原样进包，而模板里的 MYAPS_DB_* 全是租户专属真值。所以身份不符必须先停，
            # 只改 PROJECT_DIR 反而会造出「租户名对、库配置是别家」的包，比现在更难查
            if [ "${pre_existing}" = "1" ] && [ -n "${idv}" ] && [ "${idv}" != "${want}" ]; then
                die "boot.env 残留上一轮的 ${idk}=${idv}（本次 ${want}）：MYAPS_DB_* 很可能还是旧租户的值，请删掉 ${INBOX}/boot.env 后重产并重新填写"
            fi
            run sed -i "s|^${idk}[[:space:]]*=.*|${idk}=${want}|" "${INBOX}/boot.env"
            # 回读确认：现场把该行删了时 sed 无匹配会静默通过，缺 PROJECT_DIR 要到客户机 S6 才炸
            grep -qE "^${idk}=${want}\$" "${INBOX}/boot.env" \
                || printf '%s=%s\n' "${idk}" "${want}" >> "${INBOX}/boot.env"
        done
        log "P5 boot.env 身份字段：PROJECT_DIR=${TENANT} PROJECT_JSON=${PJ}"
        # 现场填写指引：能从租户 json 兜底的项直接留空，免得交付人把 json 里的值抄一遍又抄错
        if [ -n "${PJ_ENV_KEYS:-}" ]; then
            log "P5 boot.env 可留空项（${PJ}.json 已提供 ${PJ_ENV_KEYS}）"
        else
            log "P5 ${PJ}.json 无业务库配置，boot.env 的 MYAPS_DB_* 六项必须人工填齐"
        fi
    fi
    log "P5 manifest.in 已生成（arch=${ARCH} platform=${PLATFORM}）"
    line="$(grep -E '^images/' "${MANIFEST}" | head -1 || true)"
    log "P5 校验和样例：${line:-未写出（images/ 为空？）}"
}

# ------------------------------------------------------------
# P6 组装交付 tar.gz
# 同时带 scripts/bootstrap：客户机的装配器与本次交付包必须同版本，否则排障时对不上
# ------------------------------------------------------------
step_pack_all() {
    local stage="${OUT_DIR}/pkg"
    run rm -rf "${stage}"
    run mkdir -p "${stage}/scripts"
    run cp -r "${INBOX}" "${stage}/inbox"
    run cp -r scripts/bootstrap "${stage}/scripts/bootstrap"
    # 自检脚本与开发期产物不进交付包（客户机没有桩 docker，跑了也没意义）
    run rm -rf "${stage}/scripts/bootstrap/selftest"
    if [ "${DRY_RUN}" = "1" ]; then
        log "P6 (dry-run) 将输出 ${OUT_TARBALL}"
        return 0
    fi
    # -C 两段式：inbox 来自暂存目录，scripts/bootstrap 来自仓库，解包后仍是 inbox/ + scripts/bootstrap/
    tar -czf "${OUT_TARBALL}" -C "${stage}" inbox scripts
    run rm -rf "${stage}"
    log "P6 交付包：$(basename "${OUT_TARBALL}")（$(du -h "${OUT_TARBALL}" | cut -f1)）"
    log "P6 现场动作：tar -xzf $(basename "${OUT_TARBALL}") -C /opt/myaps_api && /opt/myaps_api/scripts/bootstrap/assemble.sh"
}

main() {
    command -v docker >/dev/null 2>&1 || die "准备机缺少 docker"
    command -v git >/dev/null 2>&1    || die "准备机缺少 git（需要 git_head 溯源）"
    command -v sha256sum >/dev/null 2>&1 || die "准备机缺少 sha256sum（coreutils）"
    [ -f "docker-compose.yml" ]     || die "不在项目根：缺 docker-compose.yml"
    [ -f "${BOOT_ENV_TPL}" ]        || die "缺少 boot.env 模板：${BOOT_ENV_TPL}"

    # compose 里 app 服务靠 ${DOCKER_IMAGE} 取镜像，交付包的 DOCKER_IMAGE 由装配器 S6 写入，
    # 这里只保证默认值不会把客户机引向联网拉取（compose 默认 tag 与本次 ref 不同属正常，仅提示）
    local compose_default
    compose_default="$(grep -oE '\$\{DOCKER_IMAGE:-[^}]+\}' docker-compose.yml | head -1 | sed 's/.*:-//; s/}//' || true)"
    if [ -n "${compose_default}" ] && [ "${compose_default}" != "${APP_IMAGE}" ]; then
        log "提示：compose 默认值 ${compose_default} 不在本包内，靠 S6 写 DOCKER_IMAGE 兜住（离线机若 .env 丢失会 pull 失败）"
    fi
    [ -f "docker-compose.windows.yml" ] || [ "${HOST_OS}" != "windows" ] \
        || die "HOST_OS=windows 但仓库缺 docker-compose.windows.yml（spec §6.1）"

    log "租户=${TENANT} 架构=${ARCH}(${PLATFORM}) ref=${GIT_REF} ver=${VER} 输出=${OUT_DIR}"
    [ "${DRY_RUN}" = "1" ] && log "DRY_RUN=1：只打印命令，不落盘" || mkdir -p "${INBOX}/images"

    check_tenant_config        # 只读校验先跑，缺配置就别白费一次镜像构建
    check_host_skel_src
    step_prune
    step_build_image
    step_pull_deps
    step_save_images
    step_pack_tenant
    step_pack_host_skel
    step_write_manifest
    step_pack_all
    [ "${DRY_RUN}" = "1" ] || log "产包完成：${OUT_TARBALL}"
}

main "$@"
