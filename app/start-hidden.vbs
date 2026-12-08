' API Dashen desktop launcher: starts the app without a console window.
' (Keep this file ASCII-only so Windows Script Host reads it correctly.)
' Window style 0 = hidden. python.exe is used on purpose: in a venv on some Python
' versions pythonw.exe still opens a console, while a hidden python.exe never shows one.
Option Explicit
Dim fso, sh, appDir, baseDir, py, f
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
appDir = fso.GetParentFolderName(WScript.ScriptFullName)
baseDir = fso.GetParentFolderName(appDir)
sh.CurrentDirectory = baseDir
py = baseDir & "\.venv\Scripts\python.exe"
If fso.FileExists(py) Then
  sh.Run """" & py & """ """ & appDir & "\launcher.py"" --hidden", 0, False
Else
  ' First run: open the .bat so the user can see the one-time setup.
  For Each f In fso.GetFolder(baseDir).Files
    If LCase(fso.GetExtensionName(f.Name)) = "bat" Then
      sh.Run """" & f.Path & """", 1, False
      Exit For
    End If
  Next
End If
