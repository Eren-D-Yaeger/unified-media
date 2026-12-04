# 运行 UnifiedMedia 测试套件（一律 offscreen）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\run_tests.ps1                # 全部
#   powershell -ExecutionPolicy Bypass -File scripts\run_tests.ps1 -Marker unit  # 只跑 unit
#   powershell -ExecutionPolicy Bypass -File scripts\run_tests.ps1 -Smoke         # 顺带跑离屏冒烟
#
# 约定：GUI 测试必须在 offscreen 平台运行（无显示器/CI 也能过），
#       数据目录由 tests/conftest.py 注入临时目录，不会写用户真实配置。

param(
    [string]$Marker = "",
    [switch]$Smoke,
    [switch]$Verbose
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Error "未找到虚拟环境解释器：$python"
    exit 1
}

Set-Location $projectRoot

$env:QT_QPA_PLATFORM = "offscreen"
$env:PYTHONIOENCODING = "utf-8"

$arguments = @("-m", "pytest")
if ($Verbose) { $arguments += "-v" } else { $arguments += "-q" }
if ($Marker) { $arguments += @("-m", $Marker) }

Write-Host "[run_tests] QT_QPA_PLATFORM=offscreen" -ForegroundColor Cyan
Write-Host "[run_tests] $python $($arguments -join ' ')" -ForegroundColor Cyan
& $python @arguments
$testCode = $LASTEXITCODE

if ($Smoke) {
    Write-Host "[run_tests] 离屏冒烟：python -m app.main --smoke" -ForegroundColor Cyan
    & $python -m app.main --smoke
    $smokeCode = $LASTEXITCODE
    Write-Host "[run_tests] 冒烟退出码：$smokeCode" -ForegroundColor Cyan
    if ($smokeCode -ne 0) { exit $smokeCode }
}

Write-Host "[run_tests] pytest 退出码：$testCode" -ForegroundColor Cyan
exit $testCode
