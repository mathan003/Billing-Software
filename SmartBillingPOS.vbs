' SmartBillingPOS No-Console Launcher
' Uses digitally signed pythonw.exe to bypass Windows 11 Smart App Control
Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
strCurrentDir = fso.GetParentFolderName(WScript.ScriptFullName)

strPythonw = "pythonw.exe"
If fso.FileExists("C:\Users\netco\AppData\Local\Programs\Python\Python315\pythonw.exe") Then
    strPythonw = """C:\Users\netco\AppData\Local\Programs\Python\Python315\pythonw.exe"""
End If

strAppPath = """" & strCurrentDir & "\windows_app\app.py"""
strCommand = strPythonw & " " & strAppPath

WshShell.CurrentDirectory = strCurrentDir & "\windows_app"
WshShell.Run strCommand, 0, False
