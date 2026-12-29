#!/usr/bin/env bash
# ============================================================
# 首次部署前置自检（S0）
# 判据表：docs/spec/First-Deploy-Bootstrap-Spec.md §7
# 原则：S0 全程只读，任一断言不过即中止，不留任何副作用
#
# 被 assemble.sh 以 source 方式引入，勿直接执行。
# 返回约定：0 = 通过；2 = 断言失败（中止）；3 = 该项尚未实现
# 调用约定：上层必须写 `f || rc=$?` 接单——`set -e` 下裸调时，失败分支里的 _pf_fail 会直接终止脚本而非返回 2
# ============================================================

_pf_ok()   { printf '  \033[0;32m✓\033[0m %s\n' "$*"; }
_pf_warn() { printf '  \033[0;33m!\033[0m %s\n' "$*"; }   # 告警不中止
_pf_fail() { printf '  \033[0;31m✗\033[0m %s\n' "$*" >&2; return 2; }
_pf_todo() { printf '  \033[0;36m…\033[0m %s（未实现）\n' "$*"; return 3; }

# ------------------------------------------------------------
# 解析助手（纯只读）。被 assemble.sh source，故路径变量从调用方继承
# ------------------------------------------------------------
: "${APP_ROOT:?preflight.sh 需在 assemble.sh 之后 source}"
: "${INBOX_DIR:=${APP_ROOT}/inbox}"
: "${MANIFEST_IN:=${INBOX_DIR}/manifest.in}"
: "${ENV_FILE:=${APP_ROOT}/.env}"
BOOT_ENV="${BOOT_ENV:-${INBOX_DIR}/boot.env}"
HOST_SKEL_DIR="${HOST_SKEL_DIR:-${INBOX_DIR}/host-skel}"
# compose 文件解析：显式传入优先；部署根有仓库工作副本就用部署根的；
# 裸机（无仓库）在 S0 阶段部署根还没有它，退到交付包骨架 inbox/host-skel（S1 随后补到部署根）；
# 两处都没有时仍指向部署根，由 _pf_host_files / _pf_permission 报缺失
if [ -z "${COMPOSE_FILE:-}" ]; then
    if [ -f "${APP_ROOT}/docker-compose.yml" ]; then
        COMPOSE_FILE="${APP_ROOT}/docker-compose.yml"
    elif [ -f "${HOST_SKEL_DIR}/docker-compose.yml" ]; then
        COMPOSE_FILE="${HOST_SKEL_DIR}/docker-compose.yml"
    else
        COMPOSE_FILE="${APP_ROOT}/docker-compose.yml"
    fi
fi

# manifest.in 指定 section → "key<TAB>value"
_manifest_section() {
    local sec="${1:-image}"
    [ -f "${MANIFEST_IN}" ] || return 1
    awk -v want="${sec}" '
        /\r/ { gsub(/\r/, "") }
        /^[[:space:]]*#/ { next }
        /^[[:space:]]*\[/ {
            h = $0; gsub(/[[:space:]]|\[|\]/, "", h); inseg = (h == want) ? 1 : 0; next
        }
        # 键允许路径形式（[files] 段是 images/xxx.tar），不能只限标识符
        inseg && /^[[:space:]]*[A-Za-z0-9_./-]+[[:space:]]*=/ {
            k = $0; gsub(/^[[:space:]]+/, "", k); sub(/[[:space:]]*=.*$/, "", k)
            v = $0; sub(/^[^=]*=/, "", v); sub(/[[:space:]]*#.*$/, "", v)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
            printf "%s\t%s\n", k, v
        }
    ' "${MANIFEST_IN}"
}
# 取单值：_manifest_get <section> <key>
_manifest_get() {
    _manifest_section "${1:-image}" | awk -F'\t' -v k="${2:-}" '$1 == k { print $2; exit }'
}
_manifest_images() { _manifest_section image; }

# 载入 manifest [image] 段到并行数组（不用关联数组，便于按 key 保序与空值判断）
_MANIFEST_KEYS=(); _MANIFEST_VALUES=()
_load_manifest_images() {
    _MANIFEST_KEYS=(); _MANIFEST_VALUES=()
    local k v
    while IFS=$'\t' read -r k v; do
        [ -n "${k:-}" ] || continue
        _MANIFEST_KEYS+=("${k}"); _MANIFEST_VALUES+=("${v:-}")
    done < <(_manifest_images || true)
}
_manifest_val() {
    local want="$1" i
    for i in "${!_MANIFEST_KEYS[@]}"; do
        [ "${_MANIFEST_KEYS[$i]}" = "${want}" ] && { printf '%s' "${_MANIFEST_VALUES[$i]}"; return 0; }
    done
    return 1
}
_manifest_has() {
    local want="$1" i
    [ -n "${want}" ] || return 1
    for i in "${!_MANIFEST_VALUES[@]}"; do
        [ "${_MANIFEST_VALUES[$i]}" = "${want}" ] && return 0
    done
    return 1
}

# docker-compose.yml → "service<TAB>image_ref"；服务名按 2 空格缩进识别，忽略注释与空值
_compose_image_refs() {
    local file="${1:-${COMPOSE_FILE}}"
    [ -f "${file}" ] || return 1
    awk '
        /\r/ { gsub(/\r/, "") }
        /^[[:space:]]*#/ { next }
        /^services[[:space:]]*:[[:space:]]*$/ { insvc = 1; next }
        /^[^[:space:]#]/ { insvc = 0 }
        insvc && /^  [A-Za-z0-9_.-]+[[:space:]]*:[[:space:]]*$/ {
            svc = $0; gsub(/^[[:space:]]+/, "", svc); sub(/[[:space:]]*:.*$/, "", svc); next
        }
        insvc && /^[[:space:]]+image[[:space:]]*:/ {
            ref = $0; sub(/^[[:space:]]*image[[:space:]]*:[[:space:]]*/, "", ref)
            sub(/[[:space:]]*#.*$/, "", ref); gsub(/^[[:space:]]+|[[:space:]]+$/, "", ref)
            if (ref != "") printf "%s\t%s\n", svc, ref
        }
    ' "${file}"
}

_ref_var()     { [[ "$1" =~ ^\$\{([A-Za-z_][A-Za-z0-9_]*)(:-.*)?\}$ ]] && printf '%s' "${BASH_REMATCH[1]}"; }

# 某服务的 depends_on 列表（兼容 map 与 list 两种写法，按缩进判定条目边界）
_compose_deps() {
    awk -v tgt="${2:-app}" '
        /\r/ { gsub(/\r/, "") }
        /^[[:space:]]*#/ { next }
        {
            line = $0; gsub(/^[[:space:]]+|[[:space:]]+$/, "", line)
            if (line == "") next
            ind = match($0, /[^[:space:]]/) - 1
            if (ind == 2 && line ~ /^[A-Za-z0-9_.-]+:[[:space:]]*$/) {
                svc = line; sub(/:.*$/, "", svc); indep = 0; depind = -1; next
            }
            if (svc != tgt) next
            if (indep == 0 && line == "depends_on:") { indep = 1; depind = ind; depind2 = -1; next }
            if (indep == 1) {
                if (ind <= depind) { indep = 0; next }
                if (depind2 < 0) depind2 = ind
                if (ind == depind2) {
                    if (line ~ /^-[[:space:]]*/) { gsub(/^-[[:space:]]*/, "", line); print line }
                    else { sub(/:.*$/, "", line); print line }
                }
            }
        }
    ' "${1:-${COMPOSE_FILE}}"
}

# 某服务的顶层标量配置值：_compose_svc_value <服务名> <键>
# 必须限定在服务块内取，`grep -m1 container_name` 会命中 redis 的 myaps_redis
_compose_svc_value() {
    awk -v tgt="${1:-app}" -v want="${2:-}" '
        /\r/ { gsub(/\r/, "") }
        /^[[:space:]]*#/ { next }
        {
            line = $0; gsub(/^[[:space:]]+|[[:space:]]+$/, "", line)
            if (line == "") next
            ind = match($0, /[^[:space:]]/) - 1
            if (ind == 2 && line ~ /^[A-Za-z0-9_.-]+:[[:space:]]*$/) {
                svc = line; sub(/:.*$/, "", svc); next
            }
            if (svc == tgt && ind == 4) {
                k = line; sub(/:.*$/, "", k)
                if (k == want) { sub(/^[^:]*:[[:space:]]*/, "", line); print line; exit }
            }
        }
    ' "${COMPOSE_FILE:-${APP_ROOT}/docker-compose.yml}"
}

_ref_default() { [[ "$1" =~ ^\$\{[A-Za-z_][A-Za-z0-9_]*:-(.*)\}$ ]]  && printf '%s' "${BASH_REMATCH[1]}"; }

# boot.env 取值：仅用于不含空格/特殊字符的配置项（host/port/name）；口令不解析值
_boot_get() {
    local key="$1" line val
    [ -f "${BOOT_ENV}" ] || return 1
    line="$(grep -E "^[[:space:]]*${key}[[:space:]]*=" "${BOOT_ENV}" | tail -1 || true)"
    [ -n "${line}" ] || return 1
    val="${line#*=}"
    # 只剥“由空白引出的行尾注释”：无条件 ${val%%#*} 会把 ab#cd 这类口令截成 ab，
    # 而 S6 正是拿这个返回值写进 .env 的 → 静默写错口令，现场只看到鉴权失败查不到根因
    val="$(printf '%s' "${val}" | sed 's/[[:space:]]#.*$//')"
    val="$(printf '%s' "${val}" | tr -d '[:space:]')"
    [ -n "${val}" ] || return 1
    printf '%s' "${val}"
}

# 示例占位值词表：全仓只留这一份（S0 预检与 S6 渲染同源），
# 分两处写必然漂——一边放行一边拦，现场看到的就是“相矛盾的两条结论”
_env_is_placeholder() {
    case "$1" in
        ""|your_password|your-admin-password|your-api-key-here|YOUR_PROJECT_DIR|CHANGEME|changeme|CHANGE_ME|change_me|your-aps-host) return 0 ;;
    esac
    return 1
}

# boot.env 里出现过的键（S6 透传未显式映射的对接项用，保留文件原有顺序）
_boot_keys() {
    [ -f "${BOOT_ENV}" ] || return 1
    grep -E "^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*[[:space:]]*=" "${BOOT_ENV}" \
        | sed 's/[[:space:]]*=.*//' | awk '!seen[$0]++'
}

# ------------------------------------------------------------
# 租户 json 的 env 段：boot.env 留空时的兜底源（spec §5 配置模型）
# S0 时租户目录还没解包（S5 才解），所以只从 inbox/tenant.tar.gz 里抽单个 json；
# 壳侧只判断“键名在不在”，不在 bash 里解析 JSON 值——取值的合并语义交给
# 容器内 python（与 core/settings.py 的 os.getenv(k) or json["env"][k] 同源）
# ------------------------------------------------------------

# 从租户包里抽 ${PJ}.json 到 storage/（含明文口令，所以 umask 077）
_tenant_json_prepare() {
    local pkg="${INBOX_DIR}/tenant.tar.gz" pdir pj
    TENANT_JSON_EXTRACT="${TENANT_JSON_EXTRACT:-${STORAGE_DIR:-${APP_ROOT}/storage}/.tenant_json.env}"
    TENANT_JSON_MEMBER=""
    [ -f "${pkg}" ] || return 1
    pdir="$(_boot_get PROJECT_DIR || true)"; [ -n "${pdir}" ] || return 1
    # 与 build_deliverable.sh 的 TENANT / assemble.sh S5 的 PROJECT_DIR 校验同源；
    # pdir 要进 grep -E 正则，不限死字符集的话元字符会宽匹配抽错 json
    [[ "${pdir}" =~ ^[A-Za-z0-9_-]+$ ]] || return 1
    pj="$(_boot_get PROJECT_JSON || true)"; pj="${pj:-dev}"
    [[ "${pj}" =~ ^[A-Za-z0-9_-]+$ ]] || return 1
    # 兼容两种打包形态（与 assemble.sh S5 一致）：project_files/<T>/<pj>.json 与 <T>/<pj>.json
    TENANT_JSON_MEMBER="$(tar -tzf "${pkg}" 2>/dev/null | grep -E "(^|/)${pdir}/${pj}\.json$" | head -1 || true)"
    [ -n "${TENANT_JSON_MEMBER}" ] || \
        TENANT_JSON_MEMBER="$(tar -tzf "${pkg}" 2>/dev/null | grep -E "^${pj}\.json$" | head -1 || true)"
    [ -n "${TENANT_JSON_MEMBER}" ] || return 1
    mkdir -p "${STORAGE_DIR:-${APP_ROOT}/storage}" 2>/dev/null || return 1
    ( umask 077; tar -xzOf "${pkg}" "${TENANT_JSON_MEMBER}" > "${TENANT_JSON_EXTRACT}" ) 2>/dev/null || return 1
    # 抽取件只抽一次，S0 与 S3 会各调一次，报声只在首次——否则带明文路径的日志会重复刷屏
    if [ -z "${TENANT_JSON_PREPARED:-}" ]; then
        # 这份抽取件带明文口令，且 storage/ 是挂进 app 容器的，所以必须报清权限与寿命（S3 复检完由 assemble.sh 删）
        _pf_ok "已抽出 ${TENANT_JSON_MEMBER} → ${TENANT_JSON_EXTRACT}（权限 $(stat -c %a "${TENANT_JSON_EXTRACT}" 2>/dev/null || echo '?')，仅供 S0/S3 兜底校验，S3 后删除）"
        TENANT_JSON_PREPARED=1
    fi
    return 0
}

# 该键在租户 json 的 env 段里是否真有值（null / 空串算没有，与 settings.py 的 or 一致）
# 注：不卡 env 块边界，因为 MYAPS_DB_* 只会出现在 env 段；真出现在别处属于配置异常
_tenant_json_has() {
    local key="$1"
    [ -f "${TENANT_JSON_EXTRACT:-}" ] || return 1
    grep -qE "\"${key}\"[[:space:]]*:[[:space:]]*(\"[^\"]+\"|[0-9]+)" "${TENANT_JSON_EXTRACT}"
}

# 主机视角 TCP 探测：纯 bash /dev/tcp，不依赖 nc/telnet（客户机没这些）
_tcp_probe() {
    local host="$1" port="$2" limit="${3:-3}"
    if command -v timeout >/dev/null 2>&1; then
        timeout "${limit}" bash -c "exec 3<>\"/dev/tcp/${host}/${port}\"" >/dev/null 2>&1
        return $?
    fi
    bash -c "exec 3<>\"/dev/tcp/${host}/${port}\"" >/dev/null 2>&1 &
    local pid=$! i=0
    while [ "${i}" -lt "${limit}" ]; do
        if ! kill -0 "${pid}" 2>/dev/null; then
            wait "${pid}" 2>/dev/null; return $?
        fi
        sleep 1; i=$((i + 1))
    done
    kill "${pid}" 2>/dev/null || true
    wait "${pid}" 2>/dev/null || true
    return 124
}

_server_os() { docker info --format '{{.Server.Os}}' 2>/dev/null | tr -d '[:space:]' || true; }

# 架构名归一：docker 用 amd64/arm64，uname 与 docker info 用 x86_64/aarch64
_norm_arch() {
    case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
        x86_64|amd64)           printf 'amd64' ;;
        aarch64|arm64)          printf 'arm64' ;;
        armv7l|arm32v7)         printf 'arm' ;;
        "")                     printf 'unknown' ;;
        *)                      printf '%s' "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" ;;
    esac
}
# 真正决定容器能否跑的是 daemon 报告的架构；uname 用于交叉验证（不等价即存在模拟层）
_host_arch()    { _norm_arch "$(docker info --format '{{.Architecture}}' 2>/dev/null | tr -d '[:space:]')"; }
_machine_arch() { _norm_arch "$(uname -m 2>/dev/null | tr -d '[:space:]')"; }

# 不 load 就取出 docker-save tar 内镜像的 os/arch（manifest.json → <config>.json）。
# 代价是把 tar 流读两遍（交付包共 ~200MB，秒级），换掉“装完才发现架构错”。
_tar_osarch() {
    local t="$1" cfg json os arch
    [ -f "${t}" ] || return 1
    command -v tar >/dev/null 2>&1 || return 1
    cfg="$(tar -xOf "${t}" manifest.json 2>/dev/null \
          | grep -o '"Config"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/' || true)"
    [ -n "${cfg}" ] || return 1
    json="$(tar -xOf "${t}" "${cfg}" 2>/dev/null)"
    [ -n "${json}" ] || return 1
    os="$(printf '%s' "${json}"   | grep -o '"os"[[:space:]]*:[[:space:]]*"[^"]*"'                  | head -1 | sed 's/.*"\([^"]*\)"$/\1/' || true)"
    arch="$(printf '%s' "${json}" | grep -o '"architecture"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/' || true)"
    [ -n "${os}" ] && [ -n "${arch}" ] || return 1
    printf '%s/%s' "${os}" "${arch}"
}

# 宿主机 LISTEN 端口集合：纯 /proc 实现（客户机不保证有 ss/netstat）。
# /proc/net/tcp 的 local_address 尾段是十六进制端口，状态 0A = LISTEN；strtonum 为 gawk 专有，故手写换算。
_listening_ports() {
    if [ -r /proc/net/tcp ] || [ -r /proc/net/tcp6 ]; then
        awk '
            function hex2dec(s,  i, n, c) {
                n = 0; s = toupper(s)
                for (i = 1; i <= length(s); i++) {
                    # index() 是 1 基，十六进制位值 = 位置 - 1（漏减会使 0016 算成 4391 而非 22）
                    c = substr(s, i, 1); n = n * 16 + index("0123456789ABCDEF", c) - 1
                }
                return n
            }
            FNR > 1 && $4 == "0A" { split($2, a, ":"); print hex2dec(a[2]) }
        ' /proc/net/tcp /proc/net/tcp6 2>/dev/null | sort -n -u
        return 0
    fi
    if command -v ss >/dev/null 2>&1; then
        ss -ltnH 2>/dev/null | sed 's/.*[[:space:]]//; s/.*://' | grep -E '^[0-9]+$' | sort -n -u
        return 0
    fi
    command -v netstat >/dev/null 2>&1 || return 1
    netstat -ltn 2>/dev/null | awk '$6 == "LISTEN" { print $4 }' | sed 's/.*://' | grep -E '^[0-9]+$' | sort -n -u
}

# ---- 已实现 ----
#   宿主文件 / docker 可用性 / 架构匹配 / sha256 完整性 / 镜像名一致性 / 端口占用 / MySQL 可达 /
#   资源余量 / 权限可写性 / om 交接前提
#   辅助入口：pf_mysql_container_probe（S3 后的认证级复检）、om_handoff_probe（S9/S10 后端视角对账）

# 容器名从 compose 的 app 服务块 container_name 取（默认 myaps_api，下划线）
_container_name() {
    local raw
    raw="$(_compose_svc_value app container_name || true)"
    [[ "${raw}" =~ ^\$\{[A-Za-z_][A-Za-z0-9_]*:-(.*)\}$ ]] && raw="${BASH_REMATCH[1]}"
    printf '%s' "${raw:-myaps_api}"
}

# 阈值可环境变量覆盖（开发机内存常年不足 2GB，需要能跑通完整链路）；默认值即 spec §7 的生产口径
PF_MIN_DISK_GB="${PF_MIN_DISK_GB:-6}"
PF_MIN_MEM_MB="${PF_MIN_MEM_MB:-2048}"

_pf_docker_available() {
    command -v docker >/dev/null 2>&1 || { _pf_fail "docker CLI 不存在"; return $?; }
    docker info >/dev/null 2>&1 || { _pf_fail "docker daemon 无应答（Engine 未启动/权限不足）"; return $?; }
    docker compose version >/dev/null 2>&1 \
        || { _pf_fail "缺少 Compose V2 插件（docker compose）；国产化 OS 需按 spec §12 降级 docker-compose"; return $?; }
    _pf_ok "docker + compose V2 可用：server=$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo unknown)"
}

# ---- 以下断言已实现 ----

# ---- 断言：架构匹配（spec §7：容器化后唯一剩下的产物绑定项）----
# 三个来源交叉：manifest [target].arch / manifest [image].platform / tar 内实际 architecture
_pf_arch_match() {
    local want_arch host_arch machine_arch want_platform
    want_arch="$( _norm_arch "$(_manifest_get target arch || true)" )"
    host_arch="$(_host_arch)"
    machine_arch="$(_machine_arch)"

    [ "${host_arch}" != "unknown" ] || { _pf_fail "取不到 Docker daemon 架构（docker info Architecture 为空）"; return $?; }
    if [ "${host_arch}" != "${machine_arch}" ]; then
        _pf_warn "daemon=${host_arch} 与 uname -m=${machine_arch} 不一致——存在模拟层（QEMU/Rosetta），镜像能 load 但性能与稳定性不可靠"
    fi

    if [ "${want_arch}" = "unknown" ]; then
        _pf_fail "manifest.in 缺 [target].arch，无法判断这个包是给哪种机器的"
        return $?
    fi
    if [ "${want_arch}" != "${host_arch}" ]; then
        _pf_fail "架构不匹配：交付包 target.arch=${want_arch}，本机 Docker daemon=${host_arch}"
        return $?
    fi
    _pf_ok "包目标架构 ${want_arch} 与本机一致（daemon=${host_arch}, uname=${machine_arch}）"

    want_platform="$(_manifest_get image platform || true)"
    if [ -n "${want_platform}" ]; then
        case "${want_platform}" in
            */"${host_arch}") _pf_ok "manifest platform=${want_platform} 与本机匹配" ;;
            *) _pf_fail "manifest.in [image].platform=${want_platform} 与本机 linux/${host_arch} 不符（产包参数写错）"; return $? ;;
        esac
    else
        _pf_warn "manifest.in 未声明 [image].platform，跳过该交叉项"
    fi

    # 逐包读 tar 内元数据（不依赖 load，S0 就能拦下错架构包）
    local f got n=0
    for f in "${INBOX_DIR}"/images/*.tar; do
        [ -f "${f}" ] || continue
        n=$((n + 1))
        got="$( _tar_osarch "${f}" || true )"
        if [ -z "${got}" ]; then
            _pf_warn "$(basename "${f}")：读不到 tar 内 config 的 os/arch（非 docker-save 布局或 OCI index）→ 推迟到 S3 load 后 docker image inspect 校验"
        elif [ "${got}" = "linux/${host_arch}" ]; then
            _pf_ok "$(basename "${f}")：${got}"
        else
            _pf_fail "$(basename "${f}") 内实际是 ${got}，本机只能跑 linux/${host_arch}"
            return $?
        fi
    done
    [ "${n}" -gt 0 ] || _pf_warn "${INBOX_DIR}/images/ 下没有 .tar——首次部署应当有 app + 中间件镜像包"
    _pf_ok "架构检查完成（共 ${n} 个镜像包）"
}

# ---- 断言：交付包完整性（sha256，避免 docker load 装到一半才爆）----
_pf_checksums() {
    command -v sha256sum >/dev/null 2>&1 || { _pf_fail "客户机缺少 sha256sum（coreutils）"; return $?; }
    local rows; rows="$(_manifest_section files || true)"
    if [ -z "${rows}" ]; then
        if grep -Eq '^[[:space:]]*\[files\]' "${MANIFEST_IN}" 2>/dev/null; then
            _pf_fail "manifest.in 有 [files] 段但一行都解析不出来——检查键值写法或解析器"
        else
            _pf_fail "manifest.in 缺 [files] 段，交付包无法做完整性校验"
        fi
        return $?
    fi

    local rel want got n_ok=0 n_warn=0
    while IFS=$'\t' read -r rel want; do
        [ -n "${rel:-}" ] || continue
        want="${want#sha256:}"
        if ! [[ "${want}" =~ ^[0-9a-fA-F]{64}$ ]]; then
            _pf_warn "${rel}：manifest 里的 sha256 为空或格式非法（${want:-未登记}），不经完整性校验"; n_warn=$((n_warn + 1)); continue
        fi
        if [ "${want}" = "0000000000000000000000000000000000000000000000000000000000000000" ]; then
            _pf_warn "${rel}：sha256 为占位值，准备机未回填真实摘要"; n_warn=$((n_warn + 1)); continue
        fi
        [ -f "${INBOX_DIR}/${rel}" ] || { _pf_fail "${rel}：manifest 登记了但 inbox 里不存在"; return $?; }
        got="$(sha256sum "${INBOX_DIR}/${rel}" | cut -d' ' -f1)"
        if [ "${got}" = "${want}" ]; then
            _pf_ok "${rel}：sha256 相符"; n_ok=$((n_ok + 1))
        else
            _pf_fail "${rel}：sha256 不符（传输损坏或被替换） want=${want:0:12}… got=${got:0:12}…"
            return $?
        fi
    done <<< "${rows}"

    # 反向：inbox 里出现但未登记的 tar（准备机漏写 manifest，或手工拷入的野包）
    local f base found
    for f in "${INBOX_DIR}"/images/*.tar; do
        [ -f "${f}" ] || continue
        base="images/$(basename "${f}")"
        found="$(printf '%s\n' "${rows}" | cut -f1 | grep -Fxc "${base}" || true)"; found="${found:-0}"
        [ "${found}" -gt 0 ] || { _pf_warn "${base} 未登记在 manifest [files]，不受完整性校验覆盖"; n_warn=$((n_warn + 1)); }
    done
    # 反向：inbox/host-skel/ 下的骨架文件必须已登记（未登记的 S1 不补、也不受完整性校验覆盖）
    if [ -d "${HOST_SKEL_DIR}" ]; then
        local sk
        while IFS= read -r sk; do
            [ -n "${sk}" ] || continue
            base="host-skel/${sk}"
            found="$(printf '%s\n' "${rows}" | cut -f1 | grep -Fxc "${base}" || true)"; found="${found:-0}"
            [ "${found}" -gt 0 ] || { _pf_warn "${base} 未登记在 manifest [files]，S1 不会补齐且不受完整性校验覆盖"; n_warn=$((n_warn + 1)); }
        done < <(cd "${HOST_SKEL_DIR}" && find . -type f 2>/dev/null | sed 's|^\./||')
    fi
    _pf_ok "完整性校验完成（${n_ok} 个通过，${n_warn} 条告警）"
}

# ---- 断言：本装配器只支持 Linux Docker（包侧 host_os 与 daemon Server.Os 都必须是 linux）----
# 裸机客户机没有仓库工作副本，也就没有“换一份脚本重跑”的第二条路：装错机器只能在这里停。
# Windows Docker 没有 host 网络语义（network_mode: host 静默无效），host 网络与 Linux 挂载路径都不成立，
# 本装配器只保留 Linux + Docker 场景，非 Linux 包/daemon 在 S0 直接中止
_pf_target_os() {
    local want got vend
    want="$(_manifest_get target host_os | tr '[:upper:]' '[:lower:]')"
    if [ -z "${want}" ]; then
        _pf_warn "manifest [target].host_os 未声明（旧包/手写包），跳过包侧系统声明检查（本装配器只支持 Linux Docker）"
    elif [ "${want}" != "linux" ]; then
        _pf_fail "交付包目标系统 host_os=${want} 不被支持——本装配器只支持 Linux Docker（Windows Docker 不支持 host 网络）"
        return $?
    fi
    got="$(_server_os)"
    if [ -z "${got}" ] || [ "${got}" = "unknown" ]; then
        _pf_warn "docker info 没报出 Server.Os，跳过 daemon 系统匹配断言（host_os=${want:-未声明}）"
        return 0
    fi
    if [ "${got}" != "linux" ]; then
        _pf_fail "docker daemon 的 Server.Os=${got} 不被支持——本装配器只支持 Linux Docker 场景（Linux 包在 Windows 容器下 host 网络与挂载路径都不成立）"
        return $?
    fi
    _pf_ok "目标系统匹配：Linux Docker（host_os=${want:-未声明}，Server.Os=${got}）"
    # Docker Desktop 跑 Linux 容器时 Server.Os 也是 linux，虚拟化网络下 host 网络同样不等价，只能从 daemon 厂商串给提示
    vend="$(docker info --format '{{.OperatingSystem}}' 2>/dev/null || true)"
    case "${vend}" in
        *"Docker Desktop"*) _pf_warn "daemon 跑在 Docker Desktop（${vend}）：虚拟化网络下 network_mode: host 不等价，8000 端口可达性必须实测" ;;
    esac
    return 0
}

# ---- 断言：宿主必需文件（仓库工作副本缺失时由交付包 inbox/host-skel 在 S1 补齐）----
# 客户机是裸机（无仓库）时，docker-compose.yml / .env.example / 建表脚本都在包内骨架里；
# 这里只做只读判定（部署根有则用现场，没有则要求骨架里有），真正落盘在 S1（S0 保持零副作用）
# 判据是“已登记进 manifest [files]”而不是“inbox/host-skel 下有这个文件”：S1 只按登记条目补齐，
# 光有文件没登记会一路 warn 到跑绿，事后只剩“om 页读不到 compose”这类间接症状可查
_pf_host_files() {
    local rel missing="" n=0
    local required="docker-compose.yml scripts/migrate/staging/setup_staging_tables.sh scripts/migrate/staging/staging_tables.sql"
    # 已有 .env 时 S6 以它为基线渲染，不需要 .env.example；首次部署则必须有一个基线
    if [ ! -f "${ENV_FILE}" ]; then
        required="${required} .env.example"
    fi
    local registered; registered="$(_manifest_section files 2>/dev/null | cut -f1 || true)"
    # shellcheck disable=SC2086  # required 是空格分隔的清单，需按词遍历
    for rel in ${required}; do
        if [ -f "${APP_ROOT}/${rel}" ]; then
            continue
        fi
        # -x 整行匹配，避免 docker-compose.yml 被同前缀的更长键名（如 docker-compose.old.yml）吃掉
        if [ -f "${HOST_SKEL_DIR}/${rel}" ] \
            && printf '%s\n' "${registered}" | grep -Fxc "host-skel/${rel}" >/dev/null 2>&1; then
            missing="${missing} ${rel}"; n=$((n + 1)); continue
        fi
        if [ -f "${HOST_SKEL_DIR}/${rel}" ]; then
            _pf_fail "宿主文件缺失：部署根没有 ${rel}，包内 inbox/host-skel/${rel} 在位但未登记进 manifest [files]——S1 只补登记过的条目，放行会得到“跑绿却缺件”的部署（compose 挂载源与建表脚本都不在部署根）。回准备机重产（P5 会自动回填 host-skel 摘要），手工包的 manifest 需补 ${rel} 的 sha256"
        else
            _pf_fail "宿主文件缺失：${APP_ROOT}/${rel}，且交付包未带 inbox/host-skel/${rel} 可补齐（旧包需客户机备有仓库工作副本）"
        fi
        return $?
    done
    if [ "${n}" -gt 0 ]; then
        _pf_ok "宿主仓库文件 ${n} 项缺失，S1 将从 inbox/host-skel 补齐：${missing# }"
    else
        _pf_ok "宿主仓库文件齐全（仓库工作副本或已补齐）"
    fi
    return 0
}

# ---- 断言：租户配置包形态（把 S5 才会暴露的错包拦在只读阶段）----
# tenant.tar.gz 有两种合法形态，与 S5 的两个解包分支一一对应：
#   A. project_files/<PROJECT_DIR>/...   → S5 解到部署根
#   B. <PROJECT_DIR>/...（可带 ./ 前缀） → S5 解到 project_files/
# 且包内必须有 <PROJECT_DIR>/<PROJECT_JSON>.json；否则 S3 白 load 完镜像，到 S5 才失败
_pf_tenant_pkg() {
    local pkg="${INBOX_DIR}/tenant.tar.gz" pdir pj list top
    [ -f "${pkg}" ] || { _pf_fail "S0 缺少 ${pkg}（租户配置包）"; return 2; }

    pdir="$(_boot_get PROJECT_DIR || true)"
    [ -n "${pdir}" ] || { _pf_fail "boot.env 缺 PROJECT_DIR，S5 无法确定租户目录"; return 2; }
    # 与 build_deliverable.sh / _tenant_json_prepare / S5 同源：路径分隔符或元字符会拼出错误路径
    [[ "${pdir}" =~ ^[A-Za-z0-9_-]+$ ]] || { _pf_fail "boot.env 的 PROJECT_DIR 含非法字符：${pdir}"; return 2; }
    pj="$(_boot_get PROJECT_JSON || true)"; pj="${pj:-dev}"
    [[ "${pj}" =~ ^[A-Za-z0-9_-]+$ ]] || { _pf_fail "boot.env 的 PROJECT_JSON 含非法字符：${pj}"; return 2; }

    # 包只含配置文件（KB 级），一次列全避免反复读盘；tr 去掉手工包可能带的 CR
    list="$(tar -tzf "${pkg}" 2>/dev/null | tr -d '\r' || true)"
    [ -n "${list}" ] || { _pf_fail "tenant.tar.gz 读不出目录项（包损坏或不是 gzip tar）"; return 2; }
    # 首个真实成员（跳过 "./" 自身条目）决定 S5 走哪个解包分支，判定必须与 S5 的 case "${top}" 同口径
    top="$(printf '%s\n' "${list}" | awk '$0 != "./" && $0 != "." { print; exit }' || true)"
    [ -n "${top}" ] || { _pf_fail "tenant.tar.gz 是空包（没有任何租户文件）"; return 2; }

    case "${top}" in
        project_files/*)
            # 顶层可能是 project_files/ 目录项本身（tar -C . project_files 形态），不能只比 project_files/<pdir>/
            if ! printf '%s\n' "${list}" | awk -v m="project_files/${pdir}/${pj}.json" '$0 == m { f = 1 } END { exit !f }'; then
                _pf_fail "tenant.tar.gz 顶层=${top}（带 project_files 前缀），但包内没有 project_files/${pdir}/${pj}.json（PROJECT_DIR=${pdir} / PROJECT_JSON=${pj}）——S5 解包后找不到租户目录或配置"
                return 2
            fi
            _pf_ok "tenant.tar.gz 顶层=${top}，与 PROJECT_DIR=${pdir} 一致（带 project_files 前缀），含 ${pj}.json" ;;
        "${pdir}/"*|"./${pdir}/"*)
            if ! printf '%s\n' "${list}" | awk -v a="${pdir}/${pj}.json" -v b="./${pdir}/${pj}.json" '$0 == a || $0 == b { f = 1 } END { exit !f }'; then
                _pf_fail "tenant.tar.gz 顶层=${top}，但包内没有 ${pdir}/${pj}.json（PROJECT_JSON=${pj}）"
                return 2
            fi
            _pf_ok "tenant.tar.gz 顶层=${top}，与 PROJECT_DIR=${pdir} 一致（裸租户名形态），含 ${pj}.json" ;;
        *)
            _pf_fail "tenant.tar.gz 顶层=${top}，既不匹配 ${pdir}/ 也不匹配 project_files/${pdir}/——S5 无法解出 project_files/${pdir}（包内租户名与 boot.env 的 PROJECT_DIR 不一致）"
            return 2 ;;
    esac
}

# ---- 断言：compose image 引用 与 交付包镜像名 一致性（spec §7）----
# 失败方向：compose 写死了交付包里没有的 tag → docker compose up 会联网 pull，离线机直接卡死
_pf_image_names() {
    _load_manifest_images
    [ "${#_MANIFEST_KEYS[@]}" -gt 0 ] || { _pf_fail "${MANIFEST_IN} 里没有 [image] 段，无法校验镜像名"; return $?; }

    local refs
    refs="$(_compose_image_refs "${COMPOSE_FILE}" || true)"
    [ -n "${refs}" ] || { _pf_fail "未从 $(basename "${COMPOSE_FILE}") 解析到 image: 引用——compose 结构已变，先修解析器再部署"; return $?; }

    local svc ref var def expect n_warn=0 req
    # S7 启动集合 = app + 其 depends_on 闭包。集合外的服务（如 uptime-kuma）未交付镜像只告警
    req="app $( _compose_deps "${COMPOSE_FILE}" app | tr '\n' ' ' || true)"
    while IFS=$'\t' read -r svc ref; do
        [ -n "${ref:-}" ] || continue
        var="$(_ref_var "${ref}" || true)"
        def="$(_ref_default "${ref}" || true)"

        if [ -z "${var}" ]; then
            # 字面量：必须与交付包某个镜像名完全一致，否则就是要求联网
            if _manifest_has "${ref}"; then
                _pf_ok "${svc}: ${ref}（交付包已含）"
            elif case " ${req} " in *" ${svc} "*) true ;; *) false ;; esac; then
                _pf_fail "${svc}: compose 写死 ${ref}，但 manifest.in 未交付该镜像 → 离线机会 docker pull 卡死。要么改 compose，要么重出交付包"
                return $?
            else
                _pf_warn "${svc}: 未交付 ${ref}，但该服务不在 S7 启动集合（${req}）内 → 不部署，不会触发 pull"
                n_warn=$((n_warn + 1))
            fi
            continue
        fi

        # 变量引用：只有 S6 会写入的变量才能依赖它
        case "${var}" in
            DOCKER_IMAGE) expect="$(_manifest_val app || true)" ;;
            *) expect="" ;;
        esac
        if [ -z "${expect}" ]; then
            _pf_warn "${svc}: image 引用 \${${var}}，装配器不会为该变量供值，需人工确认镜像来源"; n_warn=$((n_warn + 1)); continue
        fi
        if [ "${expect}" = "${def:-}" ]; then
            _pf_ok "${svc}: \${${var}:-${def}} 与交付包一致（无 .env 也能起）"
        elif [ -f "${ENV_FILE}" ] && [ "$(grep -E "^${var}=" "${ENV_FILE}" | tail -1 | cut -d= -f2- | tr -d '[:space:]')" = "${expect}" ]; then
            _pf_ok "${svc}: 现有 .env 已将 ${var} 指向交付镜像 ${expect}"
        else
            _pf_warn "${svc}: compose 默认值 ${def:-<空>} 不在交付包内，依赖 S6 写入 ${var}=${expect}；.env 缺失或残留旧值会触发 pull"; n_warn=$((n_warn + 1))
        fi
    done <<< "${refs}"

    # 反向：交付包里的中间件镜像必须被 compose 真正引用，否则白加载（或服务已被改名）
    local i
    for i in "${!_MANIFEST_KEYS[@]}"; do
        case "${_MANIFEST_KEYS[$i]}" in
            app|platform) continue ;;                   # app 经 DOCKER_IMAGE 间接引用，已在上轮校验
            uptime_kuma)  continue ;;                   # 允许缺省，未交付的情形由正向检查告警
        esac
        [ -n "${_MANIFEST_VALUES[$i]}" ] || { _pf_fail "manifest 的 ${_MANIFEST_KEYS[$i]} 值为空"; return $?; }
        printf '%s\n' "${refs}" | awk -F'\t' -v w="${_MANIFEST_VALUES[$i]}" '$2 == w { f = 1 } END { exit !f }' \
            || { _pf_fail "交付包含 ${_MANIFEST_VALUES[$i]}，但 compose 未引用它（多余 tar 或服务名变更）"; return $?; }
    done

    _pf_ok "镜像名一致性通过（${n_warn} 条告警）"
}

# ---- 断言：外部业务库 MySQL（MYAPS_DB_*）可达，从容器网络视角而非宿主视角（spec §7）----
# 注意区分：MYAPS_DB_* = 客户侧外部业务库（多账套），预检必预；
#           THIS_DB_* = 本项目自起的 PostgreSQL 容器，S4 前根本不存在，不得在此探测。
# 本装配器只支持 Linux host 网络：容器与宿主同一 netns，主机探测即容器视角，有效
_pf_mysql_reach() {
    if [ ! -f "${BOOT_ENV}" ]; then
        _pf_warn "未找到 ${BOOT_ENV}：无法预检业务库连接（S6 渲染 .env 时会再验）"; return 0
    fi

    local host port dbset maindb dbpw
    _tenant_json_prepare || true
    host="$(    _boot_get MYAPS_DB_HOST || true)"
    port="$(    _boot_get MYAPS_DB_PORT || true)"
    dbset="$(   _boot_get MYAPS_DB_SET  || true)"
    maindb="$(  _boot_get MYAPS_MAIN_DB || true)"

    # boot.env 留空不再是错：业务库参数允许由租户 json 的 env 段提供。
    # 但必须确认 json 里真有这个键，否则会一路活到 S7 才报连不上
    if [ -z "${host}" ] || [ -z "${port}" ]; then
        if ! _tenant_json_has MYAPS_DB_HOST || ! _tenant_json_has MYAPS_DB_PORT; then
            _pf_fail "boot.env 的 MYAPS_DB_HOST/PORT 留空，且租户 json（${TENANT_JSON_MEMBER:-未抽到}）的 env 段里也没有——业务库地址得有一个来源"
            return 2
        fi
        _pf_warn "业务库地址取自租户 json（boot.env 留空）：S0 无法做端口探测，交由 S3 认证级复检兜底"
    fi
    if [ -n "${host}" ]; then
        [[ "${host}" =~ ^[A-Za-z0-9._-]+$ ]] || { _pf_fail "MYAPS_DB_HOST 含非法字符：${host}"; return 2; }
    fi
    if [ -n "${port}" ]; then
        [[ "${port}" =~ ^[0-9]{1,5}$ ]] || { _pf_fail "MYAPS_DB_PORT 不是数字：${port}"; return 2; }
    fi
    [[ "${dbset}" =~ ^[A-Za-z0-9_,-]*$ ]]  || { _pf_fail "MYAPS_DB_SET 含非法字符：${dbset}"; return 2; }

    # 口令不解析值也不回显，但示例占位字面量必须拦：
    # 从示例直拷忘改是现场最高频的错法，而它能一路活到 S9 健康等待才报鉴权失败
    dbpw="$( _boot_get MYAPS_DB_PASSWORD || true)"
    if [ -z "${dbpw}" ]; then
        # 留空=交给 json，但得确认 json 真有；两个来源都没口令是致命配置
        _tenant_json_has MYAPS_DB_PASSWORD \
            || { _pf_fail "boot.env 的 MYAPS_DB_PASSWORD 留空，且租户 json 的 env 段里也没有该键——业务库口令至少得有一个来源"; return 2; }
        _pf_warn "业务库口令取自租户 json（boot.env 留空）"
    elif _env_is_placeholder "${dbpw}"; then
        _pf_fail "boot.env 的 MYAPS_DB_PASSWORD 仍是示例占位值（不回显口令）"; return 2
    fi

    # USER/SET/MAIN_DB 与 HOST/PORT/PASSWORD 同款双来源断言：留空=交给 json，
    # 两边都没给就不能放行——空账套集会让 S3 探针静默通过，一路活到业务运行期才炸
    local acct_key
    for acct_key in MYAPS_DB_USER MYAPS_DB_SET MYAPS_MAIN_DB; do
        [ -n "$( _boot_get "${acct_key}" || true )" ] && continue
        _tenant_json_has "${acct_key}" \
            || { _pf_fail "boot.env 的 ${acct_key} 留空，且租户 json 的 env 段里也没有该键——业务库账套配置至少得有一个来源"; return 2; }
        _pf_warn "${acct_key} 取自租户 json（boot.env 留空）"
    done

    # 账套配置自洽：主账套必须在账套列表内（应用启动到数据推送才报错，现场难查）
    if [ -n "${dbset}" ] && [ -n "${maindb}" ]; then
        printf '%s' ",${dbset}," | grep -q ",${maindb}," \
            || { _pf_fail "MYAPS_MAIN_DB=${maindb} 不在 MYAPS_DB_SET=${dbset} 内"; return $?; }
        _pf_ok "账套配置自洽：main=${maindb} ∈ set(${dbset})"
    elif [ -z "${dbset}" ]; then
        # 能走到这里说明 json 里有 SET（否则上面的双来源断言已中止），只是壳侧不解析值，
        # 所以这条不是“没填”而是“填在 json 里、主账套归属改由 S3 合并后判”
        _pf_warn "账套配置取自租户 json，壳侧不解析值，故未做“主账套∈账套集”预检"
    fi

    # boot.env 填了地址才探；留空时 host 不在壳侧解析（交给容器内 python 合并） ，跳过探测
    if [ -n "${host}" ] && [ -n "${port}" ]; then
        if ! _tcp_probe "${host}" "${port}" 3; then
            local hint=""
            case "${host}" in
                localhost|127.*|::1) hint="—— host 网络下 localhost 指部署机本机；业务库在另一台机器时必须写它的 IP/域名" ;;
            esac
            _pf_fail "业务库 TCP 不通：${host}:${port}${hint}（账套=${dbset:-?}）"
            return 2
        fi
        _pf_ok "业务库端口可达：${host}:${port}"
    fi

    _pf_warn "口令与账套库存在性尚未验证（需 app 镜像，S3 后由 pf_mysql_container_probe 做认证级复检）"
}

# S3/S6 之后调用：用 app 镜像从容器视角对 MYAPS_DB_* 做真正的 “TCP + 认证 + 账套库存在” 三级检查。
# 仅靠端口探测拦不住 §2 的“密码写错”与“库不存在”两类故障。
# 探针打印的是合并后的生效值，回吐到 _PF_DB_EFF_* 供 S10 报告引用（.env 留空时报告不能是一片空白）
_PF_DB_EFF_HOST=""; _PF_DB_EFF_PORT=""; _PF_DB_EFF_ACCOUNTS=""; _PF_DB_EFF_MAIN=""

# 用法：pf_mysql_container_probe "<已 load 的 app 镜像名>"
# 返回：0 通过 / 2 失败 / 3 条件不足（镜像未 load 或前置条件不足）
pf_mysql_container_probe() {
    local img="${1:-}"
    [ -n "${img}" ] || return 3
    command -v docker >/dev/null 2>&1 || return 3
    docker image inspect "${img}" >/dev/null 2>&1 || { _pf_warn "镜像 ${img} 尚未 load，跳过容器级复检"; return 3; }
    [ -f "${BOOT_ENV}" ] || [ -f "${ENV_FILE}" ] || return 3

    # 口令不走命令行（会进 docker CLI 进程 argv 与 shell 历史），用 0600 临时 env-file 传递
    local envf rc=0
    envf="$(mktemp "${STORAGE_DIR:-/tmp}/.probe.XXXXXX")" || return 3
    ( umask 077; : > "${envf}" ) || { rm -f "${envf}" 2>/dev/null || true; return 3; }
    local k line
    # S0 因 boot.env 不存在而跳过时 TENANT_JSON_EXTRACT 不会被赋值，复检得自己能抽 json
    _tenant_json_prepare || true
    # 取值来源：已渲染的 .env 优先（现场可能直接改过 .env，重跑装配不能拿 boot.env 把它盖回去），
    # 没有 .env 才用 boot.env；两边都没填的键不写进 env-file，交给容器内 python 落租户 json
    local srcfile="${BOOT_ENV}"
    [ -f "${ENV_FILE}" ] && srcfile="${ENV_FILE}"
    for k in MYAPS_DB_HOST MYAPS_DB_PORT MYAPS_DB_USER MYAPS_DB_PASSWORD MYAPS_DB_SET MYAPS_MAIN_DB; do
        line="$(grep -E "^[[:space:]]*${k}[[:space:]]*=" "${srcfile}" 2>/dev/null | tail -1 || true)"
        # 显式置空的键（MYAPS_DB_HOST=，= 后面为空）语义是“由 json 提供”，不能当有效值传下去；
        # 注意值本身以 = 结尾（如 base64 填充口令 xxx==）不算置空，须判 = 后是否为空而非匹配行尾
        [ -z "${line#*=}" ] && continue
        [ -n "${line}" ] && printf '%s\n' "${line}" >> "${envf}"
    done
    # 租户 json 只读挂进容器，合并语义在 python 里做（与 core/settings.py 同源），壳侧不解析 JSON
    local jmnt=()
    if [ -n "${TENANT_JSON_EXTRACT:-}" ] && [ -f "${TENANT_JSON_EXTRACT}" ]; then
        jmnt=(--env "MYAPS_JSON_ENV=/tmp/.tenant_json.env" -v "${TENANT_JSON_EXTRACT}:/tmp/.tenant_json.env:ro")
    fi
    # 得说清探的是哪份文件：重跑时 .env 已存在，探的是 .env 现值而不是 boot.env，
    # 不写这行，S3 的失败会被当成“boot.env 写错”去改，而真因是两边不一致
    _pf_warn "容器复检取值来源：${srcfile}（该文件里留空/缺失的键由租户 json 兜底）"

    local probe_out=""
    probe_out="$(docker run --rm -i --network host --env-file "${envf}" ${jmnt[@]+"${jmnt[@]}"} --entrypoint python "${img}" - <<'PY'
import asyncio, json, os, sys

JENV = {}


def eff(key, fallback=""):
    """与 core/settings.py 同语义：.env 的非空值优先，否则取租户 json 的 env 段。"""
    v = (os.environ.get(key) or "").strip()
    if v:
        return v
    raw = JENV.get(key)
    return fallback if raw is None else str(raw).strip()


async def main():
    import aiomysql

    jp = os.environ.get("MYAPS_JSON_ENV") or ""
    if jp:
        if not os.path.exists(jp):
            print("JSON_MISS %s" % jp, file=sys.stderr)
            return 2
        try:
            with open(jp, encoding="utf-8") as fh:
                JENV.update(json.load(fh).get("env") or {})
        except Exception as exc:                  # json 坏了不能当“没配”，必须显式报
            print("JSON_BAD %s (%s)" % (jp, type(exc).__name__), file=sys.stderr)
            return 2

    host = eff("MYAPS_DB_HOST")
    if not host:                                  # 原来靠 os.environ[...] 报 KeyError，会被当成“探测异常”而静默跳过
        print("NO_HOST .env 与租户 json 都没给出 MYAPS_DB_HOST", file=sys.stderr)
        return 2
    if not eff("MYAPS_DB_PASSWORD"):
        print("NO_PASSWORD .env 与租户 json 都没给出业务库口令", file=sys.stderr)
        return 2
    # 默认值必须与 core/settings.py 的 "or 3333" 一致：写 3306 的话，两侧都没给 port 时
    # 探的是一个应用根本不会用的端口（该分支现在由 S0 的双来源断言挡着，但探针对齐更安全）
    port = int(eff("MYAPS_DB_PORT", "3333") or 3333)
    dbs = [d.strip() for d in eff("MYAPS_DB_SET").split(",") if d.strip()]
    main_db = eff("MYAPS_MAIN_DB")
    if not dbs and not main_db:                   # 空账套集会让“库存在性”检查空转，必须显式报
        print("NO_ACCOUNTS .env 与租户 json 都没给出业务账套（MYAPS_DB_SET/MYAPS_MAIN_DB）", file=sys.stderr)
        return 2
    # 主账套必须落在账套集里（与 S0 壳侧同名断言同源）。壳侧只看 boot.env，
    # boot.env 留空时那段整块跳过，只有这里拿得到合并后的两个值。
    # 主账套必然属于账套列表（需求侧 2026-12-28 确认无例外）→ 硬失败，不降级成告警
    if dbs and main_db and main_db not in dbs:
        print("MAIN_OUT_OF_SET main=%s 不在 set=%s 内" % (main_db, ",".join(dbs)), file=sys.stderr)
        return 2
    if main_db and main_db not in dbs:
        dbs.append(main_db)
    try:
        conn = await aiomysql.connect(
            host=host, port=port,
            user=eff("MYAPS_DB_USER"),
            password=eff("MYAPS_DB_PASSWORD"),
            connect_timeout=5,
        )
    except Exception as exc:                      # noqa: BLE001 —— 探测失败原因要原样上报
        print("AUTH_FAIL %s:%s %s" % (host, port, type(exc).__name__), file=sys.stderr)
        return 2
    try:
        async with conn.cursor() as cur:
            await cur.execute("SHOW DATABASES")
            exists = {r[0] for r in await cur.fetchall()}
        missing = [d for d in dbs if d not in exists]
        if missing:
            print("DB_MISSING %s" % ",".join(missing), file=sys.stderr)
            return 2
        print("OK %s:%s accounts=%s main=%s" % (host, port, ",".join(dbs), main_db))
        return 0
    finally:
        conn.close()


sys.exit(asyncio.run(main()))
PY
)"
    rc=$?
    # 成功行里带的是生效值（.env 优先、json 兜底后的结果），壳侧只拆字段不判对错
    if [ -n "${probe_out}" ]; then printf '%s\n' "${probe_out}"; fi
    if [ "${rc}" = 0 ]; then
        local hp
        hp="${probe_out#OK }"; hp="${hp%% *}"
        _PF_DB_EFF_HOST="${hp%%:*}"; _PF_DB_EFF_PORT="${hp##*:}"
        case "${probe_out}" in
            *"accounts="*) _PF_DB_EFF_ACCOUNTS="${probe_out##*accounts=}"; _PF_DB_EFF_ACCOUNTS="${_PF_DB_EFF_ACCOUNTS%% *}"
                # 旧镜像的探针输出可能没有 main=，缺了就算了，报告那边会退回 .env
                case "${probe_out}" in *"main="*) _PF_DB_EFF_MAIN="${probe_out##*main=}" ;; esac ;;
        esac
    fi
    rm -f "${envf}" 2>/dev/null || true
    case "${rc}" in
        0) _pf_ok "容器视角业务库检查通过（含认证与库存在性）"; return 0 ;;
        # _pf_fail 只负责打印与返回码，不能指望它后面还有代码——这里显式结账，否则失败会被后续 return 0 吞掉
        2) _pf_fail "容器视角业务库检查未通过（见上方 AUTH_FAIL / DB_MISSING）"; return 2 ;;
        *) _pf_warn "容器探测被跳过或异常退出（rc=${rc}）"; return 3 ;;
    esac
}

# ---- 断言：端口占用（host 网络下容器直接绑宿主机端口）----
# 中间件在 host 网络下没有改端口通道：redis 镜像固定 6379，postgres 官方镜像不支持 POSTGRES_PORT（compose L62 已注释说明）
# 所以 boot.env 的 REDIS_PORT / THIS_DB_PORT 只决定 app 连哪，改了就是把它指向一个没人监听的端口
# APP_PORT 被占 → 只算备选（PROPOSED_APP_PORT）并告警，由 S6 写 .env（S0 保持只读）
_PF_REDIS_BIND="${PF_REDIS_BIND:-6379}"
_PF_PG_BIND="${PF_PG_BIND:-5432}"

# 端口占用者提示（仅诊断用）：/proc 只能给端口不能给进程名，报错里带一句占用者
# 能省掉“先清 docker”一轮误判。非 root 看不到他人进程的 users 字段、或客户机没装 ss 时返回空串，
# 调用方退回原文案——这里绝不能因为诊断失败改变断言结果
_port_owner_hint() {
    local port="$1"
    command -v ss >/dev/null 2>&1 || return 0
    ss -ltnp 2>/dev/null | awk -v p=":${port}" '
        NR > 1 && $4 ~ (p "$") && /users:\(\(/ {
            line = $0
            out = ""
            while (match(line, /"[^"]+",pid=[0-9]+/)) {
                seg = substr(line, RSTART, RLENGTH)
                split(seg, parts, "\"")
                name = parts[2]
                pid = seg; sub(/^.*pid=/, "", pid)
                if (out != "") out = out ", "
                out = out name "(pid=" pid ")"
                line = substr(line, RSTART + RLENGTH)
            }
            if (out != "") print out
            exit
        }' || true
}

_pf_ports() {
    local listening; listening="$( _listening_ports || true )"
    [ -n "${listening}" ] || { _pf_warn "取不到宿主机 LISTEN 端口（/proc/net/tcp 不可读且无 ss/netstat），跳过端口断言"; return 0; }

    local app_port kuma_port redis_decl pg_decl
    app_port="$( _boot_get APP_PORT          || true)"; app_port="${app_port:-8000}"
    kuma_port="$( _boot_get UPTIME_KUMA_PORT || true)"; kuma_port="${kuma_port:-3001}"
    redis_decl="$( _boot_get REDIS_PORT     || true)"; redis_decl="${redis_decl:-${_PF_REDIS_BIND}}"
    pg_decl="$( _boot_get THIS_DB_PORT      || true)"; pg_decl="${pg_decl:-${_PF_PG_BIND}}"

    # 声明的连接端口必须等于容器实际绑定端口，否则属于配置写错
    [ "${redis_decl}" = "${_PF_REDIS_BIND}" ] || { _pf_fail "boot.env 的 REDIS_PORT=${redis_decl} 与容器实际绑定 ${_PF_REDIS_BIND} 不符（host 网络无改端口通道，删掉该行或改回 ${_PF_REDIS_BIND}）"; return $?; }
    [ "${pg_decl}" = "${_PF_PG_BIND}" ]      || { _pf_fail "boot.env 的 THIS_DB_PORT=${pg_decl} 与容器实际绑定 ${_PF_PG_BIND} 不符（postgres 镜像不支持改监听端口）"; return $?; }

    # 仅在 _pf_ports 内使用：依赖外层动态作用域的 listening 变量，勿当全局函数调
    _port_taken() { printf '%s\n' "${listening}" | grep -qx "${1}"; }

    local p hint
    for p in "${_PF_REDIS_BIND}" "${_PF_PG_BIND}"; do
        if _port_taken "${p}"; then
            hint="$(_port_owner_hint "${p}")"
            [ -z "${hint}" ] || hint="；占用者：${hint}"
            _pf_fail "中间件端口 ${p} 已被占用（host 网络下 compose 无法改绑，redis/postgres 端口写死在交付物里）${hint}"
            return $?
        fi
    done
    _pf_ok "中间件端口空闲且与声明一致：${_PF_REDIS_BIND}/${_PF_PG_BIND}"

    if ! _port_taken "${app_port}"; then
        _pf_ok "APP_PORT=${app_port} 空闲"
    else
        local alt=""
        for p in 8010 8020 8030 8040 8050 8060 8070 8080 8090; do
            if ! _port_taken "${p}"; then alt="${p}"; break; fi
        done
        if [ -z "${alt}" ]; then
            _pf_fail "APP_PORT=${app_port} 及备选 8010~8090 全部被占用"
            return $?
        fi
        PROPOSED_APP_PORT="${alt}"
        _pf_warn "APP_PORT=${app_port} 已被占用，S6 将改写为 ${alt}（需记入部署报告）"
    fi

    if _port_taken "${kuma_port}"; then
        _pf_warn "UPTIME_KUMA_PORT=${kuma_port} 被占用——监控面板属可选服务，不阻断部署"
    else
        _pf_ok "UPTIME_KUMA_PORT=${kuma_port} 空闲"
    fi
    _pf_ok "端口探测完成（监听中共有 $(printf '%s\n' "${listening}" | grep -c . ) 个端口）"
}

# ---- 断言：资源余量（磁盘 / 可用内存，默认 ≥6GB 与 ≥2GB，可由 PF_MIN_* 覆盖）----
_pf_resources() {
    # kB 计（df -k 与 /proc/meminfo 同单位）；阈值来自 PF_MIN_DISK_GB / PF_MIN_MEM_MB
    local need_disk=$((PF_MIN_DISK_GB * 1024 * 1024)) need_mem=$((PF_MIN_MEM_MB * 1024))
    local avail_kb; avail_kb="$(df -P -k "${APP_ROOT}" 2>/dev/null | awk 'NR == 2 { print $4 }')"
    if [[ "${avail_kb}" =~ ^[0-9]+$ ]]; then
        if [ "${avail_kb}" -lt "${need_disk}" ]; then
            _pf_fail "部署目录可用空间不足：$((avail_kb / 1048576))GB < ${PF_MIN_DISK_GB}GB（镜像解包 + PG 数据卷 + 日志）"
            return $?
        fi
        _pf_ok "磁盘可用 $((avail_kb / 1048576))GB（≥${PF_MIN_DISK_GB}GB）"
    else
        _pf_warn "df 输出异常，跳过磁盘断言"
    fi

    local mem_kb; mem_kb="$(awk '/^MemAvailable:/ { print $2; exit }' /proc/meminfo 2>/dev/null)"
    if [[ "${mem_kb}" =~ ^[0-9]+$ ]]; then
        if [ "${mem_kb}" -lt "${need_mem}" ]; then
            _pf_fail "可用内存不足：$((mem_kb / 1024))MB < ${PF_MIN_MEM_MB}MB"
            return $?
        fi
        _pf_ok "可用内存 $((mem_kb / 1024))MB（≥${PF_MIN_MEM_MB}MB）"
    else
        _pf_warn "读不到 /proc/meminfo 的 MemAvailable，跳过内存断言"
    fi

    # 包体积粗校验：过小的 tar 基本等于传输被截断，能比 sha256 更早一步给出直观现象
    local bytes; bytes="$(du -sk "${INBOX_DIR}/images" 2>/dev/null | awk '{ print $1 }')"
    if [[ "${bytes}" =~ ^[0-9]+$ ]] && [ "${bytes}" -gt 0 ] && [ "${bytes}" -lt 102400 ]; then
        _pf_warn "images/ 合计仅 $((bytes / 1024))MB，远小于四个镜像的常见体积——确认包是否传完"
    fi
}

# ---- 断言：权限与可写性 ----
_pf_permission() {
    local who; who="$(id -un 2>/dev/null || echo unknown)"
    [ -w "${APP_ROOT}" ] || { _pf_fail "部署目录不可写：${APP_ROOT}（当前用户 ${who}）"; return $?; }
    _pf_ok "部署目录可写：${APP_ROOT}（user=${who}）"

    # 已存在的运行时目录（重跑场景）
    local d
    for d in logs storage; do
        [ -d "${APP_ROOT}/${d}" ] || continue
        [ -w "${APP_ROOT}/${d}" ] || { _pf_fail "${d}/ 已存在但不可写（容器内将以同样路径写入）"; return $?; }
    done

    # S6 要覆盖 .env，因此已存时必须可写
    if [ -f "${ENV_FILE}" ] && [ ! -w "${ENV_FILE}" ]; then
        _pf_fail ".env 已存在但不可写，S6 无法渲染：${ENV_FILE}"
        return $?
    fi
    [ -r "${COMPOSE_FILE}" ] || { _pf_fail "compose 文件不可读：${COMPOSE_FILE}"; return $?; }

    # docker 组成员关系仅影响“能否访问 sock”，daemon 已在 S0 开头验过；rootless 下路径不同，故只告警
    if [ "$(id -u 2>/dev/null || echo -1)" != "0" ] && ! id -nG 2>/dev/null | grep -qw docker; then
        _pf_warn "用户 ${who} 不在 docker 组且非 root：容器内 om 链路（挂载 sock 执行 docker CLI）可能无权访问 daemon"
    fi
    _pf_ok "权限检查完成"
}



# ---- 断言：om 交接前提（S0 只能查静态挂载，全部只告警不中止）----
# 这三条挂载缺任何一条，后续升级链路不是报错而是静默失效，最难查
# 判定必须看 volumes 的挂载目标，不能 grep 全文——compose 的注释里就写着 /app/.env，grep 会假通过
_pf_has_mount() {
    printf '%s\n' "$1" | awk -v want="$2" '
        /^[[:space:]]*-([[:space:]]|$)/ {
            line = $0; gsub(/^[[:space:]]*-?[[:space:]]*/, "", line); gsub(/[[:space:]]$/, "", line)
            if (line ~ /=/) next                       # environment 项，不是挂载
            n = split(line, a, ":")
            if (n >= 2) { gsub(/[[:space:]]/, "", a[2]); if (a[2] == want) found = 1 }
        }
        END { exit !found }'
}

_pf_om_handoff() {
    local miss=0 key vols
    vols="$(awk '!/^[[:space:]]*#/ { sub(/#.*/, ""); print }' "${COMPOSE_FILE}" 2>/dev/null)"
    for key in '/app/.env' '/app/docker-compose.yml' '/var/run/docker.sock'; do
        if _pf_has_mount "${vols}" "${key}"; then
            _pf_ok "compose 已声明挂载：${key}"
        else
            _pf_warn "compose 未挂载 ${key} → om 远程升级/环境变量页签会失效"
            miss=$((miss + 1))
        fi
    done

    # 宿主机绝对路径写死会使 S1 推导的 HOST_DEPLOY_DIR 失效（换机器就挂错目录）
    local hard
    hard="$(awk '/^[[:space:]]*-[[:space:]]/ { if ($0 ~ /(^|[[:space:]])\/(opt|data|home|mnt|srv)\// && $0 !~ /docker\.sock/) print }' "${COMPOSE_FILE}")"
    if [ -n "${hard}" ]; then
        _pf_warn "compose 存在写死的宿主路径（应改用 \${HOST_DEPLOY_DIR}）：$(printf '%s' "${hard}" | tr '\n' ' ' | cut -c1-120)"
    fi

    if [ -S /var/run/docker.sock ]; then
        [ -r /var/run/docker.sock ] && [ -w /var/run/docker.sock ] \
            && _pf_ok "docker.sock 可访问" \
            || _pf_warn "docker.sock 存在但当前用户不可读写 → 容器内 om 会降级为手动升级"
    else
        _pf_warn "/var/run/docker.sock 不存在（rootless 或 daemon 未暴露 sock）→ 容器内 om 降级为手动，后端会返回 auto_available:false"
    fi

    # 部署时才能完成的对账，提供函数入口给 S9/S10（详见 om_handoff_probe）
    if [ ! -f "${ENV_FILE}" ]; then
        _pf_warn ".env 尚未生成（首次部署正常，S6 写入后 om 页才能回写 DOCKER_IMAGE）"
    fi
    _pf_ok "om 交接前提检查完成（${miss} 条挂载缺失）"
}

# S9/S10 调用：进容器用标准库跑完 challenge→login→current，把后端视角的判定拉回部署报告。
# 不往命令行传口令：ADMIN_PASSWORD 本就由 compose 的 env_file 注入容器，脚本在容器内读自己的 env。
# 返回：0 一致 / 2 不一致或不可达（不中止部署，写告警）
om_handoff_probe() {
    local cname; cname="${1:-$(_container_name)}"
    docker inspect -f '{{.State.Running}}' "${cname}" 2>/dev/null | grep -qx true \
        || { _pf_warn "容器 ${cname} 未运行，跳过 om 交接对账"; return 2; }

    local out rc=0
    out="$(docker exec -i "${cname}" python - <<'PY'
import hashlib, hmac, json, os, sys, urllib.request

base = "http://127.0.0.1:%s" % (os.environ.get("PORT") or "8000")


def req(path, payload=None, token=None):
    r = urllib.request.Request(base + path)
    if payload is not None:
        r.data = json.dumps(payload).encode()
        r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("X-Om-Token", token)
    with urllib.request.urlopen(r, timeout=8) as resp:
        return json.loads(resp.read().decode())


try:
    st = req("/monitor/api/om/auth/status")
    if not st.get("enabled"):
        print("OM_AUTH_DISABLED=1")          # 运维页无口令，本身就是需要上报的风险项
        sys.exit(0)
    nonce = req("/monitor/api/om/auth/challenge")["nonce"]
    pwd = os.environ.get("ADMIN_PASSWORD") or ""
    sig = hmac.new(pwd.encode(), nonce.encode(), hashlib.sha256).hexdigest()
    token = req("/monitor/api/om/auth/login", {"nonce": nonce, "hmac": sig}).get("token", "")
    cur = req("/monitor/api/deploy/current", token=token)
    # 后端统一响应把字段包在 data 里，顶层直取会得到 mode=None / docker_image="" / permission_ok=false，
    # 于是部署报告里出现“DOCKER_IMAGE 与交付包不一致”的假告警（实际 .env 与运行镜像都是对的）
    cur = cur.get("data") or cur
    print("mode=%s" % cur.get("mode"))
    print("docker_image=%s" % (cur.get("docker_image") or ""))
    print("permission_ok=%s" % str(bool(cur.get("permission_ok"))).lower())
    print("permission_errors=%s" % ";".join(cur.get("permission_errors") or []))
    print("registry_reachable=%s" % str(bool(cur.get("registry_reachable"))).lower())
except SystemExit:
    raise
except Exception as exc:                       # noqa: BLE001
    print("PROBE_FAIL %s" % type(exc).__name__)
    sys.exit(2)
PY
)" 2>/dev/null; rc=$?

    if [ "${rc}" -ne 0 ] || printf '%s' "${out}" | grep -q '^PROBE_FAIL'; then
        _pf_warn "om 交接对账不可达：$(printf '%s' "${out}" | head -1)"
        return 2
    fi
    if printf '%s' "${out}" | grep -q '^OM_AUTH_DISABLED'; then
        _pf_warn "后端报告 om 未启用口令——运维页裸奔，写入部署报告"
        return 2
    fi

    local want got
    want="$(_manifest_get image app || true)"
    got="$(printf '%s\n' "${out}" | sed -n 's/^docker_image=//p' | head -1 || true)"
    _pf_ok "后端视角运行环境：$(printf '%s' "${out}" | tr '\n' ' ')"
    if [ -n "${want}" ] && [ "${want}" != "${got}" ]; then
        _pf_warn "后端报告的 DOCKER_IMAGE=${got} 与交付包 ${want} 不一致——.env 残留旧值会让 om 页误判已对齐"
        return 2
    fi
    printf '%s\n' "${out}" | grep -q '^permission_ok=true' \
        || { _pf_warn "后端权限预检未通过，远程升级入口会被置灰"; return 2; }
    _pf_ok "om 交接对账通过（三真相已对齐）"
    return 0
}

preflight_all() {
    # 顺序即优先级：先环境，再产物，再网络与资源
    local checks=(
        _pf_docker_available
        _pf_arch_match
        _pf_target_os
        _pf_checksums
        _pf_host_files
        _pf_tenant_pkg
        _pf_image_names
        _pf_ports
        _pf_mysql_reach
        _pf_resources
        _pf_permission
        _pf_om_handoff
    )
    local rc todo=0 done_=0 c
    printf 'S0 preflight —— 自检开始（只读）\n'
    for c in "${checks[@]}"; do
        rc=0
        "${c}" || rc=$?
        case "${rc}" in
            0) done_=$((done_ + 1)) ;;
            # 硬失败：环境不对时后续断言只会产生噪声，直接中止
            2) printf 'S0 中止于 %s（前面 %d 项已通过）\n' "${c}" "${done_}" >&2; return 1 ;;
            # 桩：记录并继续，让已实现项本轮就能跑出结果，但绝不进入写操作阶段
            3) todo=$((todo + 1)) ;;
            *) printf 'S0 中止：%s 返回了未约定的退出码 %s\n' "${c}" "${rc}" >&2; return 1 ;;
        esac
    done
    if [ "${todo}" -gt 0 ]; then
        printf '\033[0;33mS0 未完备：已实现 %d 项，尚有 %d 项为桩，为安全起见不进入写操作阶段\033[0m\n' "${done_}" "${todo}" >&2
        return 1
    fi
    _pf_ok "preflight 全部通过"
}
