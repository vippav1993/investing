# Open MOEX-Agent dashboard locally with automatic SSH tunnel and one-time #key= fragment login.
# Pure ASCII on purpose: Windows PowerShell 5.1 parses ASCII files cleanly regardless of BOM.
# Fragment after '#' is never sent in HTTP requests or server access logs and is removed by JS immediately.
param(
    [int]$Port = 18080,
    [string]$VpsHost = "",
    [string]$SshUser = "yc-user",
    [string]$SshKey = (Join-Path $env:USERPROFILE ".ssh\yandex_key"),
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($VpsHost)) {
    $VpsHost = "153.51.188.176"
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

function Test-TcpPort([string]$hostName, [int]$portNumber, [int]$timeoutMs = 2500) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect($hostName, $portNumber, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne($timeoutMs)) { return $false }
        $client.EndConnect($async)
        return $client.Connected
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
foreach ($line in Get-Content $envPath -Encoding UTF8) {
    $trim = $line.Trim()
    if ($trim.StartsWith("API_TOKEN=") -and -not $trim.StartsWith("#")) {
        $token = $trim.Substring("API_TOKEN=".Length).Trim()
        break
    }
}
if ([string]::IsNullOrWhiteSpace($token)) {
    throw "API_TOKEN is missing or empty in $envPath"
}
if (-not (Test-Path $SshKey)) {
    throw "SSH key not found at $SshKey"
}

$SshExe = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"
if (-not (Test-Path $SshExe)) {
    $SshExe = "ssh.exe"
}

if ((Test-ApiReady $Port) -and (Test-TunnelFullPage $Port)) {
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

    $errLog = Join-Path $env:TEMP "moex_dashboard_ssh_err.log"
    $outLog = Join-Path $env:TEMP "moex_dashboard_ssh_out.log"
    Remove-Item $errLog, $outLog -ErrorAction SilentlyContinue

    Write-Step "Starting fresh SSH tunnel 127.0.0.1:$Port -> ${SshUser}@${VpsHost}:8000 ..."
    $sshArgs = @(
        "-i", $SshKey,
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-C",
        "-N",
        "-L", ("127.0.0.1:" + $Port + ":127.0.0.1:8000")
    )
    # Direct TCP route to VPS SSH is fastest and has no third-party proxies.
    # Only fall back to optional local relay ssh_config if direct port 22 is unreachable.
    $localRelayCfg = Join-Path $env:USERPROFILE ".moex_ssh_relay\ssh_config"
    if (Test-TcpPort $VpsHost 22 2500) {
        Write-Step "Direct TCP to ${VpsHost}:22 is reachable; using direct SSH tunnel without relays."
        $sshArgs = @("-o", "ConnectTimeout=10") + $sshArgs
    } elseif (Test-Path -LiteralPath $localRelayCfg) {
        Write-Step "Direct TCP to ${VpsHost}:22 is unreachable (ISP block); falling back to relay ssh_config."
        $sshArgs = @("-o", "ConnectTimeout=45") + $sshArgs
        $sshArgs += @("-F", $localRelayCfg)
    } else {
        $sshArgs = @("-o", "ConnectTimeout=10") + $sshArgs
    }
    $sshArgs += ($SshUser + "@" + $VpsHost)
    $quotedArgs = foreach ($a in $sshArgs) {
        if ($a -match '[\s"]') { '"' + ($a -replace '"', '\"') + '"' } else { $a }
    }
    # Use ShellExecute so the child process never inherits caller stdout/stderr pipe handles.
    # cmd.exe /c propagates ssh's exit code and writes stderr to $errLog without keeping any pipes open.
    $cmdArgs = '/c ""' + $SshExe + '" ' + ($quotedArgs -join ' ') + ' 2>"' + $errLog + '""'
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = "cmd.exe"
    $psi.Arguments = $cmdArgs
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
            $errTail = ""
            if (Test-Path $errLog) {
                $errTail = (Get-Content $errLog -Raw -ErrorAction SilentlyContinue)
            }
            throw ("SSH tunnel exited early (code " + $sshProc.ExitCode + "): " + $errTail.Trim())
        }
    }
    if (-not $ready) {
        throw "API did not become ready through SSH tunnel within ~21s on port $Port (see $errLog)."
    }
}

$encodedKey = [uri]::EscapeDataString($token)
$url = "http://127.0.0.1:" + $Port + "/dashboard#key=" + $encodedKey
Write-Step "Dashboard is ready. Opening browser with one-time fragment login (#key=...)."
Write-Step "Token fragment is never sent over HTTP and is stripped from the address bar on page load."
if (-not $NoBrowser) {
    Start-Process $url
}
