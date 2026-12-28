# Open MOEX-Agent dashboard over public HTTPS URL (Cloudflare Tunnel) with one-time #key= login.
# Intended for a browser with a VPN extension enabled when ISP blocks public tunnel domains via SNI DPI.
# Pure ASCII on purpose: Windows PowerShell 5.1 parses ASCII files cleanly regardless of BOM.
param(
    [string]$PublicUrl = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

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

$vpsHost = "153.51.182.81"
$ipFile = Join-Path ([Environment]::GetFolderPath("Desktop")) "MOEX_VPS_IP.txt"
if (Test-Path -LiteralPath $ipFile) {
    foreach ($rawLine in Get-Content $ipFile -Encoding UTF8) {
        $ln = $rawLine.Trim()
        if ($ln.Length -gt 0 -and -not $ln.StartsWith("#")) { $vpsHost = $ln; break }
    }
}

if ([string]::IsNullOrWhiteSpace($PublicUrl)) {
    Write-Host "Fetching current tunnel URL from VPS over SSH ($vpsHost)..." -ForegroundColor Cyan
    $SshExe = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"
    if (-not (Test-Path $SshExe)) { $SshExe = "ssh.exe" }
    $sshArgs = @(
        "-i", (Join-Path $env:USERPROFILE ".ssh\yandex_key"),
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=40"
    )
    $localRelayCfg = Join-Path $env:USERPROFILE ".moex_ssh_relay\ssh_config"
    if (Test-Path -LiteralPath $localRelayCfg) {
        $sshArgs += @("-F", $localRelayCfg)
    }
    $sshArgs += @("prolex8y@$vpsHost", "cat /run/moex/cloudflared_url")
    $remoteUrl = $null
    try {
        $remoteUrl = (& $SshExe @sshArgs 2>$null | Select-Object -First 1)
    } catch {
        $remoteUrl = $null
    }
    if ($remoteUrl -and $remoteUrl.Trim().StartsWith("https://")) {
        $PublicUrl = $remoteUrl.Trim()
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText((Join-Path $env:USERPROFILE ".moex_dashboard_https_url.txt"), $PublicUrl + "`n", $utf8NoBom)
        $deskFile = Join-Path ([Environment]::GetFolderPath("Desktop")) "MOEX_HTTPS_URL.txt"
        $headerLines = @(Get-Content $deskFile -Encoding UTF8 -ErrorAction SilentlyContinue | Where-Object { $_.Trim().StartsWith("#") })
        [System.IO.File]::WriteAllLines($deskFile, [string[]]($headerLines + $PublicUrl), $utf8NoBom)
    }
}

if ([string]::IsNullOrWhiteSpace($PublicUrl)) {
    $urlFiles = @(
        (Join-Path $env:USERPROFILE ".moex_dashboard_https_url.txt"),
        (Join-Path ([Environment]::GetFolderPath("Desktop")) "MOEX_HTTPS_URL.txt")
    )
    foreach ($uf in $urlFiles) {
        if (Test-Path -LiteralPath $uf) {
            foreach ($rawLine in Get-Content $uf -Encoding UTF8) {
                $ln = $rawLine.Trim()
                if ($ln.Length -gt 0 -and -not $ln.StartsWith("#")) {
                    $PublicUrl = $ln
                    break
                }
            }
        }
        if (-not [string]::IsNullOrWhiteSpace($PublicUrl)) { break }
    }
}
if ([string]::IsNullOrWhiteSpace($PublicUrl)) {
    throw "Public HTTPS URL not given and SSH fetch failed (use -PublicUrl or Desktop\MOEX_HTTPS_URL.txt)."
}
if (-not $PublicUrl.StartsWith("https://")) {
    throw "PublicUrl must start with https:// (got: $PublicUrl)"
}

$baseUrl = $PublicUrl.TrimEnd("/")
$encodedKey = [uri]::EscapeDataString($token)
$fullUrl = $baseUrl + "/dashboard#key=" + $encodedKey

Write-Host "Dashboard HTTPS base URL: $baseUrl/dashboard" -ForegroundColor Cyan
Write-Host "If the page stalls on loading, enable your browser VPN extension first (it hides SNI from ISP DPI)." -ForegroundColor Yellow
Write-Host "Token is passed only in URL fragment (#key=...) and removed from the address bar immediately by boot.js." -ForegroundColor Cyan

if (-not $NoBrowser) {
    Start-Process $fullUrl
}
