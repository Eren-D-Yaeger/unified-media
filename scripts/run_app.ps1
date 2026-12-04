# 启动 UnifiedMedia 主程序
#
# 用法：powershell -ExecutionPolicy Bypass -File scripts\run_app.ps1
#       powershell -ExecutionPolicy Bypass -File scripts\run_app.ps1 -Smoke
#
# 约定：一律使用项目内 .venv，禁止使用系统 Python。

param(
    [switch]$Smoke,
    [string]$LogLevel = ""
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Error "未找到虚拟环境解释器：$python`n请先创建 .venv（见 docs/ENVIRONMENT.md）。"
    exit 1
}

Set-Location $projectRoot

# libmpv 位于 lib\mpv\libmpv-2.dll，由 app/services/player/mpv_locator.py（V2）负责定位；
# 这里不设置 PYMPV_DLL，避免掩盖定位逻辑本身的问题。

$arguments = @("-m", "app.main")
if ($Smoke) { $arguments += "--smoke" }
if ($LogLevel) { $arguments += @("--log-level", $LogLevel) }

Write-Host "[run_app] $python $($arguments -join ' ')" -ForegroundColor Cyan
& $python @arguments
$code = $LASTEXITCODE
Write-Host "[run_app] 退出码：$code" -ForegroundColor Cyan
exit $code
