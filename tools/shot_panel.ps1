# workmom HTML panel remote screenshot helper (PrintWindow based).
# Why: on a remote / occluded desktop, screen capture grabs whatever window is on
# top (games, messengers). PrintWindow reads the window DC directly.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File D:\workmom\tools\shot_panel.ps1
# Output: D:\workmom\logs\panel_shot.png (PrintWindow) + panel_shot.screen.png (screen grab)
param(
  [string]$OutFile = "D:\workmom\logs\panel_shot.png",
  [int]$WaitMs = 1500
)
$ErrorActionPreference = "Continue"
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Text;
using System.Runtime.InteropServices;
public class WShot {
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr hdc, uint flags);
  public struct RECT { public int Left, Top, Right, Bottom; }
  public static IntPtr FindByTitle(string part) {
    IntPtr found = IntPtr.Zero;
    EnumWindows(delegate(IntPtr h, IntPtr l) {
      var sb = new StringBuilder(512); GetWindowTextW(h, sb, 512);
      if (sb.ToString().IndexOf(part, StringComparison.OrdinalIgnoreCase) >= 0) { found = h; return false; }
      return true;
    }, IntPtr.Zero);
    return found;
  }
}
"@
$h = [WShot]::FindByTitle("workmom")
if ($h -eq [IntPtr]::Zero) { Write-Output "PANEL_NOT_RUNNING"; exit 2 }
# WebView2 PrintWindow returns wrong pixels when the window is not foreground,
# so always restore + bring to front before grabbing.
[void][WShot]::ShowWindow($h, 5)
[void][WShot]::ShowWindow($h, 9)
[void][WShot]::SetForegroundWindow($h)
Start-Sleep -Milliseconds $WaitMs
$r = New-Object WShot+RECT
[void][WShot]::GetWindowRect($h, [ref]$r)
$w = $r.Right - $r.Left
$ht = $r.Bottom - $r.Top
if ($w -lt 50 -or $ht -lt 50) { Write-Output "PANEL_BAD_RECT ${w}x${ht}"; exit 3 }
$dir = Split-Path $OutFile -Parent
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
$bmp = New-Object System.Drawing.Bitmap $w, $ht
$g = [System.Drawing.Graphics]::FromImage($bmp)
$hdc = $g.GetHdc()
$ok = [WShot]::PrintWindow($h, $hdc, 2)
$g.ReleaseHdc($hdc)
$bmp.Save($OutFile, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose()
$bmp.Dispose()
$screenFile = [System.IO.Path]::ChangeExtension($OutFile, ".screen.png")
$bmp2 = New-Object System.Drawing.Bitmap $w, $ht
$g2 = [System.Drawing.Graphics]::FromImage($bmp2)
$g2.CopyFromScreen($r.Left, $r.Top, 0, 0, (New-Object System.Drawing.Size $w, $ht))
$bmp2.Save($screenFile, [System.Drawing.Imaging.ImageFormat]::Png)
$g2.Dispose()
$bmp2.Dispose()
Write-Output "OK visible=$([WShot]::IsWindowVisible($h)) printwindow=$ok rect=${w}x${ht}"
Write-Output "FILE=$OutFile size=$((Get-Item $OutFile).Length)"
Write-Output "SCREEN=$screenFile size=$((Get-Item $screenFile).Length)"
