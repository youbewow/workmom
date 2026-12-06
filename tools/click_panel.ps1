Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;
public class W {
  public delegate bool EnumProc(IntPtr h, IntPtr p);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr p);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, uint d, IntPtr e);
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
}
"@
$script:found = [IntPtr]::Zero
$script:title = ""
$cb = [W+EnumProc]{
  param($h, $p)
  $sb = New-Object System.Text.StringBuilder 512
  [void][W]::GetWindowTextW($h, $sb, 512)
  $t = $sb.ToString()
  if ($t -like "*workmom*" -and [W]::IsWindowVisible($h)) { $script:found = $h; $script:title = $t }
  return $true
}
[void][W]::EnumWindows($cb, [IntPtr]::Zero)
Write-Output ("HWND=" + $script:found + " TITLE=" + $script:title)
if ($script:found -eq [IntPtr]::Zero) { exit 1 }
$r = New-Object W+RECT
[void][W]::GetWindowRect($script:found, [ref]$r)
Write-Output ("RECT " + $r.Left + "," + $r.Top + "," + $r.Right + "," + $r.Bottom)
[void][W]::ShowWindow($script:found, 9)
Start-Sleep -Milliseconds 350
[void][W]::SetForegroundWindow($script:found)
Start-Sleep -Milliseconds 450
$cx = $r.Left + 8 + 1080
$cy = $r.Top + 31 + 23
Write-Output ("CLICK " + $cx + "," + $cy)
[void][W]::SetCursorPos($cx, $cy)
Start-Sleep -Milliseconds 260
[W]::mouse_event(0x0002,0,0,0,[IntPtr]::Zero)
Start-Sleep -Milliseconds 80
[W]::mouse_event(0x0004,0,0,0,[IntPtr]::Zero)
Start-Sleep -Milliseconds 800
Write-Output "DONE"
