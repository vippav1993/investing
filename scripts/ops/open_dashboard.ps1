# Open MOEX-Agent dashboard locally with automatic SSH tunnel and one-time #key= fragment login.
# Pure ASCII on purpose: Windows PowerShell 5.1 parses ASCII files cleanly regardless of BOM.
# Fragment after '#' is never sent in HTTP requests or server access logs and is removed by JS immediately.
param(
    [int]$Port = 18080,
    [string]$VpsHost = "",
    [string]$SshUser = "prolex8y",
    [string]$SshKey = (Join-Path $env:USERPROFILE ".ssh\yandex_key"),
    [switch]$NoBrowser,
    [switch]$AllowLocalFallback
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($VpsHost)) {
    $VpsHost = "153.51.182.81"
    $ipFile = Join-Path ([Environment]::GetFolderPath("Desktop")) "MOEX_VPS_IP.txt"
    if (Test-Path $ipFile) {
        foreach ($rawLine in Get-Content $ipFile -Encoding UTF8) {
            $ln = $rawLine.Trim()
            if ($ln.Length -gt 0 -and -not $ln.StartsWith("#")) {
                $VpsHost = $ln
                break
            }
        }
    }
}

function Write-Step([string]$msg) {
    Write-Host $msg -ForegroundColor Cyan
}

function Test-ApiReady([int]$localPort) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri ("http://127.0.0.1:" + $localPort + "/readyz") -TimeoutSec 3
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

function Test-TunnelFullPage([int]$localPort) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri ("http://127.0.0.1:" + $localPort + "/dashboard") -TimeoutSec 8
        return ($r.StatusCode -eq 200 -and $r.RawContentLength -gt 10000)
    } catch {
        return $false
    }
}

function Test-ApiToken([int]$localPort, [string]$apiToken) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri ("http://127.0.0.1:" + $localPort + "/internal/v1/analytics/context") -Headers @{ "X-API-Key" = $apiToken } -TimeoutSec 10
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

function Test-SshBanner([string]$hostName, [int]$portNumber, [int]$timeoutMs = 4000) {
    # Corporate firewalls/DPI often accept TCP SYN-ACK on port 22 and then blackhole SSH banners.
    # Require an actual SSH-2.0/1.x banner within timeout before choosing the direct SSH route.
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect($hostName, $portNumber, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne($timeoutMs)) { return $false }
        $client.EndConnect($async)
        $client.ReceiveTimeout = $timeoutMs
        $stream = $client.GetStream()
        $stream.ReadTimeout = $timeoutMs
        $buf = New-Object byte[] 5
        $read = 0
        while ($read -lt 5) {
            $n = $stream.Read($buf, $read, 5 - $read)
            if ($n -le 0) { return $false }
            $read += $n
        }
        return ([System.Text.Encoding]::ASCII.GetString($buf, 0, 5) -eq "SSH-")
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $scriptDir "..\..")).Path
$envPath = Join-Path $repoRoot ".env"
if (-not (Test-Path $envPath)) {
    throw "Local .env not found at $envPath"
}

$token = $null
$localApiPort = "8000"
foreach ($line in Get-Content $envPath -Encoding UTF8) {
    $trim = $line.Trim()
    if ($trim.StartsWith("API_TOKEN=") -and -not $trim.StartsWith("#")) {
        $token = $trim.Substring("API_TOKEN=".Length).Trim()
    } elseif ($trim.StartsWith("API_PORT=") -and -not $trim.StartsWith("#")) {
        $localApiPort = $trim.Substring("API_PORT=".Length).Trim()
    }
}
if ([string]::IsNullOrWhiteSpace($token)) {
    throw "API_TOKEN is missing or empty in $envPath"
}

function Open-LocalDashboard([string]$reason) {
    $localUrl = "http://127.0.0.1:$localApiPort"
    Write-Step ("VPS dashboard is unavailable (" + $reason + ").")
    Write-Warning ("Opening LOCAL Docker dashboard on $localUrl (local DB on this PC, NOT the VPS live paper data).")
    $lp = [int]$localApiPort
    if (-not ((Test-ApiReady $lp) -and (Test-ApiToken $lp $token))) {
        $dockerExe = (Get-Command docker -ErrorAction SilentlyContinue)
        if ($null -ne $dockerExe) {
            Push-Location $repoRoot
            try {
                & docker compose up -d --wait 2>&1 | Out-Null
            } finally {
                Pop-Location
            }
        }
    }
    if (-not (Test-ApiReady $lp) -or -not (Test-TunnelFullPage $lp) -or -not (Test-ApiToken $lp $token)) {
        throw "Local dashboard at $localUrl is not ready or local .env API_TOKEN does not match the local app container."
    }
    $localKey = [uri]::EscapeDataString($token)
    $localFull = $localUrl + "/dashboard#key=" + $localKey
    if (-not $NoBrowser) {
        Start-Process $localFull
    }
    return
}

if (-not (Test-Path $SshKey)) {
    if ($AllowLocalFallback) {
        Open-LocalDashboard ("SSH key not found at $SshKey")
        exit 0
    }
    throw "SSH key not found at $SshKey"
}

$SshExe = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"
if (-not (Test-Path $SshExe)) {
    $SshExe = "ssh.exe"
}

try {
if ((Test-ApiReady $Port) -and (Test-TunnelFullPage $Port) -and (Test-ApiToken $Port $token)) {
    Write-Step "Existing local tunnel on 127.0.0.1:$Port already serves a healthy API; reusing it."
} else {
    # Port may be held by a stale ssh forward to this same VPS that no longer passes traffic.
    $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    $ownerPids = @($listeners | Select-Object -ExpandProperty OwningProcess -Unique)
    foreach ($pidItem in $ownerPids) {
        if ($pidItem -eq $PID -or $pidItem -le 0) { continue }
        $procInfo = Get-CimInstance Win32_Process -Filter ("ProcessId = " + [string]$pidItem) -ErrorAction SilentlyContinue
        if ($null -ne $procInfo -and $procInfo.Name -ieq "ssh.exe" -and $procInfo.CommandLine -and $procInfo.CommandLine.Contains($VpsHost)) {
            Write-Step ("Stopping stale SSH forward process PID " + $pidItem + " that holds port " + $Port + " but fails readyz.")
            Stop-Process -Id $pidItem -Force -ErrorAction SilentlyContinue
        }
    }
    Start-Sleep -Milliseconds 500

    Write-Step "Starting fresh SSH tunnel 127.0.0.1:$Port -> ${SshUser}@${VpsHost}:8000 ..."
    $sshBaseArgs = @(
        "-i", $SshKey,
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-C"
    )
    # Direct route is used only when a real SSH banner arrives (guards against DPI TCP spoofing);
    # explicit preflight + ssh.exe launch without cmd.exe wrapper (no redirect/quoting failures).
    $localRelayCfg = Join-Path $env:USERPROFILE ".moex_ssh_relay\ssh_config"
    if (Test-SshBanner $VpsHost 22 4000) {
        Write-Step "Direct SSH banner from ${VpsHost}:22 confirmed; using direct SSH tunnel without relays."
        $probeArgs = @("-o", "ProxyCommand=none", "-o", "ConnectTimeout=10") + $sshBaseArgs
    } elseif (Test-Path -LiteralPath $localRelayCfg) {
        Write-Step "Direct SSH banner not received (ISP/firewall filter); using relay ssh_config."
        $probeArgs = @("-o", "ConnectTimeout=45", "-F", $localRelayCfg) + $sshBaseArgs
    } else {
        Write-Step "Direct SSH banner not received and no relay config found; trying direct SSH with short timeout."
        $probeArgs = @("-o", "ProxyCommand=none", "-o", "ConnectTimeout=10") + $sshBaseArgs
    }
    $targetUserHost = $SshUser + "@" + $VpsHost
    # Synchronous preflight surfaces real ssh stderr (auth/key/network errors) instead of opaque exits.
    $probeOutput = (& $SshExe @probeArgs $targetUserHost "echo dashboard_ssh_probe_ok" 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0 -or -not $probeOutput.Contains("dashboard_ssh_probe_ok")) {
        throw ("SSH preflight to " + $targetUserHost + " failed (rc=" + $LASTEXITCODE + "): " + $probeOutput.Trim())
    }

    $forwardArgs = $probeArgs + @("-N", "-L", ("127.0.0.1:" + $Port + ":127.0.0.1:8000"), $targetUserHost)
    $quotedArgs = foreach ($a in $forwardArgs) {
        if ($a -match '[\s"]') { '"' + ($a -replace '"', '\"') + '"' } else { $a }
    }
    # Launch ssh.exe directly via ShellExecute (no cmd.exe quoting/redirection wrapper, no inherited pipes).
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $SshExe
    $psi.Arguments = ($quotedArgs -join ' ')
    $psi.WorkingDirectory = $env:TEMP
    $psi.UseShellExecute = $true
    $psi.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
    $sshProc = [System.Diagnostics.Process]::Start($psi)

    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 700
        if (Test-ApiReady $Port) {
            $ready = $true
            break
        }
        $sshProc.Refresh()
        if ($sshProc.HasExited) {
            throw ("SSH tunnel process exited early (code " + $sshProc.ExitCode + ") despite preflight success - check port " + $Port + " forward conflict.")
        }
    }
    if (-not $ready) {
        if (-not $sshProc.HasExited) {
            try { $sshProc.Kill() } catch { }
        }
        throw "API did not become ready through SSH tunnel within ~21s on port $Port."
    }
}
} catch {
    if ($AllowLocalFallback) {
        Open-LocalDashboard ($_.Exception.Message)
        exit 0
    }
    throw
}

$encodedKey = [uri]::EscapeDataString($token)
$url = "http://127.0.0.1:" + $Port + "/dashboard#key=" + $encodedKey
Write-Step "Dashboard is ready. Opening browser with one-time fragment login (#key=...)."
Write-Step "Token fragment is never sent over HTTP and is stripped from the address bar on page load."
if (-not $NoBrowser) {
    Start-Process $url
}
