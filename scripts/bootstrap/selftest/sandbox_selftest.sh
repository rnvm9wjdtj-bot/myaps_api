#!/usr/bin/env bash
# S0–S10 隔离沙箱自检（不进交付流程，只在开发机/演示机跑）
# 做法：把装配器复制到独立目录当项目根，用 bin/docker 桩替代真实 daemon，
#       于是不碰宿主机镜像、不启动任何容器，也能跑完 S0→S10 并落全部产物。
#       （因此镜像 tar 只做 KB 级的 docker-save 元数据壳，不依赖真镜像）
# 用法：sandbox_selftest.sh [run|plan|portmismatch|authfail|badpy|omwarn|s9db|s9app|rerun|idempotent]
#   run          全链路 S0→S10，期望 rc=0
#   plan         只打印执行计划（含 S4/S7–S10 的 plan 文案），不执行任何动作
#   portmismatch S0 拦截 boot.env 端口声明≠实际绑定，期望零副作用中止
#   authfail     S3 认证级复检失败中止；badpy  S5 租户脚本语法错中止
#   omwarn       S10 om 交接对账不一致 → 告警不阻断（rc=0）
#   s9db/s9app   S9 两条失败分类（业务库问题 / 应用异常）
#   rerun        inbox 已改名 → 拒绝重复触发；idempotent  回绕 inbox → 各项跳过
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"   # 项目根
SB="${SRC}/.bs_sandbox"
MODE="${1:-run}"
rm -rf "${SB}"
mkdir -p "${SB}/scripts/bootstrap/lib" "${SB}/bin" "${SB}/storage" "${SB}/inbox/images" "${SB}/scripts/migrate"
cp "${SRC}/scripts/bootstrap/assemble.sh" "${SB}/scripts/bootstrap/"
cp "${SRC}/scripts/bootstrap/lib/preflight.sh" "${SB}/scripts/bootstrap/lib/"
cp "${SRC}/docker-compose.yml" "${SRC}/.env.example" "${SB}/"
cp "${SRC}/scripts/bootstrap/inbox.example/manifest.in" "${SB}/inbox/"
cp "${SRC}/scripts/bootstrap/inbox.example/boot.env"    "${SB}/inbox/"
# S8 复用真实建表脚本（不预建，只把容器内 psql 桩掉）
cp -r "${SRC}/scripts/migrate/staging" "${SB}/scripts/migrate/"

# 解析层回归：_container_name 必须取 app 服务块的，不能是 compose 里第一个 container_name
# （踩过的坑：grep -m1 命中 redis 的 myaps_redis，S10 om 对账探错容器）
CN="$(APP_ROOT="${SB}" COMPOSE_FILE="${SB}/docker-compose.yml" INBOX_DIR="${SB}/inbox" BOOT_ENV="${SB}/inbox/boot.env" \
     bash -c '. "${0}/scripts/bootstrap/lib/preflight.sh" >/dev/null 2>&1; _container_name' "${SB}")"
if [ "${CN}" != "myaps_api" ]; then
    echo "❌ 容器名解析得到 '${CN}'（应为 myaps_api）" >&2
    exit 1
fi
echo "容器名解析: ${CN} ✓"

APPREF="gitea.chaoge.xyz/chaoge/myaps-api:74f52b6"

# 造三个 docker-save 形态的小 tar（RepoTags 与 manifest 对齐）
mk_image_tar() {  # $1=路径 $2=RepoTag
    local d; d="$(mktemp -d)"
    printf '{"os":"linux","architecture":"amd64"}' > "${d}/cfg.json"
    printf '[{"Config":"cfg.json","RepoTags":["%s"]}]' "$2" > "${d}/manifest.json"
    ( cd "${d}" && tar -cf "$1" manifest.json cfg.json )
    rm -rf "${d}"
}
mk_image_tar "${SB}/inbox/images/myaps-api-74f52b6.tar" "${APPREF}"
mk_image_tar "${SB}/inbox/images/redis-7-alpine.tar"    "redis:7-alpine"
mk_image_tar "${SB}/inbox/images/postgres-16-alpine.tar" "postgres:16-alpine"

# 租户包：project_files/ZEST/{dev.json,client.py,remind.py}，其中一份故意放个语法错的文件由 MODE 决定
mkdir -p "${SB}/.mk/project_files/ZEST"
printf '{"mat":[]}\n' > "${SB}/.mk/project_files/ZEST/dev.json"
printf 'X = 1\n'      > "${SB}/.mk/project_files/ZEST/client.py"
printf 'def f():\n    return 1\n' > "${SB}/.mk/project_files/ZEST/remind.py"
if [ "${MODE}" = "badpy" ]; then printf 'def broken(:\n' > "${SB}/.mk/project_files/ZEST/remind.py"; fi
tar -czf "${SB}/inbox/tenant.tar.gz" -C "${SB}/.mk" project_files
rm -rf "${SB}/.mk"

# boot.env 现场化：口令改真值、业务库指向本机在听的端口
LP="$(awk 'FNR>1 && $4=="0A"{split($2,a,":"); print a[2]}' /proc/net/tcp 2>/dev/null | head -1)"
[[ "${LP:-}" =~ ^[0-9A-Fa-f]{4}$ ]] && LP=$((16#${LP})) || LP=22
sed -i "s|^MYAPS_DB_PASSWORD=.*|MYAPS_DB_PASSWORD=RealPass123|; s|^MYAPS_DB_HOST=.*|MYAPS_DB_HOST=127.0.0.1|; s|^MYAPS_DB_PORT=.*|MYAPS_DB_PORT=${LP}|" "${SB}/inbox/boot.env"
# 透传用例：一个基线里有的键（应生效）+ 一个基线里没有的键（应被忽略并告警）
sed -i "s|^LOG_LEVEL=.*|LOG_LEVEL=WARNING|; s|^TRUNON_SCHEDULER=.*|TRUNON_SCHEDULER=false|" "${SB}/inbox/boot.env"
printf 'NOT_IN_BASE=xx\n' >> "${SB}/inbox/boot.env"

# docker 桩：只实现装配器 S0/S3/S5 用到的子命令
cat > "${SB}/bin/docker" <<'SH'
#!/usr/bin/env bash
STATE="${BS_STATE}"
CSTATE="${STATE}.containers"
touch "${STATE}" "${CSTATE}"
arg_has() { local want="$1"; shift; for a in "$@"; do [ "${a}" = "${want}" ] && return 0; done; return 1; }
case "${1:-}" in
    info)
        if arg_has "{{.Server.Os}}" "$@"; then echo linux; exit 0; fi
        if arg_has "{{.Architecture}}" "$@"; then echo x86_64; exit 0; fi
        exit 0 ;;
    version) echo 29.1.3; exit 0 ;;
    compose)
        shift
        toks=(); prev=""
        for a in "$@"; do
            if [ "${prev}" = "-f" ]; then prev=""; continue; fi
            case "${a}" in -f) prev="-f"; continue ;; -*) continue ;; esac
            toks+=("${a}")
        done
        sub="${toks[0]:-}"; svc="${toks[1]:-}"
        case "${sub}" in
            version) echo "Docker Compose version v2.24.0"; exit 0 ;;
            up)
                [ -n "${svc}" ] || { echo "stub: compose up 缺服务名" >&2; exit 1; }
                if [ "${BS_DOWN:-}" = "${svc}" ]; then
                    echo "Error response from daemon: no such image: ${svc}" >&2; exit 1
                fi
                id="$(printf 'cid%s%04x' "${svc}" "${RANDOM}")"
                grep -q "^${svc} " "${CSTATE}" || echo "${svc} ${id}" >> "${CSTATE}"
                echo " Container ${svc}  Started"; exit 0 ;;
            ps)
                [ -n "${svc}" ] || { echo "stub: compose ps 缺服务名" >&2; exit 1; }
                grep "^${svc} " "${CSTATE}" | head -1 | cut -d' ' -f2; exit 0 ;;
            logs)
                if [ -f "${BS_LOG:-}" ]; then cat "${BS_LOG}"; else echo "[stub] ${svc} 启动日志"; fi
                exit 0 ;;
        esac
        echo "stub: 不支持 compose ${sub:-?}" >&2; exit 1 ;;
    inspect)
        shift
        fmt=""
        if [ "${1:-}" = "-f" ]; then fmt="$2"; shift 2; fi
        case "${fmt}" in
            "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}nohc{{end}}")
                echo "${BS_CSTATUS:-running}" "${BS_CHEALTH:-healthy}" ;;
            "{{.State.Status}}")  echo "${BS_CSTATUS:-running}" ;;
            "{{.State.Running}}") echo "${BS_CRUN:-true}" ;;
            *) echo '[{"Name":"stub"}]' ;;
        esac
        exit 0 ;;
    ps) echo; exit 0 ;;
    exec)
        shift
        drain=0
        for a in "$@"; do [ "${a}" = "-i" ] && drain=1; done
        while [ $# -gt 0 ]; do case "$1" in -*) shift ;; *) break ;; esac; done
        shift   # 容器名/ID
        cmd="${1:-}"
        case "${cmd}" in
            python)
                # 两个探针都以 heredoc 递代码；非管道 stdin（行终端）时绝不能读，否则挂住
                prog=""; [ -t 0 ] || prog="$(cat 2>/dev/null)"
                case "${prog}" in
                    *"/monitor/api/health"*)               # S9 健康探针
                        if [ "${BS_HEALTH:-ok}" = "ok" ]; then echo 200; exit 0; fi
                        echo "${BS_HEALTH_REASON:-ConnectionRefusedError}"; exit 1 ;;
                    *"om/auth/challenge"*)                 # S10 交接对账
                        [ "${BS_OM:-ok}" = "ok" ] || { echo "PROBE_FAIL URLError"; exit 2; }
                        printf 'mode=docker\ndocker_image=%s\npermission_ok=true\npermission_errors=\nregistry_reachable=false\n' "${BS_APP_IMAGE}"
                        exit 0 ;;
                esac
                echo "stub: 不认识的 python 探针" >&2; exit 1 ;;
            psql|createdb)
                if [ "${cmd}" = "createdb" ]; then exit 0; fi
                q=""
                while [ $# -gt 0 ]; do
                    if [ "${1:-}" = "-tAc" ]; then q="${2:-}"; shift 2; continue; fi
                    shift
                done
                # 只有 docker exec -i（管道喂 SQL）才消费 stdin
                if [ "${drain}" = 1 ] && [ ! -t 0 ]; then cat >/dev/null 2>&1 || true; fi
                case "${q}" in
                    *"pg_database"*) echo 1 ;;
                    *"pg_tables"*)   printf 't_mat_wc_staging\nt_schema_version\nt_validation_error\n' ;;
                    *t_schema_version*) echo "1.0" ;;
                    *) echo "CREATE TABLE" ;;
                esac
                exit 0 ;;
        esac
        echo "stub: 未实现的 docker exec ${cmd:-?}" >&2; exit 1 ;;
    image)
        # docker image inspect [-f FMT] REF
        shift; [ "${1:-}" = inspect ] && shift
        fmt=""
        if [ "${1:-}" = "-f" ]; then fmt="$2"; shift 2; fi
        ref="${1:-}"
        grep -qxF "${ref}" "${STATE}" || exit 1
        case "${fmt}" in
            "{{.Id}}") echo "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef" ;;
            "{{.Os}}/{{.Architecture}}") echo "linux/amd64" ;;
            *) echo "[{\"Id\":\"sha256:stub\"}]" ;;
        esac
        exit 0 ;;
    load)
        # docker load -i TAR：从包内 manifest.json 取 RepoTags 并记账
        t="${*: -1}"
        tags="$(tar -xOf "${t}" manifest.json | grep -o '"RepoTags"[[:space:]]*:[[:space:]]*\[[^]]*\]' | head -1 | sed 's/.*\[//; s/\].*//; s/"//g' | tr ',' '\n')"
        [ -n "${tags}" ] || { echo "stub: ${t} 无 RepoTags" >&2; exit 1; }
        while IFS= read -r g; do
            [ -n "${g}" ] || continue
            echo "Loaded image: ${g}"
            grep -qxF "${g}" "${STATE}" || echo "${g}" >> "${STATE}"
        done <<< "${tags}"
        exit 0 ;;
    run)
        # S5 的 compileall 与 S3 的 MySQL 复检都走这里
        if arg_has "--entrypoint" "$@"; then
            if [ "${BS_PROBE:-ok}" = "authfail" ]; then
                echo "AUTH_FAIL 127.0.0.1:${LP:-3306} OperationalError" >&2; exit 2
            fi
            echo "OK 127.0.0.1:3306 accounts=a01,a02"; exit 0
        fi
        # 找到 python 之后的参数，交宿主 python3 执行（cwd 已是沙箱根）
        set -- "$@"
        while [ $# -gt 0 ] && [ "${1}" != "python" ]; do shift; done
        [ $# -gt 0 ] || { echo "stub: docker run 参数不认识" >&2; exit 1; }
        shift
        cd "${BS_ROOT}" || exit 1
        python3 "$@" ;;
    *) echo "stub: 未实现的 docker 子命令 $*" >&2; exit 1 ;;
esac
SH
chmod +x "${SB}/bin/docker"
ln -sf "$(command -v python3)" "${SB}/bin/python"

export PATH="${SB}/bin:${PATH}"
export BS_ROOT="${SB}"
export BS_STATE="${SB}/storage/.stub_images"
export BS_PROBE="${MODE}"
export BS_APP_IMAGE="${APPREF}"

# S9 两条失败分类：业务库问题（日志命中关键字） vs 应用异常（不命中）
case "${MODE}" in
    s9db)
        export BS_HEALTH=fail BOOT_HEALTH_WAIT=6
        export BS_HEALTH_REASON="pymysql.err.OperationalError: (2003, \"Can't connect to MySQL server on '10.0.0.9'\")"
        printf '%s\n' 'Traceback (most recent call last):' "  File \"main.py\", line 1, in <module>" "pymysql.err.OperationalError: (2003, Can't connect to MySQL server on '10.0.0.9')" > "${SB}/storage/.stub_applog"
        export BS_LOG="${SB}/storage/.stub_applog" ;;
    s9app)
        export BS_HEALTH=fail BOOT_HEALTH_WAIT=6
        export BS_HEALTH_REASON="ModuleNotFoundError: No module named 'tortoise'"
        printf '%s\n' 'Traceback (most recent call last):' '  File "main.py", line 8, in <module>' 'ImportError: cannot import name create_app' > "${SB}/storage/.stub_applog"
        export BS_LOG="${SB}/storage/.stub_applog" ;;
    omwarn)
        export BS_OM=fail ;;
    portmismatch)
        # S0 断言项：boot.env 声明的中间件端口 ≠ 容器实际绑定（host 网络无改端口通道）
        printf 'REDIS_PORT=1234\n' >> "${SB}/inbox/boot.env" ;;
esac

# 沙箱里 compose 的 ${HOST_DEPLOY_DIR} 等插值不影响 S0（纯文本解析），把卷目录建好
mkdir -p "${SB}/volumes/redis" "${SB}/volumes/postgres" "${SB}/volumes/uptime-kuma" "${SB}/logs"

# 资源阈值放宽（开发机内存不足 2GB），中间件绑定端口改到空闲值（本机 6379/5432 已被占）
RUN_ARGS=""
[ "${MODE}" = "plan" ] && RUN_ARGS="--plan"
run_once() {
    PF_MIN_DISK_GB=1 PF_MIN_MEM_MB=256 PF_REDIS_BIND=16399 PF_PG_BIND=15499 \
        bash "${SB}/scripts/bootstrap/assemble.sh" ${RUN_ARGS} </dev/null 2>&1 | sed "s|${SB}|<SB>|g" | tail -"${1:-70}"
    echo "assemble rc=${PIPESTATUS[0]}"
}
run_once
if [ "${MODE}" = "rerun" ]; then
    echo "===== 第二遍（inbox 已改名 → 必须拒绝重复触发）====="
    run_once 12
fi
if [ "${MODE}" = "idempotent" ]; then
    echo "===== 回绕 inbox 后第二遍（校幂等：镜像跳过 / 租户跳过 / .env 不写 / 死锁接管）====="
    done_dir="$(find "${SB}" -maxdepth 1 -name 'inbox.done-*' | head -1)"
    [ -n "${done_dir}" ] && mv "${done_dir}" "${SB}/inbox"
    run_once
fi
echo "--- 产物 ---"
if [ -f "${SB}/.env" ]; then
    echo ".env 权限=$(stat -c %a "${SB}/.env")"
    grep -E '^(HOST_DEPLOY_DIR|REDIS_HOST|THIS_DB_HOST|THIS_DB_PORT|PROJECT_DIR|PROJECT_JSON|PORT|DOCKER_IMAGE|MYAPS_DB_HOST|MYAPS_DB_PORT|MYAPS_DB_SET|MYAPS_MAIN_DB|LOG_LEVEL|TRUNON_SCHEDULER|NOT_IN_BASE)=' "${SB}/.env" | sed "s|${SB}|<SB>|g"
    grep -cE '^(ADMIN_PASSWORD|THIS_DB_PASSWORD)=[A-Za-z0-9]{8,}' "${SB}/.env" | sed 's/^/已生口令条数: /'
fi
if [ -f "${SB}/storage/.first_boot" ]; then
    echo ".first_boot 权限=$(stat -c %a "${SB}/storage/.first_boot") 键=$(cut -d= -f1 "${SB}/storage/.first_boot" | tr '\n' ' ')"
fi
[ -d "${SB}/project_files/ZEST" ] && echo "租户目录: $(ls "${SB}/project_files/ZEST" | tr '\n' ' ')"
if [ -d "${SB}/storage/.bootstrap.lock" ]; then echo "锁仍在（异常退出保留现场）"; else echo "锁已释放"; fi
if [ -f "${SB}/storage/deploy_manifest.json" ]; then
    echo "--- deploy_manifest.json ---"
    cat "${SB}/storage/deploy_manifest.json"
fi
if [ -f "${SB}/storage/first_deploy_report.md" ]; then
    echo "--- first_deploy_report.md ---"
    cat "${SB}/storage/first_deploy_report.md"
    if [ -f "${SB}/storage/.first_boot" ] && grep -qF "$(cut -d= -f2 "${SB}/storage/.first_boot" | head -1)" "${SB}/storage/first_deploy_report.md"; then
        echo "❌ 报告里泄漏了明文口令"
    else
        echo "报告不含明文口令 ✓"
    fi
fi
ls -d "${SB}"/inbox.done-* 2>/dev/null | sed 's|.*/|inbox 已改名: |'
if [ -f "${SB}/storage/s9_app_logs.txt" ]; then echo "S9 取证日志: $(wc -l < "${SB}/storage/s9_app_logs.txt") 行"; fi
