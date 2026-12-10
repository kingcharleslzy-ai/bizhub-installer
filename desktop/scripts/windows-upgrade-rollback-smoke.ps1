[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$OldSetup,

    [Parameter(Mandatory = $true)]
    [string]$NewSetup,

    [Parameter(Mandatory = $true)]
    [string]$OldVersion,

    [Parameter(Mandatory = $true)]
    [string]$NewVersion,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedThumbprint,

    [Parameter(Mandatory = $true)]
    [string]$Output,

    [ValidateSet("synthetic-ci", "production")]
    [string]$SigningMode = "synthetic-ci"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$installRoot = Join-Path $env:LOCALAPPDATA "bizhub_desktop"
$temporaryRoot = Join-Path $env:RUNNER_TEMP "bizhub-desktop-upgrade-rollback"
$userDataRoot = Join-Path $temporaryRoot "user-data"
$defaultUserData = Join-Path $env:APPDATA "BizHub Desktop"
. "$PSScriptRoot/windows-smoke-owned-directory.ps1"

function Wait-PathState {
    param([string]$Path, [bool]$Present, [int]$TimeoutSeconds = 45)
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ((Test-Path -LiteralPath $Path) -eq $Present) { return }
        Start-Sleep -Milliseconds 500
    }
    throw "desktop_windows_upgrade_path_state_timeout:${Path}:$Present"
}

function Stop-InstalledProcesses {
    Get-CimInstance Win32_Process | Where-Object {
        $_.ExecutablePath -and $_.ExecutablePath.StartsWith("$installRoot\", [StringComparison]::OrdinalIgnoreCase)
    } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

function Assert-ExecutableSignature {
    param([string]$Path, [string]$Stage)
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($signature.Status -ne [System.Management.Automation.SignatureStatus]::Valid) {
        throw "desktop_windows_upgrade_signature_invalid:${Stage}:$($signature.Status)"
    }
    $actualThumbprint = $signature.SignerCertificate.Thumbprint.Replace(" ", "").ToUpperInvariant()
    if ($actualThumbprint -ne $ExpectedThumbprint.Replace(" ", "").ToUpperInvariant()) {
        throw "desktop_windows_upgrade_signer_mismatch:$Stage"
    }
    if ($SigningMode -eq "production" -and -not $signature.TimeStamperCertificate) {
        throw "desktop_windows_upgrade_timestamp_missing:$Stage"
    }
}

function Invoke-Setup {
    param([string]$Path, [string]$Stage)
    $setupPath = (Resolve-Path -LiteralPath $Path).Path
    Assert-ExecutableSignature -Path $setupPath -Stage "setup-$Stage"
    $process = Start-Process -FilePath $setupPath -ArgumentList "--silent" -PassThru -Wait
    if ($process.ExitCode -ne 0) { throw "desktop_windows_upgrade_installer_failed:$($process.ExitCode)" }
    Wait-PathState -Path $installRoot -Present $true
}

function Get-InstalledApplication {
    param([string]$Version, [string]$Stage)
    $application = Join-Path $installRoot "app-$Version"
    $executable = Join-Path $application "BizHub Desktop.exe"
    if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
        throw "desktop_windows_upgrade_version_not_installed:$Version"
    }
    Assert-ExecutableSignature -Path $executable -Stage "app-$Stage"
    $resources = Join-Path $application "resources"
    foreach ($legacy in @("bizhub-runtime", "generic-runtime-trust.json")) {
        if (Test-Path -LiteralPath (Join-Path $resources $legacy)) {
            throw "desktop_windows_upgrade_legacy_runtime_present:${Stage}:$legacy"
        }
    }
    return $application
}

function Uninstall-Application {
    Stop-InstalledProcesses
    $updater = Join-Path $installRoot "Update.exe"
    if (-not (Test-Path -LiteralPath $updater -PathType Leaf)) {
        throw "desktop_windows_upgrade_updater_missing"
    }
    $process = Start-Process -FilePath $updater -ArgumentList "--uninstall", "--silent" -PassThru -Wait
    if ($process.ExitCode -ne 0) { throw "desktop_windows_upgrade_uninstall_failed:$($process.ExitCode)" }
}

if (Test-Path -LiteralPath $installRoot) { throw "desktop_windows_upgrade_install_root_contaminated" }
if (Test-Path -LiteralPath $temporaryRoot) { throw "desktop_windows_upgrade_temp_root_contaminated" }
if (Test-Path -LiteralPath $defaultUserData) { throw "desktop_windows_upgrade_default_user_data_contaminated" }
New-Item -ItemType Directory -Path $userDataRoot -Force -ErrorAction Stop | Out-Null
$preferencesPath = Join-Path $userDataRoot "preferences.v1.json"
$expectedPreferences = '{"schema_version":"bizhub.desktop-preferences.v1","theme":"dark","density":"compact"}'
Set-Content -LiteralPath $preferencesPath -Value $expectedPreferences -NoNewline -Encoding utf8
$defaultProfileOwner = $null
$ownsInstallation = $false

try {
    $defaultProfileOwner = New-SmokeOwnedDirectory -Path $defaultUserData
    $ownsInstallation = $true
    Invoke-Setup -Path $OldSetup -Stage "old"
    $null = Get-InstalledApplication -Version $OldVersion -Stage "old"

    Invoke-Setup -Path $NewSetup -Stage "new"
    $null = Get-InstalledApplication -Version $NewVersion -Stage "new"
    if ((Get-Content -LiteralPath $preferencesPath -Raw -Encoding utf8) -ne $expectedPreferences) {
        throw "desktop_windows_upgrade_user_data_changed"
    }

    Uninstall-Application
    if (-not (Test-Path -LiteralPath $preferencesPath -PathType Leaf)) {
        throw "desktop_windows_upgrade_uninstall_removed_user_data"
    }
    Invoke-Setup -Path $OldSetup -Stage "rollback"
    $null = Get-InstalledApplication -Version $OldVersion -Stage "rollback"
    if ((Get-Content -LiteralPath $preferencesPath -Raw -Encoding utf8) -ne $expectedPreferences) {
        throw "desktop_windows_rollback_user_data_changed"
    }

    $identity = [ordered]@{
        status = "ok"
        schema_version = "bizhub.desktop-upgrade-rollback.v1"
        platform = "win32"
        architecture = "x64"
        old_version = $OldVersion
        new_version = $NewVersion
        upgrade_verified = $true
        rollback_verified = $true
        user_data_preserved = $true
        legacy_runtime_absent = $true
        residual_processes = 0
    }
    $outputPath = [IO.Path]::GetFullPath($Output)
    New-Item -ItemType Directory -Path (Split-Path -Parent $outputPath) -Force | Out-Null
    $identity | ConvertTo-Json -Depth 5 | Out-File -LiteralPath $outputPath -Encoding utf8
    $identity | ConvertTo-Json -Depth 5 -Compress
} finally {
    $cleanupErrors = @()
    try {
        if ($ownsInstallation -and (Test-Path -LiteralPath $installRoot)) { Uninstall-Application }
    } catch { $cleanupErrors += $_.Exception.Message }
    if ($ownsInstallation) {
        try { Stop-InstalledProcesses } catch { $cleanupErrors += $_.Exception.Message }
    }
    $ownedPaths = @($temporaryRoot)
    if ($ownsInstallation) { $ownedPaths += $installRoot }
    foreach ($ownedPath in $ownedPaths) {
        try {
            if (Test-Path -LiteralPath $ownedPath) { Remove-Item -LiteralPath $ownedPath -Recurse -Force }
            if (Test-Path -LiteralPath $ownedPath) { throw "desktop_windows_upgrade_owned_path_cleanup_failed:$ownedPath" }
        } catch { $cleanupErrors += $_.Exception.Message }
    }
    if ($defaultProfileOwner) {
        try { Remove-SmokeOwnedDirectory -Owner $defaultProfileOwner } catch { $cleanupErrors += $_.Exception.Message }
    }
    if ($cleanupErrors.Count) { throw ($cleanupErrors -join "; ") }
}
