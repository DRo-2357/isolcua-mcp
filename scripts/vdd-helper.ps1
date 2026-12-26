#requires -Version 5.1
<#
.SYNOPSIS
    Restricted IsolCUA VDD PnP device helper (Windows PowerShell 5.1).

.DESCRIPTION
    Runs elevated from a Scheduled Task in the protected install directory
    (default: C:\Program Files\IsolCUA\vdd-helper) and serves a single-purpose
    local named pipe (\\.\pipe\wmis-vdd-device-helper).

    Commands are a fixed whitelist: ping, status, enable, disable.  The helper can
    only enable/disable the single "Virtual Display Driver" PnP instance listed in
    its administrator-only allowed-devices.json, after re-verifying that the
    device is a Display-class "Virtual Display Driver" rooted at ROOT\DISPLAY\.
    There is no arbitrary PowerShell, path or command parameter.

    Protocol: one UTF-8 JSON line in, one UTF-8 JSON line out.
      Request:  {"version":1,"cmd":"ping|status|enable|disable"}
      Response: {"ok":true,"version":1,"instance_id":"...","status":"OK|Error|Unknown",
                 "problem":0,"disabled":false,"child_monitor_present":true,
                 "changed":false,"error":""}

    The named pipe DACL allows only the current user (read/write) plus
    SYSTEM/Administrators (full control); each client is verified with
    GetNamedPipeClientProcessId + process token SID (same user only).
#>
[CmdletBinding()]
param(
    [string]$PipeName = 'wmis-vdd-device-helper',
    [string]$AllowedDevicesPath = '',
    [string]$LogDir = '',
    [int]$EnableWaitSeconds = 8,
    [int]$DisableWaitSeconds = 6
)

# Resolve defaults in the script body: Windows PowerShell 5.1 can leave $PSScriptRoot
# empty inside param() default expressions when the script is launched with -File.
if (-not $AllowedDevicesPath) {
    $AllowedDevicesPath = Join-Path $PSScriptRoot 'allowed-devices.json'
}
if (-not $LogDir) {
    $LogDir = Join-Path $PSScriptRoot 'logs'
}

$ErrorActionPreference = 'Stop'
$HelperVersion = 1
$MaxRequestChars = 4096

Add-Type -AssemblyName System.Core
Add-Type -AssemblyName System.Security

if (-not ('WmisVddNative' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using Microsoft.Win32;

public static class WmisVddNative
{
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool GetNamedPipeClientProcessId(IntPtr hPipe, out uint clientProcessId);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr OpenProcess(uint desiredAccess, bool inheritHandle, uint processId);

    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern bool OpenProcessToken(IntPtr processHandle, uint desiredAccess, out IntPtr tokenHandle);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool CloseHandle(IntPtr handle);

    [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)]
    private static extern int CM_Locate_DevNodeW(out uint pdnDevInst, string pDeviceID, uint ulFlags);

    [DllImport("cfgmgr32.dll")]
    private static extern int CM_Get_DevNode_Status(out uint pulStatus, out uint pulProblemNumber, uint dnDevInst, uint ulFlags);

    [DllImport("cfgmgr32.dll")]
    private static extern int CM_Disable_DevNode(uint dnDevInst, uint ulFlags);

    [DllImport("cfgmgr32.dll")]
    private static extern int CM_Enable_DevNode(uint dnDevInst, uint ulFlags);

    [DllImport("cfgmgr32.dll")]
    private static extern int CM_Reenumerate_DevNode(uint dnDevInst, uint ulFlags);

    private const uint DN_STARTED = 0x00000008;

    public static string QueryDevice(string instanceId, out uint status, out uint problem, out bool started, out bool disabled)
    {
        status = 0;
        problem = 0;
        started = false;
        disabled = false;
        uint devInst;
        int cr = CM_Locate_DevNodeW(out devInst, instanceId, 0);
        if (cr != 0) { return "locate_failed_" + cr; }
        cr = CM_Get_DevNode_Status(out status, out problem, devInst, 0);
        if (cr != 0) { return "status_failed_" + cr; }
        started = (status & DN_STARTED) != 0;
        disabled = problem == 22;
        return "ok";
    }

    public static int EnableDevice(string instanceId, out uint status, out uint problem, out bool started, out bool disabled)
    {
        status = 0; problem = 0; started = false; disabled = false;
        uint devInst;
        int cr = CM_Locate_DevNodeW(out devInst, instanceId, 0);
        if (cr != 0) { return cr; }
        cr = CM_Enable_DevNode(devInst, 0);
        if (cr == 0) {
            try { CM_Reenumerate_DevNode(devInst, 0); } catch { }
            CM_Get_DevNode_Status(out status, out problem, devInst, 0);
            started = (status & DN_STARTED) != 0;
            disabled = problem == 22;
        }
        return cr;
    }

    public static int DisableDevice(string instanceId, out uint status, out uint problem, out bool started, out bool disabled)
    {
        status = 0; problem = 0; started = false; disabled = false;
        uint devInst;
        int cr = CM_Locate_DevNodeW(out devInst, instanceId, 0);
        if (cr != 0) { return cr; }
        cr = CM_Disable_DevNode(devInst, 0);
        if (cr == 0) {
            CM_Get_DevNode_Status(out status, out problem, devInst, 0);
            started = (status & DN_STARTED) != 0;
            disabled = problem == 22;
        }
        return cr;
    }

    public static bool ReadIdentity(string instanceId, out string friendly, out string classGuid, out string hardwareIds)
    {
        friendly = "";
        classGuid = "";
        hardwareIds = "";
        try
        {
            using (RegistryKey key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Enum\" + instanceId, false))
            {
                if (key == null) { return false; }
                object fv = key.GetValue("FriendlyName");
                if (fv != null) { friendly = Convert.ToString(fv); }
                object dv = key.GetValue("DeviceDesc");
                if (dv != null)
                {
                    string desc = Convert.ToString(dv);
                    if (friendly.Length == 0)
                    {
                        int idx = desc.LastIndexOf(';');
                        friendly = idx >= 0 ? desc.Substring(idx + 1) : desc;
                    }
                }
                object cg = key.GetValue("ClassGUID");
                if (cg != null) { classGuid = Convert.ToString(cg); }
                object hv = key.GetValue("HardwareID");
                if (hv != null)
                {
                    string[] arr = hv as string[];
                    if (arr != null) { hardwareIds = String.Join("|", arr); }
                    else { hardwareIds = Convert.ToString(hv); }
                }
                return true;
            }
        }
        catch { return false; }
    }

    public static bool HasStartedMttMonitor()
    {
        try
        {
            using (RegistryKey baseKey = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Enum\DISPLAY", false))
            {
                if (baseKey == null) { return false; }
                foreach (string vendor in baseKey.GetSubKeyNames())
                {
                    if (!vendor.StartsWith("MTT", StringComparison.OrdinalIgnoreCase)) { continue; }
                    using (RegistryKey vendorKey = baseKey.OpenSubKey(vendor, false))
                    {
                        if (vendorKey == null) { continue; }
                        foreach (string inst in vendorKey.GetSubKeyNames())
                        {
                            string id = "DISPLAY\\" + vendor + "\\" + inst;
                            uint st, prob;
                            bool started, disabled;
                            if (QueryDevice(id, out st, out prob, out started, out disabled) == "ok" && started && prob == 0)
                            {
                                return true;
                            }
                        }
                    }
                }
            }
        }
        catch { }
        return false;
    }
}
'@
}

$script:CurrentUserSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$script:CurrentUserName = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

function Write-HelperLog {
    param([string]$Message)
    try {
        if (-not (Test-Path -LiteralPath $LogDir)) {
            New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
        }
        $logFile = Join-Path $LogDir 'helper.log'
        try {
            $info = Get-Item -LiteralPath $logFile -ErrorAction SilentlyContinue
            if ($info -and $info.Length -gt 1048576) {
                $old = Join-Path $LogDir 'helper.log.1'
                if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue }
                Move-Item -LiteralPath $logFile -Destination $old -Force -ErrorAction SilentlyContinue
            }
        } catch { }
        $line = ('{0} pid={1} {2}' -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss.fff'), $PID, $Message)
        Add-Content -LiteralPath $logFile -Value $line -Encoding UTF8
    } catch { }
}

function Write-Response {
    param(
        [System.IO.StreamWriter]$Writer,
        [hashtable]$Payload
    )
    $script:LastOk = [string]$Payload['ok']
    $script:LastChanged = [string]$Payload['changed']
    $script:LastError = [string]$Payload['error']
    $json = $Payload | ConvertTo-Json -Compress -Depth 5
    $Writer.Write($json + "`n")
    $Writer.Flush()
}

function Get-ChildMonitorPresent {
    try {
        return [bool][WmisVddNative]::HasStartedMttMonitor()
    } catch {
        return $false
    }
}

function Get-Whitelist {
    if (-not (Test-Path -LiteralPath $AllowedDevicesPath)) {
        throw 'whitelist_missing'
    }
    $raw = Get-Content -LiteralPath $AllowedDevicesPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($null -eq $raw -or $null -eq $raw.devices) {
        throw 'whitelist_invalid'
    }
    $items = @($raw.devices)
    if ($items.Count -ne 1) {
        throw 'whitelist_invalid'
    }
    $item = $items[0]
    $instanceId = [string]$item.instance_id
    if (-not $instanceId -or -not $instanceId.StartsWith('ROOT\DISPLAY\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw 'whitelist_invalid'
    }
    return @{
        instance_id = $instanceId
        friendly = [string]$item.friendly
        hardware_prefix = 'ROOT\DISPLAY\'
    }
}

function Test-DeviceIdentity {
    param([hashtable]$Whitelist)
    $instanceId = [string]$Whitelist.instance_id
    if (-not $instanceId.StartsWith('ROOT\DISPLAY\', [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
    $friendly = ''
    $classGuid = ''
    $hardwareIds = ''
    $readOk = [WmisVddNative]::ReadIdentity($instanceId, [ref]$friendly, [ref]$classGuid, [ref]$hardwareIds)
    if (-not $readOk) { return $false }
    if ($friendly -ne 'Virtual Display Driver') { return $false }
    # Display adapters class GUID corresponds to PnP Class = 'Display'.
    if ($classGuid.ToLowerInvariant() -ne '{4d36e968-e325-11ce-bfc1-08002be10318}') { return $false }
    $hw = ([string]$hardwareIds).ToLowerInvariant()
    if (-not ($hw.Contains('root\mttvdd') -or $hw.StartsWith('root\display') -or $hw.Contains('|root\display'))) { return $false }
    return $true
}

function Get-DeviceState {
    param([hashtable]$Whitelist)
    $statusFlags = [uint32]0
    $problem = [uint32]0
    $started = $false
    $isDisabled = $false
    $query = [WmisVddNative]::QueryDevice($Whitelist.instance_id, [ref]$statusFlags, [ref]$problem, [ref]$started, [ref]$isDisabled)
    if ($query -ne 'ok') {
        return @{ ok = $false; error = 'device_not_found'; detail = $query; devices_found = 0 }
    }
    $friendly = ''
    $classGuid = ''
    $hardwareIds = ''
    [void][WmisVddNative]::ReadIdentity($Whitelist.instance_id, [ref]$friendly, [ref]$classGuid, [ref]$hardwareIds)
    $identityOk = Test-DeviceIdentity -Whitelist $Whitelist
    if ($isDisabled) {
        $statusText = 'Error'
    } elseif ($started -and ($problem -eq 0)) {
        $statusText = 'OK'
    } else {
        $statusText = 'Unknown'
    }
    $child = $false
    if (-not $isDisabled) {
        $child = Get-ChildMonitorPresent
    }
    return @{
        ok = $true
        identity_ok = [bool]$identityOk
        instance_id = [string]$Whitelist.instance_id
        friendly = [string]$friendly
        status = $statusText
        problem = [int]$problem
        disabled = [bool]$isDisabled
        child_monitor_present = [bool]$child
        devices_found = 1
        error = ''
    }
}

function Invoke-DeviceStateChange {
    param(
        [hashtable]$Whitelist,
        [string]$Command,
        [int]$WaitSeconds
    )
    $state = Get-DeviceState -Whitelist $Whitelist
    if (-not $state.ok) {
        return @{
            ok = $false
            version = $HelperVersion
            error = [string]$state.error
            devices_found = $state.devices_found
            changed = $false
        }
    }
    if (-not $state.identity_ok) {
        return @{
            ok = $false
            version = $HelperVersion
            instance_id = [string]$state.instance_id
            error = 'device_identity_mismatch'
            changed = $false
        }
    }
    $already = ($Command -eq 'enable' -and (-not $state.disabled) -and $state.status -eq 'OK') -or
               ($Command -eq 'disable' -and $state.disabled)
    if ($already) {
        $state['changed'] = $false
        $state['version'] = $HelperVersion
        return $state
    }
    $changed = $false
    try {
        if ($Command -eq 'enable') {
            $st = [uint32]0
            $pr = [uint32]0
            $started = $false
            $disabledFlag = $false
            $cr = [WmisVddNative]::EnableDevice($Whitelist.instance_id, [ref]$st, [ref]$pr, [ref]$started, [ref]$disabledFlag)
            if ($cr -ne 0) {
                $state['ok'] = $false
                $state['version'] = $HelperVersion
                $state['changed'] = $false
                $state['error'] = ('enable_failed_cr_' + $cr)
                return $state
            }
            $changed = $true
            $deadline = (Get-Date).AddSeconds($WaitSeconds)
            do {
                Start-Sleep -Milliseconds 150
                $state = Get-DeviceState -Whitelist $Whitelist
                if ($state.ok -and (-not $state.disabled) -and $state.status -eq 'OK') { break }
            } while ((Get-Date) -lt $deadline)
            $state['changed'] = $changed
            $state['version'] = $HelperVersion
            if (-not ($state.ok -and (-not $state.disabled) -and $state.status -eq 'OK')) {
                $state['ok'] = $false
                $state['error'] = 'enable_verify_failed'
            }
            return $state
        }
        if ($Command -eq 'disable') {
            $st = [uint32]0
            $pr = [uint32]0
            $started = $false
            $disabledFlag = $false
            $cr = [WmisVddNative]::DisableDevice($Whitelist.instance_id, [ref]$st, [ref]$pr, [ref]$started, [ref]$disabledFlag)
            if ($cr -ne 0) {
                $state['ok'] = $false
                $state['version'] = $HelperVersion
                $state['changed'] = $false
                $state['error'] = ('disable_failed_cr_' + $cr)
                return $state
            }
            $changed = $true
            $deadline = (Get-Date).AddSeconds($WaitSeconds)
            do {
                Start-Sleep -Milliseconds 150
                $state = Get-DeviceState -Whitelist $Whitelist
                if ($state.ok -and $state.disabled) { break }
            } while ((Get-Date) -lt $deadline)
            $state['changed'] = $changed
            $state['version'] = $HelperVersion
            if (-not ($state.ok -and $state.disabled)) {
                $state['ok'] = $false
                $state['error'] = 'disable_verify_failed'
            }
            return $state
        }
        return @{ ok = $false; version = $HelperVersion; error = 'unsupported_command'; changed = $false }
    } catch {
        $state['ok'] = $false
        $state['version'] = $HelperVersion
        $state['changed'] = $changed
        $state['error'] = ('pnp_operation_failed: ' + $_.Exception.Message)
        return $state
    }
}

function Confirm-PipeClient {
    param([System.IO.Pipes.NamedPipeServerStream]$Pipe)
    try {
        $clientPid = [uint32]0
        $handle = $Pipe.SafePipeHandle.DangerousGetHandle()
        if (-not [WmisVddNative]::GetNamedPipeClientProcessId($handle, [ref]$clientPid)) {
            return @{ ok = $false; pid = 0; error = 'client_pid_unavailable' }
        }
        if ($clientPid -eq 0) {
            return @{ ok = $false; pid = 0; error = 'remote_or_unknown_client' }
        }
        $processHandle = [WmisVddNative]::OpenProcess(0x1000, $false, [uint32]$clientPid)
        if ($processHandle -eq [IntPtr]::Zero) {
            return @{ ok = $false; pid = [int]$clientPid; error = 'client_process_unavailable' }
        }
        $tokenHandle = [IntPtr]::Zero
        try {
            if (-not [WmisVddNative]::OpenProcessToken($processHandle, 0x0008, [ref]$tokenHandle)) {
                return @{ ok = $false; pid = [int]$clientPid; error = 'client_token_unavailable' }
            }
            $identity = New-Object -TypeName System.Security.Principal.WindowsIdentity -ArgumentList $tokenHandle
            $sid = $identity.User.Value
            if ($sid -ne $script:CurrentUserSid.Value) {
                return @{ ok = $false; pid = [int]$clientPid; error = 'client_user_mismatch' }
            }
            return @{ ok = $true; pid = [int]$clientPid; error = '' }
        } finally {
            if ($tokenHandle -ne [IntPtr]::Zero) { [void][WmisVddNative]::CloseHandle($tokenHandle) }
            [void][WmisVddNative]::CloseHandle($processHandle)
        }
    } catch {
        return @{ ok = $false; pid = 0; error = 'client_check_failed' }
    }
}

function New-HelperPipeSecurity {
    $security = New-Object -TypeName System.IO.Pipes.PipeSecurity
    $security.SetAccessRuleProtection($true, $false)
    $rightsFull = [System.IO.Pipes.PipeAccessRights]::FullControl
    $rightsReadWrite = [System.IO.Pipes.PipeAccessRights]::ReadWrite
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    $userRule = New-Object -TypeName System.IO.Pipes.PipeAccessRule -ArgumentList $script:CurrentUserSid, $rightsReadWrite, $allow
    $security.AddAccessRule($userRule)
    $systemSid = New-Object -TypeName System.Security.Principal.SecurityIdentifier -ArgumentList 'S-1-5-18'
    $adminSid = New-Object -TypeName System.Security.Principal.SecurityIdentifier -ArgumentList 'S-1-5-32-544'
    $systemRule = New-Object -TypeName System.IO.Pipes.PipeAccessRule -ArgumentList $systemSid, $rightsFull, $allow
    $adminRule = New-Object -TypeName System.IO.Pipes.PipeAccessRule -ArgumentList $adminSid, $rightsFull, $allow
    $security.AddAccessRule($systemRule)
    $security.AddAccessRule($adminRule)
    return $security
}

function New-HelperPipeServer {
    $security = New-HelperPipeSecurity
    $direction = [System.IO.Pipes.PipeDirection]::InOut
    $mode = [System.IO.Pipes.PipeTransmissionMode]::Byte
    $options = [System.IO.Pipes.PipeOptions]::None
    $pipe = New-Object -TypeName System.IO.Pipes.NamedPipeServerStream -ArgumentList @(
        $PipeName,
        $direction,
        1,
        $mode,
        $options,
        4096,
        4096,
        $security
    )
    return $pipe
}

function Handle-Request {
    param(
        [System.IO.StreamReader]$Reader,
        [System.IO.StreamWriter]$Writer,
        [hashtable]$Whitelist
    )
    $line = $Reader.ReadLine()
    if ($null -eq $line -or $line.Trim().Length -eq 0) {
        return
    }
    if ($line.Length -gt $MaxRequestChars) {
        Write-Response -Writer $Writer -Payload @{ ok = $false; version = $HelperVersion; error = 'request_too_large'; changed = $false }
        return
    }
    $request = $null
    try {
        $request = $line | ConvertFrom-Json
    } catch {
        Write-Response -Writer $Writer -Payload @{ ok = $false; version = $HelperVersion; error = 'invalid_json'; changed = $false }
        return
    }
    if ($null -eq $request -or $null -eq $request.cmd) {
        Write-Response -Writer $Writer -Payload @{ ok = $false; version = $HelperVersion; error = 'invalid_request'; changed = $false }
        return
    }
    $version = 0
    try { $version = [int]$request.version } catch { $version = 0 }
    if ($version -ne $HelperVersion) {
        Write-Response -Writer $Writer -Payload @{ ok = $false; version = $HelperVersion; error = 'unsupported_version'; changed = $false }
        return
    }
    $cmd = ([string]$request.cmd).Trim().ToLowerInvariant()
    switch ($cmd) {
        'ping' {
            Write-Response -Writer $Writer -Payload @{
                ok = $true
                version = $HelperVersion
                instance_id = $Whitelist.instance_id
                pid = $PID
                helper = 'vdd-helper'
                changed = $false
                error = ''
            }
        }
        'status' {
            $state = Get-DeviceState -Whitelist $Whitelist
            $state['version'] = $HelperVersion
            $state['changed'] = $false
            Write-Response -Writer $Writer -Payload $state
        }
        'enable' {
            $result = Invoke-DeviceStateChange -Whitelist $Whitelist -Command 'enable' -WaitSeconds $EnableWaitSeconds
            Write-Response -Writer $Writer -Payload $result
        }
        'disable' {
            $result = Invoke-DeviceStateChange -Whitelist $Whitelist -Command 'disable' -WaitSeconds $DisableWaitSeconds
            Write-Response -Writer $Writer -Payload $result
        }
        default {
            Write-Response -Writer $Writer -Payload @{ ok = $false; version = $HelperVersion; error = 'unsupported_command'; changed = $false }
        }
    }
    Write-HelperLog ('cmd={0} ok={1} changed={2} error={3}' -f $cmd, [string]$script:LastOk, [string]$script:LastChanged, [string]$script:LastError)
}

try {
    $whitelist = Get-Whitelist
} catch {
    Write-HelperLog ('startup_failed reason=' + $_.Exception.Message)
    exit 1
}

Write-HelperLog ('helper_start user=' + $script:CurrentUserName + ' pipe=' + $PipeName + ' instance=' + $whitelist.instance_id)

while ($true) {
    $pipe = $null
    try {
        $pipe = New-HelperPipeServer
        $pipe.WaitForConnection()
        $client = Confirm-PipeClient -Pipe $pipe
        $utf8Encoding = [System.Text.Encoding]::UTF8
        $utf8NoBom = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList $false
        $readerArgs = @($pipe, $utf8Encoding, $false, 4096, $true)
        $writerArgs = @($pipe, $utf8NoBom, 4096, $true)
        $reader = New-Object -TypeName System.IO.StreamReader -ArgumentList $readerArgs
        $writer = New-Object -TypeName System.IO.StreamWriter -ArgumentList $writerArgs
        $writer.AutoFlush = $true
        if (-not $client.ok) {
            Write-HelperLog ('client_rejected pid=' + $client.pid + ' reason=' + $client.error)
            Write-Response -Writer $writer -Payload @{ ok = $false; version = $HelperVersion; error = 'client_not_allowed'; changed = $false }
        } else {
            Handle-Request -Reader $reader -Writer $writer -Whitelist $whitelist
        }
        try { $writer.Dispose() } catch { }
        try { $reader.Dispose() } catch { }
    } catch {
        Write-HelperLog ('connection_error ' + $_.Exception.Message)
    } finally {
        if ($null -ne $pipe) {
            try { $pipe.Dispose() } catch { }
        }
    }
}
