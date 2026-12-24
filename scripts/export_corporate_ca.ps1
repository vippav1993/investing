param([string]$DnsName = "pypi.org")

$ErrorActionPreference = "Stop"

$client = New-Object System.Net.Sockets.TcpClient($DnsName, 443)
$callback = [System.Net.Security.RemoteCertificateValidationCallback]{ param($s, $c, $ch, $e) return $true }
$stream = New-Object System.Net.Security.SslStream($client.GetStream(), $false, $callback)
$stream.AuthenticateAsClient($DnsName)
$leaf = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2($stream.RemoteCertificate)
$sysChain = New-Object System.Security.Cryptography.X509Certificates.X509Chain
$sysChain.ChainPolicy.RevocationMode = [System.Security.Cryptography.X509Certificates.X509RevocationMode]::NoCheck
[void]$sysChain.Build($leaf)
foreach ($el in $sysChain.ChainElements) {
    $cert = $el.Certificate
    $fp = $cert.Thumbprint
    $inRoot = $null -ne (Get-Item "Cert:\LocalMachine\Root\$fp" -ErrorAction SilentlyContinue) -or `
              $null -ne (Get-Item "Cert:\CurrentUser\Root\$fp" -ErrorAction SilentlyContinue)
    if ($inRoot -and ($cert.Subject -eq $cert.Issuer)) {
        New-Item -ItemType Directory -Force -Path "infra/certs" | Out-Null
        $b64 = [Convert]::ToBase64String($cert.RawData, [Base64FormattingOptions]::InsertLineBreaks)
        $name = ($cert.Thumbprint).Substring(0, 16)
        $dest = Join-Path (Get-Location) "infra/certs/corporate-root-$name.crt"
        $lines = @("-----BEGIN CERTIFICATE-----") + ($b64 -split "`r?`n" | Where-Object { $_ -ne "" }) + @("-----END CERTIFICATE-----", "")
        [System.IO.File]::WriteAllLines($dest, $lines, (New-Object System.Text.UTF8Encoding($false)))
        Write-Output "Exported $DnsName root CA -> $dest (thumbprint $fp)"
    }
}
$stream.Dispose()
$client.Dispose()
