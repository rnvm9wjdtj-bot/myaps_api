#!/usr/bin/env pwsh
<#
.SYNOPSIS
    assemble.ps1 的 host-skel 逻辑自检（开发期夹具，不进交付包）
.DESCRIPTION
    用法：pwsh -File scripts/bootstrap/selftest/ps1_skel_selftest.ps1
    覆盖：manifest [files] 解析（含 CRLF/注释/跨 section）、裸机判定的两种成因、按登记条目补齐、
          现场文件不覆盖、非法键名拦截、override 的「现场优先、缺则骨架」回退顺序。
    边界：Linux/macOS 容器里的 pwsh 只能证明 PowerShell 逻辑本身，不等于 Windows 行为
          （盘符路径、File sharing、命名管道属 spec §13 B6 的实机项）。
    注意：PowerShell 里 `Ok(cond, 'desc')` 会把整串当成一个数组传给第一个参数（逗号是数组运算符，
          不是参数分隔符），所以断言函数一律写成 `Ok <cond> <desc>`（空格分隔）。
#>
$ErrorActionPreference = 'Stop'

$SelfDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Assemble = Join-Path $SelfDir '../assemble.ps1'
# 约定：MYAPS_PS1_LIB_ONLY=1 时 assemble.ps1 只定义函数就 return（见该文件的守卫行）
$env:MYAPS_PS1_LIB_ONLY = '1'
. $Assemble

foreach ($fn in 'Get-ManifestFileKey', 'Test-HostSkeleton', 'Resolve-HostSkeleton', 'Resolve-ComposeOverride') {
    if (-not (Get-Command -Name $fn -ErrorAction SilentlyContinue)) {
        Write-Host "❌ assemble.ps1 未导出函数 $fn"
        exit 1
    }
}

$script:fail = 0
function Ok {
    param($cond, [string]$desc)
    if ($cond) { Write-Host "  ✓ $desc" } else { Write-Host "❌ $desc"; $script:fail++ }
}
function ThrowsLike {
    param($block, [string]$needle, [string]$desc)
    $msg = ''
    try { & $block | Out-Null } catch { $msg = $_.Exception.Message }
    if ($msg -ne '' -and $msg.Contains($needle)) {
        Write-Host "  ✓ $desc"
    } else {
        Write-Host "❌ $desc —— 期望文案含「$needle」，实际：$(if ($msg) { $msg } else { '未抛异常' })"
        $script:fail++
    }
}

$Root = Join-Path ([IO.Path]::GetTempPath()) ('ps1skel-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $Root -Force | Out-Null

# 造 inbox/：Present=骨架里实际有的文件，Register=写进 manifest [files] 的键（可故意漏登记）
function New-Inbox {
    param([string]$Base, [string[]]$Register, [string[]]$Present)
    $inbox = Join-Path $Base 'inbox'
    $skel  = Join-Path $inbox 'host-skel'
    New-Item -ItemType Directory -Path $skel -Force | Out-Null
    foreach ($rel in $Present) {
        $p = Join-Path $skel $rel
        New-Item -ItemType Directory -Path (Split-Path -Parent $p) -Force | Out-Null
        Set-Content -LiteralPath $p -Value ("skel:" + $rel)
    }
    $lines = @('[files]')
    foreach ($k in $Register) { $lines += ($k + '=sha256:' + ('0' * 64)) }
    $mf = Join-Path $inbox 'manifest.in'
    Set-Content -LiteralPath $mf -Value $lines
    return @{ inbox = $inbox; skel = $skel; manifest = $mf }
}
function New-Case {
    param([string]$Name, [string[]]$Register, [string[]]$Present, [string[]]$OnSite)
    $base = Join-Path $Root $Name
    New-Item -ItemType Directory -Path $base -Force | Out-Null
    foreach ($rel in $OnSite) {
        $p = Join-Path $base $rel
        New-Item -ItemType Directory -Path (Split-Path -Parent $p) -Force | Out-Null
        Set-Content -LiteralPath $p -Value ("onsite:" + $rel)
    }
    return New-Inbox -Base $base -Register $Register -Present $Present
}

$req = @('docker-compose.yml',
         'scripts/migrate/staging/setup_staging_tables.sh',
         'scripts/migrate/staging/staging_tables.sql',
         '.env.example')
$regAll = @($req | ForEach-Object { "host-skel/$_" })

Write-Host "夹具根：$Root"
Write-Host '—— manifest [files] 解析 ——'
$mftest = Join-Path $Root 'keys.txt'
@(
    '[package]'
    'ver=1.0.0'
    '[files]'
    '# 注释行不是键'
    'images/app.tar=sha256:aaa'
    '   spaced.key =sha256:bbb'
    "host-skel/crlf.yml=sha256:ccc`r"
    '[image]'
    'app=myaps-api:1'
) | Set-Content -LiteralPath $mftest
$keys = @(Get-ManifestFileKey -ManifestPath $mftest)
Ok ($keys -contains 'images/app.tar') '取到 [files] 段的键'
Ok ($keys -contains 'spaced.key') '键名前导空格与等号前空格不影响解析'
Ok ($keys -contains 'host-skel/crlf.yml') 'CRLF 行尾的 \r 已剥掉（不被并进键名）'
Ok ((-not ($keys -contains 'app')) -and (-not ($keys -contains 'ver'))) '其它 section 的键不混进来'
Ok (@(Get-ManifestFileKey -ManifestPath (Join-Path $Root 'no-such-file')).Count -eq 0) 'manifest 不存在时返回空集合而不是报错'

Write-Host '—— Test-HostSkeleton（S0 只读判定）——'
$a = New-Case -Name 'A' -Register $regAll -Present $req -OnSite @()
$caseA = Join-Path $Root 'A'
$miss = @(Test-HostSkeleton -AppRoot $caseA -HostSkelDir $a.skel -ManifestPath $a.manifest -Required $req)
Ok ($miss.Count -eq 4) "裸机（部署根无仓库文件）：判为待补齐 $($miss.Count) 项（期望 4）"
Ok (-not (Test-Path -LiteralPath (Join-Path $caseA 'docker-compose.yml'))) '判定过程不写盘（S0 保持零副作用）'

$b = New-Case -Name 'B' -Register $regAll -Present $req -OnSite @('docker-compose.yml')
$missB = @(Test-HostSkeleton -AppRoot (Join-Path $Root 'B') -HostSkelDir $b.skel -ManifestPath $b.manifest -Required $req)
Ok ($missB.Count -eq 3) "有仓库工作副本：现场已有的 compose 不算待补齐（实得 $($missB.Count)）"

# 骨架在包里但 manifest 漏登记 compose —— 与 bash 侧 skelunreg 同一形状，必须硬失败
$c = New-Case -Name 'C' -Register @($regAll | Where-Object { $_ -ne 'host-skel/docker-compose.yml' }) -Present $req -OnSite @()
ThrowsLike { Test-HostSkeleton -AppRoot (Join-Path $Root 'C') -HostSkelDir $c.skel -ManifestPath $c.manifest -Required $req } `
    '未登记进 manifest' '漏登记骨架 → 中止并点名 manifest（不是静默放行）'

# 旧包：既无现场又无骨架
$d = New-Case -Name 'D' -Register @() -Present @('scripts/migrate/staging/staging_tables.sql') -OnSite @()
ThrowsLike { Test-HostSkeleton -AppRoot (Join-Path $Root 'D') -HostSkelDir $d.skel -ManifestPath $d.manifest -Required $req } `
    '旧包需客户机备有仓库工作副本' '包内无骨架 → 中止并说明旧包前提'

Write-Host '—— Resolve-HostSkeleton（S1 落盘）——'
$caseE = Join-Path $Root 'E'
$e = New-Case -Name 'E' -Register $regAll -Present $req -OnSite @('docker-compose.yml')
$n = Resolve-HostSkeleton -AppRoot $caseE -HostSkelDir $e.skel -ManifestPath $e.manifest
Ok ($n -eq 3) "补齐现场缺件 3 个（实得 $n）"
Ok ((Get-Content -LiteralPath (Join-Path $caseE '.env.example') -Raw).StartsWith('skel:')) '缺失件从骨架落盘'
Ok (Test-Path -LiteralPath (Join-Path $caseE 'scripts/migrate/staging/setup_staging_tables.sh')) '嵌套目录随键名创建'
Ok ((Get-Content -LiteralPath (Join-Path $caseE 'docker-compose.yml') -Raw).StartsWith('onsite:')) '现场已有文件不被覆盖'

# 非法键名：.. 穿越与绝对路径都不能把文件写到部署根之外
$fBase = Join-Path $Root 'F'
$f = New-Case -Name 'F' -Register @('host-skel/../../evil_parent', 'host-skel//tmp/evil_abs') -Present @('.env.example') -OnSite @()
# 穿越键若不被拦截，写目标会跑到部署根之外；绝对路径键则会写到 /tmp
Set-Content -LiteralPath (Join-Path $fBase 'evil_parent') -Value 'escape-src-untouched'
$nf = Resolve-HostSkeleton -AppRoot $fBase -HostSkelDir $f.skel -ManifestPath $f.manifest
Ok ($nf -eq 0) "非法键名全部跳过（补齐数 $nf）"
Ok ((-not (Test-Path -LiteralPath (Join-Path $Root 'evil_parent'))) -and (-not (Test-Path -LiteralPath (Join-Path (Split-Path -Parent $Root) 'evil_parent')))) '未穿越写出部署根之外'
Ok ((Get-Content -LiteralPath (Join-Path $fBase 'evil_parent') -Raw).StartsWith('escape-src-untouched')) '穿越源文件未被改动'
Ok (-not (Test-Path -LiteralPath '/tmp/evil_abs')) '未写出绝对路径目标'

Write-Host '—— Resolve-ComposeOverride ——'
$gBase = Join-Path $Root 'G'
$gSkel = Join-Path $gBase 'inbox/host-skel'
New-Item -ItemType Directory -Path $gSkel -Force | Out-Null
$r0 = Resolve-ComposeOverride -AppRoot $gBase -HostSkelDir $gSkel
Ok ([string]::IsNullOrEmpty($r0)) '两处都没有 override 时返回空（交由调用方中止）'
Set-Content -LiteralPath (Join-Path $gSkel 'docker-compose.windows.yml') -Value 'ov:skel'
$r1 = Resolve-ComposeOverride -AppRoot $gBase -HostSkelDir $gSkel
Ok ($r1 -eq (Join-Path $gSkel 'docker-compose.windows.yml')) '裸机：回退到包内骨架 override'
Set-Content -LiteralPath (Join-Path $gBase 'docker-compose.windows.yml') -Value 'ov:onsite'
$r2 = Resolve-ComposeOverride -AppRoot $gBase -HostSkelDir $gSkel
Ok ($r2 -eq (Join-Path $gBase 'docker-compose.windows.yml')) '有仓库副本：现场 override 优先'

Write-Host ''
if ($script:fail -gt 0) {
    Write-Host "❌ 失败断言 $($script:fail) 条"
    exit 1
}
Write-Host '✅ host-skel 断言全部通过'
exit 0
