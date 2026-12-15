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

distIndex = baseDir & "\web\dist\index.html"
If Not fso.FileExists(distIndex) Then
    MsgBox "Frontend build not found: " & distIndex & vbCrLf & "Run start.bat (or npm run build in web\) to build the Web UI. Continuing backend startup...", vbExclamation, "Weabot 2.0"
End If

appPort = "8001"
envPath = baseDir & "\.env"
If fso.FileExists(envPath) Then
    Set rePort = New RegExp
    rePort.Pattern = "^\s*PORT\s*=\s*([^#]*?)\s*(?:#.*)?$"
    rePort.IgnoreCase = True
    Set reDigits = New RegExp
    reDigits.Pattern = "^\d{1,5}$"
    Set envFile = fso.OpenTextFile(envPath, 1)
    Do Until envFile.AtEndOfStream
        line = envFile.ReadLine
        If rePort.Test(line) Then
            Set m = rePort.Execute(line)
            rawVal = Trim(m(0).SubMatches(0))
            rawVal = Replace(Replace(rawVal, """", ""), "'", "")
            rawVal = Trim(rawVal)
            If reDigits.Test(rawVal) Then
                portNum = CLng(rawVal)
                If portNum >= 1 And portNum <= 65535 Then
                    appPort = CStr(portNum)
                Else
                    appPort = "8001"
                End If
            Else
                appPort = "8001"
            End If
        End If
    Loop
    envFile.Close
End If

' Stop any previous Python/Weabot instance first so port and bot_run.log are cleanly released
stopCmd = "powershell -NoProfile -WindowStyle Hidden -Command ""$conns = Get-NetTCPConnection -LocalPort " & appPort & " -State Listen -ErrorAction SilentlyContinue; foreach ($c in $conns) { $ownerPid = [int]$c.OwningProcess; if ($ownerPid -le 0 -or $ownerPid -eq $PID) { continue }; $proc = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue; if ($proc -and ($proc.ProcessName -like 'python*' -or $proc.ProcessName -like 'weabot*')) { Stop-Process -Id $ownerPid -Force -ErrorAction SilentlyContinue } }; Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessId -ne $PID -and (($_.Name -like 'weabot*') -or ($_.Name -like 'python*' -and ($_.CommandLine -like '*weabot.cli*' -or $_.CommandLine -match '(?i)[\\/\""\s]weabot(?:-script\.py|\.exe)?(?:[\""\s]|$)'))) } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Start-Sleep -Milliseconds 400"""
shell.Run stopCmd, 0, True

Set procEnv = shell.Environment("Process")
procEnv("PYTHONPATH") = baseDir & "\src"

logFile = logDir & "\bot_run.log"
cmd = "cmd.exe /c """"" & pyExe & """ -m weabot.cli >> """ & logFile & """ 2>&1"""
shell.Run cmd, 0, False

psCmd = "powershell -NoProfile -WindowStyle Hidden -Command ""for ($i=0; $i -lt 30; $i++) { try { $r=Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:" & appPort & "/api/health' -TimeoutSec 1; if ($r.StatusCode -eq 200) { Start-Process 'http://127.0.0.1:" & appPort & "'; break } } catch {}; Start-Sleep -Milliseconds 500 }"""
shell.Run psCmd, 0, False
