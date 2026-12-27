<#
.SYNOPSIS
    MyAPS API 首次部署装配器（Windows 骨架）
.DESCRIPTION
    方案：docs/spec/First-Deploy-Bootstrap-Spec.md §6 + §6.1（Windows Docker 四处差异）
    前提：客户机只有 Docker + git；Docker Desktop / Docker Engine on Windows 承载全部运行时与中间件。

    当前状态：仅步骤编排与只读探测可用，写操作均为 TODO，实际执行即中止且无副作用。
    阻塞项（P0.5 未完成前不可对 Windows 客户交付）：
      1) docker-compose.windows.yml（去掉 host 网络 + 显式 ports）
      2) REDIS_HOST / THIS_DB_HOST 改容器网络服务名
      3) /var/run/docker.sock 实测（不通则 om 远程升级降级为手动）
      4) C:\ 盘符路径归一化与 Docker Desktop File sharing 断言
#>
[CmdletBinding()]
param(
    [switch]$Plan,          # 只打印执行计划，不做任何动作
    [switch]$Unattended     # 无人值守：禁止交互，失败即退出
)

$ErrorActionPreference = 'Stop'

# 装配器位于 scripts/bootstrap/，项目根为上两级
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppRoot   = Split-Path -Parent (Split-Path -Parent $ScriptDir)
# HOST_DEPLOY_DIR 由脚本自身路径推导，禁止人工填写（spec §5）
$HostDeployDir = $AppRoot

$InboxDir    = Join-Path $AppRoot 'inbox'
$ManifestIn  = Join-Path $InboxDir 'manifest.in'
$StorageDir  = Join-Path $AppRoot 'storage'
$ReportFile  = Join-Path $StorageDir 'first_deploy_report.md'
$OverrideFile = Join-Path $AppRoot 'docker-compose.windows.yml'

function Write-Log($msg)  { Write-Host ("[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $msg) }
function Stop-Step($step, $action) {
    throw "$step（$action）尚未实现 —— 见 docs/spec/First-Deploy-Bootstrap-Spec.md §6.1"
}

if (-not (Test-Path $ManifestIn)) {
    throw "未找到 $ManifestIn —— 请先投递 bootstrap 交付包（spec §4.1）"
}
if ($Plan) { Write-Log 'plan 模式：以下动作均不执行' }

# ---------------- S0 preflight（只读） ----------------
Write-Log 'S0 preflight —— 自检开始'
$serverVer = docker version --format '{{.Server.Version}}' 2>$null
if (-not $serverVer) { throw 'docker daemon 无应答（Docker Desktop / Engine 未启动或权限不足）' }
Write-Log "  ✓ docker 可用，Server=$serverVer"
# TODO: 架构匹配 / sha256 完整性 / 镜像名一致性 / 端口占用 / MySQL 容器视角可达 / 磁盘内存 / File sharing 授权
Stop-Step 'S0' 'Windows 专项自检（§6.1 #4 与 #3 必须实测）'

# ---------------- 以下为写操作阶段，逐项实现后放开 ----------------
# S1  建目录 logs/ storage/ volumes/{redis,postgres,uptime-kuma}
# S2  网络模式判定：Windows 必须叠加 $OverrideFile（缺失即中止）
# S3  docker load inbox/images/*.tar
# S4  docker compose up -d redis postgres（bridge 网络，不发布中间件端口）
# S5  解包 tenant.tar.gz → project_files/，用 app 镜像跑 python -m compileall 校验
# S6  由 .env.example + boot.env 渲染 .env（REDIS_HOST=redis / THIS_DB_HOST=postgres）
# S7  docker compose -f docker-compose.yml -f docker-compose.windows.yml up -d app
# S8  docker exec -i myaps_postgres psql 建缓冲表（监控表由应用 lifespan 自建）
# S9  轮询 /monitor/api/health ≥120s —— 必须从 Windows 侧 curl，不能只在容器内
# S10 写 storage/deploy_manifest.json + 报告，inbox 改名 inbox.done-<ts>
Stop-Step 'S1' 'Windows 装配写操作阶段'
