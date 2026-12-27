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

if ([string]::IsNullOrWhiteSpace($PublicUrl)) {
    $urlFiles = @(
        (Join-Path ([Environment]::GetFolderPath("Desktop")) "MOEX_HTTPS_URL.txt"),
        (Join-Path $env:USERPROFILE ".moex_dashboard_https_url.txt")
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
    throw "Public HTTPS URL not given (use -PublicUrl or Desktop\MOEX_HTTPS_URL.txt)."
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
