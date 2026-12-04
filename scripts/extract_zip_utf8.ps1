<#
.SYNOPSIS
    以 UTF-8 方式解压 zip，规避 Windows 自带 Expand-Archive 对未设置 UTF-8 flag 的
    中文/日文文件名产生乱码目录名并报「路径中具有非法字符」的问题。

.DESCRIPTION
    背景：部分 zip 由 Python zipfile / 某些打包器生成，条目名实际是 UTF-8 字节，
    但 general purpose bit 11（UTF-8 flag）未置位。.NET 默认用 CP437/系统 ANSI 解码
    条目名，于是得到乱码。

    本脚本显式用 [System.Text.Encoding]::UTF8 构造 ZipArchive，因此条目名被正确解码。
    随后手工遍历 Entries：
      - 目录项（EndsWith('/')）→ 创建目录
      - 文件项              → ZipFileExtensions::ExtractToFile($e, $target, $true)

    注意：ExtractToFile 不会自动创建父目录，必须自己 CreateDirectory。

.PARAMETER ZipPath
    源 zip 的完整路径。

.PARAMETER Destination
    解压目标目录（不存在则创建）。

.PARAMETER StripTopLevel
    若 zip 内所有条目共享同一个顶层目录，则剥掉该层，把其内容直接铺到 Destination。
    默认 $true —— 这样 Destination 本身就充当「一层同名子目录」，避免
    Destination\<zip 内顶层目录>\... 的双重嵌套。

.PARAMETER Force
    目标文件已存在时覆盖。默认 $false，遇到已存在文件会失败而不是静默覆盖，
    以防误改只读参考源码。

.EXAMPLE
    .\extract_zip_utf8.ps1 -ZipPath D:\a\pkg.zip -Destination D:\ref\proj

.NOTES
    只读参考目录约定：只应解压一次。之后不要再用本脚本覆盖参考源码。
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ZipPath,

    [Parameter(Mandatory = $true)]
    [string]$Destination,

    [bool]$StripTopLevel = $true,

    [switch]$Force
)

$ErrorActionPreference = 'Stop'

# ---- 前置校验 ----------------------------------------------------------
if (-not (Test-Path -LiteralPath $ZipPath -PathType Leaf)) {
    throw "Zip not found: $ZipPath"
}
$ZipPath = (Resolve-Path -LiteralPath $ZipPath).ProviderPath
$Destination = [System.IO.Path]::GetFullPath($Destination)

Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

if (-not (Test-Path -LiteralPath $Destination)) {
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
}

# ---- 打开 zip（关键：显式 UTF8）----------------------------------------
$fs = [System.IO.File]::OpenRead($ZipPath)
try {
    # 第 4 个参数 $false = leaveOpen:$false；第 5 个参数 = 条目名编码
    $za = New-Object System.IO.Compression.ZipArchive(
        $fs,
        [System.IO.Compression.ZipArchiveMode]::Read,
        $false,
        [System.Text.Encoding]::UTF8
    )
    try {
        $entries = @($za.Entries)
        if ($entries.Count -eq 0) {
            throw "Zip contains no entries: $ZipPath"
        }

        # ---- 计算公共顶层目录 ------------------------------------------
        $prefix = ''
        if ($StripTopLevel) {
            $firstSegs = New-Object System.Collections.Generic.HashSet[string]
            foreach ($e in $entries) {
                $n = $e.FullName -replace '\\', '/'
                $seg = ($n -split '/')[0]
                if ($seg) { [void]$firstSegs.Add($seg) }
            }
            if ($firstSegs.Count -eq 1) {
                $candidate = @($firstSegs)[0]
                # 只有当所有条目都在该目录之下，且顶层是一个目录项时，才剥离
                $allUnder = $true
                foreach ($e in $entries) {
                    $n = $e.FullName -replace '\\', '/'
                    if (-not ($n -eq "$candidate/" -or $n.StartsWith("$candidate/"))) {
                        $allUnder = $false; break
                    }
                }
                if ($allUnder) { $prefix = "$candidate/" }
            }
        }

        $dirCount = 0
        $fileCount = 0
        $skipped = 0

        foreach ($e in $entries) {
            $name = $e.FullName -replace '\\', '/'

            if ($prefix -and $name.StartsWith($prefix)) {
                $name = $name.Substring($prefix.Length)
            }
            if (-not $name) { continue }   # 顶层目录项本身

            # 防御：拒绝绝对路径与 .. 穿越
            if ($name -match '^[A-Za-z]:' -or $name.StartsWith('/')) {
                throw "Refusing absolute entry path: $($e.FullName)"
            }
            $segments = $name -split '/'
            if ($segments -contains '..') {
                throw "Refusing path traversal entry: $($e.FullName)"
            }

            $target = Join-Path $Destination ($name -replace '/', [System.IO.Path]::DirectorySeparatorChar)

            if ($name.EndsWith('/')) {
                if (-not (Test-Path -LiteralPath $target)) {
                    New-Item -ItemType Directory -Force -Path $target | Out-Null
                }
                $dirCount++
                continue
            }

            # 注意：Windows PowerShell 5.1 的 Split-Path -LiteralPath 不支持 -Parent
            # （该开关只存在于 -Path 参数集），因此改用 .NET API。
            $parent = [System.IO.Path]::GetDirectoryName($target)
            if ($parent -and -not (Test-Path -LiteralPath $parent)) {
                New-Item -ItemType Directory -Force -Path $parent | Out-Null
            }

            if ((Test-Path -LiteralPath $target) -and -not $Force) {
                throw "Target already exists (use -Force to overwrite): $target"
            }

            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($e, $target, $true)
            $fileCount++
        }

        Write-Output ("OK  zip={0}" -f $ZipPath)
        Write-Output ("    dest={0}" -f $Destination)
        Write-Output ("    strippedPrefix='{0}'" -f $prefix)
        Write-Output ("    dirs={0} files={1} skipped={2}" -f $dirCount, $fileCount, $skipped)
    }
    finally { $za.Dispose() }
}
finally { $fs.Dispose() }
