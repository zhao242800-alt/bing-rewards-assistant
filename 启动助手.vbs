Option Explicit
Dim fso, shell, scriptDir, appDir, appPath, logDir, vbsLogPath, diagLogPath, bootMarkerPath
Dim pythonwPath, usePyw, extraArgs, i, cmd, diagCmd, diagRc

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
appDir = fso.BuildPath(scriptDir, "app")
appPath = fso.BuildPath(appDir, "app.py")
logDir = fso.BuildPath(scriptDir, "logs")
vbsLogPath = fso.BuildPath(logDir, "launcher_vbs.log")
diagLogPath = fso.BuildPath(logDir, "launcher_vbs_diag.log")
bootMarkerPath = fso.BuildPath(logDir, ".boot_ok")

Sub EnsureDir(d)
    On Error Resume Next
    If Not fso.FolderExists(d) Then fso.CreateFolder d
    On Error GoTo 0
End Sub

Sub WriteLog(msg)
    On Error Resume Next
    EnsureDir logDir
    If fso.FileExists(vbsLogPath) Then
        If fso.GetFile(vbsLogPath).Size > 524288 Then
            fso.DeleteFile vbsLogPath, True
        End If
    End If
    Dim ts, fh
    ts = Year(Now) & "-" & Right("0" & Month(Now), 2) & "-" & Right("0" & Day(Now), 2) & " " & _
         Right("0" & Hour(Now), 2) & ":" & Right("0" & Minute(Now), 2) & ":" & Right("0" & Second(Now), 2)
    Set fh = fso.OpenTextFile(vbsLogPath, 8, True)
    fh.WriteLine ts & " " & msg
    fh.Close
    On Error GoTo 0
End Sub

WriteLog "=== VBS Launcher Start ==="
WriteLog "ScriptFullName=" & WScript.ScriptFullName
WriteLog "ScriptDir=" & scriptDir
WriteLog "AppPyExists=" & fso.FileExists(appPath)
WriteLog "RuntimePyW=" & fso.FileExists(fso.BuildPath(appDir, "runtime\python\pythonw.exe")) & _
         " | RuntimeDll=" & fso.FileExists(fso.BuildPath(appDir, "runtime\python\python313.dll")) & _
         " | RuntimeZip=" & fso.FileExists(fso.BuildPath(appDir, "runtime\python\python313.zip")) & _
         " | RuntimePth=" & fso.FileExists(fso.BuildPath(appDir, "runtime\python\python313._pth")) & _
         " | RuntimeTk=" & fso.FileExists(fso.BuildPath(appDir, "runtime\python\DLLs\_tkinter.pyd"))

If Not fso.FileExists(appPath) Then
    WriteLog "ERROR: app.py missing at " & appPath
    MsgBox "app\app.py not found: " & appPath & vbCrLf & "Log: " & vbsLogPath, vbCritical, "Bing Rewards Assistant"
    WScript.Quit 1
End If

' 1. Prefer system Python 3.13+, fallback to bundled portable app\runtime\python\pythonw.exe
Dim candidates, c
candidates = Array( _
    shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"), _
    shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe"), _
    "C:\Program Files\Python313\pythonw.exe", _
    "C:\Program Files\Python314\pythonw.exe", _
    fso.BuildPath(appDir, "runtime\python\pythonw.exe") _
)
pythonwPath = ""
usePyw = False
For Each c In candidates
    If fso.FileExists(c) Then
        WriteLog "Candidate [FOUND] " & c
        pythonwPath = c
        Exit For
    Else
        WriteLog "Candidate [MISS]  " & c
    End If
Next

' 2. Fallback to pyw.exe / pythonw.exe on Windows PATH
If pythonwPath = "" Then
    If shell.Run("cmd /c where pyw.exe >nul 2>&1", 0, True) = 0 Then
        WriteLog "PATH [FOUND] pyw.exe"
        pythonwPath = "pyw"
        usePyw = True
    ElseIf shell.Run("cmd /c where pythonw.exe >nul 2>&1", 0, True) = 0 Then
        WriteLog "PATH [FOUND] pythonw.exe"
        pythonwPath = "pythonw"
    Else
        WriteLog "ERROR: No Python executable found anywhere."
        Dim errMsg, errTitle
        errMsg = ChrW(&H672A) & ChrW(&H627E) & ChrW(&H5230) & ChrW(&H5185) & ChrW(&H7F6E) & " Python " & _
                 ChrW(&H8FD0) & ChrW(&H884C) & ChrW(&H65F6) & " (app\runtime\python\pythonw.exe)" & ChrW(&HFF0C) & _
                 ChrW(&H4E14) & ChrW(&H7CFB) & ChrW(&H7EDF) & ChrW(&H672A) & ChrW(&H5B89) & ChrW(&H88C5) & " Python 3.13+." & _
                 vbCrLf & vbCrLf & "Log: " & vbsLogPath
        errTitle = "Bing Rewards Assistant"
        MsgBox errMsg, vbCritical, errTitle
        WScript.Quit 1
    End If
End If

extraArgs = ""
For i = 0 To WScript.Arguments.Count - 1
    extraArgs = extraArgs & " """ & WScript.Arguments(i) & """"
Next

On Error Resume Next
If fso.FileExists(bootMarkerPath) Then fso.DeleteFile bootMarkerPath, True
Err.Clear

shell.CurrentDirectory = scriptDir
If usePyw Then
    cmd = "pyw -3 -s """ & appPath & """" & extraArgs
Else
    cmd = """" & pythonwPath & """ -s """ & appPath & """" & extraArgs
End If
WriteLog "Executing: " & cmd
shell.Run cmd, 1, False
If Err.Number <> 0 Then
    Dim runErrNum, runErrDesc
    runErrNum = Err.Number
    runErrDesc = Err.Description
    On Error GoTo 0
    WriteLog "ERROR: shell.Run failed err=" & runErrNum & " desc=" & runErrDesc
    MsgBox "Failed to launch Python (" & runErrNum & "): " & runErrDesc & vbCrLf & "Log: " & vbsLogPath, vbCritical, "Bing Rewards Assistant"
    WScript.Quit 1
End If
On Error GoTo 0

' Wait up to 4 seconds for app.py to confirm it started executing Python code
Dim tick, booted
booted = False
For tick = 1 To 16
    WScript.Sleep 250
    If fso.FileExists(bootMarkerPath) Then
        booted = True
        Exit For
    End If
Next

If booted Then
    WriteLog "Verified: app.py entered cleanly within " & (tick * 250) & "ms (see logs\startup_trace.log)."
    WScript.Quit 0
End If

WriteLog "ERROR: app.py did not enter within 4000ms. Running hidden console diagnostic..."
Dim diagExe
If usePyw Then
    diagExe = "py -3"
ElseIf LCase(Right(pythonwPath, 11)) = "pythonw.exe" Then
    diagExe = """" & Left(pythonwPath, Len(pythonwPath) - 11) & "python.exe"""
Else
    diagExe = "python"
End If

On Error Resume Next
diagCmd = "cmd /c """ & diagExe & " -s """ & appPath & """ --help > """ & diagLogPath & """ 2>&1"""
diagRc = shell.Run(diagCmd, 0, True)
WriteLog "Diagnostic command=" & diagCmd & " | exitCode=" & diagRc & " | err=" & Err.Number & " " & Err.Description
On Error GoTo 0

Dim failMsg
failMsg = ChrW(&H7A0B) & ChrW(&H5E8F) & ChrW(&H542F) & ChrW(&H52A8) & ChrW(&H5931) & ChrW(&H8D25) & ChrW(&HFF0C) & _
          "Python " & ChrW(&H672A) & ChrW(&H80FD) & ChrW(&H6B63) & ChrW(&H5E38) & ChrW(&H8FDB) & ChrW(&H5165) & " app\app.py" & _
          " (diag exit=" & diagRc & ")." & vbCrLf & vbCrLf & _
          ChrW(&H8BF7) & ChrW(&H67E5) & ChrW(&H770B) & ChrW(&H65E5) & ChrW(&H5FD7) & ":" & vbCrLf & _
          vbsLogPath & vbCrLf & diagLogPath
MsgBox failMsg, vbCritical, "Bing Rewards Assistant"
WScript.Quit 1
