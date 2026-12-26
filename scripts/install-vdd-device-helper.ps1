#requires -Version 5.1
<#
.SYNOPSIS
    One-time administrator installer for the restricted IsolCUA VDD device helper.

.DESCRIPTION
    Installs scripts\vdd-helper.ps1 into C:\Program Files\IsolCUA\vdd-helper with an
    administrator-only ACL, writes allowed-devices.json for the single MttVDD
    "Virtual Display Driver" PnP instance, and registers the scheduled task
    "IsolCUA VDD Device Helper" (current user, interactive logon, highest privileges).

    After installation IsolCUA talks to the helper over the user-scoped named pipe
    \\.\pipe\wmis-vdd-device-helper without any runtime UAC prompt or self-elevation.
    Run this script once from an elevated PowerShell (Run as Administrator).

.PARAMETER InstanceId
    Optional explicit PnP InstanceId (must still match the Virtual Display Driver identity).

.PARAMETER NoStart
    Register the task and install files but do not start the helper immediately.
#>
[CmdletBinding()]
param(
    [string]$InstanceId = '',
    [switch]$NoStart
)

$ErrorActionPreference = 'Stop'
$TaskName = 'IsolCUA VDD Device Helper'
$PipeName = 'wmis-vdd-device-helper'
$InstallDir = Join-Path $env:ProgramFiles 'IsolCUA\vdd-helper'
$HelperFileName = 'vdd-helper.ps1'
$WhitelistFileName = 'allowed-devices.json'

function Assert-Administrator {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object -TypeName System.Security.Principal.WindowsPrincipal -ArgumentList $identity
    if (-not $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Please run this script from an elevated PowerShell (Run as Administrator).'
    }
}

function Invoke-HelperPipeCommand {
    param(
        [string]$Command,
        [int]$TimeoutMs = 5000
    )
    $client = $null
    try {
        $clientDirection = [System.IO.Pipes.PipeDirection]::InOut
        $clientOptions = [System.IO.Pipes.PipeOptions]::None
        $clientArgs = @('.', $PipeName, $clientDirection, $clientOptions)
        $client = New-Object -TypeName System.IO.Pipes.NamedPipeClientStream -ArgumentList $clientArgs
        $client.Connect($TimeoutMs)
        $utf8NoBom = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList $false
        $utf8Encoding = [System.Text.Encoding]::UTF8
        $writerArgs = @($client, $utf8NoBom, 4096, $true)
        $readerArgs = @($client, $utf8Encoding, $false, 4096, $true)
        $writer = New-Object -TypeName System.IO.StreamWriter -ArgumentList $writerArgs
        $reader = New-Object -TypeName System.IO.StreamReader -ArgumentList $readerArgs
        $line = (@{ version = 1; cmd = $Command } | ConvertTo-Json -Compress) + "`n"
        $writer.Write($line)
        $writer.Flush()
        $response = $reader.ReadLine()
        if (-not $response) {
            return [pscustomobject]@{ ok = $false; error = 'empty_response' }
        }
        return ($response | ConvertFrom-Json)
    } catch {
        return [pscustomobject]@{ ok = $false; error = ('pipe_error: ' + $_.Exception.Message) }
    } finally {
        if ($null -ne $client) {
            try { $client.Dispose() } catch { }
        }
    }
}

function Stop-ExistingHelper {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $task) {
        try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue } catch { }
    }
    $installedHelper = Join-Path $InstallDir $HelperFileName
    try {
        $procs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
            $_.CommandLine -and ($_.CommandLine -like ('*' + $installedHelper + '*'))
        })
        foreach ($proc in $procs) {
            try { Stop-Process -Id ([int]$proc.ProcessId) -Force -ErrorAction SilentlyContinue } catch { }
        }
    } catch { }
    Start-Sleep -Milliseconds 300
}

Assert-Administrator

$sourceHelper = Join-Path $PSScriptRoot $HelperFileName
if (-not (Test-Path -LiteralPath $sourceHelper)) {
    throw ('Helper source not found: ' + $sourceHelper)
}

$candidates = @(Get-PnpDevice -Class Display -PresentOnly -ErrorAction Stop | Where-Object {
    ([string]$_.FriendlyName -eq 'Virtual Display Driver') -and
    ([string]$_.InstanceId).StartsWith('ROOT\DISPLAY\', [System.StringComparison]::OrdinalIgnoreCase)
})
if ($InstanceId) {
    $selected = @($candidates | Where-Object { [string]$_.InstanceId -eq $InstanceId })
    if ($selected.Count -ne 1) {
        throw ('The specified InstanceId does not match a single Display-class Virtual Display Driver: ' + $InstanceId)
    }
} else {
    if ($candidates.Count -eq 0) {
        throw 'Virtual Display Driver PnP device (ROOT\DISPLAY\*) was not found. Install the signed MttVDD driver first or pass -InstanceId.'
    }
    if ($candidates.Count -gt 1) {
        $ids = ($candidates | ForEach-Object { [string]$_.InstanceId }) -join ', '
        throw ('Multiple Virtual Display Driver devices were found (' + $ids + '). Pass -InstanceId to choose one explicitly.')
    }
    $selected = @($candidates[0])
}
$device = $selected[0]
$deviceInstanceId = [string]$device.InstanceId
try {
    $regPath = 'HKLM:\SYSTEM\CurrentControlSet\Enum\' + $deviceInstanceId
    $regProps = Get-ItemProperty -LiteralPath $regPath -ErrorAction Stop
    $hws = @($regProps.HardwareID)
    if ($hws.Count -eq 0) {
        throw 'Virtual Display Driver HardwareID is missing from the device registry key.'
    }
    if (-not ($hws | Where-Object { ([string]$_) -match '^(?i)root\\(mttvdd|display)' })) {
        throw ('Unexpected Virtual Display Driver HardwareID: ' + ($hws -join ', '))
    }
    $cg = [string]$regProps.ClassGUID
    if ($cg -and ($cg.ToLowerInvariant() -ne '{4d36e968-e325-11ce-bfc1-08002be10318}')) {
        throw ('Unexpected device ClassGUID: ' + $cg)
    }
} catch {
    throw
}

Stop-ExistingHelper

New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
$logsDir = Join-Path $InstallDir 'logs'
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
$installedHelper = Join-Path $InstallDir $HelperFileName

# Lock down the install directory: disable inheritance, Administrators/SYSTEM full control,
# Users read+execute only.  Apply the ACL to the directory first (without /T: icacls /T with
# (OI)(CI) flags on files would leave the files with an empty DACL), then explicitly set
# file ACLs without inheritance flags.  The elevated helper must never run code from a
# user-writable path.
$dirGrants = @(
    '*S-1-5-32-544:(OI)(CI)F',
    '*S-1-5-18:(OI)(CI)F',
    '*S-1-5-32-545:(OI)(CI)RX'
)
$fileGrants = @(
    '*S-1-5-32-544:F',
    '*S-1-5-18:F',
    '*S-1-5-32-545:RX'
)
& icacls.exe $InstallDir /inheritance:r /Q | Out-Null
if ($LASTEXITCODE -ne 0) { throw ('Failed to reset ACL inheritance on ' + $InstallDir + ' (icacls exit ' + $LASTEXITCODE + ').') }
& icacls.exe $InstallDir /grant:r @dirGrants /Q | Out-Null
if ($LASTEXITCODE -ne 0) { throw ('Failed to set ACL on ' + $InstallDir + ' (icacls exit ' + $LASTEXITCODE + ').') }
& icacls.exe $logsDir /inheritance:r /grant:r @dirGrants /Q | Out-Null
if ($LASTEXITCODE -ne 0) { throw ('Failed to set ACL on ' + $logsDir + ' (icacls exit ' + $LASTEXITCODE + ').') }

# Repair pre-existing files that may have a broken/empty DACL from an interrupted upgrade:
# an owner (Administrators) may take ownership and reset the DACL to the protected parent's.
foreach ($existingPath in @($installedHelper, (Join-Path $InstallDir $WhitelistFileName))) {
    if (Test-Path -LiteralPath $existingPath) {
        & takeown.exe /F $existingPath /A 2>$null | Out-Null
        & icacls.exe $existingPath /reset /Q 2>$null | Out-Null
    }
}
Copy-Item -LiteralPath $sourceHelper -Destination $installedHelper -Force
$whitelist = @{
    version = 1
    generated_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    devices = @(
        @{
            instance_id = $deviceInstanceId
            friendly = 'Virtual Display Driver'
            hardware_prefix = 'ROOT\DISPLAY\'
        }
    )
}
$utf8NoBom = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList $false
$whitelistPath = Join-Path $InstallDir $WhitelistFileName
[System.IO.File]::WriteAllText($whitelistPath, ($whitelist | ConvertTo-Json -Depth 5), $utf8NoBom)

foreach ($filePath in @($installedHelper, $whitelistPath)) {
    & icacls.exe $filePath /inheritance:r /grant:r @fileGrants /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw ('Failed to set ACL on ' + $filePath + ' (icacls exit ' + $LASTEXITCODE + ').') }
}
try {
    Get-Content -LiteralPath $installedHelper -TotalCount 1 -ErrorAction Stop | Out-Null
    Get-Content -LiteralPath $whitelistPath -Raw -ErrorAction Stop | Out-Null
} catch {
    throw ('Installed helper files are not readable by the current user (ACL check failed): ' + $_.Exception.Message)
}

$taskUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$powershellExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $installedHelper + '"'
$action = New-ScheduledTaskAction -Execute $powershellExe -Argument $arguments
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $taskUser
$principal = New-ScheduledTaskPrincipal -UserId $taskUser -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Restricted IsolCUA VDD PnP device helper (enable/disable Virtual Display Driver only).' -Force | Out-Null

if (-not $NoStart) {
    Start-ScheduledTask -TaskName $TaskName
}

$ping = $null
$status = $null
if (-not $NoStart) {
    $deadline = (Get-Date).AddSeconds(15)
    do {
        Start-Sleep -Milliseconds 300
        $ping = Invoke-HelperPipeCommand -Command 'ping' -TimeoutMs 1500
    } while ((-not $ping.ok) -and ((Get-Date) -lt $deadline))
    if ($ping.ok) {
        $status = Invoke-HelperPipeCommand -Command 'status' -TimeoutMs 5000
    } else {
        $status = [pscustomobject]@{ ok = $false; error = 'helper_not_responded' }
    }
}

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$taskInfo = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
$aclText = (& icacls.exe $InstallDir 2>$null) -join "`n"

$summary = [pscustomobject]@{
    installed = $true
    install_dir = $InstallDir
    helper_script = $installedHelper
    whitelist_path = $whitelistPath
    whitelist = $whitelist
    task_name = $TaskName
    task_registered = ($null -ne $task)
    task_state = if ($null -ne $task) { [string]$task.State } else { '' }
    task_last_result = if ($null -ne $taskInfo) { $taskInfo.LastTaskResult } else { $null }
    pipe = $PipeName
    ping = $ping
    device_status = $status
    acl = $aclText
    hint = 'Run "isolcua-mcp doctor" (and optionally --vdd-attach-probe) to verify device_gate integration.'
}
$summary | ConvertTo-Json -Depth 6

if ($NoStart) { exit 0 }
if ($null -eq $ping -or -not $ping.ok) {
    Write-Error 'Helper task was installed but the named pipe did not respond in time. Check Task Scheduler and the helper log.'
    exit 1
}
exit 0
