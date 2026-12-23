<#
.SYNOPSIS
Removes the native messaging host "com.example.outlook_draft_helper" registration
created by install.ps1 for Chrome and Edge.

.DESCRIPTION
Only removes a registry key if it points at this InstallDir's generated manifest
(or this checkout's template path from older manual installs), so restoring
OutlookNativeBridge-1.1.0's registration afterwards is never undone by mistake.
Deletes generated launcher/manifest files in $InstallDir unless -KeepFiles is
given. Never deletes the checked-in template files in this source folder, never
touches OutlookHelper.exe or its HKCU Run startup entry, and leaves log files.

.PARAMETER InstallDir
Folder passed to install.ps1 (default: %LOCALAPPDATA%\OutlookBridge).

.PARAMETER Machine
Remove HKLM registrations instead of HKCU (requires elevated PowerShell).

.PARAMETER KeepFiles
Keep generated launcher/manifest files in $InstallDir.

.EXAMPLE
.\uninstall.ps1
#>
param(
    [string]$InstallDir = "",
    [switch]$Machine,
    [switch]$KeepFiles
)

$ErrorActionPreference = "Stop"

$HostName = "com.example.outlook_draft_helper"
$Here = $PSScriptRoot

if (-not $InstallDir) {
    $baseDir = $env:LOCALAPPDATA
    if (-not $baseDir) { $baseDir = Join-Path $HOME "AppData\Local" }
    $InstallDir = Join-Path $baseDir "OutlookBridge"
}
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)
$ExpectedManifest = [System.IO.Path]::GetFullPath((Join-Path $InstallDir "$HostName.json"))
$LegacyTemplate = [System.IO.Path]::GetFullPath((Join-Path $Here "$HostName.json"))

$hive = if ($Machine) { "HKLM:" } else { "HKCU:" }
foreach ($key in @(
    "$hive\Software\Google\Chrome\NativeMessagingHosts\$HostName",
    "$hive\Software\Microsoft\Edge\NativeMessagingHosts\$HostName"
)) {
    $item = Get-Item -LiteralPath $key -ErrorAction SilentlyContinue
    if (-not $item) { continue }
    $target = [string]$item.GetValue("")
    if (-not $target -or $target -eq $ExpectedManifest -or $target -eq $LegacyTemplate) {
        Remove-Item -LiteralPath $key -Recurse -Force
        Write-Host "Removed: $key"
    } else {
        Write-Host "Left untouched (points to another install): $key -> $target"
    }
}

if (-not $KeepFiles -and (Test-Path -LiteralPath $InstallDir)) {
    foreach ($file in @("$HostName.json", "native_host_launcher.exe", "run_host.bat")) {
        $path = Join-Path $InstallDir $file
        if (Test-Path -LiteralPath $path) {
            Remove-Item -LiteralPath $path -Force
            Write-Host "Deleted: $path"
        }
    }
}

Write-Host "Done. Log files (if any) remain in $InstallDir. Remove the extension in chrome://extensions or edge://extensions if no longer needed."
