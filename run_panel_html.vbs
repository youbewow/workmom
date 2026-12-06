' workmom - HTML panel launcher (pywebview + WebView2, no console window)
' Only starts panel_html.py. Does NOT touch relay / guard / WorkBuddy.
Option Explicit
Dim fso, base, py, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
py = ResolvePy()
If py = "" Then Die "pythonw.exe not found: put its full path in pythonw.txt, or install Python 3.9+"
Dim sh, q
q = Chr(34)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = base
cmd = q & py & q & " " & q & base & "\panel_html.py" & q
sh.Run cmd, 0, False

Function ResolvePy()
    Dim sh, p, f, t, dirs, d, i
    Set sh = CreateObject("WScript.Shell")
    p = sh.ExpandEnvironmentStrings("%PATH%")
    f = base & "\pythonw.txt"
    If fso.FileExists(f) Then t = Trim(fso.OpenTextFile(f, 1).ReadLine)
    If t <> "" And fso.FileExists(t) Then ResolvePy = t : Exit Function
    f = base & "\.venv\Scripts\pythonw.exe"
    If fso.FileExists(f) Then ResolvePy = f : Exit Function
    dirs = Split(p, ";")
    For i = 0 To UBound(dirs)
        d = dirs(i)
        If d <> "" Then
            If fso.FileExists(d & "\pythonw.exe") Then ResolvePy = d & "\pythonw.exe" : Exit Function
        End If
    Next
    ResolvePy = ""
End Function

Sub Die(msg)
    Dim f, fd
    On Error Resume Next
    If Not fso.FolderExists(base & "\logs") Then fso.CreateFolder base & "\logs"
    f = base & "\logs\launch_error.log"
    Set fd = fso.OpenTextFile(f, 8, True)
    fd.WriteLine Now & "  [panel_html] " & msg
    fd.Close
    WScript.Quit 1
End Sub
