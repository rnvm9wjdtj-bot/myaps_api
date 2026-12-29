#!/usr/bin/env bash
# S0–S10 隔离沙箱自检（不进交付流程，只在开发机/演示机跑）
# 做法：把装配器复制到独立目录当项目根，用 bin/docker 桩替代真实 daemon，
#       于是不碰宿主机镜像、不启动任何容器，也能跑完 S0→S10 并落全部产物。
#       （因此镜像 tar 只做 KB 级的 docker-save 元数据壳，不依赖真镜像）
# 用法：sandbox_selftest.sh [run|plan|portmismatch|authfail|badpy|omwarn|s9db|s9app|rerun|idempotent|jsonenv|nosource|pwkeep|pwplaceholder|setmismatch|baremetal|skelunreg]
#   run          全链路 S0→S10，期望 rc=0
#   plan         只打印执行计划（含 S4/S7–S10 的 plan 文案），不执行任何动作
#   portmismatch S0 拦截 boot.env 端口声明≠实际绑定，期望零副作用中止
#   authfail     S3 认证级复检失败中止；badpy  S5 租户脚本语法错中止
#   omwarn       S10 om 交接对账不一致 → 告警不阻断（rc=0）
#   s9db/s9app   S9 两条失败分类（业务库问题 / 应用异常）
#   rerun        inbox 已改名 → 拒绝重复触发；idempotent  回绕 inbox → 各项跳过
#   jsonenv      boot.env 业务库六项留空 → 真值取自租户 json（S0 告警放行 + S3 容器探针真跑合并）
#   nosource     boot.env 留空且租户 json 无 env 段 → S0 必须拦（两个来源都没给）
#   pwkeep       jsonenv 基础上跑完首遍后手改 .env 口令再跑二遍：boot.env 留空不得盖掉现场值
#   pwplaceholder  boot.env 口令写的是 CHANGEME：留空合法但占位值仍必须被 S0 拦住
#   setmismatch  只在租户 json 里把主账套写歪（MAIN_DB 不在 SET 内）：S0 看不见，S3 合并后必须拦
#   baremetal    裸机（无仓库工作副本）：部署根无宿主文件，S0 用骨架 compose 预检、S1 从 inbox/host-skel 补齐
#   skelunreg    裸机 + 包内有骨架但 manifest 未登记 compose：S1 只按登记条目补齐，这种包必须 S0 中止（不能只 warn）
#   osmismatch   非 Linux daemon：host_os=linux 的包碰上 Server.Os=windows 的 daemon，必须 S0 中止（本装配器只支持 Linux Docker）
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"   # 项目根
SB="${SRC}/.bs_sandbox"
MODE="${1:-run}"
rm -rf "${SB}"
mkdir -p "${SB}/scripts/bootstrap/lib" "${SB}/bin" "${SB}/storage" "${SB}/inbox/images" \
         "${SB}/inbox/host-skel/scripts/migrate/staging"
cp "${SRC}/scripts/bootstrap/assemble.sh" "${SB}/scripts/bootstrap/"
cp "${SRC}/scripts/bootstrap/lib/preflight.sh" "${SB}/scripts/bootstrap/lib/"
cp "${SRC}/scripts/bootstrap/inbox.example/manifest.in" "${SB}/inbox/"
cp "${SRC}/scripts/bootstrap/inbox.example/boot.env"    "${SB}/inbox/"
# 宿主骨架样本（交付包内由 P4.5 打包）：baremetal 模式只保留 inbox/host-skel，部署根不放任何仓库文件
cp "${SRC}/docker-compose.yml" "${SRC}/.env.example" "${SB}/inbox/host-skel/"
cp "${SRC}/scripts/migrate/staging/setup_staging_tables.sh" \
   "${SRC}/scripts/migrate/staging/staging_tables.sql" \
   "${SB}/inbox/host-skel/scripts/migrate/staging/"
if [ "${MODE}" != "baremetal" ] && [ "${MODE}" != "skelunreg" ]; then
    # 模拟“客户机有仓库工作副本”：宿主文件已在部署根，S1 不应动用骨架
    cp "${SRC}/docker-compose.yml" "${SRC}/.env.example" "${SB}/"
    # S8 复用真实建表脚本（不预建，只把容器内 psql 桩掉）
    mkdir -p "${SB}/scripts/migrate"
    cp -r "${SRC}/scripts/migrate/staging" "${SB}/scripts/migrate/"
fi
if [ "${MODE}" = "baremetal" ] || [ "${MODE}" = "skelunreg" ]; then
    # 产包 P5 会把 host-skel 的 sha256 回填真值；沙箱手工做同一件事，让 S0 真做一次完整性校验
    for rel in docker-compose.yml .env.example scripts/migrate/staging/setup_staging_tables.sh scripts/migrate/staging/staging_tables.sql; do
        kh="$(sha256sum "${SB}/inbox/host-skel/${rel}" | cut -d' ' -f1)"
        sed -i "s|^host-skel/${rel}=sha256:.*|host-skel/${rel}=sha256:${kh}|" "${SB}/inbox/manifest.in"
    done
fi
if [ "${MODE}" = "skelunreg" ]; then
    # 造一个“骨架文件在包里但 manifest 漏登记”的包（手工产包/手改 manifest 的形状）
    sed -i "\|^host-skel/docker-compose\.yml=|d" "${SB}/inbox/manifest.in"
fi

# 解析层回归：_container_name 必须取 app 服务块的，不能是 compose 里第一个 container_name
# （踩过的坑：grep -m1 命中 redis 的 myaps_redis，S10 om 对账探错容器）
# COMPOSE_FILE 用仓库里的那份：baremetal 模式下沙箱部署根此刻还没有 compose（S1 才补）
CN="$(APP_ROOT="${SB}" COMPOSE_FILE="${SRC}/docker-compose.yml" INBOX_DIR="${SB}/inbox" BOOT_ENV="${SB}/inbox/boot.env" \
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

# 桩 MySQL 端口：借一个本机确实在 LISTEN 的端口，让 S0 的 TCP 探测能连上而不必装真 MySQL
LP="$(awk 'FNR>1 && $4=="0A"{split($2,a,":"); print a[2]}' /proc/net/tcp 2>/dev/null | head -1)"
[[ "${LP:-}" =~ ^[0-9A-Fa-f]{4}$ ]] && LP=$((16#${LP})) || LP=22

# 租户包：project_files/ZEST/{dev.json,client.py,remind.py}，其中一份故意放个语法错的文件由 MODE 决定
mkdir -p "${SB}/.mk/project_files/ZEST"
if [ "${MODE}" = "jsonenv" ] || [ "${MODE}" = "pwkeep" ] || [ "${MODE}" = "pwplaceholder" ] || [ "${MODE}" = "setmismatch" ]; then
    # 带完整 env 段的租户 json：boot.env 留空时它就是业务库唯一真值来源
    # 口令故意取含 # 与 = 的形状：这两个字符都是静默截断的诱因（行尾注释剔除、置空判定）
    # setmismatch 只把主账套写到账套集之外，其余与 jsonenv 一致
    jm="jacct1"
    [ "${MODE}" = "setmismatch" ] && jm="jacct9"
    printf '{"mat":[],"env":{"MYAPS_DB_HOST":"127.0.0.1","MYAPS_DB_PORT":%s,"MYAPS_DB_USER":"jsonuser","MYAPS_DB_PASSWORD":"Json#Pw==","MYAPS_DB_SET":"jacct1,jacct2","MYAPS_MAIN_DB":"%s"}}\n' "${LP}" "${jm}" \
        > "${SB}/.mk/project_files/ZEST/dev.json"
else
    printf '{"mat":[]}\n' > "${SB}/.mk/project_files/ZEST/dev.json"
fi
printf 'X = 1\n'      > "${SB}/.mk/project_files/ZEST/client.py"
printf 'def f():\n    return 1\n' > "${SB}/.mk/project_files/ZEST/remind.py"
if [ "${MODE}" = "badpy" ]; then printf 'def broken(:\n' > "${SB}/.mk/project_files/ZEST/remind.py"; fi
tar -czf "${SB}/inbox/tenant.tar.gz" -C "${SB}/.mk" project_files
rm -rf "${SB}/.mk"

# boot.env 现场化：身份字段由产包侧注入（模板已留空），这里模拟 P5 的写入
cat "${SB}/inbox/boot.env" | sed "s|^PROJECT_DIR=.*|PROJECT_DIR=ZEST|; s|^PROJECT_JSON=.*|PROJECT_JSON=dev|" > "${SB}/inbox/boot.env.tmp"
if [ "${MODE}" = "jsonenv" ] || [ "${MODE}" = "pwkeep" ] || [ "${MODE}" = "pwplaceholder" ] || [ "${MODE}" = "nosource" ] || [ "${MODE}" = "setmismatch" ]; then
    # 这几个模式要校的就是留空分支，六项保持模板原样（jsonenv/pwkeep/setmismatch 由租户 json 兜底，nosource 两边都没有）
    :
else
    # 其余模式的夹具 dev.json 没有 env 段，业务库六项必须在这里填全，走的正是“boot.env 填了”那条路
    # 口令含 # 与 == ：_boot_get 无条件剥行尾注释会把 ab#cd 截成 ab，这个夹具就是校它不截
    BOOT_FILLED=1
    sed -i "s|^MYAPS_DB_PASSWORD=.*|MYAPS_DB_PASSWORD=Real#Pass==1|; s|^MYAPS_DB_HOST=.*|MYAPS_DB_HOST=127.0.0.1|; s|^MYAPS_DB_PORT=.*|MYAPS_DB_PORT=${LP}|; s|^MYAPS_DB_USER=.*|MYAPS_DB_USER=probeuser|; s|^MYAPS_DB_SET=.*|MYAPS_DB_SET=acct1,acct2|; s|^MYAPS_MAIN_DB=.*|MYAPS_MAIN_DB=acct1|" "${SB}/inbox/boot.env.tmp"
fi
mv "${SB}/inbox/boot.env.tmp" "${SB}/inbox/boot.env"
if [ "${MODE}" = "pwplaceholder" ]; then
    # 只有口令一项写回占位值：其余留空且 json 齐备，要验的就是“占位值不等于留空”
    sed -i "s|^MYAPS_DB_PASSWORD=.*|MYAPS_DB_PASSWORD=CHANGEME|" "${SB}/inbox/boot.env"
fi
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
        if arg_has "{{.Server.Os}}" "$@"; then echo "${BS_SERVER_OS:-linux}"; exit 0; fi
        if arg_has "{{.OperatingSystem}}" "$@"; then echo "${BS_SERVER_VENDOR:-Ubuntu 24.04 LTS}"; exit 0; fi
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
            if [ "${BS_ENTRY_PY:-}" = "1" ]; then
                # jsonenv：不糊弄，按 docker 参数真跑一遍探针——翻译 --env-file / --env / -v，
                # aiomysql 由桩模块提供，这样 .env 与租户 json 的合并语义才是实测出来的
                ef=""; mnt=""
                while [ $# -gt 0 ]; do
                    case "$1" in
                        --env-file) ef="${2:-}"; shift 2 ;;
                        --env)      case "${2:-}" in *=*) export "${2}" ;; esac; shift 2 ;;
                        -v)         mnt="${2:-}"; shift 2 ;;
                        *)          shift ;;
                    esac
                done
                if [ -n "${ef}" ] && [ -f "${ef}" ]; then
                    while IFS= read -r ln; do
                        case "${ln}" in *=*) [ -n "${ln}" ] && export "${ln}" ;; esac
                    done < "${ef}"
                fi
                if [ -n "${mnt}" ]; then
                    # 容器内路径不可用，把 MYAPS_JSON_ENV 改指到宿主上被挂载的那个抽取文件
                    export MYAPS_JSON_ENV="${mnt%%:*}"
                fi
                PYTHONPATH="${BS_STUBPY:-}" python3 -
                exit $?
            fi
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

# aiomysql 桩：jsonenv 模式下让容器内探针真跑一遍，并把合并后的连接参数落盘供断言
mkdir -p "${SB}/bin/stubpy"
cat > "${SB}/bin/stubpy/aiomysql.py" <<'PY'
import os


class _Cur:
    def __init__(self, dbs):
        self._rows = tuple((d,) for d in dbs)

    async def execute(self, sql):
        pass

    async def fetchall(self):
        return self._rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Conn:
    def __init__(self, dbs):
        self._dbs = dbs

    def cursor(self):
        return _Cur(self._dbs)

    def close(self):
        pass


async def connect(**kw):
    seen = "host=%s port=%s user=%s password=%s" % (
        kw.get("host"), kw.get("port"), kw.get("user"), kw.get("password"))
    path = os.environ.get("BS_MYSQL_SEEN") or ""
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(seen + "\n")
    if not kw.get("password"):
        raise RuntimeError("stub: empty password")
    # “库里有哪些库”由夹具声明，这样 DB_MISSING 分支仍然是真判定而不是恒过
    dbs = [d for d in (os.environ.get("BS_FAKE_DBS") or "").split(",") if d]
    return _Conn(dbs)
PY

export PATH="${SB}/bin:${PATH}"
export BS_ROOT="${SB}"
export BS_STATE="${SB}/storage/.stub_images"
export BS_PROBE="${MODE}"
export BS_APP_IMAGE="${APPREF}"

# jsonenv/pwkeep：让容器探针真跑；桩 MySQL 里只有租户 json 提供的那几个账套库
case "${MODE}" in
    jsonenv|pwkeep|setmismatch)
        export BS_ENTRY_PY=1
        export BS_STUBPY="${SB}/bin/stubpy"
        export BS_MYSQL_SEEN="${SB}/storage/.stub_mysql_seen"
        export BS_FAKE_DBS="jacct1,jacct2" ;;
esac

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
    osmismatch)
        # 交付包写的是 host_os=linux（模板默认），把 daemon 换成非 Linux 形状 → S0 必须中止
        export BS_SERVER_OS=windows ;;
    portmismatch)
        # S0 断言项：boot.env 声明的中间件端口 ≠ 容器实际绑定（host 网络无改端口通道）
        printf 'REDIS_PORT=1234\n' >> "${SB}/inbox/boot.env" ;;
esac

# 沙箱里 compose 的 ${HOST_DEPLOY_DIR} 等插值不影响 S0（纯文本解析），把卷目录建好
mkdir -p "${SB}/volumes/redis" "${SB}/volumes/postgres" "${SB}/volumes/uptime-kuma" "${SB}/logs"

# 资源阈值放宽（开发机内存不足 2GB），中间件绑定端口改到空闲值（本机 6379/5432 已被占）
RUN_ARGS=""
[ "${MODE}" = "plan" ] && RUN_ARGS="--plan"
SB_OUT="${SB}/storage/.stub_out"; : > "${SB_OUT}"
run_once() {
    PF_MIN_DISK_GB=1 PF_MIN_MEM_MB=256 PF_REDIS_BIND=16399 PF_PG_BIND=15499 \
        bash "${SB}/scripts/bootstrap/assemble.sh" ${RUN_ARGS} </dev/null 2>&1 | sed "s|${SB}|<SB>|g" | tee -a "${SB_OUT}" | tail -"${1:-70}"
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
    grep -cE '^THIS_DB_PASSWORD=[A-Za-z0-9]{8,}' "${SB}/.env" | sed 's/^/已生口令条数: /'
    grep -qE '^ADMIN_PASSWORD=111111$' "${SB}/.env" \
        && echo "ADMIN_PASSWORD 留空默认 111111 ✓" || echo "❌ ADMIN_PASSWORD 未落到默认 111111"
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

# 业务库双来源（boot.env 与租户 json）的定向断言
if [ "${MODE}" = "pwkeep" ]; then
    echo "===== pwkeep：现场改 .env 口令后回绕 inbox 再跑一遍 ====="
    PWLINE0="$(grep -m1 '^MYAPS_DB_PASSWORD=' "${SB}/.env")"
    sed -i 's|^MYAPS_DB_PASSWORD=.*|MYAPS_DB_PASSWORD=SiteChangedPw|' "${SB}/.env"
    echo "首遍 .env 口令行: ${PWLINE0}（留空即 json 兜底），现改为现场值后重跑"
    rm -f "${SB}/storage/.stub_mysql_seen"
    done_dir="$(find "${SB}" -maxdepth 1 -name 'inbox.done-*' | head -1)"
    [ -n "${done_dir}" ] && mv "${done_dir}" "${SB}/inbox"
    run_once 40
    echo "--- pwkeep 断言 ---"
    echo "重跑后 .env 口令行: $(grep -m1 '^MYAPS_DB_PASSWORD=' "${SB}/.env")"
    grep -m1 '^MYAPS_DB_PASSWORD=SiteChangedPw$' "${SB}/.env" >/dev/null \
        && echo "✓ 现场改的口令未被 boot.env 留空盖掉" || echo "❌ 现场口令被重跑抹掉了"
    grep -E 'S6 MYAPS_DB_PASSWORD 保留 .env 现值' "${SB_OUT}" | tail -1
    [ -f "${SB}/storage/.stub_mysql_seen" ] && echo "重跑后探针实收: $(tail -1 "${SB}/storage/.stub_mysql_seen")"
fi
if [ "${MODE}" = "jsonenv" ]; then
    echo "===== jsonenv 断言 ====="
    JX="${SB}/storage/.tenant_json.env"
    # 抽取件在 S3 用完就删，所以权限只能从日志里取证（当场看文件已不存在）
    grep -E '已抽出 .*权限 600' "${SB_OUT}" | head -1
    grep -qE '已抽出 .*权限 600' "${SB_OUT}" \
        && echo "✓ 租户 json 已抽取且权限 600" || echo "❌ 没看到抽取件的 600 权限记录"
    [ -f "${JX}" ] && echo "❌ 明文口令抽取件还驻留在 storage/（该目录挂进容器）" \
        || echo "✓ 抽取件已清理，storage/ 不留明文副本"
    if [ -f "${SB}/storage/.stub_mysql_seen" ]; then
        echo "容器探针实收合并结果: $(head -1 "${SB}/storage/.stub_mysql_seen")"
        [ "$(grep -c 'password=Json#Pw==' "${SB}/storage/.stub_mysql_seen")" -ge 1 ] \
            && echo "✓ 口令来自租户 json（boot.env 未填，含 # 与 == 也没被截断）" || echo "❌ 口令未从 json 兜底"
    else
        echo "❌ 探针未跑到（看上方 S3 输出）"
    fi
    # 探针里的 python 是 heredoc 递进去的，heredoc 嵌在命令替换里少写一个收尾括号就会整段变字面量，得有声报警
    grep -qE "^OK 127\.0\.0\.1:${LP} accounts=jacct1,jacct2 main=jacct1" "${SB_OUT}" \
        && echo "✓ S3 探针输出已回吐生效值" || echo "❌ S3 探针没交出 OK 行（heredoc/参数传递断了）"
    grep -E '^MYAPS_DB_(HOST|PORT|USER|PASSWORD|SET|MAIN_DB)=' "${SB}/.env"
    grep -E 'S0.*(留空|取自租户 json)' "${SB_OUT}" | head -4
    grep -E 'S6 .*(已置空|保留 .env 现值)' "${SB_OUT}" | head -8
    grep -qF '取自租户 json 的 env 段' "${SB}/storage/first_deploy_report.md" \
        && echo "✓ 报告标明了业务库取值来源" || echo "❌ 报告未标明来源"
    RPT="$(grep -m1 '^- 业务库：' "${SB}/storage/first_deploy_report.md")"
    case "${RPT}" in *"127.0.0.1:${LP}"*jacct1*jacct2*) echo "✓ 报告写出的是生效值：${RPT}" ;; *) echo "❌ 报告里业务库仍是空白：${RPT}" ;; esac
fi
if [ "${MODE}" = "nosource" ] || [ "${MODE}" = "pwplaceholder" ]; then
    echo "===== ${MODE} 断言 ====="
    grep -E 'S0 中止|得有一个来源|至少得有一个来源|占位值' "${SB_OUT}" | head -4
    [ -f "${SB}/.env" ] && echo "❌ S0 拦不住，已经写到 .env" || echo "✓ S0 拦截且零副作用（未生成 .env）"
fi
if [ "${MODE}" = "setmismatch" ]; then
    echo "===== setmismatch 断言（主账套不在账套集里，只写在 json）====="
    grep -E 'MAIN_OUT_OF_SET|S3 业务库复检未通过|容器复检取值来源' "${SB_OUT}" | head -4
    grep -q 'MAIN_OUT_OF_SET' "${SB_OUT}" \
        && echo "✓ S3 合并后拦住了 json 里的主账套错配" || echo "❌ 探针把 MAIN_DB 隐式追加进账套集，错配没拦"
    grep -q '账套配置自洽' "${SB_OUT}" \
        && echo "❌ 壳侧居然说自洽（boot.env 全留空，它看不到值）" || echo "✓ 壳侧未误判，判定确实落在 S3"
    [ -f "${SB}/.env" ] && echo "❌ 拦不住，已经写到 .env" || echo "✓ S3 拦截且零副作用（未生成 .env）"
    [ -f "${SB}/storage/.tenant_json.env" ] && echo "❌ 抽取件未清理" || echo "✓ 抽取件已清理"
fi
# boot.env 填了值的模式：口令里的 # 与 = 必须原样落到 .env（_boot_get 只剥空白引出的注释）
if [ "${MODE}" = "baremetal" ]; then
    echo "===== baremetal 断言（裸机无仓库：宿主文件全由 S1 从 inbox/host-skel 补齐）====="
    grep -E '宿主仓库文件 .* 项缺失|S1 已从 inbox/host-skel 补齐' "${SB_OUT}" | head -4
    grep -q '宿主仓库文件 4 项缺失，S1 将从 inbox/host-skel 补齐' "${SB_OUT}" \
        && echo "✓ S0 识别出部署根无仓库文件，交由 S1 从骨架补齐" || echo "❌ S0 未识别宿主文件缺失"
    grep -q 'host-skel/docker-compose.yml：sha256 相符' "${SB_OUT}" \
        && echo "✓ S0 对 host-skel 做了真实 sha256 校验" || echo "❌ S0 未校验 host-skel 摘要"
    grep -q 'S1 已从 inbox/host-skel 补齐 4 个宿主文件' "${SB_OUT}" \
        && echo "✓ S1 按 manifest 补齐 4 个宿主文件" || echo "❌ S1 未按 manifest 补齐宿主文件"
    done_dir="$(find "${SB}" -maxdepth 1 -name 'inbox.done-*' | head -1)"
    if [ -n "${done_dir}" ]; then
        badsk=""
        for rel in docker-compose.yml .env.example scripts/migrate/staging/setup_staging_tables.sh scripts/migrate/staging/staging_tables.sql; do
            if [ ! -f "${SB}/${rel}" ] || ! cmp -s "${SB}/${rel}" "${done_dir}/host-skel/${rel}"; then
                badsk="${badsk} ${rel}"
            fi
        done
        [ -z "${badsk}" ] \
            && echo "✓ 部署根补齐件与包内骨架逐字节一致（含嵌套目录 scripts/migrate/staging）" \
            || echo "❌ 补齐件缺失或不一致：${badsk# }"
    else
        echo "❌ 未找到 inbox.done-* 目录（S10 未跑完？）"
    fi
    [ -f "${SB}/.env" ] && echo "✓ .env 已由骨架 .env.example 渲染" || echo "❌ 未生成 .env（S6 找不到基线？）"
fi
if [ "${MODE}" = "skelunreg" ]; then
    echo "===== skelunreg 断言（骨架在包内但未登记 manifest：必须 S0 中止）====="
    grep -E '未登记进 manifest|S0 preflight 未通过' "${SB_OUT}" | head -3 | sed 's/\x1b\[[0-9;]*m//g'
    grep -q 'host-skel/docker-compose.yml 在位但未登记进 manifest' "${SB_OUT}" \
        && echo "✓ S0 把“未登记”当硬失败（不再只 warn）" || echo "❌ S0 未拦住未登记的骨架文件"
    grep -q 'S1 已从 inbox/host-skel 补齐' "${SB_OUT}" \
        && echo "❌ S0 已中止，不应走到 S1" || echo "✓ 已在 S1 之前中止"
    # 零副作用：S0 不写任何东西，三个补齐目标都没落盘、也没生成 .env 与 inbox.done-*
    [ ! -f "${SB}/docker-compose.yml" ] && [ ! -f "${SB}/.env.example" ] \
        && echo "✓ 部署根未被写入任何宿主文件" || echo "❌ 中止前已把骨架落到部署根"
    [ ! -f "${SB}/.env" ] && echo "✓ 零副作用：未生成 .env" || echo "❌ S0 中止后仍渲染了 .env"
    [ -z "$(find "${SB}" -maxdepth 1 -name 'inbox.done-*')" ] \
        && echo "✓ 零副作用：inbox 未改名" || echo "❌ 已跑到 S10"
fi
if [ "${MODE}" = "osmismatch" ]; then
    echo "===== osmismatch 断言（非 Linux daemon 必须被 S0 拦截）====="
    grep -E 'Server.Os=windows 不被支持|S0 preflight 未通过' "${SB_OUT}" | head -3 | sed 's/\x1b\[[0-9;]*m//g'
    grep -q 'Server.Os=windows 不被支持' "${SB_OUT}" \
        && echo "✓ S0 拦住了非 Linux daemon（本装配器只支持 Linux Docker）" || echo "❌ 非 Linux daemon 未拦住"
    grep -q 'S0 中止于 _pf_target_os' "${SB_OUT}" \
        && echo "✓ 在 _pf_target_os 处中止，后面的断言不再产生噪声" || echo "❌ 中止位置不对（应停在 _pf_target_os）"
    [ ! -f "${SB}/.env" ] && echo "✓ 零副作用：未生成 .env" || echo "❌ S0 中止后仍渲染了 .env"
    [ -z "$(find "${SB}" -maxdepth 1 -name 'inbox.done-*')" ] \
        && echo "✓ 零副作用：inbox 未改名" || echo "❌ 已跑到 S10"
fi
if [ "${MODE}" = "run" ]; then
    echo "===== run 反向断言（仓库工作副本在位，S1 不得动用骨架）====="
    grep -q 'S1 已从 inbox/host-skel 补齐' "${SB_OUT}" \
        && echo "❌ 仓库文件已在位，不应从 host-skel 补齐" \
        || echo "✓ 仓库文件在位时未动用 host-skel 骨架"
fi
if [ "${BOOT_FILLED:-}" = "1" ] && [ -f "${SB}/.env" ]; then
    grep -q '^MYAPS_DB_PASSWORD=Real#Pass==1$' "${SB}/.env" \
        && echo "✓ boot.env 口令含 # 与 == 也完整透传进 .env" \
        || echo "❌ 口令被截断了：$(grep -m1 '^MYAPS_DB_PASSWORD=' "${SB}/.env")"
fi
