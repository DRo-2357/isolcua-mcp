<#
.SYNOPSIS
Starts Microsoft Edge with anti-occlusion flags for IsolCUA shared-window mode.

.DESCRIPTION
Chromium/Edge pauses page repainting while fully occluded, so shared preview and
Screenshot/Snapshot can hold an old page frame. These flags keep the page painting
while covered by other windows. The default profile is used, so sign-ins, bookmarks
and history stay intact. The flags only take effect when the Edge process is started
with them: close all Edge windows first, then run this script. While this Edge process
stays open, later ShareWindow sessions keep working without another restart.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File scripts\start-sharing-edge.ps1 -RestoreLastSession
#>
param(
    [switch]$RestoreLastSession,
    [string]$Url
)

$ErrorActionPreference = "Stop"

$candidates = @(
    (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe"),
    (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe")
)
$edge = $candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
if (-not $edge) {
    Write-Error "Microsoft Edge was not found."
    exit 1
}

$mains = Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine -notmatch "--type=" -and $_.CommandLine -notmatch "--headless" }
if ($mains) {
    $flagged = $mains | Where-Object { $_.CommandLine -match "CalculateNativeWinOcclusion" }
    if ($flagged -and @($flagged).Count -eq @($mains).Count) {
        Write-Host "Edge is already running with anti-occlusion flags."
        exit 0
    }
    Write-Error "Edge is already running without anti-occlusion flags. Close all Edge windows, then run this script again."
    exit 2
}

$edgeArgs = @(
    "--profile-directory=Default",
    "--disable-features=CalculateNativeWinOcclusion",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling"
)
if ($RestoreLastSession) { $edgeArgs += "--restore-last-session" }
if ($Url) { $edgeArgs += $Url }

Start-Process -FilePath $edge -ArgumentList $edgeArgs
Write-Host "Started Edge with anti-occlusion flags (default profile retained)."
