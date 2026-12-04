param([string]$Title,[string]$Out,[int]$W=1320,[int]$H=820,[int]$Wait=900)
$ErrorActionPreference="Stop"
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;using System.Runtime.InteropServices;
public class PW{
 [StructLayout(LayoutKind.Sequential)] public struct R{public int L,T,Rr,B;}
 [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h,out R r);
 [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h,IntPtr dc,uint f);
 [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h,IntPtr a,int x,int y,int cx,int cy,uint f);
 [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
 [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h,int c);
}
"@
$p = Get-Process | Where-Object { $_.MainWindowTitle -eq $Title } | Select-Object -First 1
if(-not $p){ Write-Error "no window: $Title"; exit 1 }
$h=$p.MainWindowHandle
[PW]::ShowWindow($h,9)|Out-Null; [PW]::SetForegroundWindow($h)|Out-Null
[PW]::SetWindowPos($h,[IntPtr]::Zero,60,60,$W,$H,0x40)|Out-Null
Start-Sleep -Milliseconds $Wait
$r=New-Object PW+R; [PW]::GetWindowRect($h,[ref]$r)|Out-Null
$cw=$r.Rr-$r.L; $ch=$r.B-$r.T
$bmp=New-Object System.Drawing.Bitmap($cw,$ch)
$g=[System.Drawing.Graphics]::FromImage($bmp); $hdc=$g.GetHdc()
$ok=[PW]::PrintWindow($h,$hdc,2)   # PW_RENDERFULLCONTENT
$g.ReleaseHdc($hdc); $g.Dispose()
$dir=Split-Path -Parent ([System.IO.Path]::GetFullPath((Join-Path (Get-Location) $Out)))
if(-not(Test-Path $dir)){New-Item -ItemType Directory -Path $dir -Force|Out-Null}
$outPath=[System.IO.Path]::GetFullPath((Join-Path (Get-Location) $Out))
$bmp.Save($outPath,[System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose()
Write-Output ("PRINTWINDOW ok={0} {1} {2}x{3} {4:N0} B" -f $ok,$outPath,$cw,$ch,(Get-Item $outPath).Length)