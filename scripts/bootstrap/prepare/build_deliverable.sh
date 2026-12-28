#!/usr/bin/env bash
# ============================================================
# 中心准备机产包脚本 —— 唯一有外网/有工具链的一环
# 方案：docs/spec/First-Deploy-Bootstrap-Spec.md §4.3、§4.4
# 产物：dist/myaps-bootstrap-<ver>-<TENANT>.tar.gz
#       内含 inbox/（images/*.tar + tenant.tar.gz + boot.env + manifest.in）与 scripts/bootstrap/
#
# 用法：
#   TENANT=ZEST ARCH=x86_64 ./build_deliverable.sh [git-ref]        # 完整产包
#   TENANT=ZEST DRY_RUN=1 ./build_deliverable.sh 74f52b6            # 只打印将要执行的命令
#   SKIP_BUILD=1 ./build_deliverable.sh 74f52b6                     # 复用已构建镜像，只重出包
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
# P4 打包租户配置
# 只装 project_files/<TENANT>：其他租户的目录进包等于泄露别客户数据
# ------------------------------------------------------------
step_pack_tenant() {
    local src="project_files/${TENANT}"
    [ -d "${src}" ] || die "租户目录不存在：${src}"
    if [ "${DRY_RUN}" != "1" ]; then
        local njson; njson="$(find "${src}" -maxdepth 1 -name '*.json' | wc -l)"
        [ "${njson}" -gt 0 ] || die "${src} 下没有 *.json 配置文件（boot.env 的 PROJECT_JSON 将无处取值）"
    fi
    # dev.json 必须进包：.dockerignore 把它排除在镜像外，客户机只能从宿主机挂载拿
    # 但编译缓存不能进包：工作区的 __pycache__ 是本地跑出来的 .pyc，跟源码版本无关地跟着交付物走
    # （tar 的 --exclude 默认 no-anchored，`__pycache__` 能命中任意层级的该目录，命中即整目录跳过）
    run tar -czf "${TENANT_PKG}" --exclude='__pycache__' --exclude='*.py[co]' -C project_files "${TENANT}"
    log "P4 租户包：${src} → $(basename "${TENANT_PKG}")"
}

# ------------------------------------------------------------
# P5 生成 manifest.in
# 模板里的 sha256 占位值（全 0）会被 S0 当作未校验处理，所以这里必须算真值
# ------------------------------------------------------------
step_write_manifest() {
    [ -f "${MANIFEST_TPL}" ] || die "缺少 manifest 模板：${MANIFEST_TPL}"
    if [ "${DRY_RUN}" = "1" ]; then
        log "P5 (dry-run) 将生成 ${MANIFEST}（sha256 正式产包时计算）"
        [ -f "${INBOX}/boot.env" ] || log "P5 (dry-run) 将放置 boot.env 模板供现场填写"
        return 0
    fi
    local built_at; built_at="$(date +%Y%m%dT%H%M)"
    local f line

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
    } > "${MANIFEST}"

    # boot.env 随包下发，现场只改 5~8 项（缺了它装配器会在 S6 停住）
    if [ -f "${BOOT_ENV_TPL}" ] && [ ! -f "${INBOX}/boot.env" ]; then
        run cp "${BOOT_ENV_TPL}" "${INBOX}/boot.env"
        log "P5 已放置 boot.env 模板，交付前请填 MYAPS_DB_* 与 PROJECT_DIR"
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

    step_prune
    step_build_image
    step_pull_deps
    step_save_images
    step_pack_tenant
    step_write_manifest
    step_pack_all
    [ "${DRY_RUN}" = "1" ] || log "产包完成：${OUT_TARBALL}"
}

main "$@"
