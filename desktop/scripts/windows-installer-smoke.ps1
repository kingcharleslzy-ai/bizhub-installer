[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$SetupExe,

    [Parameter(Mandatory = $true)]
    [string]$PackagedDirectory,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedThumbprint,

    [ValidateSet("synthetic-ci", "production")]
    [string]$SigningMode = "synthetic-ci"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

function Assert-AuthenticodeSignature {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [string]$Expected
    )

    $resolved = (Resolve-Path -LiteralPath $Path).Path
    $signature = Get-AuthenticodeSignature -LiteralPath $resolved
    if ($signature.Status -ne [System.Management.Automation.SignatureStatus]::Valid) {
        throw "desktop_windows_signature_invalid:${resolved}:$($signature.Status)"
    }
    $actualThumbprint = $signature.SignerCertificate.Thumbprint.Replace(" ", "").ToUpperInvariant()
    $wantedThumbprint = $Expected.Replace(" ", "").ToUpperInvariant()
    if ($actualThumbprint -ne $wantedThumbprint) {
        throw "desktop_windows_signer_mismatch:$resolved"
    }
    return [ordered]@{
        path = $resolved
        status = $signature.Status.ToString()
        subject = $signature.SignerCertificate.Subject
        thumbprint = $actualThumbprint
    }
}

function Wait-PathState {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [bool]$Present,

        [int]$TimeoutSeconds = 30
    )

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ((Test-Path -LiteralPath $Path) -eq $Present) {
            return
        }
        Start-Sleep -Milliseconds 500
    }
    throw "desktop_windows_path_state_timeout:${Path}:$Present"
}

$setupPath = (Resolve-Path -LiteralPath $SetupExe).Path
$packagedRoot = (Resolve-Path -LiteralPath $PackagedDirectory).Path
$packagedExecutable = Join-Path $packagedRoot "BizHub Desktop.exe"
$packagedResources = Join-Path $packagedRoot "resources"
$installRoot = Join-Path $env:LOCALAPPDATA "bizhub_desktop"
$defaultUserData = Join-Path $env:APPDATA "BizHub Desktop"
$syntheticUserData = Join-Path $env:RUNNER_TEMP "bizhub-d3-installed-user-data"

if (Test-Path -LiteralPath $installRoot) {
    throw "desktop_windows_install_root_contaminated:$installRoot"
}
if (Test-Path -LiteralPath $defaultUserData) {
    throw "desktop_windows_default_user_data_contaminated:$defaultUserData"
}
if (Test-Path -LiteralPath $syntheticUserData) {
    throw "desktop_windows_synthetic_data_contaminated:$syntheticUserData"
}

$setupSignature = Assert-AuthenticodeSignature -Path $setupPath -Expected $ExpectedThumbprint
$packagedSignature = Assert-AuthenticodeSignature -Path $packagedExecutable -Expected $ExpectedThumbprint

. "$PSScriptRoot/windows-smoke-owned-directory.ps1"
$defaultProfileOwner = $null
$ownsInstallation = $false
try {
$defaultProfileOwner = New-SmokeOwnedDirectory -Path $defaultUserData
$ownsInstallation = $true
$setupProcess = Start-Process -FilePath $setupPath -ArgumentList "--silent" -PassThru -Wait
if ($setupProcess.ExitCode -ne 0) {
    throw "desktop_windows_installer_failed:$($setupProcess.ExitCode)"
}
Wait-PathState -Path $installRoot -Present $true

$installedExecutable = Get-ChildItem -LiteralPath $installRoot -Directory -Filter "app-*" |
    Sort-Object Name -Descending |
    ForEach-Object { Join-Path $_.FullName "BizHub Desktop.exe" } |
    Where-Object { Test-Path -LiteralPath $_ } |
    Select-Object -First 1
if (-not $installedExecutable) {
    throw "desktop_windows_installed_executable_missing"
}

Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -and $_.ExecutablePath.StartsWith("$installRoot\", [System.StringComparison]::OrdinalIgnoreCase)
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

$unexpectedLocalInstance = Join-Path $defaultUserData "local-instance"
if (Test-Path -LiteralPath $unexpectedLocalInstance) {
    throw "desktop_windows_install_created_local_instance:$unexpectedLocalInstance"
}

$installedSignature = Assert-AuthenticodeSignature -Path $installedExecutable -Expected $ExpectedThumbprint
$installedResources = Join-Path (Split-Path -Parent $installedExecutable) "resources"
foreach ($rootToCheck in @($packagedResources, $installedResources)) {
    foreach ($legacyName in @("bizhub-runtime", "generic-runtime-trust.json")) {
        if (Test-Path -LiteralPath (Join-Path $rootToCheck $legacyName)) {
            throw "desktop_windows_legacy_runtime_present:$rootToCheck\$legacyName"
        }
    }
}

New-Item -ItemType Directory -Path $syntheticUserData -Force | Out-Null
$preferencesMarker = Join-Path $syntheticUserData "preferences.v1.json"
Set-Content -LiteralPath $preferencesMarker -Value '{"schema_version":"bizhub.desktop-preferences.v1"}' -NoNewline -Encoding utf8

$updateExecutable = Join-Path $installRoot "Update.exe"
$uninstallProcess = Start-Process -FilePath $updateExecutable -ArgumentList "--uninstall", "--silent" -PassThru -Wait
if ($uninstallProcess.ExitCode -ne 0) {
    throw "desktop_windows_uninstall_failed:$($uninstallProcess.ExitCode)"
}
Wait-PathState -Path $installedExecutable -Present $false
if (-not (Test-Path -LiteralPath $preferencesMarker -PathType Leaf)) {
    throw "desktop_windows_uninstall_removed_user_data"
}

$result = [ordered]@{
    status = "ok"
    signing_mode = $SigningMode
    setup_signature = $setupSignature
    packaged_signature = $packagedSignature
    installed_signature = $installedSignature
    legacy_runtime_absent = $true
    install_root_removed = -not (Test-Path -LiteralPath $installedExecutable)
    install_created_database = $false
    uninstall_preserved_user_data = $true
}
$result | ConvertTo-Json -Depth 5 -Compress

} finally {
    if ($ownsInstallation) {
        $cleanupErrors = @()
        try {
            Get-CimInstance Win32_Process | Where-Object {
                $_.ExecutablePath -and $_.ExecutablePath.StartsWith("$installRoot\", [System.StringComparison]::OrdinalIgnoreCase)
            } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
            $updateExecutable = Join-Path $installRoot "Update.exe"
            if ((Test-Path -LiteralPath $updateExecutable) -and -not (Test-Path -LiteralPath (Join-Path $installRoot ".dead"))) {
                $cleanupUninstall = Start-Process -FilePath $updateExecutable -ArgumentList "--uninstall", "--silent" -PassThru -Wait
                if ($cleanupUninstall.ExitCode -ne 0) { throw "desktop_windows_cleanup_uninstall_failed:$($cleanupUninstall.ExitCode)" }
            }
        } catch {
            $cleanupErrors += $_.Exception.Message
        }
        foreach ($ownedPath in @($installRoot, $syntheticUserData)) {
            try {
                if (Test-Path -LiteralPath $ownedPath) { Remove-Item -LiteralPath $ownedPath -Recurse -Force }
                if (Test-Path -LiteralPath $ownedPath) { throw "desktop_windows_owned_path_cleanup_failed:$ownedPath" }
            } catch {
                $cleanupErrors += $_.Exception.Message
            }
        }
        if ($defaultProfileOwner) {
            try { Remove-SmokeOwnedDirectory -Owner $defaultProfileOwner } catch { $cleanupErrors += $_.Exception.Message }
        }
        if ($cleanupErrors.Count) { throw ($cleanupErrors -join "; ") }
    }
}
