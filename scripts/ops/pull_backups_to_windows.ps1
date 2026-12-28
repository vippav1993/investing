param(
    [string]$LocalDir = "$env:USERPROFILE\Backups\moex",
    [int]$KeepLocal = 60,
    [string]$SshUser = 'prolex8y'
)

$ErrorActionPreference = 'Stop'

$keyPath = Join-Path $env:USERPROFILE '.ssh\yandex_key'
$vpsHost = '153.51.182.81'
$ipFile = Join-Path ([Environment]::GetFolderPath('Desktop')) 'MOEX_VPS_IP.txt'
if (Test-Path -LiteralPath $ipFile) {
    foreach ($rawLine in Get-Content -LiteralPath $ipFile -Encoding UTF8) {
        $ln = $rawLine.Trim()
        if ($ln.Length -gt 0 -and -not $ln.StartsWith('#')) { $vpsHost = $ln; break }
    }
}
if ([string]::IsNullOrWhiteSpace($env:MOEX_VPS_SSH_USER)) {
    $sshUserEffective = $SshUser
} else {
    $sshUserEffective = $env:MOEX_VPS_SSH_USER.Trim()
}
$remote = $sshUserEffective + '@' + $vpsHost
$sshExe = Join-Path $env:WINDIR 'System32\OpenSSH\ssh.exe'
if (-not (Test-Path -LiteralPath $sshExe)) { $sshExe = 'ssh.exe' }
$sshArgs = @('-n', '-T', '-i', $keyPath, '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=2')
$localRelayCfg = Join-Path $env:USERPROFILE '.moex_ssh_relay\ssh_config'
# Direct SSH first (public relay proxies drop multi-MB downloads); relay only when direct SSH is unreachable.
$directProbe = @('-o', 'ProxyCommand=none', '-o', 'ConnectTimeout=6') + $sshArgs
$null = & $sshExe @directProbe $remote 'echo direct_ok' 2>$null
if ($LASTEXITCODE -eq 0) {
    $sshArgs = @('-o', 'ProxyCommand=none') + $sshArgs
} elseif (Test-Path -LiteralPath $localRelayCfg) {
    $sshArgs += @('-F', $localRelayCfg)
}

New-Item -ItemType Directory -Force -Path $LocalDir | Out-Null
$logFile = Join-Path $LocalDir 'pull_history.log'
$statusFile = Join-Path $LocalDir 'last_pull_status.json'

function Write-Log([string]$msg) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg"
    Add-Content -LiteralPath $logFile -Value $line -Encoding UTF8
}

$status = [ordered]@{
    ok = $false
    checked_at = (Get-Date).ToUniversalTime().ToString('o')
    downloaded = 0
    already_present = 0
    verified_total_local = 0
    local_dir = $LocalDir
    error = $null
}

try {
    if (-not (Test-Path -LiteralPath $keyPath)) {
        throw "SSH key not found: $keyPath"
    }

    $rawList = & $sshExe @sshArgs $remote 'sudo -n ls -1 /opt/backups/moex/logical/'
    if ($LASTEXITCODE -ne 0) {
        throw "ssh list failed rc=$LASTEXITCODE"
    }
    $names = @($rawList | ForEach-Object { $_.ToString().Trim() } | Where-Object { $_ -match '^moex_[0-9A-Za-z_]+\.dump$' } | Sort-Object -Descending)
    if ($names.Count -eq 0) {
        throw 'No remote logical dumps found in /opt/backups/moex/logical'
    }

    $namesToCheck = $names | Select-Object -First 30
    $absPaths = @($namesToCheck | ForEach-Object { "/opt/backups/moex/logical/$_" })
    $shaCmd = 'sudo -n sha256sum ' + ($absPaths -join ' ')
    $sizeCmd = 'sudo -n stat -c %s\ %n ' + ($absPaths -join ' ')
    $hashOut = & $sshExe @sshArgs $remote $shaCmd
    $rcH = $LASTEXITCODE
    $sizeOut = & $sshExe @sshArgs $remote $sizeCmd
    $rcS = $LASTEXITCODE
    if ($rcH -ne 0 -or $rcS -ne 0) {
        throw "remote sha256/stat failed rcH=$rcH rcS=$rcS"
    }
    $infoOut = @($hashOut) + @($sizeOut)

    $hashes = @{}
    $sizes = @{}
    foreach ($line in $infoOut) {
        $s = $line.ToString().Trim()
        if ($s -match '^([0-9a-f]{64})\s+(/opt/backups/moex/logical/\S+)$') {
            $hashes[$Matches[2]] = $Matches[1]
        } elseif ($s -match '^(\d+)\s+(/opt/backups/moex/logical/\S+)$') {
            $sizes[$Matches[2]] = [int64]$Matches[1]
        }
    }

    foreach ($p in $absPaths) {
        if (-not $hashes.ContainsKey($p) -or -not $sizes.ContainsKey($p)) {
            throw "Missing remote hash/size metadata for $p"
        }
        $name = Split-Path $p -Leaf
        $dest = Join-Path $LocalDir $name

        if (Test-Path -LiteralPath $dest) {
            $localHash = (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash.ToLowerInvariant()
            $localLen = (Get-Item -LiteralPath $dest).Length
            if ($localHash -eq $hashes[$p] -and $localLen -eq $sizes[$p]) {
                $status.already_present++
                continue
            }
            throw "Local file exists with different hash/size (refusing silent overwrite): $dest"
        }

        $tmp = Join-Path $LocalDir ("{0}.part" -f $name)
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $sshExe
        $psi.Arguments = ($sshArgs -join ' ') + " $remote sudo -n cat $p"
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $fs = [System.IO.File]::Open($tmp, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write)
        try {
            $proc = [System.Diagnostics.Process]::Start($psi)
            $errTask = $proc.StandardError.ReadToEndAsync()
            $proc.StandardOutput.BaseStream.CopyTo($fs)
            $errText = $errTask.GetAwaiter().GetResult()
            $proc.WaitForExit()
            $rcDownload = $proc.ExitCode
        } finally {
            $fs.Dispose()
        }
        if ($rcDownload -ne 0) {
            if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
            throw "Download failed for $p rc=$rcDownload"
        }
        $tmpLen = (Get-Item -LiteralPath $tmp).Length
        $tmpHash = (Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($tmpLen -ne $sizes[$p] -or $tmpHash -ne $hashes[$p]) {
            Remove-Item -LiteralPath $tmp -Force
            throw "Downloaded size/hash mismatch for $name (len $tmpLen vs $($sizes[$p]))"
        }
        Move-Item -LiteralPath $tmp -Destination $dest -Force
        $status.downloaded++
    }

    $allLocal = @(Get-ChildItem -LiteralPath $LocalDir -Filter 'moex_*.dump' | Sort-Object Name -Descending)
    $verifiedCount = 0
    foreach ($f in $allLocal) {
        if ($hashes.ContainsKey("/opt/backups/moex/logical/$($f.Name)")) {
            $h = (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($h -eq $hashes["/opt/backups/moex/logical/$($f.Name)"]) { $verifiedCount++ }
        } else {
            $verifiedCount++
        }
    }
    $status.verified_total_local = $verifiedCount

    if ($allLocal.Count -gt $KeepLocal) {
        $toRemove = $allLocal | Select-Object -Skip $KeepLocal
        foreach ($f in $toRemove) {
            if ($f.Name -like 'moex_*.dump') {
                Remove-Item -LiteralPath $f.FullName -Force
            }
        }
    }

    $status.ok = $true
    $status | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statusFile -Encoding UTF8
    Write-Log "OK downloaded=$($status.downloaded) already_present=$($status.already_present) local_total=$($status.verified_total_local)"
    exit 0
} catch {
    $status.error = $_.Exception.Message
    $status | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statusFile -Encoding UTF8
    Write-Log "ERROR $($status.error)"
    Write-Error $_.Exception.Message
    exit 1
}
