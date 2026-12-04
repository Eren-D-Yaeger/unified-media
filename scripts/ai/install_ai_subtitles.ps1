#Requires -Version 5.1
<#
.SYNOPSIS
    一键重建 UnifiedMedia 的本地 AI 字幕运行时（.venv_ai）+ 安装依赖 + 下载 faster-whisper 模型。

.DESCRIPTION
    只写 <项目根>\.venv_ai\ 和 <项目根>\models\，**绝不**触碰 .venv\、app\、_reference\。

    为什么单独一个 .venv_ai：
      * AI 依赖体积大（ctranslate2 / onnxruntime / av），且版本约束与主程序不同；
      * 旧项目 LocalSpeedPlayer 的结论是「AI worker 必须独立进程 + 独立解释器」，
        崩溃/显存不会拖垮播放器（见 ai_subtitles/worker_main.py:1-13）。
    为什么 av 必须锁 13.1.0：
      faster-whisper 1.2.1 内部调用 av.open(..., metadata_errors="ignore")，
      而 PyAV 19 已移除该关键字参数；本机实测 av 19.0.2 + faster-whisper 1.2.1
      直接抛 TypeError: open() got an unexpected keyword argument 'metadata_errors'。
      （av 14/15 在 Windows + Python 3.12 上没有预编译 wheel，只能源码编译，故锁 13.1.0。）

.PARAMETER ModelSize
    模型档位：tiny / base / small / medium / large-v3（默认 small，484MB 左右）。

.PARAMETER Mirror
    none       = 官方源（huggingface.co / pypi.org）
    hf-mirror  = 模型走 https://hf-mirror.com，pip 走清华镜像
    tuna       = 只把 pip 换成清华镜像
    auto       = 默认先官方，失败自动用镜像重试一次（推荐）

.PARAMETER Cuda
    额外安装 CUDA 运行时 pip 包（nvidia-cublas-cu12 + nvidia-cudnn-cu12），
    仅当你打算用 GPU 推理时才需要；CPU int8 不需要。

.PARAMETER SkipTranslate
    跳过中→英翻译语言包（Argos translate-zh_en，约 71MB）的下载。
    跳过时 AI 字幕仍可用，但翻译只能回退到 Whisper 语音级翻译（质量明显更差）。

.EXAMPLE
    .\scripts\ai\install_ai_subtitles.ps1
    .\scripts\ai\install_ai_subtitles.ps1 -ModelSize tiny -Mirror hf-mirror
    .\scripts\ai\install_ai_subtitles.ps1 -ModelSize small -Cuda -Force
#>
[CmdletBinding()]
param(
    [ValidateSet('tiny', 'base', 'small', 'medium', 'large-v3')]
    [string]$ModelSize = 'small',

    [ValidateSet('auto', 'none', 'hf-mirror', 'tuna')]
    [string]$Mirror = 'auto',

    [switch]$Cuda,
    [switch]$SkipModel,
    [switch]$SkipTranslate,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# --------------------------------------------------------------------------- 路径
$ScriptDir   = $PSScriptRoot
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $ScriptDir)
$VenvDir     = Join-Path $ProjectRoot '.venv_ai'
$ModelsDir   = Join-Path $ProjectRoot 'models'
$VenvPython  = Join-Path $VenvDir 'Scripts\python.exe'

# 安全闸：只允许删自己创建的 .venv_ai
if ((Split-Path -Leaf $VenvDir) -ne '.venv_ai') { throw "拒绝操作：目标不是 .venv_ai（$VenvDir）" }
if ((Split-Path -Leaf (Join-Path $ProjectRoot '.venv')) -eq '.venv') {
    # 显式声明永不触碰主 venv（仅作文档性检查，不参与逻辑）
    $ProtectedVenv = Join-Path $ProjectRoot '.venv'
}

Write-Host "== UnifiedMedia AI 字幕运行时安装 ==" -ForegroundColor Cyan
Write-Host "  项目根   : $ProjectRoot"
Write-Host "  venv     : $VenvDir"
Write-Host "  模型目录 : $ModelsDir\$ModelSize"
Write-Host "  模型档位 : $ModelSize"
Write-Host "  镜像策略 : $Mirror"
Write-Host ""

# --------------------------------------------------------------------------- 1. 解释器
function Find-SystemPython {
    $candidates = @()
    if ($env:UM_SYSTEM_PYTHON) { $candidates += $env:UM_SYSTEM_PYTHON }
    $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe')
    $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe')
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) {
        try {
            $p = & py -3.12 -c "import sys;print(sys.executable)" 2>$null
            if ($p) { $candidates += $p.Trim() }
        } catch { }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $candidates += $cmd.Source }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c) -and ($c -notlike "*\.venv\*")) { return $c }
    }
    throw "找不到系统 Python 3.12。请设置环境变量 UM_SYSTEM_PYTHON 指向 python.exe。"
}

$SystemPython = Find-SystemPython
Write-Host "[1/5] 系统解释器 : $SystemPython"

# --------------------------------------------------------------------------- 2. venv
if ($Force -and (Test-Path $VenvDir)) {
    Write-Host "[2/5] -Force：删除旧 .venv_ai 并重建"
    Remove-Item -Recurse -Force $VenvDir
}
if (-not (Test-Path $VenvPython)) {
    Write-Host "[2/5] 创建 .venv_ai …"
    & $SystemPython -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "venv 创建失败（exit $LASTEXITCODE）" }
} else {
    Write-Host "[2/5] .venv_ai 已存在，复用"
}

# --------------------------------------------------------------------------- 3. pip 依赖
function Invoke-Pip([string[]]$PipArgs, [string]$IndexUrl) {
    $pipCmd = @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-input') + $PipArgs
    if ($IndexUrl) { $pipCmd += @('-i', $IndexUrl) }
    # 必须 Out-Host：否则 pip 的输出会混进函数返回值，$rc 变成数组，-ne 0 永远为真
    & $VenvPython @pipCmd | Out-Host
    return $LASTEXITCODE
}

# 锁版本的原因见文件头注释；numpy/huggingface_hub/tokenizers 由 faster-whisper 传递依赖，
# 这里显式列出便于审计。
$Pins = @(
    'faster-whisper==1.2.1',
    'ctranslate2==4.8.5',
    'av==13.1.0',
    'onnxruntime',
    'numpy',
    'huggingface_hub',
    'tokenizers'
)
if ($Cuda) { $Pins += @('nvidia-cublas-cu12', 'nvidia-cudnn-cu12') }

Write-Host "[3/5] 安装依赖（首次约 200 MB 下载）…"
$tuna = 'https://pypi.tuna.tsinghua.edu.cn/simple'
$rc = switch ($Mirror) {
    'tuna'      { Invoke-Pip $Pins $tuna }
    'hf-mirror' { Invoke-Pip $Pins $tuna }
    'none'      { Invoke-Pip $Pins $null }
    default     {
        $r = Invoke-Pip $Pins $null
        if ($r -ne 0) { Write-Host "  官方 PyPI 失败，改用清华镜像重试一次…" -ForegroundColor Yellow; $r = Invoke-Pip $Pins $tuna }
        $r
    }
}
if ($rc -ne 0) { throw "pip 安装失败（exit $rc）。若为网络问题，改用 -Mirror tuna 重试。" }

Write-Host "[3/5] 已安装版本："
& $VenvPython -c "import importlib.metadata as m;[print('  ',p,m.version(p)) for p in ['faster-whisper','ctranslate2','av','numpy','huggingface_hub','tokenizers','onnxruntime']]"

# --------------------------------------------------------------------------- 4. 模型
if (-not $SkipModel) {
    Write-Host "[4/5] 下载模型 Systran/faster-whisper-$ModelSize …"
    New-Item -ItemType Directory -Force -Path (Join-Path $ModelsDir $ModelSize) | Out-Null
    $Endpoint = switch ($Mirror) { 'hf-mirror' { 'https://hf-mirror.com' } default { '' } }
    $env:HF_HUB_DISABLE_TELEMETRY = '1'
    if ($Endpoint) { $env:HF_ENDPOINT = $Endpoint } else { Remove-Item Env:\HF_ENDPOINT -ErrorAction SilentlyContinue }

    $py = @"
import os, sys, time
from huggingface_hub import snapshot_download, hf_hub_download
repo = 'Systran/faster-whisper-$ModelSize'
dest = r'$ModelsDir\$ModelSize'
REQUIRED = ('config.json', 'model.bin', 'tokenizer.json', 'vocabulary.txt')
t0 = time.time()
try:
    p = snapshot_download(repo_id=repo, local_dir=dest)
    print('snapshot OK', p, round(time.time() - t0, 1), 's', flush=True)
except Exception as exc:
    print('FAILED', type(exc).__name__, exc, file=sys.stderr, flush=True)
    sys.exit(9)
# 网络抖动时 snapshot_download 可能留下"缺文件但看起来正常"的目录
# （实测 tiny 缺 vocabulary.txt -> Cannot load the vocabulary from the model directory），这里补齐
for name in REQUIRED:
    if not os.path.isfile(os.path.join(dest, name)):
        print('补文件:', name, flush=True)
        hf_hub_download(repo_id=repo, filename=name, local_dir=dest)
missing = [n for n in REQUIRED if not os.path.isfile(os.path.join(dest, n))]
if missing:
    print('模型不完整，缺:', missing, file=sys.stderr, flush=True)
    sys.exit(9)
print('model ready:', dest, flush=True)
"@
    $tmpPy = Join-Path $env:TEMP ("um_dl_{0}.py" -f $ModelSize)
    Set-Content -Path $tmpPy -Value $py -Encoding UTF8
    & $VenvPython $tmpPy
    $rc = $LASTEXITCODE
    if ($rc -ne 0 -and -not $Endpoint) {
        Write-Host "  官方 HF 失败，改用 hf-mirror.com 重试一次…" -ForegroundColor Yellow
        $env:HF_ENDPOINT = 'https://hf-mirror.com'
        & $VenvPython $tmpPy
        $rc = $LASTEXITCODE
    }
    Remove-Item $tmpPy -Force -ErrorAction SilentlyContinue
    if ($rc -ne 0) { throw "模型下载失败（exit $rc）。可手动下载 $ModelSize 档并解压到 $ModelsDir\$ModelSize。" }

    $sizeMb = [math]::Round((Get-ChildItem (Join-Path $ModelsDir $ModelSize) -Recurse -File |
        Measure-Object Length -Sum).Sum / 1MB, 1)
    Write-Host "[4/5] 模型就绪：$(Join-Path $ModelsDir $ModelSize)  ($sizeMb MB)"
} else {
    Write-Host "[4/5] -SkipModel：跳过模型下载"
}

# --------------------------------------------------------------------------- 4b. 翻译语言包
# P9（中→英）用 Argos 语言包：纯 CTranslate2 权重（~83MB），不需要 torch。
# 详见 app/services/player/translate_backend.py 文件头。
$TranslateDir  = Join-Path $ModelsDir 'translate'
$TranslatePair = Join-Path $TranslateDir 'zh_en'
if ($SkipTranslate) {
    Write-Host "[4b/5] -SkipTranslate：跳过翻译语言包（翻译将回退 Whisper 语音级）"
} elseif ((Test-Path (Join-Path $TranslatePair 'model\model.bin')) -and
          (Test-Path (Join-Path $TranslatePair 'sentencepiece.model'))) {
    Write-Host "[4b/5] 翻译语言包已就绪：$TranslatePair"
} else {
    Write-Host "[4b/5] 下载中→英翻译语言包 translate-zh_en-1_9（约 71MB）…"
    $ArgosUrl = 'https://argos-net.com/v1/translate-zh_en-1_9.argosmodel'
    $ArgosZip = Join-Path $env:TEMP 'translate-zh_en-1_9.argosmodel'
    New-Item -ItemType Directory -Force -Path $TranslateDir | Out-Null
    try {
        Invoke-WebRequest -Uri $ArgosUrl -OutFile $ArgosZip -UseBasicParsing -TimeoutSec 600
    } catch {
        throw ("翻译语言包下载失败：$ArgosUrl`n$($_.Exception.Message)`n" +
               "可手动下载该 .argosmodel 后解压，把 translate-zh_en-1_9 里的 model\ 与 " +
               "sentencepiece.model 放到 $TranslatePair。")
    }
    # .argosmodel 本质是 zip；stanza\ 只用于句子切分且依赖 torch，本项目不展开
    # 注意：不能用 Expand-Archive——它按扩展名白名单拒绝 .argosmodel
    # （实测报"不是支持的存档文件格式。只有 .zip 才是支持的存档文件格式"），
    # 必须走 ZipFile API，它只认内容不认扩展名。
    $ExtractRoot = Join-Path $env:TEMP ("um_argos_{0}" -f [guid]::NewGuid().ToString('N'))
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ArgosZip, $ExtractRoot)
    $PkgRoot = Join-Path $ExtractRoot 'translate-zh_en-1_9'
    if (-not (Test-Path $PkgRoot)) { throw "语言包结构异常：$PkgRoot 不存在" }
    New-Item -ItemType Directory -Force -Path $TranslatePair | Out-Null
    Copy-Item -Path (Join-Path $PkgRoot '*') -Destination $TranslatePair -Recurse -Force
    Remove-Item -Path (Join-Path $TranslatePair 'stanza') -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -Path $ExtractRoot -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -Path $ArgosZip -Force -ErrorAction SilentlyContinue

    $Need = @('model\model.bin', 'model\config.json', 'sentencepiece.model')
    $Miss = @($Need | Where-Object { -not (Test-Path (Join-Path $TranslatePair $_)) })
    if ($Miss.Count -gt 0) { throw "翻译语言包不完整，缺：$($Miss -join ', ')" }
    $tMb = [math]::Round((Get-ChildItem $TranslatePair -Recurse -File |
        Measure-Object Length -Sum).Sum / 1MB, 1)
    Write-Host "[4b/5] 翻译语言包就绪：$TranslatePair  ($tMb MB)"
}

# --------------------------------------------------------------------------- 5. 自检
Write-Host "[5/5] 自检（导入 + 设备探测 + 翻译后端）…"
& $VenvPython -c "import ctranslate2, av, faster_whisper; print('  av', av.__version__, '| ct2', ctranslate2.__version__, '| fw', faster_whisper.__version__); print('  cuda devices =', ctranslate2.get_cuda_device_count()); print('  cpu compute types =', ctranslate2.get_supported_compute_types('cpu'))"
& $VenvPython -c "import sys; sys.path.insert(0, r'$ProjectRoot'); from app.services.player.translate_backend import select_backend; s = select_backend('auto'); print('  翻译后端 =', s.backend, '|', s.availability.reason)"

Write-Host ""
Write-Host "完成。冒烟测试：" -ForegroundColor Green
Write-Host "  & '$VenvPython' '$ScriptDir\transcribe_smoke.py' <某个音频或视频文件> --device cpu"
Write-Host "  & '$VenvPython' '$ScriptDir\translate_smoke.py'   # 3 句中文 → 英文，人工看质量"
if ($Cuda) {
    Write-Host ""
    Write-Host "GPU 注意：CUDA 推理必须在 import ctranslate2 **之前**把" -ForegroundColor Yellow
    Write-Host "  .venv_ai\Lib\site-packages\nvidia\*\bin 注册进 os.add_dll_directory / PATH，"
    Write-Host "  否则首次 encode 会报 'Library cublas64_12.dll is not found'。"
    Write-Host "  transcribe_smoke.py 里的 prepare_cuda_dll_dirs() 已经做了这件事。"
}
