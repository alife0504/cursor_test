# restore-db.ps1
# 從 pg_dump 備份還原資料庫。先還原到「新資料庫」，零錯誤才切換；原資料庫改名保留，不刪除。
#
# 用法（PowerShell，專案根目錄）：
#   ./scripts/restore-db.ps1                     # 用 D:\tradingagents-backup 最新備份
#   ./scripts/restore-db.ps1 -Dump D:\xxx.dump   # 指定備份
#
# 不可對 pg_restore 加 --clean：會先刪掉 timescaledb extension，之後所有時序表都還原失敗
# （2026-12-28 演練：733 個錯誤）。
param([string]$Dump, [switch]$Yes, [string]$Container = "ta-timescaledb")

$db = "tradingagents_tw"
$new = "${db}_restoring"
$pause = "C:\Projects\TradingAgents\logs\watchdog.pause"
$services = "ta-backend", "ta-celery-worker", "ta-celery-beat"

function Invoke-Sql([string]$Database, [string]$Sql) {
    docker exec $Container psql -U postgres -d $Database -X -At -v ON_ERROR_STOP=1 -c $Sql
    if ($LASTEXITCODE -ne 0) { throw "SQL 失敗：$Sql" }
}

if (-not $Dump) {
    $Dump = (Get-ChildItem "D:\tradingagents-backup\ta_*.dump" | Sort-Object LastWriteTime | Select-Object -Last 1).FullName
}
if (-not $Dump -or -not (Test-Path $Dump)) { Write-Host "找不到備份檔" -ForegroundColor Red; exit 1 }
Write-Host "將以 $Dump 還原 $db（原資料庫會改名保留）" -ForegroundColor Yellow
if (-not $Yes -and (Read-Host "  輸入 YES 繼續") -ne "YES") { Write-Host "已取消"; exit 1 }

# 1) 還原到新庫；此階段服務照常運作
docker cp $Dump "${Container}:/tmp/restore.dump"
if ($LASTEXITCODE -ne 0) { exit 1 }
Invoke-Sql "postgres" "DROP DATABASE IF EXISTS $new WITH (FORCE)"
Invoke-Sql "postgres" "CREATE DATABASE $new"
Invoke-Sql $new "CREATE EXTENSION IF NOT EXISTS timescaledb"
Invoke-Sql $new "SELECT timescaledb_pre_restore()"
docker exec $Container pg_restore -U postgres -d $new /tmp/restore.dump
$rc = $LASTEXITCODE
docker exec $Container rm -f /tmp/restore.dump
if ($rc -ne 0) { Write-Host "還原有錯誤，未切換；原資料庫完好" -ForegroundColor Red; exit 1 }
Invoke-Sql $new "SELECT timescaledb_post_restore()"
$n = Invoke-Sql $new "SELECT count(*) FROM stock_prices"
if ([int64]$n -lt 1000000) { Write-Host "還原後日K 只有 $n 筆，未切換" -ForegroundColor Red; exit 1 }

# 2) 切換（數秒）；守護程式先暫停，避免中途把服務拉起來
$old = "${db}_before_$(Get-Date -Format 'yyyyMMdd_HHmmss')"
$isLive = $Container -eq "ta-timescaledb"
if ($isLive) { New-Item -ItemType File -Force $pause | Out-Null; docker stop $services | Out-Null }
try {
    Invoke-Sql "postgres" "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname IN ('$db','$new') AND pid <> pg_backend_pid()" | Out-Null
    # 同一交易：兩個改名要嘛都成功、要嘛都不做
    Invoke-Sql "postgres" "BEGIN; ALTER DATABASE $db RENAME TO $old; ALTER DATABASE $new RENAME TO $db; COMMIT"
} finally {
    if ($isLive) { docker start $services | Out-Null; Remove-Item $pause -Force -Confirm:$false }
}
Write-Host "還原完成：日K $n 筆。原資料庫保留為 $old" -ForegroundColor Green
exit 0
