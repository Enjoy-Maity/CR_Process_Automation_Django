<#
.SYNOPSIS
Installs the native messaging host "com.example.outlook_draft_helper" for Chrome and Edge.
Per-user install (HKCU) by default: no admin rights required.

.DESCRIPTION
1. Writes a launcher into a neutral state folder (%LOCALAPPDATA%\OutlookBridge by
   default, or -InstallDir): a .bat launcher by default, or compiles a small C#
   .exe launcher with -CompileExe. Tracked files in this folder are NOT modified.
2. Writes the native host manifest JSON into that folder (not the checked-in
   template com.example.outlook_draft_helper.json).
3. Registers the manifest for Chrome and Edge (HKCU, or HKLM with -Machine).

This keeps the native host name com.example.outlook_draft_helper and the pinned
extension ID acciccdpiddkkoehcmdcocajbffjnlec, so it is wire-compatible with the
OutlookNativeBridge-1.1.0 client package. Registering this host overrides any
existing registration for the same name in the selected hive; re-running
OutlookNativeBridge-1.1.0's Install-OutlookBridge.ps1 restores the exe host.

Logs (written by native_host.py at runtime):
  - OUTLOOK_HOST_LOG_PATH : full path of native_host.log (highest priority)
  - OUTLOOK_HOST_LOG_DIR  : directory for native_host.log
  - Default               : %LOCALAPPDATA%\OutlookBridge\native_host.log
  Set them as persistent User/Machine environment variables so the browser
  process inherits them (a $env: assignment in one console is not inherited).

.PARAMETER PythonPath
Python executable to use. Defaults to the first "python" on PATH.
Must have pywin32 installed (checked during install).

.PARAMETER InstallDir
Folder for the generated launcher, host manifest, and default logs.
Default: %LOCALAPPDATA%\OutlookBridge

.PARAMETER UseBat
Use a .bat launcher (default). Chromium launches non-.exe hosts through cmd.exe,
which avoids endpoint security blocking unsigned freshly compiled executables.

.PARAMETER CompileExe
Compile the small C# launcher exe instead of using the .bat launcher.

.PARAMETER Machine
Register the host for all users (HKLM) instead of the current user (HKCU).
Needed when browser policy NativeMessagingUserLevelHosts=0 blocks per-user hosts
("Access to the native messaging host was disabled by the system administrator").
Requires an elevated PowerShell.

.EXAMPLE
.\install.ps1
.EXAMPLE
.\install.ps1 -PythonPath "C:\path\to\.venv\Scripts\python.exe"
.EXAMPLE
.\install.ps1 -Machine
#>
param(
    [string]$PythonPath = "",
    [string]$InstallDir = "",
    [switch]$UseBat,
    [switch]$CompileExe,
    [switch]$Machine
)

$ErrorActionPreference = "Stop"

$HostName = "com.example.outlook_draft_helper"
$ExtensionId = "acciccdpiddkkoehcmdcocajbffjnlec"
$Here = $PSScriptRoot

if ($Machine) {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "Machine-wide install needs an elevated PowerShell (Run as Administrator), or omit -Machine."
    }
}

if (-not $InstallDir) {
    $baseDir = $env:LOCALAPPDATA
    if (-not $baseDir) { $baseDir = Join-Path $HOME "AppData\Local" }
    $InstallDir = Join-Path $baseDir "OutlookBridge"
}
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)

if (-not $PythonPath) {
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command python -ErrorAction SilentlyContinue }
    if (-not $cmd) {
        throw "python.exe not found on PATH. Pass -PythonPath C:\path\to\python.exe (the one with pywin32 installed)."
    }
    $PythonPath = $cmd.Source
}
$PythonPath = [System.IO.Path]::GetFullPath($PythonPath)
if (-not (Test-Path -LiteralPath $PythonPath)) { throw "Python not found at: $PythonPath" }

# Import-only check: verifies pywin32 is installed without starting Outlook.
$pyCheck = Start-Process -FilePath $PythonPath -ArgumentList '-c "import pythoncom,win32com.client"' -Wait -PassThru -WindowStyle Hidden
if ($pyCheck.ExitCode -ne 0) {
    throw "pywin32 is missing in $PythonPath. Install it first: `"$PythonPath`" -m pip install pywin32"
}

$HostScript = Join-Path $Here "native_host.py"
if (-not (Test-Path -LiteralPath $HostScript)) { throw "native_host.py not found in $Here" }

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

# Stop only host processes running this script so the launcher file is replaceable.
Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine.Contains($HostScript) } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# --- 1) Launcher (written to $InstallDir, never over tracked files) ---------
if ($CompileExe -and -not $UseBat) {
    $Launcher = Join-Path $InstallDir "native_host_launcher.exe"
    $cs = @'
using System;
using System.Diagnostics;
using System.IO;
using System.Threading;

public static class NativeHostLauncher
{
    // Explicit blocking pump: read a chunk, write it immediately, flush.
    // Close the destination when the source reaches EOF, otherwise the child
    // (python host) never sees EOF on its stdin and lingers after each job.
    static void Pump(Stream src, Stream dst, bool closeDst)
    {
        var buf = new byte[4096];
        try
        {
            while (true)
            {
                int n = src.Read(buf, 0, buf.Length);
                if (n <= 0) break;
                dst.Write(buf, 0, n);
                dst.Flush();
            }
        }
        catch (IOException) { }
        catch (ObjectDisposedException) { }
        finally
        {
            if (closeDst)
            {
                try { dst.Close(); } catch (Exception) { }
            }
        }
    }

    public static int Main()
    {
        const string Python = @"__PYTHON__";
        const string Script = @"__SCRIPT__";
        var psi = new ProcessStartInfo(Python, "\"" + Script + "\"")
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        using (var child = Process.Start(psi))
        {
            var toChild = new Thread(() => Pump(Console.OpenStandardInput(), child.StandardInput.BaseStream, true));
            var fromChild = new Thread(() => Pump(child.StandardOutput.BaseStream, Console.OpenStandardOutput(), false));
            var fromErr = new Thread(() => Pump(child.StandardError.BaseStream, Console.OpenStandardError(), false));
            toChild.IsBackground = fromChild.IsBackground = fromErr.IsBackground = true;
            toChild.Start();
            fromChild.Start();
            fromErr.Start();
            child.WaitForExit();
            return child.ExitCode;
        }
    }
}
'@
    $cs = $cs.Replace("__PYTHON__", $PythonPath.Replace('"', '""')).Replace("__SCRIPT__", $HostScript.Replace('"', '""'))

    Get-CimInstance Win32_Process -Filter "Name = 'native_host_launcher.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ExecutablePath -eq $Launcher } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 500

    if (Test-Path -LiteralPath $Launcher) { Remove-Item -LiteralPath $Launcher -Force }
    Add-Type -TypeDefinition $cs -OutputAssembly $Launcher -OutputType ConsoleApplication
    Write-Host "Compiled launcher: $Launcher"
} else {
    $Launcher = Join-Path $InstallDir "run_host.bat"
    $bat = "@echo off`r`n`"$PythonPath`" -u `"$HostScript`"`r`n"
    [System.IO.File]::WriteAllText($Launcher, $bat, (New-Object System.Text.ASCIIEncoding))
    Write-Host "Wrote launcher: $Launcher"
}

# --- 2) Manifest (generated copy in $InstallDir; template left untouched) ----
$ManifestPath = Join-Path $InstallDir "$HostName.json"
$manifest = [ordered]@{
    name            = $HostName
    description     = "Outlook Bridge native messaging host for CR Process Automation (Outlook COM)"
    path            = $Launcher
    type            = "stdio"
    allowed_origins = @("chrome-extension://$ExtensionId/")
}
$json = $manifest | ConvertTo-Json -Depth 5
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($ManifestPath, $json, $utf8NoBom)
Write-Host "Wrote manifest: $ManifestPath"

# --- 3) Registry (Chrome + Edge) --------------------------------------------
$hive = if ($Machine) { "HKLM:" } else { "HKCU:" }
$regPaths = @(
    "$hive\Software\Google\Chrome\NativeMessagingHosts\$HostName",
    "$hive\Software\Microsoft\Edge\NativeMessagingHosts\$HostName"
)
foreach ($key in $regPaths) {
    $existing = Get-Item -LiteralPath $key -ErrorAction SilentlyContinue
    if ($existing) {
        $oldTarget = [string]$existing.GetValue("")
        if ($oldTarget -and $oldTarget -ne $ManifestPath) {
            Write-Warning "Overriding existing registration $key (was: $oldTarget). Re-run OutlookNativeBridge-1.1.0's Install-OutlookBridge.ps1 to restore it."
        }
    }
    New-Item -Path $key -Force -Value $ManifestPath | Out-Null
    Write-Host "Registered: $key"
}

$otherHive = if ($Machine) { "HKCU:" } else { "HKLM:" }
foreach ($browserKey in @("Google\Chrome", "Microsoft\Edge")) {
    $otherKey = "${otherHive}\Software\$browserKey\NativeMessagingHosts\$HostName"
    $other = Get-Item -LiteralPath $otherKey -ErrorAction SilentlyContinue
    if ($other) {
        Write-Warning "Also found in ${otherHive}: $otherKey -> $($other.GetValue('')). If the browser launches the wrong host, remove or align this duplicate key."
    }
}

$ExtFolder = Join-Path (Split-Path $Here -Parent) "extension"
Write-Host ""
Write-Host "Done. Load the extension (only ONE copy of this pinned ID per browser profile):" -ForegroundColor Cyan
Write-Host "  Chrome: chrome://extensions -> enable 'Developer mode' -> 'Load unpacked' -> $ExtFolder"
Write-Host "  Edge  : edge://extensions  -> enable 'Developer mode' -> 'Load unpacked' -> $ExtFolder"
Write-Host "Extension ID: $ExtensionId"
Write-Host "Native host:  $HostName -> $ManifestPath"
Write-Host "Logs folder:  $InstallDir (override with OUTLOOK_HOST_LOG_DIR / OUTLOOK_HOST_LOG_PATH)"
