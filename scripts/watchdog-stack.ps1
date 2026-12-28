# watchdog-stack.ps1
# 主機端守護：每 5 分鐘確認 TradingAgents 全棧存活，異常自動恢復；每日備份資料庫一次。
# 由排程任務「TradingAgents-Watchdog」呼叫（見 scripts/register-watchdog.ps1）。
#
# 為什麼要在 Docker 之外：restart policy 與 autoheal 都活在 Docker 裡，引擎停了、或容器被
# docker compose down 移除時，沒有任何機制會把服務帶回來（原本只有下次登入才會補）。
#
# 恢復原則（由輕到重，連續異常才動手，避免與部署/冷啟動互相干擾）：
#   Docker Desktop 沒在跑        → 啟動它
#   容器缺席或停止（60 秒後複查） → compose up（不重建、不改動執行中的容器）
#   容器在跑但網頁無回應（3 次）  → 只重啟該容器
#   引擎無回應持續 15 分鐘        → 重啟 Docker Desktop（會短暫中斷同機其他專案；2 小時內最多一次，
#                                   使用者 2026-12-28 同意）
#
# 維護時暫停：New-Item logs\watchdog.pause（60 分鐘後自動失效）
# 手動檢查一次：powershell -File scripts\watchdog-stack.ps1

$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root "logs"
$log = Join-Path $logDir "watchdog.log"
$stateFile = Join-Path $logDir "watchdog-state.json"
$pauseFile = Join-Path $logDir "watchdog.pause"
$backupDir = "D:\tradingagents-backup"
$backupKeep = 7
$containers = @("ta-timescaledb", "ta-redis", "ta-qdrant", "ta-backend", "ta-celery-worker",
    "ta-celery-beat", "ta-frontend", "ta-autoheal", "ta-prometheus", "ta-grafana")
$endpoints = @{
    "ta-backend"  = "http://127.0.0.1:8000/health/ready"
    "ta-frontend" = "http://127.0.0.1:3000/login"
}

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Write-Log($msg) {
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 5MB) { Move-Item $log "$log.1" -Force }
    Add-Content -Path $log -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $msg" -Encoding utf8
}

# 執行 docker 指令並設時限：引擎卡死時 docker CLI 會無限等待
function Invoke-Docker([string]$arguments, [int]$timeoutSec) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = "docker"
    $psi.Arguments = $arguments
    $psi.WorkingDirectory = $root
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $p = [System.Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEndAsync()
    $err = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit($timeoutSec * 1000)) {
        try { $p.Kill() } catch {}
        return @{ Code = -1; Out = ""; Err = "timeout ${timeoutSec}s" }
    }
    return @{ Code = $p.ExitCode; Out = $out.Result; Err = $err.Result }
}

# 應執行而未執行的容器；查詢失敗時回空（不可把「查不到」當成「全部停了」）
function Get-Missing {
    $ps = Invoke-Docker "ps --format {{.Names}}" 60
    if ($ps.Code -ne 0) { Write-Log "容器清單查詢失敗：$($ps.Err.Trim())"; return }
    $running = $ps.Out -split "`r?`n"
    $containers | Where-Object { $running -notcontains $_ }
}

function Test-Http([string]$url) {
    try {
        return (Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 20).StatusCode -eq 200
    } catch { return $false }
}

# 狀態（連續失敗次數、上次備份時間）
$state = @{}
if (Test-Path $stateFile) {
    try {
        (Get-Content $stateFile -Raw -Encoding utf8 | ConvertFrom-Json).PSObject.Properties |
            ForEach-Object { $state[$_.Name] = $_.Value }
    } catch { Write-Log "狀態檔損壞，重新開始計數" }
}
function Save-State { $state | ConvertTo-Json | Out-File $stateFile -Encoding utf8 }
function Add-Fail([string]$key) { $state[$key] = [int]$state[$key] + 1; return $state[$key] }
function Clear-Fail([string]$key) {
    if ([int]$state[$key] -gt 0) { Write-Log "恢復正常：$key" }
    $state[$key] = 0
}

# 同時只允許一個實例（備份或 compose 可能超過 5 分鐘）
$mutex = New-Object System.Threading.Mutex($false, "TradingAgentsWatchdog")
try { $owned = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) { exit 0 }

try {
    if (Test-Path $pauseFile) {
        if ((Get-Item $pauseFile).LastWriteTime -gt (Get-Date).AddMinutes(-60)) { exit 0 }
        Remove-Item $pauseFile -Force
        Write-Log "暫停檔已逾 60 分鐘，恢復守護"
    }

    # ── 1. Docker 引擎 ──
    # 主機忙碌時單次查詢可能超過 30 秒（2026-12-27 演練實測）→ 同一輪內重試，不可一次就放棄
    $dockerProcess = "Docker Desktop", "com.docker.backend"
    foreach ($try in 1..3) {
        $info = Invoke-Docker "version --format {{.Server.Version}}" 45
        if ($info.Code -eq 0) { break }
        if (-not (Get-Process $dockerProcess -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Seconds 10
    }
    if ($info.Code -ne 0) {
        $n = Add-Fail "engine"
        Write-Log "Docker 引擎查詢失敗（第 $n 次）：$($info.Err.Trim())"
        if (-not (Get-Process $dockerProcess -ErrorAction SilentlyContinue)) {
            Write-Log "Docker Desktop 未執行 → 啟動"
            Start-Process "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
        } else {
            if (-not $state["engineSince"]) { $state["engineSince"] = (Get-Date).ToString("s") }
            $since = [datetime]$state["engineSince"]
            $lastRestart = if ($state["engineRestart"]) { [datetime]$state["engineRestart"] } else { [datetime]::MinValue }
            # 主機滿載時管理介面會塞住、但容器仍正常服務（2026-12-29 實測）→ 重啟反而造成中斷
            $serving = @($endpoints.Values | Where-Object { Test-Http $_ }).Count -gt 0
            if ($serving) {
                Write-Log "網站仍正常服務，不重啟 Docker"
                $state["engineSince"] = ""
            } elseif ($n -ge 3 -and $since -lt (Get-Date).AddMinutes(-15) -and $lastRestart -lt (Get-Date).AddHours(-2)) {
                Write-Log "Docker 引擎自 $since 起無回應 → 重啟 Docker Desktop"
                $state["engineRestart"] = (Get-Date).ToString("s")
                Save-State
                $rs = Invoke-Docker "desktop restart --timeout 300" 330
                Write-Log "docker desktop restart → exit=$($rs.Code) $($rs.Err.Trim())"
                if ($rs.Code -ne 0) {
                    # 官方指令也卡住時，結束 Docker Desktop 程序再啟動
                    Get-Process $dockerProcess -ErrorAction SilentlyContinue | Stop-Process -Force -Confirm:$false
                    Start-Sleep -Seconds 15
                    Start-Process "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
                    Write-Log "已改以重新啟動程序方式恢復"
                }
            }
        }
        Save-State
        exit 1
    }
    Clear-Fail "engine"
    $state["engineSince"] = ""

    # ── 2. 容器 ──
    $missing = @(Get-Missing)
    if ($missing.Count -gt 0) {
        Write-Log "容器未執行：$($missing -join ', ')，60 秒後複查"
        Start-Sleep -Seconds 60
        # 複查期間可能剛開始部署
        if (Test-Path $pauseFile) { exit 0 }
        $missing = @(Get-Missing)
    }
    if ($missing.Count -gt 0) {
        $n = Add-Fail "containers"
        $up = Invoke-Docker "compose --profile frontend --profile monitoring up -d --no-build --no-recreate" 400
        Write-Log "自動啟動（第 $n 次）：$($missing -join ', ') → exit=$($up.Code)"
        if ($up.Code -ne 0) { Write-Log $up.Err.Trim() }
        Save-State
        exit 1
    }
    Clear-Fail "containers"

    # ── 3. 實際連線 ──
    foreach ($name in $endpoints.Keys) {
        if (Test-Http $endpoints[$name]) { Clear-Fail $name; continue }
        $n = Add-Fail $name
        Write-Log "$name 無回應（第 $n 次）"
        if ($n -ge 3) {
            $r = Invoke-Docker "restart $name" 180
            Write-Log "重啟 $name → exit=$($r.Code)"
            $state[$name] = 0
        }
    }
    Save-State

    # ── 4. 每日備份（資料庫健康時才做；失敗 1 小時後再試）──
    $newest = Get-ChildItem "$backupDir\ta_*.dump" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime | Select-Object -Last 1
    $due = (-not $newest) -or ($newest.LastWriteTime -lt (Get-Date).AddHours(-24))
    $lastTry = if ($state["backupTry"]) { [datetime]$state["backupTry"] } else { [datetime]::MinValue }
    if ($due -and $lastTry -lt (Get-Date).AddHours(-1) -and (Test-Path "D:\")) {
        $state["backupTry"] = (Get-Date).ToString("s")
        Save-State
        New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
        $file = "ta_$(Get-Date -Format 'yyyyMMdd_HHmmss').dump"
        $partial = Join-Path $backupDir "partial.tmp"
        $tmp = "/tmp/ta-watchdog.dump"
        $d = Invoke-Docker "exec ta-timescaledb pg_dump -U postgres -Fc -f $tmp tradingagents_tw" 1800
        # 能列出目錄才算可還原的檔案
        $v = if ($d.Code -eq 0) { Invoke-Docker "exec ta-timescaledb pg_restore -l $tmp" 120 } else { $d }
        $c = if ($v.Code -eq 0) { Invoke-Docker "cp ta-timescaledb:$tmp `"$partial`"" 600 } else { $v }
        Invoke-Docker "exec ta-timescaledb rm -f $tmp" 60 | Out-Null
        if ($c.Code -eq 0 -and (Get-Item $partial).Length -gt 50MB) {
            Move-Item $partial (Join-Path $backupDir $file) -Force
            (Get-Item (Join-Path $backupDir $file)).LastWriteTime = Get-Date
            Write-Log "備份完成 $file（$([int]((Get-Item (Join-Path $backupDir $file)).Length/1MB)) MB）"
            Get-ChildItem "$backupDir\ta_*.dump" | Sort-Object LastWriteTime -Descending |
                Select-Object -Skip $backupKeep | Remove-Item -Force -Confirm:$false
        } else {
            Remove-Item $partial -Force -ErrorAction SilentlyContinue
            Write-Log "備份失敗：$($c.Err.Trim())"
        }
    }
    exit 0
} finally {
    $mutex.ReleaseMutex()
}
