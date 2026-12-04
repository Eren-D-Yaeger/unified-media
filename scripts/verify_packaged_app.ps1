# 打包版真实验证脚本（V6 Stage 3 复用）
#
# 用法：powershell -ExecutionPolicy Bypass -File scripts\verify_packaged_app.ps1 [-ExpectTitle "UnifiedMedia 1.0.0 - UnifiedMedia"]
#
# 关键口径（踩过的坑）：
#  * 存活/残留判定按 **进程名** UnifiedMedia.exe，不用 CommandLine 通配——
#    否则会匹配到命令行里含项目路径的 DSH NEXT.exe / powershell.exe。
#  * 关窗口按**精确标题**定位，避免关错窗口。
#  * venv 源码运行才需要按命令行整树（python.exe 是 py.exe 垫片）。

param(
    [string]$Exe = "dist\UnifiedMedia\UnifiedMedia.exe",
    [string]$ExpectTitle = "UnifiedMedia 1.0.0 - UnifiedMedia",
    [int]$StartupWaitSeconds = 8,
    [int]$ExitWaitSeconds = 3
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $projectRoot

function Get-AppProcesses {
    # 单实例时 PowerShell 会把单元素数组"拆包"成标量，直接 `.Count` 在本机拿到
    # $null（"明明活着却判 FAIL"）。这里保持输出对象，调用点统一用 @(...) 重新包成数组。
    Get-CimInstance Win32_Process -Filter "Name='UnifiedMedia.exe'"
}

Write-Output "[1/5] 启动 $Exe"
$resolved = (Resolve-Path $Exe).Path
$proc = Start-Process -FilePath $resolved -PassThru
Start-Sleep -Seconds $StartupWaitSeconds

$tree = @(Get-AppProcesses)
Write-Output ("[2/5] 进程数（按进程名）: {0}" -f $tree.Count)
foreach ($item in $tree) { Write-Output ("      pid={0} ws={1:N1}MB path={2}" -f $item.ProcessId, ($item.WorkingSetSize/1MB), $item.ExecutablePath) }
if ($tree.Count -lt 1) { Write-Output "FAIL: 打包版未能保持存活(>${StartupWaitSeconds}s)"; exit 1 }

$window = Get-Process | Where-Object { $_.MainWindowTitle -eq $ExpectTitle } | Select-Object -First 1
if (-not $window) {
    $anyTitle = Get-Process | Where-Object { $_.MainWindowTitle -like "*UnifiedMedia*" } | Select-Object -ExpandProperty MainWindowTitle
    Write-Output "FAIL: 未找到精确标题 '$ExpectTitle'；当前含 UnifiedMedia 的标题：$($anyTitle -join ' | ')"
    exit 1
}
Write-Output ("[3/5] 窗口标题精确匹配: {0} (pid={1})" -f $window.MainWindowTitle, $window.Id)

$logFile = Join-Path $env:LOCALAPPDATA "UnifiedMedia\logs\unifiedmedia.log"
if (Test-Path $logFile) {
    Write-Output "[4/5] 日志尾部:"
    Get-Content $logFile -Tail 6 -Encoding UTF8 | ForEach-Object { Write-Output "      $_" }
} else {
    Write-Output "FAIL: 日志文件不存在: $logFile"
    exit 1
}

Write-Output "[5/5] 关闭窗口并等待进程归零 (<=${ExitWaitSeconds}s)"
$window.CloseMainWindow() | Out-Null
$deadline = (Get-Date).AddSeconds($ExitWaitSeconds)
while ((Get-Date) -lt $deadline) {
    if (@(Get-AppProcesses).Count -eq 0) { break }
    Start-Sleep -Milliseconds 200
}
$remaining = @(Get-AppProcesses)
if ($remaining.Count -ne 0) {
    Write-Output "FAIL: 退出后仍有残留进程"
    foreach ($item in $remaining) { Write-Output ("      pid={0} path={1}" -f $item.ProcessId, $item.ExecutablePath) }
    exit 1
}
Write-Output "PASS: 启动/窗口/日志/退出归零 全部通过"
exit 0
