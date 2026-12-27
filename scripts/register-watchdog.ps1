# register-watchdog.ps1
# 註冊排程任務「TradingAgents-Watchdog」：登入後 3 分鐘起，每 5 分鐘執行 watchdog-stack.ps1。
# 執行一次即可：  ./scripts/register-watchdog.ps1
# 移除：          Unregister-ScheduledTask -TaskName 'TradingAgents-Watchdog' -Confirm:$false

$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "watchdog-stack.ps1"
if (-not (Test-Path $script)) { throw "找不到 $script" }

$taskName = "TradingAgents-Watchdog"
# conhost --headless：每 5 分鐘執行一次而不閃出視窗
$action = New-ScheduledTaskAction -Execute "conhost.exe" `
    -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$script`""
$every = New-TimeSpan -Minutes 5
$now = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval $every
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$logon.Delay = "PT3M"
$logon.Repetition = $now.Repetition
# Interactive：Docker Desktop 需要使用者桌面工作階段才能啟動
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 60)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $now, $logon `
    -Principal $principal -Settings $settings -Force | Out-Null
Write-Host "已註冊排程任務：$taskName（每 5 分鐘）" -ForegroundColor Green
