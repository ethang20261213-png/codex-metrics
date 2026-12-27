# Windows 一键部署脚本：安装跨平台核心引擎、编译/部署 WPF 原生托盘应用并配置自启
param(
    [switch]$NoBuild,
    [string]$PrebuiltExe = "",
    [switch]$NoAutoStart
)

$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
$MetricsDir = Join-Path $CodexHome "token-metrics"
$AppInstallDir = Join-Path $env:LOCALAPPDATA "CodexMetrics"
$ExeTarget = Join-Path $AppInstallDir "CodexMetrics.exe"

Write-Host "1/5 检查 Python 3.11+ 环境..."
$PythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PythonCmd) {
    $PythonCmd = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $PythonCmd) {
    throw "未检测到 Python，请先安装 Python 3.11+（https://www.python.org/downloads/）。"
}
& $PythonCmd.Source -c "import sys; assert sys.version_info >= (3, 11), f'Need Python >= 3.11, got {sys.version}'"

Write-Host "2/5 复制跨平台后台采集引擎至 $MetricsDir ..."
New-Item -ItemType Directory -Force -Path $MetricsDir | Out-Null
New-Item -ItemType Directory -Force -Path $AppInstallDir | Out-Null

$CoreFiles = @(
    "codex-metrics",
    "platform_compat.py",
    "live_quota.py",
    "enrichment.py",
    "metrics_daemon.py",
    "zstd_rollout.py",
    "rates.json"
)
foreach ($file in $CoreFiles) {
    Copy-Item -Force (Join-Path $RootDir "core\$file") (Join-Path $MetricsDir $file)
}

# 生成命令行包装器 codex-metrics.cmd 便于在任意终端调用
$CmdWrapper = Join-Path $AppInstallDir "codex-metrics.cmd"
@"
@echo off
"$($PythonCmd.Source)" "%USERPROFILE%\.codex\token-metrics\codex-metrics" %*
"@ | Set-Content -Encoding ASCII -Path $CmdWrapper

Write-Host "3/5 构建或部署 Windows 原生托盘应用..."
Get-Process -Name "CodexMetrics" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 300

if ($PrebuiltExe -and (Test-Path $PrebuiltExe)) {
    Copy-Item -Force $PrebuiltExe $ExeTarget
} elseif (-not $NoBuild) {
    $Dotnet = Get-Command dotnet -ErrorAction SilentlyContinue
    if (-not $Dotnet) {
        throw "未检测到 .NET 8 SDK。请安装 .NET 8 SDK，或从 GitHub Releases 下载预编译的 CodexMetrics.exe 并传入 -PrebuiltExe。"
    }
    $PublishDir = Join-Path $env:TEMP ("codex-metrics-publish-" + [Guid]::NewGuid().ToString("N"))
    try {
        & $Dotnet.Source publish (Join-Path $RootDir "apps\windows\CodexMetrics.Windows.csproj") `
            -c Release -r win-x64 --self-contained false `
            -p:PublishSingleFile=true -p:IncludeNativeLibrariesForSelfExtract=true `
            -o $PublishDir
        Copy-Item -Force (Join-Path $PublishDir "CodexMetrics.exe") $ExeTarget
    } finally {
        Remove-Item -Recurse -Force $PublishDir -ErrorAction SilentlyContinue
    }
}

Write-Host "4/5 配置用户 PATH 与开机自启..."
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $UserPath) { $UserPath = "" }
if ($UserPath -notlike "*$AppInstallDir*") {
    $NewPath = if ($UserPath.TrimEnd(";")) { "$($UserPath.TrimEnd(';'));$AppInstallDir" } else { $AppInstallDir }
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
}

if (-not $NoAutoStart -and (Test-Path $ExeTarget)) {
    Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name "CodexMetrics" -Value "`"$ExeTarget`""
}

Write-Host "5/5 启动后台守护进程与系统托盘应用..."
if (Test-Path $ExeTarget) {
    Start-Process -FilePath $ExeTarget
} else {
    $Pyw = Get-Command pythonw -ErrorAction SilentlyContinue
    $Runner = if ($Pyw) { $Pyw.Source } else { $PythonCmd.Source }
    Start-Process -FilePath $Runner -ArgumentList "`"$(Join-Path $MetricsDir 'codex-metrics')`" daemon" -WindowStyle Hidden
}

Write-Host ""
Write-Host "✅ Windows 安装完成！"
Write-Host "   - 托盘应用：$ExeTarget"
Write-Host "   - 核心引擎：$MetricsDir"
Write-Host "   - 命令行：重新打开终端后直接运行 codex-metrics today / quota --print"
