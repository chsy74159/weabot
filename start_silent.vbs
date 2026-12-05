Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = baseDir

logDir = baseDir & "\logs"
If Not fso.FolderExists(logDir) Then
    fso.CreateFolder(logDir)
End If

pyExe = baseDir & "\.venv\Scripts\python.exe"
If Not fso.FileExists(pyExe) Then
    MsgBox "Python virtualenv not found: " & pyExe, vbCritical, "Weabot 2.0"
    WScript.Quit 1
End If

appPort = "8001"
envPath = baseDir & "\.env"
If fso.FileExists(envPath) Then
    Set envFile = fso.OpenTextFile(envPath, 1)
    Do Until envFile.AtEndOfStream
        line = Trim(envFile.ReadLine)
        If Left(UCase(line), 5) = "PORT=" Then
            val = Trim(Mid(line, 6))
            If val <> "" Then appPort = val
        End If
    Loop
    envFile.Close
End If

' Stop any previous Python Weabot instance first so port and bot_run.log are cleanly released
stopCmd = "powershell -NoProfile -WindowStyle Hidden -Command ""$conns = Get-NetTCPConnection -LocalPort " & appPort & " -State Listen -ErrorAction SilentlyContinue; foreach ($c in $conns) { Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue }; Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*weabot.cli*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Start-Sleep -Milliseconds 400"""
shell.Run stopCmd, 0, True

Set procEnv = shell.Environment("Process")
procEnv("PYTHONPATH") = baseDir & "\src"

logFile = logDir & "\bot_run.log"
cmd = "cmd.exe /c """"" & pyExe & """ -m weabot.cli >> """ & logFile & """ 2>&1"""
shell.Run cmd, 0, False

psCmd = "powershell -NoProfile -WindowStyle Hidden -Command ""for ($i=0; $i -lt 30; $i++) { try { $r=Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:" & appPort & "/api/health' -TimeoutSec 1; if ($r.StatusCode -eq 200) { Start-Process 'http://127.0.0.1:" & appPort & "'; break } } catch {}; Start-Sleep -Milliseconds 500 }"""
shell.Run psCmd, 0, False
