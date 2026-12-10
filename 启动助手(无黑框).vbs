Option Explicit
Dim fso, shell, scriptDir, pythonwPath, appPath, extraArgs, i
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
appPath = fso.BuildPath(scriptDir, "app.py")

' Locate Python 3.13 pythonw.exe cleanly (fallback to pyw launcher)
pythonwPath = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe")
If Not fso.FileExists(pythonwPath) Then
    pythonwPath = "pyw"
End If

extraArgs = ""
For i = 0 To WScript.Arguments.Count - 1
    extraArgs = extraArgs & " """ & WScript.Arguments(i) & """"
Next

shell.CurrentDirectory = scriptDir
If pythonwPath = "pyw" Then
    shell.Run "pyw -3.13 -s """ & appPath & """" & extraArgs, 1, False
Else
    shell.Run """" & pythonwPath & """ -s """ & appPath & """" & extraArgs, 1, False
End If
