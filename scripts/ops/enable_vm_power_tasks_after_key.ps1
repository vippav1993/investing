param(
    [string]$RepoRoot = (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
)

# Pure ASCII script on purpose (Windows PowerShell 5.1 compatibility).
# Verifies Service Account key live via --dry-run (read-only auth + GET instance, NO start/stop),
# then enables MOEX-VPS-Start-Morning and MOEX-VPS-Stop-Evening tasks starting 2026-12-29.

$ErrorActionPreference = 'Stop'

$saKeyPath = Join-Path $env:USERPROFILE '.moex_yc\sa_key.json'
$vmCfgPath = Join-Path $env:USERPROFILE '.moex_yc\vm_config.json'
if (-not (Test-Path -LiteralPath $saKeyPath)) {
    throw "SA key file not found. Put downloaded JSON key here: $saKeyPath"
}
if (-not (Test-Path -LiteralPath $vmCfgPath)) {
    throw "vm_config.json not found: $vmCfgPath"
}

$pythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "Python not found: $pythonExe"
}

& $pythonExe -u (Join-Path $RepoRoot 'scripts\ops\vm_power_schedule.py') --action start --dry-run
if ($LASTEXITCODE -ne 0) {
    throw "Power start --dry-run failed with exit code $LASTEXITCODE. Check SA role compute.editor and key JSON."
}
& $pythonExe -u (Join-Path $RepoRoot 'scripts\ops\vm_power_schedule.py') --action stop --dry-run
if ($LASTEXITCODE -ne 0) {
    throw "Power stop --dry-run failed with exit code $LASTEXITCODE."
}

# Best-effort NTFS ACL tighten on ~/.moex_yc folder: current user + SYSTEM + local Administrators only.
try {
    $cfgDir = Split-Path -Parent $saKeyPath
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $gUser = $identity + ':(OI)(CI)F'
    $gSys = '*S-1-5-18:(OI)(CI)F'
    $gAdm = '*S-1-5-32-544:(OI)(CI)F'
    & icacls.exe $cfgDir /inheritance:r /grant:r $gUser $gSys $gAdm | Out-Null
} catch {
    Write-Warning "icacls ACL tighten skipped"
}

$installer = Join-Path $RepoRoot 'scripts\ops\install_local_kimi_schedule.ps1'
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $installer -RepoRoot $RepoRoot -EnablePowerTasks
if ($LASTEXITCODE -ne 0) {
    throw "install_local_kimi_schedule.ps1 failed with exit code $LASTEXITCODE"
}

Write-Host 'VM power scheduled tasks are now ENABLED starting 2026-12-29 (exchange trading days only).' -ForegroundColor Green
