Option Explicit
Dim fso, shell, scriptDir, appPath, pythonwPath, usePyw, extraArgs, i, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
appPath = fso.BuildPath(scriptDir, "app.py")

' 1. Prefer bundled portable Python runtime inside the project (zero install required)
pythonwPath = fso.BuildPath(scriptDir, "runtime\python\pythonw.exe")
usePyw = False

' 2. Fallback to system Python installations
If Not fso.FileExists(pythonwPath) Then
    Dim candidates, c
    candidates = Array( _
        shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"), _
        shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe"), _
        shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"), _
        "C:\Program Files\Python313\pythonw.exe", _
        "C:\Program Files\Python314\pythonw.exe" _
    )
    pythonwPath = ""
    For Each c In candidates
        If fso.FileExists(c) Then
            pythonwPath = c
            Exit For
        End If
    Next
End If

' 3. Fallback to pyw.exe / pythonw.exe on Windows PATH
If pythonwPath = "" Then
    If shell.Run("cmd /c where pyw.exe >nul 2>&1", 0, True) = 0 Then
        pythonwPath = "pyw"
        usePyw = True
    ElseIf shell.Run("cmd /c where pythonw.exe >nul 2>&1", 0, True) = 0 Then
        pythonwPath = "pythonw"
    Else
        Dim errMsg, errTitle
        errMsg = ChrW(&H672A) & ChrW(&H627E) & ChrW(&H5230) & ChrW(&H5185) & ChrW(&H7F6E) & " Python " & _
                 ChrW(&H8FD0) & ChrW(&H884C) & ChrW(&H65F6) & " (runtime\python\pythonw.exe)" & ChrW(&HFF0C) & _
                 ChrW(&H4E14) & ChrW(&H7CFB) & ChrW(&H7EDF) & ChrW(&H672A) & ChrW(&H5B89) & ChrW(&H88C5) & " Python 3.12+." & _
                 vbCrLf & vbCrLf & ChrW(&H8BF7) & ChrW(&H786E) & ChrW(&H8BA4) & ChrW(&H5B8C) & ChrW(&H6574) & _
                 ChrW(&H89E3) & ChrW(&H538B) & ChrW(&H9879) & ChrW(&H76EE) & ChrW(&H5305) & ChrW(&HFF0C) & _
                 ChrW(&H6216) & ChrW(&H4ECE) & " python.org " & ChrW(&H5B89) & ChrW(&H88C5) & " Python 3.13 " & _
                 ChrW(&H540E) & ChrW(&H91CD) & ChrW(&H8BD5) & "."
        errTitle = "Bing Rewards Assistant"
        MsgBox errMsg, vbCritical, errTitle
        WScript.Quit 1
    End If
End If

extraArgs = ""
For i = 0 To WScript.Arguments.Count - 1
    extraArgs = extraArgs & " """ & WScript.Arguments(i) & """"
Next

shell.CurrentDirectory = scriptDir
If usePyw Then
    cmd = "pyw -3 -s """ & appPath & """" & extraArgs
Else
    cmd = """" & pythonwPath & """ -s """ & appPath & """" & extraArgs
End If
shell.Run cmd, 1, False

