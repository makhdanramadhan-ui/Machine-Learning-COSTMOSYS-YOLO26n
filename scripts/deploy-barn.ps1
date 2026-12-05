param(
    [switch]$DryRun,
    [string]$BarnHost = "100.65.15.86",
    [string]$BarnUser = "My Work",
    [string]$SshKey = "C:\Users\LyNx\.ssh\id_ed25519_msi",
    [string]$RemoteDir = "C:\COSTMOSYS",
    [string]$TaskName = "COSTMOSYS-YOLO26n",
    [int]$ViewerPort = 8090,
    [int]$VerifyTimeoutSec = 90,
    [string]$FirebaseToken = $env:COSTMOSYS_FIREBASE_TOKEN
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$RuntimeDir = Join-Path $RepoRoot "runtime"
if (-not (Test-Path $RuntimeDir)) {
    Write-Error "Runtime directory not found: $RuntimeDir"
    exit 1
}

$Timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$SshTarget = "$BarnUser@$BarnHost"
$SshOpts = @(
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=5",
    "-o", "IdentitiesOnly=yes",
    "-i", $SshKey
)

function Invoke-RemotePs {
    param([string]$Script)
    $bytes = [System.Text.Encoding]::Unicode.GetBytes($Script)
    $encoded = [Convert]::ToBase64String($bytes)
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $out = & ssh @SshOpts $SshTarget "powershell.exe -NoProfile -NonInteractive -EncodedCommand $encoded" 2>&1
    $ec = $LASTEXITCODE
    $ErrorActionPreference = $prevEap
    return @{
        ExitCode = $ec
        Output   = ($out | Out-String).Trim()
    }
}

function Get-LocalRuntimeFiles {
    Get-ChildItem -Path $RuntimeDir -File | Where-Object {
        $_.Name -notmatch '^\.env' -and
        $_.Name -notmatch 'secret' -and
        $_.Extension -notin @('.pyc', '.pyo', '.key', '.pem', '.log')
    } | Sort-Object Name
}

function Format-RollbackCommand {
    param([string]$BackupPath)
    if ($DryRun) {
        return "Copy-Item -Path '$BackupPath\*' -Destination '$TargetDir' -Force"
    }
    $rbScript = "Copy-Item -Path '$BackupPath\*' -Destination '$RemoteDir' -Force; Stop-ScheduledTask -TaskName '$TaskName' -ErrorAction SilentlyContinue; Start-ScheduledTask -TaskName '$TaskName'"
    $rbBytes = [System.Text.Encoding]::Unicode.GetBytes($rbScript)
    $rbEnc = [Convert]::ToBase64String($rbBytes)
    return "ssh -o BatchMode=yes -i `"$SshKey`" `"$SshTarget`" `"powershell.exe -NoProfile -EncodedCommand $rbEnc`""
}

$LocalFiles = Get-LocalRuntimeFiles
if ($LocalFiles.Count -eq 0) {
    Write-Error "No deployable files found in $RuntimeDir"
    exit 1
}

$DryRunRoot = $null
$HttpListener = $null

try {
    if ($DryRun) {
        $DryRunRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("costmosys-deploy-dryrun-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
        $TargetDir = Join-Path $DryRunRoot "COSTMOSYS"
        $BackupDir = Join-Path $TargetDir ("backup\" + $Timestamp)
        $LogDir = Join-Path $TargetDir "logs"
        New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
        New-Item -ItemType Directory -Path $LogDir -Force | Out-Null

        Set-Content -Path (Join-Path $TargetDir ".env") -Value "DUMMY_ENV=keep_me" -NoNewline
        Set-Content -Path (Join-Path $TargetDir "infer_rtsp.py") -Value "# old" -NoNewline
        Set-Content -Path (Join-Path $TargetDir "live_viewer.py") -Value "# old" -NoNewline
        Set-Content -Path (Join-Path $TargetDir "herd_publisher.py") -Value "# old" -NoNewline

        Write-Host "[1/5] DryRun target ready: $TargetDir"

        New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null
        Get-ChildItem -Path $TargetDir -File | Where-Object { $_.Name -notmatch '^\.env' } | ForEach-Object {
            Copy-Item -Path $_.FullName -Destination (Join-Path $BackupDir $_.Name) -Force
        }
        Write-Host "[2/5] Backup created: $BackupDir"

        $Copied = @()
        $Skipped = @()
        foreach ($file in $LocalFiles) {
            $dest = Join-Path $TargetDir $file.Name
            $srcHash = (Get-FileHash -Path $file.FullName -Algorithm SHA256).Hash
            $dstHash = if (Test-Path $dest) { (Get-FileHash -Path $dest -Algorithm SHA256).Hash } else { "" }
            if ($srcHash -ne $dstHash) {
                Copy-Item -Path $file.FullName -Destination $dest -Force
                $Copied += $file.Name
            } else {
                $Skipped += $file.Name
            }
        }
        $envIntact = (Get-Content -Path (Join-Path $TargetDir ".env") -Raw) -eq "DUMMY_ENV=keep_me"
        if (-not $envIntact) {
            throw "DryRun safety check failed: .env was modified"
        }
        Write-Host "[3/5] Copied ($($Copied.Count)): $($Copied -join ', ') | Unchanged ($($Skipped.Count)): $($Skipped -join ', ')"

        $RestartTime = Get-Date
        Start-Sleep -Milliseconds 100
        Write-Host "[4/5] Simulated Scheduled Task restart: $TaskName"

        $logTs = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss,fff")
        Set-Content -Path (Join-Path $LogDir "service.log") -Value "$logTs INFO herd_publisher: Firebase write ok status=200 path=devices/cow-sprinkler-01/herd/days/2026-12-05/test windowS=60.0 samples=110 standing=10.0 lying=2.0 mixed=0.0 unobs=0.0 gap=0.0"

        $tcp = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
        $tcp.Start()
        $DryPort = ($tcp.LocalEndpoint).Port
        $tcp.Stop()

        $HttpListener = [System.Net.HttpListener]::new()
        $HttpListener.Prefixes.Add("http://127.0.0.1:$DryPort/")
        $HttpListener.Start()

        $runspace = [runspacefactory]::CreateRunspace()
        $runspace.Open()
        $psJob = [powershell]::Create()
        $psJob.Runspace = $runspace
        [void]$psJob.AddScript({
            param($listener)
            $tick = 0
            while ($listener.IsListening) {
                try {
                    $ctx = $listener.GetContext()
                    $reqPath = $ctx.Request.Url.AbsolutePath
                    $tick++
                    $ts = (Get-Date).AddSeconds($tick).ToString("yyyy-MM-ddTHH:mm:ss+07:00")
                    if ($reqPath -eq "/stats.json") {
                        $body = @{ ip = "192.168.8.6"; fps = 4.8; ts = $ts; cow_standing = 10; cow_lying = 2 } | ConvertTo-Json -Compress
                    } elseif ($reqPath -eq "/live/status.json") {
                        $body = @{ ok = $true; stalls = @{ S01 = "standing"; S02 = "lying" } } | ConvertTo-Json -Compress
                    } else {
                        $ctx.Response.StatusCode = 404
                        $ctx.Response.Close()
                        continue
                    }
                    $buf = [System.Text.Encoding]::UTF8.GetBytes($body)
                    $ctx.Response.ContentType = "application/json"
                    $ctx.Response.StatusCode = 200
                    $ctx.Response.OutputStream.Write($buf, 0, $buf.Length)
                    $ctx.Response.Close()
                } catch {
                    break
                }
            }
        }).AddArgument($HttpListener)
        $asyncHandle = $psJob.BeginInvoke()

        $StatsUrl = "http://127.0.0.1:$DryPort/stats.json"
        $LiveStatusUrl = "http://127.0.0.1:$DryPort/live/status.json"
        $VerifyTimeoutSec = 10
    } else {
        if (-not (Test-Path $SshKey)) {
            Write-Host "OFFLINE / CONFIG ERROR: SSH key not found at $SshKey"
            exit 2
        }

        Write-Host "[1/5] Checking SSH connectivity to $SshTarget..."
        $probe = Invoke-RemotePs -Script "Write-Output 'OK'"
        if ($probe.ExitCode -ne 0 -or $probe.Output -notmatch 'OK') {
            Write-Host "OFFLINE: Barn PC ($BarnHost) is unreachable over SSH. ($($probe.Output))"
            exit 2
        }

        $BackupDir = "$RemoteDir\backup\$Timestamp"
        $backupScript = @"
New-Item -ItemType Directory -Path '$BackupDir' -Force | Out-Null
Get-ChildItem -Path '$RemoteDir' -File | Where-Object { `$_.Name -notmatch '^\.env' -and `$_.Extension -in @('.py', '.json') } | ForEach-Object {
    Copy-Item -Path `$_.FullName -Destination (Join-Path '$BackupDir' `$_.Name) -Force
}
Write-Output 'BACKUP_OK'
"@
        $bk = Invoke-RemotePs -Script $backupScript
        if ($bk.ExitCode -ne 0 -or $bk.Output -notmatch 'BACKUP_OK') {
            Write-Host "FAIL: Backup failed on barn PC: $($bk.Output)"
            exit 3
        }
        Write-Host "[2/5] Backup created: $BackupDir"

        $hashScript = @"
Get-ChildItem -Path '$RemoteDir' -File | Where-Object { `$_.Name -notmatch '^\.env' } | ForEach-Object {
    `$h = (Get-FileHash -Path `$_.FullName -Algorithm SHA256).Hash
    Write-Output ("{0}={1}" -f `$_.Name, `$h)
}
"@
        $remoteHashesRaw = Invoke-RemotePs -Script $hashScript
        if ($remoteHashesRaw.ExitCode -ne 0) {
            Write-Host "FAIL: Could not hash remote files: $($remoteHashesRaw.Output)"
            exit 3
        }
        $remoteHashes = @{}
        foreach ($line in ($remoteHashesRaw.Output -split "`r?`n")) {
            if ($line -match '^([^=]+)=([A-Fa-f0-9]+)$') {
                $remoteHashes[$Matches[1]] = $Matches[2].ToUpperInvariant()
            }
        }

        $Copied = @()
        $Skipped = @()
        foreach ($file in $LocalFiles) {
            $srcHash = (Get-FileHash -Path $file.FullName -Algorithm SHA256).Hash.ToUpperInvariant()
            $dstHash = if ($remoteHashes.ContainsKey($file.Name)) { $remoteHashes[$file.Name] } else { "" }
            if ($srcHash -ne $dstHash) {
                $prevEap = $ErrorActionPreference
                $ErrorActionPreference = "Continue"
                $scpOut = & scp @SshOpts $file.FullName "${SshTarget}:${RemoteDir}/$($file.Name)" 2>&1
                $scpEc = $LASTEXITCODE
                $ErrorActionPreference = $prevEap
                if ($scpEc -ne 0) {
                    Write-Host "FAIL: scp failed for $($file.Name): $scpOut"
                    Write-Host "Rollback command:"
                    Write-Host (Format-RollbackCommand -BackupPath $BackupDir)
                    exit 4
                }
                $Copied += $file.Name
            } else {
                $Skipped += $file.Name
            }
        }
        Write-Host "[3/5] Copied ($($Copied.Count)): $($Copied -join ', ') | Unchanged ($($Skipped.Count)): $($Skipped -join ', ')"

        $restartScript = @"
`$now = (Get-Date).ToString('o')
Stop-ScheduledTask -TaskName '$TaskName' -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
Start-ScheduledTask -TaskName '$TaskName'
Write-Output "RESTART_AT=`$now"
"@
        $rs = Invoke-RemotePs -Script $restartScript
        if ($rs.ExitCode -ne 0 -or $rs.Output -notmatch 'RESTART_AT=(.+)') {
            Write-Host "FAIL: Could not restart Scheduled Task $TaskName`: $($rs.Output)"
            Write-Host "Rollback command:"
            Write-Host (Format-RollbackCommand -BackupPath $BackupDir)
            exit 5
        }
        $RestartTime = [datetimeoffset]::Parse($Matches[1]).LocalDateTime
        Write-Host "[4/5] Restarted Scheduled Task: $TaskName"

        $StatsUrl = "http://${BarnHost}:${ViewerPort}/stats.json"
        $LiveStatusUrl = "http://${BarnHost}:${ViewerPort}/live/status.json"
    }

    Write-Host "[5/5] Verifying deployment..."
    $deadline = (Get-Date).AddSeconds($VerifyTimeoutSec)

    $statsPass = $false
    $statsDetail = "timeout"
    while ((Get-Date) -lt $deadline) {
        try {
            $s1 = Invoke-RestMethod -Uri $StatsUrl -TimeoutSec 4
            Start-Sleep -Seconds 2
            $s2 = Invoke-RestMethod -Uri $StatsUrl -TimeoutSec 4
            $hasIp = -not [string]::IsNullOrWhiteSpace($s2.ip)
            $fpsOk = ([double]$s2.fps) -gt 0
            $framesAdvancing = ($s2.ts -ne $s1.ts) -or $fpsOk
            if ($hasIp -and $fpsOk -and $framesAdvancing) {
                $statsPass = $true
                $statsDetail = "ip=$($s2.ip) fps=$($s2.fps) ts=$($s2.ts)"
                break
            }
            $statsDetail = "waiting for camera/fps (ip=$($s2.ip) fps=$($s2.fps))"
        } catch {
            $statsDetail = $_.Exception.Message
        }
        Start-Sleep -Seconds 2
    }

    $livePass = $false
    $liveDetail = "not checked"
    try {
        if (-not [string]::IsNullOrWhiteSpace($FirebaseToken) -or $DryRun) {
            $headers = @{}
            if (-not [string]::IsNullOrWhiteSpace($FirebaseToken)) {
                $headers["Authorization"] = "Bearer $FirebaseToken"
            }
            $ls = Invoke-RestMethod -Uri $LiveStatusUrl -Headers $headers -TimeoutSec 4
            if ($ls.PSObject.Properties.Name -contains "stalls") {
                $livePass = $true
                $liveDetail = "stalls key present"
            } else {
                $liveDetail = "stalls key missing"
            }
        } else {
            $httpCode = $null
            try {
                $resp = Invoke-WebRequest -Uri $LiveStatusUrl -TimeoutSec 4 -UseBasicParsing
                $httpCode = [int]$resp.StatusCode
                if ($resp.Content -match '"stalls"') {
                    $livePass = $true
                    $liveDetail = "HTTP $httpCode with stalls"
                }
            } catch {
                if ($_.Exception.Response) {
                    $httpCode = [int]$_.Exception.Response.StatusCode
                }
            }
            if (-not $livePass -and $httpCode -eq 401) {
                $pyCheck = Invoke-RemotePs -Script "& '$RemoteDir\.venv\Scripts\python.exe' -c `"import sys; sys.path.insert(0, '$RemoteDir'); import live_viewer; s = live_viewer.LiveState(); print('STALLS_OK' if 'stalls' in s.get_public_status() else 'NO_STALLS')`""
                if ($pyCheck.ExitCode -eq 0 -and $pyCheck.Output -match 'STALLS_OK') {
                    $livePass = $true
                    $liveDetail = "HTTP 401 auth-gated on :$ViewerPort; LiveState.get_public_status() exposes stalls"
                } else {
                    $liveDetail = "HTTP 401 on :$ViewerPort; python check failed: $($pyCheck.Output)"
                }
            } elseif (-not $livePass) {
                $liveDetail = "unexpected response (HTTP $httpCode)"
            }
        }
    } catch {
        $liveDetail = $_.Exception.Message
    }

    $logPass = $false
    $logDetail = "no Firebase write ok after restart"
    while ((Get-Date) -lt $deadline) {
        if ($DryRun) {
            $lines = Get-Content -Path (Join-Path $TargetDir "logs\service.log") -Tail 100 -ErrorAction SilentlyContinue
        } else {
            $logRead = Invoke-RemotePs -Script "if (Test-Path '$RemoteDir\logs\service.log') { Get-Content -Path '$RemoteDir\logs\service.log' -Tail 120 }"
            $lines = $logRead.Output -split "`r?`n"
        }
        foreach ($line in $lines) {
            if ($line -match '^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+.*Firebase write ok status=200') {
                $entryTime = [datetime]::ParseExact($Matches[1], "yyyy-MM-dd HH:mm:ss", $null)
                if ($entryTime -ge $RestartTime.AddSeconds(-2)) {
                    $logPass = $true
                    $logDetail = $line.Trim()
                    break
                }
            }
        }
        if ($logPass) { break }
        Start-Sleep -Seconds 3
    }

    Write-Host ("{0,-4} stats.json: {1}" -f $(if ($statsPass) { "PASS" } else { "FAIL" }), $statsDetail)
    Write-Host ("{0,-4} /live/status.json: {1}" -f $(if ($livePass) { "PASS" } else { "FAIL" }), $liveDetail)
    Write-Host ("{0,-4} service.log: {1}" -f $(if ($logPass) { "PASS" } else { "FAIL" }), $logDetail)

    if (-not ($statsPass -and $livePass -and $logPass)) {
        Write-Host ""
        Write-Host "Deploy verification FAILED. Rollback command:"
        Write-Host (Format-RollbackCommand -BackupPath $BackupDir)
        exit 6
    }

    Write-Host "Deploy verification PASSED."
    exit 0
} finally {
    if ($HttpListener) {
        try { $HttpListener.Stop(); $HttpListener.Close() } catch {}
    }
    if ($DryRunRoot -and (Test-Path $DryRunRoot)) {
        Remove-Item -Path $DryRunRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
