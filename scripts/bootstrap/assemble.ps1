<#
.SYNOPSIS
    MyAPS API 首次部署装配器（Windows 骨架）
.DESCRIPTION
    方案：docs/spec/First-Deploy-Bootstrap-Spec.md §6 + §6.1（Windows Docker 四处差异）
    前提：客户机只需 Docker（不要求 git 与仓库工作副本）；Docker Desktop / Docker Engine on Windows 承载全部运行时与中间件。
    宿主必需文件（docker-compose.yml / .env.example / 建表脚本）优先取部署根现场，缺则由交付包
    inbox/host-skel/ 按 manifest [files] 登记条目补齐 —— 判据与 bash 侧 _pf_host_files 一致。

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
# $PSScriptRoot 优先：它不受调用方式（-File / 点源）影响，$MyInvocation 只做旧版本兼容
$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$AppRoot   = Split-Path -Parent (Split-Path -Parent $ScriptDir)
# HOST_DEPLOY_DIR 由脚本自身路径推导，禁止人工填写（spec §5）
$HostDeployDir = $AppRoot

$InboxDir    = Join-Path $AppRoot 'inbox'
$ManifestIn  = Join-Path $InboxDir 'manifest.in'
$StorageDir  = Join-Path $AppRoot 'storage'
$ReportFile  = Join-Path $StorageDir 'first_deploy_report.md'
# 裸机（无仓库工作副本）时宿主必需文件来自交付包骨架，S1 补齐到部署根
$HostSkelDir = Join-Path $InboxDir 'host-skel'
# 宿主必需清单是五处同源之一：本数组、lib/preflight.sh 的 _pf_host_files、
# prepare/build_deliverable.sh 的 HOST_SKEL_FILES、inbox.example/manifest.in、
# selftest/sandbox_selftest.sh 的 sha 回填循环 —— 新增宿主依赖文件要五处一起改
$HostRequired = @(
    'docker-compose.yml'
    'scripts/migrate/staging/setup_staging_tables.sh'
    'scripts/migrate/staging/staging_tables.sql'
)

function Write-Log($msg)  { Write-Host ("[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $msg) }
function Stop-Step($step, $action) {
    throw "$step（$action）尚未实现 —— 见 docs/spec/First-Deploy-Bootstrap-Spec.md §6.1"
}

# manifest.in 的 [files] 段键名列表（键相对 inbox/）。
# 键名白名单与 bash 侧 _manifest_section 保持同一套字符集，两端解析结果必须一致
function Get-ManifestFileKey {
    param([string]$ManifestPath)
    if (-not (Test-Path -LiteralPath $ManifestPath)) { return @() }
    $keys = @(); $inFiles = $false
    foreach ($line in @(Get-Content -LiteralPath $ManifestPath)) {
        $t = $line -replace "`r", ''
        if ($t -match '^\s*#') { continue }
        if ($t -match '^\s*\[(.+)\]\s*$') { $inFiles = ($Matches[1].Trim() -eq 'files'); continue }
        if ($inFiles -and $t -match '^\s*([A-Za-z0-9_./-]+)\s*=') { $keys += $Matches[1] }
    }
    return $keys
}

# S0 只读判定：部署根有则用现场；没有则要求包内有骨架且已登记进 manifest [files]。
# 判据必须是“已登记”而不是“盘上有同名文件”——S1 只遍历登记条目，光有文件没登记会跑绿却缺件
function Test-HostSkeleton {
    param([string]$AppRoot, [string]$HostSkelDir, [string]$ManifestPath, [string[]]$Required)
    $keys = @(Get-ManifestFileKey -ManifestPath $ManifestPath)
    $missing = @()
    foreach ($rel in $Required) {
        if (Test-Path -LiteralPath (Join-Path $AppRoot $rel)) { continue }
        $skel = Join-Path $HostSkelDir $rel
        if ((Test-Path -LiteralPath $skel) -and ($keys -contains "host-skel/$rel")) { $missing += $rel; continue }
        if (Test-Path -LiteralPath $skel) {
            throw "宿主文件缺失：部署根没有 $rel，包内 inbox/host-skel/$rel 在位但未登记进 manifest [files] —— S1 只补登记过的条目，放行会得到「跑绿却缺件」的部署。回准备机重产，手工包的 manifest 需补 $rel 的 sha256"
        }
        throw "宿主文件缺失：$(Join-Path $AppRoot $rel)，且交付包未带 inbox/host-skel/$rel 可补齐（旧包需客户机备有仓库工作副本）"
    }
    return $missing
}

# S1 落盘：按 manifest 登记的 host-skel/ 条目补齐，部署根已存在的一律不覆盖。
# 键名是交付包内容（外部输入），绝对路径与 .. 穿越必须先挡住，否则会写到部署根之外
function Resolve-HostSkeleton {
    param([string]$AppRoot, [string]$HostSkelDir, [string]$ManifestPath)
    if (-not (Test-Path -LiteralPath $HostSkelDir)) { return 0 }
    $n = 0
    foreach ($key in @(Get-ManifestFileKey -ManifestPath $ManifestPath)) {
        if (-not $key.StartsWith('host-skel/')) { continue }
        $rel = $key.Substring('host-skel/'.Length)
        if ($rel.StartsWith('/') -or $rel.StartsWith('\') -or [IO.Path]::IsPathRooted($rel) `
            -or (($rel -split '[\/]') -contains '..') -or ($rel -notmatch '^[A-Za-z0-9_./-]+$')) {
            Write-Log "S1 告警：host-skel 键名非法，跳过：$key"; continue
        }
        $src = Join-Path $HostSkelDir $rel
        $dst = Join-Path $AppRoot $rel
        if (-not (Test-Path -LiteralPath $src)) { continue }
        if (Test-Path -LiteralPath $dst) { continue }
        $dstDir = Split-Path -Parent $dst
        if (-not (Test-Path -LiteralPath $dstDir)) { New-Item -ItemType Directory -Path $dstDir -Force | Out-Null }
        Copy-Item -LiteralPath $src -Destination $dst
        $n++
    }
    if ($n -gt 0) { Write-Log "S1 已从 inbox/host-skel 补齐 $n 个宿主文件（客户机无仓库工作副本）" }
    return $n
}

# override 位置：现场仓库优先，裸机退到包内骨架（与 bash 侧 _pf_windows 同一回退顺序）
function Resolve-ComposeOverride {
    param([string]$AppRoot, [string]$HostSkelDir)
    foreach ($d in @($AppRoot, $HostSkelDir)) {
        $f = Join-Path $d 'docker-compose.windows.yml'
        if (Test-Path -LiteralPath $f) { return $f }
    }
    return $null
}

# 自检夹具用：MYAPS_PS1_LIB_ONLY=1 时只加载上面的函数就退出（selftest/ps1_skel_selftest.ps1 依赖此约定）
# 守卫必须在函数定义之后、执行流之前，且不依赖 $MyInvocation 是否有值
if ($env:MYAPS_PS1_LIB_ONLY -eq '1') { return }

if (-not (Test-Path $ManifestIn)) {
    throw "未找到 $ManifestIn —— 请先投递 bootstrap 交付包（spec §4.1）"
}
if ($Plan) { Write-Log 'plan 模式：以下动作均不执行' }

# ---------------- S0 preflight（只读） ----------------
Write-Log 'S0 preflight —— 自检开始'
$serverVer = docker version --format '{{.Server.Version}}' 2>$null
if (-not $serverVer) { throw 'docker daemon 无应答（Docker Desktop / Engine 未启动或权限不足）' }
Write-Log "  ✓ docker 可用，Server=$serverVer"

# 裸机判定（只读，与 bash 侧 _pf_host_files 同判据）：无仓库工作副本时依赖包内骨架，缺件即中止
$required = @($HostRequired)
if (-not (Test-Path -LiteralPath (Join-Path $AppRoot '.env'))) { $required += '.env.example' }
$pending = @(Test-HostSkeleton -AppRoot $AppRoot -HostSkelDir $HostSkelDir -ManifestPath $ManifestIn -Required $required)
if ($pending.Count -gt 0) {
    Write-Log "  ✓ 宿主仓库文件 $($pending.Count) 项缺失，S1 将从 inbox/host-skel 补齐：$($pending -join ' ')"
} else {
    Write-Log '  ✓ 宿主仓库文件齐全（仓库工作副本或已补齐）'
}

$OverrideFile = Resolve-ComposeOverride -AppRoot $AppRoot -HostSkelDir $HostSkelDir
if (-not $OverrideFile) {
    throw '缺少 docker-compose.windows.yml（部署根与 inbox/host-skel/ 都没有）—— 不叠加 override 时 host 网络在 Windows 下静默无效，端口不通（spec §6.1 #1）'
}
Write-Log "  · override：$OverrideFile"
# TODO: 架构匹配 / sha256 完整性 / 镜像名一致性 / 端口占用 / MySQL 容器视角可达 / 磁盘内存 / File sharing 授权
Stop-Step 'S0' 'Windows 专项自检（§6.1 #4 与 #3 必须实测）'

# ---------------- 以下为写操作阶段，逐项实现后放开 ----------------
# S1  建目录 logs/ storage/ volumes/{redis,postgres,uptime-kuma}；无仓库副本时 Resolve-HostSkeleton 补齐宿主文件，
#     补齐后要把 compose 解析基准切回部署根（S10 会把 inbox 改名 inbox.done-*，骨架路径会消失）
# S2  网络模式判定：Windows 必须叠加 $OverrideFile（S0 已定位：现场优先、缺则骨架）
# S3  docker load inbox/images/*.tar
# S4  docker compose up -d redis postgres（bridge 网络，不发布中间件端口）
# S5  解包 tenant.tar.gz → project_files/，用 app 镜像跑 python -m compileall 校验
# S6  由 .env.example + boot.env 渲染 .env（REDIS_HOST=redis / THIS_DB_HOST=postgres）
# S7  docker compose -f docker-compose.yml -f $OverrideFile up -d app
# S8  docker exec -i myaps_postgres psql 建缓冲表（监控表由应用 lifespan 自建）
# S9  轮询 /monitor/api/health ≥120s —— 必须从 Windows 侧 curl，不能只在容器内
# S10 写 storage/deploy_manifest.json + 报告，inbox 改名 inbox.done-<ts>
Stop-Step 'S1' 'Windows 装配写操作阶段'
