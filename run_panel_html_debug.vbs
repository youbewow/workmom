' workmom - HTML panel DEBUG launcher
' Opens a real console (so tracebacks are visible) + enables webview debug (F12 devtools),
' then tails logs\panel_html.log in that same console after the panel exits.
Option Explicit
Dim fso, base, py, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
py = ResolvePy()
If py = "" Then py = "python.exe"
Dim sh, q
q = Chr(34)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = base
sh.Environment("PROCESS")("WORKMOM_PANEL_DEBUG") = "1"
sh.Environment("PROCESS")("PYTHONIOENCODING") = "utf-8"
cmd = "cmd.exe /k " & q & "title workmom HTML panel DEBUG (F12 = devtools) && " & _
      q & py & q & " " & q & base & "\panel_html.py" & q & _
      " & echo. & echo ==== exit code %errorlevel% ==== & " & _
      "if exist " & q & base & "\logs\panel_html.log" & q & " (echo ==== last 40 log lines ==== & " & _
      "powershell -NoProfile -Command " & q & "Get-Content -Path '" & base & "\logs\panel_html.log' -Tail 40 -Encoding UTF8" & q & ")" & q
sh.Run cmd, 1, False

Function ResolvePy()
    Dim sh2, p, f, t, dirs, d, i
    Set sh2 = CreateObject("WScript.Shell")
    p = sh2.ExpandEnvironmentStrings("%PATH%")
    f = base & "\python.txt"
    If fso.FileExists(f) Then t = Trim(fso.OpenTextFile(f, 1).ReadLine)
    If t <> "" And fso.FileExists(t) Then ResolvePy = t : Exit Function
    f = base & "\.venv\Scripts\python.exe"
    If fso.FileExists(f) Then ResolvePy = f : Exit Function
    dirs = Split(p, ";")
    For i = 0 To UBound(dirs)
        d = dirs(i)
        If d <> "" Then
            If fso.FileExists(d & "\python.exe") Then ResolvePy = d & "\python.exe" : Exit Function
        End If
    Next
    ResolvePy = ""
End Function
