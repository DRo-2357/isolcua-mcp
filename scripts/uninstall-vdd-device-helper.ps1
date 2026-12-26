#requires -Version 5.1
<#
.SYNOPSIS
    Status check and uninstaller for the restricted IsolCUA VDD device helper.

.DESCRIPTION
    -Status (no admin required): print scheduled task state, whitelist and helper pipe
    ping/status.
    Default uninstall (elevated PowerShell): restore the whitelisted VDD PnP device to
    Enabled (unless -KeepDisabled), stop/remove the scheduled task and helper process,
    then delete C:\Program Files\IsolCUA\vdd-helper (including logs).

.PARAMETER Status
    Only report installation/helper state; do not change anything.

.PARAMETER KeepDisabled
    Do not re-enable the VDD device before uninstalling (default: restore Enabled).
#>
[CmdletBinding()]
param(
    [switch]$Status,
    [switch]$KeepDisabled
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
        throw 'Please run this uninstall action from an elevated PowerShell (Run as Administrator); use -Status for a read-only check.'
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

function Read-WhitelistInstanceId {
    $path = Join-Path $InstallDir $WhitelistFileName
    if (-not (Test-Path -LiteralPath $path)) { return '' }
    try {
        $raw = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
        $items = @($raw.devices)
        if ($items.Count -ge 1) { return [string]$items[0].instance_id }
    } catch { }
    return ''
}

function Get-DeviceSnapshot {
    param([string]$TargetInstanceId)
    $dev = Get-PnpDevice -Class Display -ErrorAction SilentlyContinue | Where-Object { [string]$_.InstanceId -eq $TargetInstanceId } | Select-Object -First 1
    if ($null -eq $dev) {
        return [pscustomobject]@{ found = $false; instance_id = $TargetInstanceId }
    }
    $problem = 0
    try { $problem = [int]$dev.Problem } catch { $problem = 0 }
    return [pscustomobject]@{
        found = $true
        instance_id = [string]$dev.InstanceId
        friendly = [string]$dev.FriendlyName
        status = [string]$dev.Status
        problem = $problem
        disabled = ($problem -eq 22)
    }
}

function Get-HelperProcesses {
    $installedHelper = Join-Path $InstallDir $HelperFileName
    try {
        return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
            $_.CommandLine -and ($_.CommandLine -like ('*' + $installedHelper + '*'))
        })
    } catch {
        return @()
    }
}

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$taskInfo = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
$helperExists = Test-Path -LiteralPath (Join-Path $InstallDir $HelperFileName)
$instanceId = Read-WhitelistInstanceId
$ping = Invoke-HelperPipeCommand -Command 'ping' -TimeoutMs 1500
$pipeStatus = $null
if ($ping.ok) {
    $pipeStatus = Invoke-HelperPipeCommand -Command 'status' -TimeoutMs 5000
}

if ($Status) {
    $report = [pscustomobject]@{
        installed = ($helperExists -or ($null -ne $task))
        install_dir = $InstallDir
        helper_exists = $helperExists
        whitelist_instance_id = $instanceId
        task_name = $TaskName
        task_registered = ($null -ne $task)
        task_state = if ($null -ne $task) { [string]$task.State } else { '' }
        task_last_result = if ($null -ne $taskInfo) { $taskInfo.LastTaskResult } else { $null }
        helper_process_count = (Get-HelperProcesses).Count
        pipe = $PipeName
        ping = $ping
        device_status = $pipeStatus
        device = if ($instanceId) { Get-DeviceSnapshot -TargetInstanceId $instanceId } else { $null }
    }
    $report | ConvertTo-Json -Depth 6
    exit 0
}

Assert-Administrator

$restoreResult = $null
if (-not $KeepDisabled -and $instanceId) {
    # Prefer the helper (it owns the whitelisted device and runs elevated); fall back to a
    # direct Enable-PnpDevice after re-checking the device identity in this elevated session.
    if ($ping.ok) {
        $restoreResult = Invoke-HelperPipeCommand -Command 'enable' -TimeoutMs 15000
    }
    if ($null -eq $restoreResult -or -not $restoreResult.ok) {
        $dev = Get-PnpDevice -InstanceId $instanceId -ErrorAction SilentlyContinue | Select-Object -First 1
        $identityOk = ($null -ne $dev) -and ([string]$dev.Class -eq 'Display') -and ([string]$dev.FriendlyName -eq 'Virtual Display Driver') -and ([string]$dev.InstanceId).StartsWith('ROOT\DISPLAY\', [System.StringComparison]::OrdinalIgnoreCase)
        if ($identityOk) {
            try {
                Enable-PnpDevice -InstanceId $instanceId -Confirm:$false -ErrorAction Stop | Out-Null
                $restoreResult = [pscustomobject]@{ ok = $true; instance_id = $instanceId; method = 'direct_enable_pnp_device' }
            } catch {
                $restoreResult = [pscustomobject]@{ ok = $false; instance_id = $instanceId; error = $_.Exception.Message }
            }
        } else {
            $restoreResult = [pscustomobject]@{ ok = $false; instance_id = $instanceId; error = 'device_identity_check_failed' }
        }
    }
}

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -ne $task) {
    try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue } catch { }
}
Start-Sleep -Milliseconds 300
foreach ($proc in (Get-HelperProcesses)) {
    try { Stop-Process -Id ([int]$proc.ProcessId) -Force -ErrorAction SilentlyContinue } catch { }
}
Start-Sleep -Milliseconds 200

if ($null -ne $task) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
}
if (Test-Path -LiteralPath $InstallDir) {
    Remove-Item -LiteralPath $InstallDir -Recurse -Force -ErrorAction Stop
}

$after = [pscustomobject]@{
    uninstalled = (-not (Test-Path -LiteralPath $InstallDir)) -and ($null -eq (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue))
    install_dir = $InstallDir
    install_dir_exists = (Test-Path -LiteralPath $InstallDir)
    task_registered = ($null -ne (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue))
    helper_processes = (Get-HelperProcesses).Count
    restore_enabled = $restoreResult
    kept_disabled = [bool]$KeepDisabled
}
$after | ConvertTo-Json -Depth 6
if (-not $after.uninstalled) { exit 1 }
exit 0
