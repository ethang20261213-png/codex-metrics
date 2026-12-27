# Windows 一键卸载脚本（默认保留 metrics.sqlite3 历史账本，传 -Purge 一并清除）
param(
    [switch]$Purge
)

$ErrorActionPreference = "SilentlyContinue"

$CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
$MetricsDir = Join-Path $CodexHome "token-metrics"
$AppInstallDir = Join-Path $env:LOCALAPPDATA "CodexMetrics"

Write-Host "1/3 停止托盘应用与后台采集进程..."
Get-Process -Name "CodexMetrics" | Stop-Process -Force
Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and $_.CommandLine -like "*token-metrics*codex-metrics*daemon*"
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force
}

Write-Host "2/3 移除开机自启项与托盘程序目录..."
Remove-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name "CodexMetrics"
Remove-Item -Recurse -Force $AppInstallDir

if ($Purge) {
    Write-Host "3/3 清理全部本地数据与账本：$MetricsDir ..."
    Remove-Item -Recurse -Force $MetricsDir
} else {
    Write-Host "3/3 移除程序脚本（保留历史账本 $MetricsDir\metrics.sqlite3*）..."
    Remove-Item -Force (Join-Path $MetricsDir "codex-metrics"), (Join-Path $MetricsDir "*.py"), (Join-Path $MetricsDir "rates.json")
}

Write-Host "✅ Windows 卸载完成。"
