# Stage 6 打包版一键复验（缺陷 1/2/4 的取证脚本）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\verify_stage6.ps1 [-WorkDir D:\Temp\um_v6_verify]
#
# 前置：dist\UnifiedMedia\ 已构建；随包分发形态要求 models\ 与 .venv_ai\ 放在
#       **exe 的上一级**（即 dist\models、dist\.venv_ai），本脚本会检查并提示。
#
# 口径（踩过的坑）：
#  * windowed exe 不能用 `&` / `Start-Process` 取退出码 → 统一走 build\pw_run_exe.ps1；
#  * 每个用例都写 --result-json，只认 JSON + 退出码；
#  * 图片用例用**独立 UNIFIEDMEDIA_HOME**，避免历史去重把产物"跳过"掉；
#  * 本地 http.server 由本脚本启动，结束时只杀自己启动的 PID。

param(
    [string]$WorkDir = "D:\Temp\um_v6_verify",
    [string]$Exe = "dist\UnifiedMedia\UnifiedMedia.exe"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $projectRoot

$runner = [scriptblock]::Create((Get-Content -Raw (Join-Path $PSScriptRoot "..\build\pw_run_exe.ps1")))
New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
$summary = [ordered]@{}
$fail = 0

function Invoke-App {
    param([string[]]$Arguments, [int]$Timeout = 300)
    $r = & $runner -Exe $Exe -ArgumentList $Arguments -TimeoutSec $Timeout
    return $r
}

function Show-Result {
    param([string]$Name, $Result, [string]$JsonPath)
    $payload = $null
    if ($JsonPath -and (Test-Path $JsonPath)) {
        $payload = Get-Content $JsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    $ok = ($Result.ExitCode -eq 0)
    if (-not $ok) { $script:fail++ }
    Write-Output ("[{0}] {1}  exit={2} t={3}s" -f ($(if ($ok) { "PASS" } else { "FAIL" })), $Name, $Result.ExitCode, $Result.ElapsedSec)
    return $payload
}

# --- 0. 随包分发形态检查 ----------------------------------------------------
$exeRoot = Split-Path -Parent (Resolve-Path $Exe).Path
$modelsSibling = Join-Path (Split-Path -Parent $exeRoot) "models"
$venvSibling = Join-Path (Split-Path -Parent $exeRoot) ".venv_ai\Scripts\python.exe"
Write-Output ("[check] exe 同级 models: {0}" -f ($(if (Test-Path $modelsSibling) { "OK $modelsSibling" } else { "缺失 $modelsSibling" })))
Write-Output ("[check] exe 同级 .venv_ai: {0}" -f ($(if (Test-Path $venvSibling) { "OK $venvSibling" } else { "缺失 $venvSibling" })))

# --- 1. --version -----------------------------------------------------------
$r = Invoke-App -Arguments @("--version") -Timeout 60
$summary["version"] = @{ exit = $r.ExitCode; stdout = $r.StdOut.Trim() }
if ($r.ExitCode -ne 0) { $fail++ }
Write-Output ("[version] exit={0} stdout={1}" -f $r.ExitCode, $r.StdOut.Trim())

# --- 2. --probe-translate（缺陷 1）-----------------------------------------
$probeJson = Join-Path $WorkDir "probe.json"
$r = Invoke-App -Arguments @("--probe-translate", "--result-json", $probeJson) -Timeout 300
$p = Show-Result -Name "probe-translate" -Result $r -JsonPath $probeJson
if ($p) {
    Write-Output ("          verdict={0} backend={1} models={2}" -f $p.verdict, $p.translation_backend, $p.translate_models_root)
    Write-Output ("          sample: {0} -> {1}" -f $p.sample_translation_in, $p.sample_translation_out)
    $summary["probe"] = @{ verdict = $p.verdict; backend = $p.translation_backend; models = $p.translate_models_root; ai_python = $p.ai_python; sample_out = $p.sample_translation_out }
}

# --- 3. AI 字幕（缺陷 1）---------------------------------------------------
$wav = Join-Path $WorkDir "zh_speech.wav"
if (-not (Test-Path $wav)) {
    Add-Type -AssemblyName System.Speech
    $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $synth.SelectVoice("Microsoft Huihui Desktop")
    $synth.SetOutputToWaveFile($wav)
    $synth.Speak("你好，欢迎使用统一媒体工作站。这是一次人工智能字幕的测试。今天的天气很好。")
    $synth.Dispose()
}
$aiJson = Join-Path $WorkDir "ai.json"
$r = Invoke-App -Arguments @("--ai-subtitle", $wav, "--subtitle-out", (Join-Path $WorkDir "zh_speech.ai.zh.srt"),
    "--ai-model", "small", "--ai-language", "zh", "--result-json", $aiJson) -Timeout 900
$p = Show-Result -Name "ai-subtitle(zh)" -Result $r -JsonPath $aiJson
if ($p) {
    $summary["ai_zh"] = @{ ok = $p.ok; segments = $p.segments; device = $p.device; srt = $p.srt }
    Write-Output ("          segments={0} device={1}" -f $p.segments, $p.device)
    Write-Output ("          srt: {0}" -f (($p.srt_preview -split "`n") -join " | "))
}
$aiEnJson = Join-Path $WorkDir "ai_en.json"
$r = Invoke-App -Arguments @("--ai-subtitle", $wav, "--subtitle-out", (Join-Path $WorkDir "zh_speech.ai.en.srt"),
    "--ai-model", "small", "--ai-language", "zh", "--ai-task", "translate", "--result-json", $aiEnJson) -Timeout 900
$p = Show-Result -Name "ai-subtitle(zh->en)" -Result $r -JsonPath $aiEnJson
if ($p) {
    $summary["ai_en"] = @{ ok = $p.ok; segments = $p.segments; backend = $p.translation_backend }
    Write-Output ("          translation_backend={0} segments={1}" -f $p.translation_backend, $p.segments)
    Write-Output ("          srt: {0}" -f (($p.srt_preview -split "`n") -join " | "))
}

# --- 4. 视频下载（本地 http.server）----------------------------------------
$srv = Join-Path $WorkDir "srv"
New-Item -ItemType Directory -Force -Path $srv | Out-Null
$sample = Join-Path $srv "sample.mp4"
if (-not (Test-Path $sample)) {
    & .\bin\ffmpeg.exe -y -f lavfi -i "testsrc2=size=320x240:rate=15:duration=3" `
        -f lavfi -i "sine=frequency=440:duration=3" -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest $sample | Out-Null
}
$server = Start-Process -FilePath ".\.venv\Scripts\python.exe" -ArgumentList "-m", "http.server", "8791", "--bind", "127.0.0.1" `
    -WorkingDirectory $srv -PassThru -WindowStyle Hidden
Start-Sleep -Seconds 2
try {
    $env:UNIFIEDMEDIA_HOME = Join-Path $WorkDir "home"
    if (Test-Path $env:UNIFIEDMEDIA_HOME) { Remove-Item $env:UNIFIEDMEDIA_HOME -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $env:UNIFIEDMEDIA_HOME | Out-Null
    $videoJson = Join-Path $WorkDir "video.json"
    $outVideo = Join-Path $WorkDir "out_video"
    if (Test-Path $outVideo) { Remove-Item $outVideo -Recurse -Force }
    $r = Invoke-App -Arguments @("--download", "http://127.0.0.1:8791/sample.mp4", "--out", $outVideo, "--result-json", $videoJson) -Timeout 180
    $p = Show-Result -Name "video-download" -Result $r -JsonPath $videoJson
    $srcBytes = (Get-Item $sample).Length
    if ($p) {
        $summary["video"] = @{ ok = $p.ok; bytes = $p.bytes; source_bytes = $srcBytes; library_added = $p.library_added; origin = $p.origin }
        Write-Output ("          bytes={0} source={1} library {2}->{3} origin={4}" -f $p.bytes, $srcBytes, $p.library_count_before, $p.library_count, $p.origin)
    }
}
finally {
    if ($server -and -not $server.HasExited) { Stop-Process -Id $server.Id -Force }
}

# --- 5. 图片下载 ×3（独立 home，避免历史去重）------------------------------
$env:UNIFIEDMEDIA_HOME = Join-Path $WorkDir "home_img"
if (Test-Path $env:UNIFIEDMEDIA_HOME) { Remove-Item $env:UNIFIEDMEDIA_HOME -Recurse -Force }
New-Item -ItemType Directory -Force -Path $env:UNIFIEDMEDIA_HOME | Out-Null
$imageUrls = @(
    "https://www.w3school.com.cn/i/photo/tulip.jpg",
    "https://www.w3school.com.cn/i/photo/img_5terre.jpg",
    "https://www.w3school.com.cn/i/photo/klematis.jpg"
)
$outImage = Join-Path $WorkDir "out_image"
if (Test-Path $outImage) { Remove-Item $outImage -Recurse -Force }
$imgIndex = 1
foreach ($url in $imageUrls) {
    $imgJson = Join-Path $WorkDir ("img_{0}.json" -f $imgIndex)
    $r = Invoke-App -Arguments @("--download", $url, "--out", $outImage, "--kind", "image", "--result-json", $imgJson) -Timeout 180
    $p = Show-Result -Name ("image-{0}" -f $imgIndex) -Result $r -JsonPath $imgJson
    if ($p) { Write-Output ("          files={0} bytes={1} origin={2}" -f ($p.files -join ","), $p.total_bytes, $p.origin) }
    $imgIndex++
}

# --- 6. 主页扫描 ------------------------------------------------------------
$scanJson = Join-Path $WorkDir "scan.json"
$r = Invoke-App -Arguments @("--scan-profile", "https://www.youtube.com/@NASA", "--limit", "3", "--result-json", $scanJson) -Timeout 300
$p = Show-Result -Name "scan-profile" -Result $r -JsonPath $scanJson
if ($p) {
    $summary["scan"] = @{ count = $p.count; normalized_url = $p.normalized_url }
    Write-Output ("          count={0} url={1}" -f $p.count, $p.normalized_url)
}

# --- 7. 窗口几何（缺陷 4）--------------------------------------------------
$geomJson = Join-Path $WorkDir "geom.json"
$r = Invoke-App -Arguments @("--dump-geometry", "--geometry-page", "downloader", "--geometry-size", "1040x660", "--result-json", $geomJson) -Timeout 300
$p = Show-Result -Name "dump-geometry" -Result $r -JsonPath $geomJson
if ($p) {
    $clipCount = ($p.clipped_controls | Measure-Object).Count
    $summary["geometry"] = @{ min_height = $p.minimum_size_hint.height; work_height = $p.work_area.height; clipped = $clipCount }
    Write-Output ("          min_height={0} work_area={1} clipped={2} window={3}x{4}" -f `
        $p.minimum_size_hint.height, $p.work_area.height, $clipCount, $p.window.width, $p.window.height)
}

Remove-Item Env:UNIFIEDMEDIA_HOME -ErrorAction SilentlyContinue
$summary | ConvertTo-Json -Depth 5 | Set-Content -Path (Join-Path $WorkDir "stage6_summary.json") -Encoding UTF8
Write-Output ""
Write-Output ("STAGE6_SUMMARY failures={0} -> {1}" -f $fail, (Join-Path $WorkDir "stage6_summary.json"))
exit ([Math]::Min(1, $fail))
