# Windows Task Scheduler 註冊範本（不會自動執行；確認無誤後由使用者自行決定執行）
# 預設每天早上 10:00（水利署每日 09:30 前完成登錄後）執行一次每日管線。

param(
    [string]$TaskName = "Thesis_Bao2_Daily_Pipeline",
    [string]$Time = "10:00",
    [string]$PythonExe = (Get-Command python).Source,
    [string]$ScriptPath = "D:\master_thesis\scip-water-scarcity-gis-ai-main\src\automation\run_daily_pipeline.py"
)

Write-Host "預計註冊工作排程：$TaskName（每日 $Time）"
Write-Host "執行指令：$PythonExe `"$ScriptPath`""
Write-Host ""
Write-Host "若要正式註冊，請手動在系統管理員 PowerShell 執行："
Write-Host "  `$action  = New-ScheduledTaskAction -Execute '$PythonExe' -Argument '`"$ScriptPath`"'"
Write-Host "  `$trigger = New-ScheduledTaskTrigger -Daily -At '$Time'"
Write-Host "  Register-ScheduledTask -TaskName '$TaskName' -Action `$action -Trigger `$trigger -Description '寶山第二水庫每日水情抓取、基準風險算分與儀表板刷新'"
