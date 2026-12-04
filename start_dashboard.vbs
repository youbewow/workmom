' workmom dashboard launcher - starts panel with pythonw.exe (NO console window)
' Double-click to open. Closing the panel window ends the process; nothing stays behind.
Option Explicit
Dim sh, fso, home, pyw, cmd
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
home = "D:\workmom"

pyw = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe")
If Not fso.FileExists(pyw) Then
    pyw = "C:\Users\Admin\AppData\Local\Programs\Python\Python311\pythonw.exe"
End If

sh.CurrentDirectory = home
cmd = """" & pyw & """ """ & home & "\dashboard.py"""
sh.Run cmd, 0, False
