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
    Dim sh, p, f, t, dirs, d, i, roots, ri, root, subf, bestnum
    Set sh = CreateObject("WScript.Shell")
    p = sh.ExpandEnvironmentStrings("%PATH%")
    f = base & "\pythonw.txt"
    If fso.FileExists(f) Then
        t = Trim(fso.OpenTextFile(f, 1).ReadLine)
        If t <> "" And fso.FileExists(t) Then
            ResolvePy = t
            Exit Function
        End If
    End If
    f = base & "\.venv\Scripts\python.exe"
    If fso.FileExists(f) Then
        ResolvePy = f
        Exit Function
    End If
    dirs = Split(p, ";")
    For i = 0 To UBound(dirs)
        d = dirs(i)
        If d <> "" Then
            If fso.FileExists(d & "\python.exe") Then
                ResolvePy = d & "\python.exe"
                Exit Function
            End If
        End If
    Next
    ' 0.8.26: python.org installer does NOT add itself to PATH by default.
    ' Scan the usual install roots and pick the highest version
    ' (Python312 > Python311 > Python39). No hardcoded user name.
    roots = Array(sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python"), _
                  sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Python"), _
                  sh.ExpandEnvironmentStrings("%ProgramFiles%"), _
                  sh.ExpandEnvironmentStrings("%ProgramFiles(x86)%"), _
                  sh.ExpandEnvironmentStrings("%SystemDrive%\") & "Python")
    bestnum = -1
    For ri = 0 To UBound(roots)
        root = roots(ri)
        If root <> "" Then
            If fso.FolderExists(root) Then
                For Each subf In fso.GetFolder(root).SubFolders
                    If LCase(Left(subf.Name, 6)) = "python" Then
                        If fso.FileExists(subf.Path & "\python.exe") Then
                            If Val(Mid(subf.Name, 7)) > bestnum Then
                                bestnum = Val(Mid(subf.Name, 7))
                                d = subf.Path
                            End If
                        End If
                    End If
                Next
            End If
        End If
    Next
    If bestnum >= 0 Then
        ResolvePy = d & "\python.exe"
        Exit Function
    End If
    ResolvePy = ""
End Function
