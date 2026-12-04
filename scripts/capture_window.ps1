# 截取指定窗口的真实截图（打包版验证用）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\capture_window.ps1 -Title "UnifiedMedia 1.0.0 - UnifiedMedia" -Out docs\screenshots\01_workbench.png
#   powershell -ExecutionPolicy Bypass -File scripts\capture_window.ps1 -Title "..." -Out ... -Width 1040 -Height 660   # 先调整窗口大小再截
#
# 说明：用 user32 的 GetWindowRect + SetWindowPos + System.Drawing 的 CopyFromScreen。
# 只能截到"真实窗口"；最小化/被遮挡时会截到别的窗口——所以调用方要保证窗口在前台。

param(
    [Parameter(Mandatory = $true)][string]$Title,
    [Parameter(Mandatory = $true)][string]$Out,
    [int]$Width = 0,
    [int]$Height = 0,
    [int]$WaitMs = 800
)

$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class Win32Capture {
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int X, int Y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
"@

$proc = Get-Process | Where-Object { $_.MainWindowTitle -eq $Title } | Select-Object -First 1
if (-not $proc) {
    $titles = Get-Process | Where-Object { $_.MainWindowTitle -like "*UnifiedMedia*" } | Select-Object -ExpandProperty MainWindowTitle
    Write-Error "未找到标题为 '$Title' 的窗口。当前含 UnifiedMedia 的标题：$($titles -join ' | ')"
    exit 1
}

$hwnd = $proc.MainWindowHandle
[Win32Capture]::ShowWindow($hwnd, 9) | Out-Null        # SW_RESTORE
[Win32Capture]::SetForegroundWindow($hwnd) | Out-Null
if ($Width -gt 0 -and $Height -gt 0) {
    [Win32Capture]::SetWindowPos($hwnd, [IntPtr]::Zero, 60, 60, $Width, $Height, 0x0040) | Out-Null   # SWP_SHOWWINDOW
}
Start-Sleep -Milliseconds $WaitMs

$rect = New-Object Win32Capture+RECT
[Win32Capture]::GetWindowRect($hwnd, [ref]$rect) | Out-Null
$width = $rect.Right - $rect.Left
$height = $rect.Bottom - $rect.Top
if ($width -le 0 -or $height -le 0) { Write-Error "窗口尺寸异常：${width}x${height}"; exit 1 }

$outPath = [System.IO.Path]::GetFullPath((Join-Path (Get-Location) $Out))
$dir = Split-Path -Parent $outPath
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }

$bmp = New-Object System.Drawing.Bitmap($width, $height)
$graphics = [System.Drawing.Graphics]::FromImage($bmp)
$graphics.CopyFromScreen($rect.Left, $rect.Top, 0, 0, (New-Object System.Drawing.Size($width, $height)))
$bmp.Save($outPath, [System.Drawing.Imaging.ImageFormat]::Png)
$graphics.Dispose()
$bmp.Dispose()

Write-Output ("CAPTURED {0} {1}x{2} {3:N0} bytes" -f $outPath, $width, $height, (Get-Item $outPath).Length)
