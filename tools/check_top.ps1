Add-Type @"
using System;using System.Runtime.InteropServices;
public class W2{
 [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr h,int i);
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
}
"@
$p = Get-Process pythonw -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle -like "*workmom*" }
if (-not $p) { "NO_WINDOW"; exit }
$h = $p.MainWindowHandle
$ex = [W2]::GetWindowLong($h, -20)
"PID=$($p.Id)"
"TITLE=$($p.MainWindowTitle)"
"EXSTYLE=0x{0:X}" -f $ex
"TOPMOST=$([bool]($ex -band 0x8))"
"VISIBLE=$([W2]::IsWindowVisible($h))"
