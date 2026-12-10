' workmom dashboard launcher - starts dashboard.py with pythonw.exe (NO console window)
' Double-click to open. Closing the panel window ends the process; nothing stays behind.
' 0.8.26: removed the hardcoded D:\workmom home and the Python311 user path;
'         base is now the script's own folder and the interpreter is resolved
'         dynamically, so a fresh download on another drive/account still works.
Option Explicit
Dim sh, fso, base, py, cmd, q
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)

py = ResolvePy()
If py = "" Then
    Die "pythonw.exe not found: put its full path in pythonw.txt, or install Python 3.9+"
End If

q = Chr(34)
sh.CurrentDirectory = base
cmd = q & py & q & " " & q & base & "\dashboard.py" & q
sh.Run cmd, 0, False


' ---- helpers ----
Function ResolvePy()
    Dim p, f, t, dirs, d, i, roots, ri, root, subf, bestnum
    p = sh.ExpandEnvironmentStrings("%PATH%")
    f = base & "\pythonw.txt"
    If fso.FileExists(f) Then
        t = Trim(fso.OpenTextFile(f, 1).ReadLine)
        If t <> "" And fso.FileExists(t) Then
            ResolvePy = t
            Exit Function
        End If
    End If
    f = base & "\.venv\Scripts\pythonw.exe"
    If fso.FileExists(f) Then
        ResolvePy = f
        Exit Function
    End If
    dirs = Split(p, ";")
    For i = 0 To UBound(dirs)
        d = dirs(i)
        If d <> "" Then
            If fso.FileExists(d & "\pythonw.exe") Then
                ResolvePy = d & "\pythonw.exe"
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
                        If fso.FileExists(subf.Path & "\pythonw.exe") Then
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
        ResolvePy = d & "\pythonw.exe"
        Exit Function
    End If
    ResolvePy = ""
End Function

Sub Die(msg)
    Dim f, fd
    On Error Resume Next
    If Not fso.FolderExists(base & "\logs") Then fso.CreateFolder base & "\logs"
    f = base & "\logs\launch_error.log"
    Set fd = fso.OpenTextFile(f, 8, True)
    fd.WriteLine Now & "  [dashboard] " & msg
    fd.Close
    WScript.Quit 1
End Sub
