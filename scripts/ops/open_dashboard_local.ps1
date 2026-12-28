# Open the local Docker dashboard on 127.0.0.1 with one-time #key= fragment login.
# Pure ASCII on purpose: Windows PowerShell 5.1 parses ASCII files cleanly regardless of BOM.
param(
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
$localPort = 8000
foreach ($line in Get-Content $envPath -Encoding UTF8) {
    $trim = $line.Trim()
    if ($trim.StartsWith("API_TOKEN=") -and -not $trim.StartsWith("#")) {
        $token = $trim.Substring("API_TOKEN=".Length).Trim()
    } elseif ($trim.StartsWith("API_PORT=") -and -not $trim.StartsWith("#")) {
        $localPort = [int]$trim.Substring("API_PORT=".Length).Trim()
    }
}
if ([string]::IsNullOrWhiteSpace($token)) {
    throw "API_TOKEN is missing or empty in $envPath"
}

function Test-LocalReady {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri ("http://127.0.0.1:" + $localPort + "/readyz") -TimeoutSec 3
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

if (-not (Test-LocalReady)) {
    Push-Location $repoRoot
    try {
        & docker compose up -d --wait
        if ($LASTEXITCODE -ne 0) { throw "docker compose up -d --wait failed with exit code $LASTEXITCODE" }
    } finally {
        Pop-Location
    }
}
if (-not (Test-LocalReady)) {
    throw "Local API on 127.0.0.1:$localPort is not ready (/readyz failed)."
}

$encodedKey = [uri]::EscapeDataString($token)
$url = "http://127.0.0.1:" + $localPort + "/dashboard#key=" + $encodedKey
Write-Host "Opening LOCAL Docker dashboard on http://127.0.0.1:$localPort/dashboard (local DB)." -ForegroundColor Cyan
if (-not $NoBrowser) {
    Start-Process $url
}
