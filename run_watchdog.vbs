' workmom - 自愈看门狗（selfheal v1，2026-12-19）
' 单实例：脚本自身靠 data\.watchdog.lock 互斥，重复启动会自己退出，可以放心被多次拉。
Option Explicit

Dim fso, base, py, q, sh
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
py = ResolvePy()
If py = "" Then
  On Error Resume Next
  If Not fso.FolderExists(base & "\logs") Then fso.CreateFolder base & "\logs"
  Set fd = fso.OpenTextFile(base & "\logs\launch_error.log", 8, True)
  fd.WriteLine Now & "  watchdog: pythonw.exe not found"
  fd.Close
  WScript.Quit 1
End If
q = Chr(34)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = base
sh.Run q & py & q & " " & q & base & "\workmom_watchdog.py" & q, 0, False

' ---- helpers ----
Function ResolvePy()
Set sh = CreateObject("WScript.Shell")
p = sh.ExpandEnvironmentStrings("%PATH%")
f = base & "\pythonw.txt"
If fso.FileExists(f) Then t = Trim(fso.OpenTextFile(f, 1).ReadLine); If t <> "" And fso.FileExists(t) Then ResolvePy = t; Exit Function
f = base & "\.venv\Scripts\pythonw.exe"; If fso.FileExists(f) Then ResolvePy = f; Exit Function
dirs = Split(p, ";")
For i = 0 To UBound(dirs)
  d = dirs(i)
  If d <> "" Then If fso.FileExists(d & "\pythonw.exe") Then ResolvePy = d & "\pythonw.exe"; Exit Function
Next
roots = Array(sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python"), sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Python"), sh.ExpandEnvironmentStrings("%ProgramFiles%"), sh.ExpandEnvironmentStrings("%ProgramFiles(x86)%"), sh.ExpandEnvironmentStrings("%SystemDrive%\") & "Python")
bestnum = -1
For ri = 0 To UBound(roots)
  root = roots(ri)
  If root <> "" Then If fso.FolderExists(root) Then For Each subf In fso.GetFolder(root).SubFolders If LCase(Left(subf.Name, 6)) = "python" Then If fso.FileExists(subf.Path & "\pythonw.exe") Then If Val(Mid(subf.Name, 7)) > bestnum Then bestnum = Val(Mid(subf.Name, 7)); d = subf.Path; End If Next Next
If bestnum >= 0 Then ResolvePy = d & "\pythonw.exe"; Exit Function
ResolvePy = ""
End Function
