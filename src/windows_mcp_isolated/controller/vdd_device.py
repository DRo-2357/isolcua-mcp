"""VDD PnP device gate (Route 3 virtual display lifecycle).

The MttVDD driver always enumerates at least one virtual monitor while its PnP device
is enabled, so detaching the display topology with ``SetDisplayConfig`` is not enough:
``Win+P -> Extend`` (or a reboot) can bring the dormant virtual monitor back.  When a
restricted local helper is installed, this gate disables the VDD PnP device while
Route 3 is idle and re-enables it only while a virtual desktop session needs it.

Permissions / elevation policy
------------------------------
* The MCP server itself keeps running as the normal user: it never self-elevates,
  never spawns an elevated child, and never prompts UAC at runtime.
* The only elevated component is the single-purpose local helper installed once by the
  user (``scripts/install-vdd-device-helper.ps1``, run from an elevated PowerShell).  It
  lives in an administrator-only directory, listens on a user-scoped named pipe, and can
  only enable/disable the whitelisted ``Virtual Display Driver`` PnP device.
* ``PowerShellBackend`` is read-only status only (emergency diagnostics); it is never
  used to enable/disable devices.

``WMIS_VDD_DEVICE_GATE``:
* ``auto`` (default): use the helper when online; otherwise fall back to topology-only
  lifecycle and expose ``gate_mode="topology-fallback"`` + ``hint``.
* ``helper``: require the helper; Route 3 attach fails with a hint when it is unavailable.
* ``topology`` / ``off``: legacy topology-only behaviour; never probe or use the helper.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Protocol

from windows_mcp_isolated.config import Settings

logger = logging.getLogger("wmis.controller")

HELPER_PIPE_NAME = r"\\.\pipe\wmis-vdd-device-helper"
HELPER_SCRIPT_PATH = Path(r"C:\Program Files\IsolCUA\vdd-helper\vdd-helper.ps1")
HELPER_VERSION = 1
SUPPORTED_COMMANDS = {"ping", "status", "enable", "disable"}
SUPPORTED_GATE_MODES = {"auto", "helper", "topology", "off"}
DEVICE_FRIENDLY_NAME = "Virtual Display Driver"
DEVICE_HARDWARE_PREFIX = "ROOT\\DISPLAY\\"
PROBLEM_CODE_DISABLED = 22  # CM_PROB_DISABLED

INSTALL_HINT = (
    r"Install the restricted VDD device helper once from an elevated PowerShell: "
    r"scripts\install-vdd-device-helper.ps1"
)
FALLBACK_HINT = (
    r"Install the IsolCUA VDD device helper (run scripts\install-vdd-device-helper.ps1 once from an "
    r"elevated PowerShell) to disable the VDD PnP device while idle so Win+P cannot re-enable it."
)

_READONLY_STATUS_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
if (-not ('WmisReadOnlyPnpNative' -as [type])) {
  Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32;
public static class WmisReadOnlyPnpNative {
  [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)]
  private static extern int CM_Locate_DevNodeW(out uint pdnDevInst, string pDeviceID, uint ulFlags);
  [DllImport("cfgmgr32.dll")]
  private static extern int CM_Get_DevNode_Status(out uint pulStatus, out uint pulProblemNumber, uint dnDevInst, uint ulFlags);
  public static string Query(string id, out uint status, out uint problem, out bool started, out bool disabled) {
    status = 0; problem = 0; started = false; disabled = false;
    uint devInst;
    int cr = CM_Locate_DevNodeW(out devInst, id, 0);
    if (cr != 0) { return "locate_failed_" + cr; }
    cr = CM_Get_DevNode_Status(out status, out problem, devInst, 0);
    if (cr != 0) { return "status_failed_" + cr; }
    started = (status & 0x8) != 0;
    disabled = problem == 22;
    return "ok";
  }
  public static string ReadInfo(string id, out string classGuid, out string hardwareIds) {
    classGuid = ""; hardwareIds = "";
    try {
      using (RegistryKey key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Enum\" + id, false)) {
        if (key == null) { return ""; }
        object fv = key.GetValue("FriendlyName");
        string friendly = fv != null ? Convert.ToString(fv) : "";
        object dv = key.GetValue("DeviceDesc");
        if (friendly.Length == 0 && dv != null) {
          string desc = Convert.ToString(dv);
          int idx = desc.LastIndexOf(';');
          friendly = idx >= 0 ? desc.Substring(idx + 1) : desc;
        }
        object cg = key.GetValue("ClassGUID");
        if (cg != null) { classGuid = Convert.ToString(cg); }
        object hv = key.GetValue("HardwareID");
        if (hv != null) {
          string[] arr = hv as string[];
          hardwareIds = arr != null ? String.Join("|", arr) : Convert.ToString(hv);
        }
        return friendly;
      }
    } catch { return ""; }
  }
  public static bool HasStartedMttMonitor() {
    try {
      using (RegistryKey baseKey = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Enum\DISPLAY", false)) {
        if (baseKey == null) { return false; }
        foreach (string vendor in baseKey.GetSubKeyNames()) {
          if (!vendor.StartsWith("MTT", StringComparison.OrdinalIgnoreCase)) { continue; }
          using (RegistryKey vendorKey = baseKey.OpenSubKey(vendor, false)) {
            if (vendorKey == null) { continue; }
            foreach (string inst in vendorKey.GetSubKeyNames()) {
              string id = "DISPLAY\\" + vendor + "\\" + inst;
              uint st, prob; bool started, dis;
              if (Query(id, out st, out prob, out started, out dis) == "ok" && started && prob == 0) { return true; }
            }
          }
        }
      }
    } catch { }
    return false;
  }
}
'@
}
$base = 'HKLM:\SYSTEM\CurrentControlSet\Enum\ROOT\DISPLAY'
$candidates = @()
foreach ($sub in @(Get-ChildItem -LiteralPath $base -ErrorAction SilentlyContinue)) {
  $id = 'ROOT\DISPLAY\' + $sub.PSChildName
  $classGuid = ''
  $hardwareIds = ''
  $friendly = [WmisReadOnlyPnpNative]::ReadInfo($id, [ref]$classGuid, [ref]$hardwareIds)
  if ($friendly -ne 'Virtual Display Driver') { continue }
  if ($classGuid.ToLowerInvariant() -ne '{4d36e968-e325-11ce-bfc1-08002be10318}') { continue }
  $hw = ([string]$hardwareIds).ToLowerInvariant()
  if (-not ($hw.Contains('root\mttvdd') -or $hw.StartsWith('root\display') -or $hw.Contains('|root\display'))) { continue }
  $candidates += @{ id = $id; friendly = $friendly }
}
if ($candidates.Count -eq 0) {
  @{ ok = $false; error = 'device_not_found'; devices_found = 0; readonly = $true } | ConvertTo-Json -Compress
  exit 0
}
if ($candidates.Count -gt 1) {
  @{ ok = $false; error = 'multiple_vdd_devices'; devices_found = $candidates.Count; readonly = $true } | ConvertTo-Json -Compress
  exit 0
}
$c = $candidates[0]
$statusFlags = [uint32]0
$problem = [uint32]0
$started = $false
$isDisabled = $false
$query = [WmisReadOnlyPnpNative]::Query($c.id, [ref]$statusFlags, [ref]$problem, [ref]$started, [ref]$isDisabled)
if ($query -ne 'ok') {
  @{ ok = $false; error = 'device_status_failed'; detail = $query; devices_found = 1; readonly = $true } | ConvertTo-Json -Compress
  exit 0
}
if ($isDisabled) { $statusText = 'Error' } elseif ($started -and $problem -eq 0) { $statusText = 'OK' } else { $statusText = 'Unknown' }
$child = $false
if (-not $isDisabled) { $child = [bool][WmisReadOnlyPnpNative]::HasStartedMttMonitor() }
@{ ok = $true; version = 1; instance_id = $c.id; friendly = $c.friendly; status = $statusText; problem = [int]$problem; disabled = [bool]$isDisabled; child_monitor_present = $child; devices_found = 1; readonly = $true; error = '' } | ConvertTo-Json -Compress
""".strip()


class DeviceGateError(Exception):
    """Structured failure for a device backend call."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})


class DeviceBackend(Protocol):
    name: str

    def request(self, cmd: str, *, timeout: float = 15.0) -> dict[str, Any]: ...


def _pipe_exchange(pipe_name: str, line: str, timeout: float) -> str:
    """Send one JSON line over the helper named pipe and return one response line.

    The blocking Win32 pipe I/O runs in a daemon worker thread so the caller can honour
    a hard timeout instead of hanging the controller thread forever.
    """
    box: dict[str, Any] = {}
    done = threading.Event()

    def _worker() -> None:
        import win32file  # pywin32; imported lazily so non-Windows unit tests stay light

        handle = None
        try:
            deadline = time.monotonic() + max(0.05, float(timeout))
            missing_deadline: float | None = None
            while True:
                try:
                    handle = win32file.CreateFile(
                        pipe_name,
                        win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                        0,
                        None,
                        win32file.OPEN_EXISTING,
                        0,
                        None,
                    )
                    break
                except Exception as exc:  # pywintypes.error / OSError
                    winerror = getattr(exc, "winerror", None)
                    if winerror is None:
                        winerror = getattr(exc, "args", [None])[0]
                    now = time.monotonic()
                    if winerror == 2:
                        # The single-instance helper briefly has no listening pipe between
                        # disposing one connection and creating the next server instance.
                        if missing_deadline is None:
                            missing_deadline = now + 0.25
                        if now < min(deadline, missing_deadline):
                            time.sleep(0.02)
                            continue
                        raise FileNotFoundError("helper pipe not found") from exc
                    # ERROR_PIPE_BUSY: the single-instance helper is finishing another request.
                    if winerror == 231 and now < deadline:
                        time.sleep(0.03)
                        continue
                    raise
            data = line.encode("utf-8")
            win32file.WriteFile(handle, data)
            chunks: list[bytes] = []
            total = 0
            while total < 65536:
                try:
                    _err, chunk = win32file.ReadFile(handle, 4096)
                except Exception:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if b"\n" in chunk:
                    break
            raw = b"".join(chunks)
            if b"\n" in raw:
                raw = raw.split(b"\n", 1)[0]
            box["data"] = raw.decode("utf-8", errors="replace")
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            if handle is not None:
                try:
                    win32file.CloseHandle(handle)
                except Exception:
                    pass
            done.set()

    thread = threading.Thread(target=_worker, name="wmis-vdd-helper-pipe", daemon=True)
    thread.start()
    if not done.wait(max(0.05, float(timeout))):
        raise DeviceGateError("helper_timeout", f"VDD device helper did not respond within {float(timeout):g}s.")
    if "error" in box:
        exc = box["error"]
        if isinstance(exc, FileNotFoundError):
            raise DeviceGateError("helper_unavailable", "VDD device helper pipe is not available (helper is not running).") from exc
        if isinstance(exc, DeviceGateError):
            raise exc
        raise DeviceGateError("helper_unavailable", f"VDD device helper pipe error: {exc}") from exc
    return str(box.get("data") or "")


class PnpHelperBackend:
    """Client for the elevated, whitelist-only PowerShell VDD helper named pipe."""

    name = "pnp-helper"

    def __init__(
        self,
        *,
        pipe_name: str = HELPER_PIPE_NAME,
        timeout: float = 15.0,
        transport: Callable[[str, float], str] | None = None,
        script_path: Path | str = HELPER_SCRIPT_PATH,
    ) -> None:
        self.pipe_name = pipe_name
        self.timeout = float(timeout)
        self._custom_transport = transport is not None
        self._transport = transport or (lambda line, t: _pipe_exchange(self.pipe_name, line, t))
        self._script_path = Path(script_path)
        self._lock = threading.Lock()

    def installed(self) -> bool:
        try:
            return self._script_path.is_file()
        except Exception:
            return False

    def request(self, cmd: str, *, timeout: float | None = None) -> dict[str, Any]:
        cmd = str(cmd or "").strip().lower()
        if cmd not in SUPPORTED_COMMANDS:
            raise DeviceGateError("invalid_command", f"Unsupported VDD device helper command: {cmd!r}")
        if not self._custom_transport and not self.installed():
            # Fast path: no helper is installed in the protected directory, so do not even
            # attempt a pipe connection / wait on hot status paths.
            raise DeviceGateError("helper_unavailable", "VDD device helper is not installed.")
        try:
            limit = float(self.timeout if timeout is None else timeout)
        except (TypeError, ValueError):
            limit = self.timeout
        limit = max(0.05, min(self.timeout, limit))
        payload = json.dumps({"version": HELPER_VERSION, "cmd": cmd}, separators=(",", ":")) + "\n"
        with self._lock:
            try:
                raw = self._transport(payload, limit)
            except DeviceGateError:
                raise
            except TimeoutError as exc:
                raise DeviceGateError("helper_timeout", f"VDD device helper did not respond within {limit:g}s.") from exc
            except FileNotFoundError as exc:
                raise DeviceGateError("helper_unavailable", "VDD device helper pipe is not available (helper is not running).") from exc
            except OSError as exc:
                raise DeviceGateError("helper_unavailable", f"VDD device helper pipe is not available: {exc}") from exc
            except Exception as exc:  # noqa: BLE001
                raise DeviceGateError("helper_unavailable", f"VDD device helper request failed: {exc}") from exc
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        text = str(raw or "").strip()
        if not text:
            raise DeviceGateError("protocol_error", "VDD device helper returned an empty response.")
        line = text.splitlines()[0].strip()
        try:
            response = json.loads(line)
        except Exception as exc:  # noqa: BLE001
            raise DeviceGateError("protocol_error", f"VDD device helper returned invalid JSON: {exc}") from exc
        if not isinstance(response, dict) or "ok" not in response:
            raise DeviceGateError("protocol_error", "VDD device helper response is missing the 'ok' field.")
        try:
            version = int(response.get("version", HELPER_VERSION))
        except (TypeError, ValueError):
            version = -1
        if version != HELPER_VERSION:
            raise DeviceGateError("protocol_error", f"Unsupported VDD device helper protocol version: {version}")
        return response


class PowerShellBackend:
    """Read-only PnP status backend (no elevation, never enables/disables devices)."""

    name = "powershell-readonly"

    def __init__(
        self,
        *,
        runner: Callable[[list[str], float], str] | None = None,
        powershell: str = "powershell.exe",
    ) -> None:
        self._runner = runner
        self._powershell = powershell

    def installed(self) -> bool:
        return os.name == "nt"

    def _run(self, script: str, timeout: float) -> str:
        if self._runner is not None:
            return self._runner(
                [self._powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                timeout,
            )
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            [self._powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.5, float(timeout)),
            creationflags=flags,
        )
        if proc.returncode != 0:
            raise DeviceGateError("status_failed", f"PowerShell PnP status query failed (exit {proc.returncode}).")
        return proc.stdout or ""

    def request(self, cmd: str, *, timeout: float = 8.0) -> dict[str, Any]:
        cmd = str(cmd or "").strip().lower()
        if cmd == "ping":
            return {"ok": os.name == "nt", "version": HELPER_VERSION, "readonly": True, "error": "" if os.name == "nt" else "windows_only"}
        if cmd == "status":
            try:
                out = self._run(_READONLY_STATUS_SCRIPT, timeout)
            except subprocess.TimeoutExpired as exc:
                raise DeviceGateError("helper_timeout", f"PowerShell PnP status query timed out after {timeout:g}s.") from exc
            except DeviceGateError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise DeviceGateError("status_failed", f"PowerShell PnP status query failed: {exc}") from exc
            lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
            if not lines:
                raise DeviceGateError("protocol_error", "PowerShell PnP status query returned no output.")
            try:
                response = json.loads(lines[-1])
            except Exception as exc:  # noqa: BLE001
                raise DeviceGateError("protocol_error", f"PowerShell PnP status output is not JSON: {exc}") from exc
            if not isinstance(response, dict) or "ok" not in response:
                raise DeviceGateError("protocol_error", "PowerShell PnP status output is missing 'ok'.")
            response.setdefault("version", HELPER_VERSION)
            response["readonly"] = True
            return response
        raise DeviceGateError("readonly_backend", "PowerShellBackend is read-only and cannot enable/disable PnP devices.")


class NullBackend:
    name = "null"

    def installed(self) -> bool:
        return False

    def request(self, cmd: str, *, timeout: float = 15.0) -> dict[str, Any]:
        raise DeviceGateError("helper_unavailable", "VDD device helper is not configured.")


class VddDeviceGate:
    """High-level device gate consumed by ``VddTopologyController``."""

    def __init__(
        self,
        settings: Settings,
        *,
        backend: DeviceBackend | None = None,
        status_backend: DeviceBackend | None = None,
        cache_ttl: float = 1.0,
        poll_interval: float = 0.15,
        sleep_fn: Callable[[float], None] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self.settings = settings
        raw_mode = str(getattr(settings, "vdd_device_gate", "auto") or "auto").strip().lower()
        if raw_mode not in SUPPORTED_GATE_MODES:
            logger.warning("Invalid WMIS_VDD_DEVICE_GATE=%r, using auto", raw_mode)
            raw_mode = "auto"
        self.mode = raw_mode
        self.cache_ttl = max(0.0, float(cache_ttl))
        self.poll_interval = max(0.01, float(poll_interval))
        self._sleep = sleep_fn or time.sleep
        self._clock = clock_fn or time.monotonic
        self._op_lock = threading.RLock()
        self._status_cache: dict[str, Any] | None = None
        self._status_cache_at = 0.0
        self._last_action = ""
        self._last_error = ""
        self._last_logged_gate = ""
        if backend is not None:
            self.backend: DeviceBackend = backend
        elif self.operational and os.name == "nt":
            self.backend = PnpHelperBackend()
        else:
            self.backend = NullBackend()
        self.status_backend = status_backend

    # ------------------------------------------------------------------ helpers
    @property
    def configured_mode(self) -> str:
        return self.mode

    @property
    def operational(self) -> bool:
        """True when the gate actively controls the VDD PnP device."""
        return self.mode in {"auto", "helper"}

    @property
    def require_child(self) -> bool:
        return bool(getattr(self.settings, "vdd_device_require_child", True))

    def _enable_timeout(self) -> float:
        try:
            value = float(getattr(self.settings, "vdd_device_enable_timeout", 10.0))
        except (TypeError, ValueError):
            value = 10.0
        return max(1.0, min(60.0, value))

    def _base_status(self) -> dict[str, Any]:
        return {
            "configured_mode": self.mode,
            "gate_mode": self._static_gate_mode(),
            "operational": self.operational,
            "fallback": False,
            "skipped": False,
            "device_found": False,
            "instance_id": "",
            "friendly": "",
            "status": "",
            "problem": None,
            "disabled": None,
            "enabled": None,
            "child_monitor_present": None,
            "helper_installed": False,
            "helper_online": False,
            "helper_version": "",
            "readonly_status": False,
            "last_action": self._last_action,
            "last_error": self._last_error,
            "error": "",
            "hint": "",
        }

    def _static_gate_mode(self) -> str:
        if self.mode in {"auto", "helper"}:
            return self.mode
        return self.mode  # "topology" or "off"

    def _parse_device_response(
        self,
        response: dict[str, Any],
        *,
        helper_online: bool,
        readonly: bool = False,
    ) -> dict[str, Any]:
        base = self._base_status()
        ok = bool(response.get("ok"))
        status_text = str(response.get("status") or "")
        problem: int | None
        try:
            problem = int(response.get("problem")) if response.get("problem") is not None else None
        except (TypeError, ValueError):
            problem = None
        disabled_raw = response.get("disabled")
        if disabled_raw is not None:
            disabled = bool(disabled_raw)
        else:
            disabled = bool(status_text.lower() == "error" and problem == PROBLEM_CODE_DISABLED)
        child_raw = response.get("child_monitor_present")
        child_present = bool(child_raw) if child_raw is not None else False
        instance_id = str(response.get("instance_id") or "")
        enabled = bool(ok and instance_id and not disabled and status_text.lower() == "ok")
        base.update(
            {
                "instance_id": instance_id,
                "friendly": str(response.get("friendly") or ""),
                "status": status_text or ("OK" if enabled else "Unknown"),
                "problem": problem,
                "disabled": disabled if ok else None,
                "enabled": enabled if ok else None,
                "child_monitor_present": child_present if ok else None,
                "helper_installed": bool(helper_online or getattr(self.backend, "installed", lambda: False)()),
                "helper_online": bool(helper_online),
                "helper_version": str(response.get("version") or "") if helper_online else "",
                "gate_mode": "helper" if helper_online else ("topology-fallback" if self.mode == "auto" else "helper"),
                "fallback": bool(not helper_online and self.mode == "auto"),
                "device_found": bool(ok and instance_id),
                "readonly_status": bool(readonly or response.get("readonly")),
                "error": "" if ok else str(response.get("error") or response.get("code") or "device_not_found"),
                "hint": "",
            }
        )
        if not ok:
            base["last_error"] = self._last_error or base["error"]
        else:
            base["last_error"] = self._last_error
        return base

    def _fallback_status(self, error: str) -> dict[str, Any]:
        base = self._base_status()
        installed = False
        try:
            installed = bool(getattr(self.backend, "installed", lambda: False)())
        except Exception:
            installed = False
        base.update(
            {
                "helper_installed": installed,
                "helper_online": False,
                "gate_mode": "topology-fallback" if self.mode == "auto" else "helper",
                "fallback": self.mode == "auto",
                "error": error,
                "last_error": self._last_error or error,
                "hint": FALLBACK_HINT if self.mode == "auto" else INSTALL_HINT,
            }
        )
        if self.status_backend is not None:
            try:
                readonly = self.status_backend.request("status", timeout=4.0)
                parsed = self._parse_device_response(readonly, helper_online=False, readonly=True)
                for key in (
                    "instance_id",
                    "friendly",
                    "status",
                    "problem",
                    "disabled",
                    "enabled",
                    "child_monitor_present",
                    "device_found",
                    "readonly_status",
                    "error",
                ):
                    base[key] = parsed[key]
            except Exception as exc:  # noqa: BLE001
                base["status_error"] = str(exc)
        if self._last_logged_gate != base["gate_mode"]:
            logger.warning(
                "VirtualDevice:gate mode=%s configured=%s error=%s hint=%s",
                base["gate_mode"],
                self.mode,
                error,
                base["hint"],
            )
            self._last_logged_gate = str(base["gate_mode"])
        return base

    def _status_uncached(self) -> dict[str, Any]:
        if not self.operational:
            base = self._base_status()
            base["skipped"] = True
            return base
        try:
            response = self.backend.request("status", timeout=min(5.0, 15.0))
        except DeviceGateError as exc:
            return self._fallback_status(exc.message)
        except Exception as exc:  # noqa: BLE001
            return self._fallback_status(f"helper_error: {exc}")
        parsed = self._parse_device_response(response, helper_online=True)
        self._last_logged_gate = "helper"
        return parsed

    # ------------------------------------------------------------------ public API
    def status(self, *, refresh: bool = False) -> dict[str, Any]:
        with self._op_lock:
            if not self.operational:
                return self._status_uncached()
            now = self._clock()
            if (
                not refresh
                and self._status_cache is not None
                and (now - self._status_cache_at) < self.cache_ttl
            ):
                return copy.deepcopy(self._status_cache)
            result = self._status_uncached()
            self._status_cache = copy.deepcopy(result)
            self._status_cache_at = now
            return result

    def is_enabled(self) -> bool | None:
        st = self.status(refresh=True)
        if not self.operational:
            return None
        value = st.get("enabled")
        return bool(value) if value is not None else None

    def is_disabled(self) -> bool | None:
        st = self.status(refresh=True)
        if not self.operational:
            return None
        value = st.get("disabled")
        return bool(value) if value is not None else None

    def _finalize(self, action: str, source: str, result: dict[str, Any], started: float) -> dict[str, Any]:
        duration_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 1)
        ok = bool(result.get("ok"))
        self._last_action = f"{action}:{'ok' if ok else 'failed'}"
        if ok:
            if not result.get("skipped") and not result.get("fallback"):
                self._last_error = ""
            elif result.get("fallback") or result.get("error"):
                self._last_error = str(result.get("error") or self._last_error)
        else:
            self._last_error = str(result.get("error") or "device gate failed")
        result["duration_ms"] = duration_ms
        result["source"] = source
        self._status_cache = None
        self._status_cache_at = 0.0
        try:
            logger.info(
                "VirtualDevice:%s source=%s ok=%s skipped=%s fallback=%s changed=%s gate_mode=%s error=%s duration_ms=%.1f",
                action,
                source,
                ok,
                bool(result.get("skipped")),
                bool(result.get("fallback")),
                bool(result.get("changed")),
                result.get("gate_mode"),
                result.get("error") or "",
                duration_ms,
            )
        except Exception:
            pass
        return result

    def _disabled_result(self, *, code: str, error: str, hint: str, changed: bool = False, device: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "ok": False,
            "skipped": False,
            "fallback": False,
            "changed": changed,
            "enabled_by_gate": False,
            "gate_mode": "helper",
            "code": code,
            "error": error,
            "hint": hint,
            "device": device or {},
        }

    def ensure_enabled(self, timeout: float | None = None, *, source: str = "route3") -> dict[str, Any]:
        started = time.perf_counter()
        timeout_s = self._enable_timeout() if timeout is None else max(0.05, float(timeout))
        with self._op_lock:
            result = self._ensure_enabled_locked(timeout_s)
            return self._finalize("enable", source, result, started)

    def _ensure_enabled_locked(self, timeout_s: float) -> dict[str, Any]:
        if not self.operational:
            return {
                "ok": True,
                "skipped": True,
                "fallback": False,
                "changed": False,
                "enabled_by_gate": False,
                "gate_mode": self.mode,
                "reason": f"gate_mode_{self.mode}",
                "error": "",
                "hint": "",
                "device": self.status(),
            }
        st = self._status_uncached()
        if not st.get("helper_online"):
            error = str(st.get("error") or "VDD device helper is unavailable")
            if self.mode == "helper":
                return self._disabled_result(
                    code="VDD_DEVICE_HELPER_UNAVAILABLE",
                    error=error,
                    hint=INSTALL_HINT,
                    device=st,
                )
            return {
                "ok": True,
                "skipped": True,
                "fallback": True,
                "changed": False,
                "enabled_by_gate": False,
                "gate_mode": "topology-fallback",
                "error": error,
                "hint": FALLBACK_HINT,
                "device": st,
            }
        if not st.get("device_found"):
            error = str(st.get("error") or "Virtual Display Driver PnP device was not found.")
            if self.mode == "helper":
                return self._disabled_result(
                    code="VDD_DEVICE_NOT_FOUND",
                    error=error,
                    hint="Check that the signed MttVDD 'Virtual Display Driver' device is installed and unique.",
                    device=st,
                )
            return {
                "ok": True,
                "skipped": True,
                "fallback": True,
                "changed": False,
                "enabled_by_gate": False,
                "gate_mode": "topology-fallback",
                "error": error,
                "hint": FALLBACK_HINT,
                "device": st,
            }
        was_enabled = bool(st.get("enabled"))
        if was_enabled and (not self.require_child or st.get("child_monitor_present")):
            return {
                "ok": True,
                "skipped": False,
                "fallback": False,
                "changed": False,
                "already_enabled": True,
                "enabled_by_gate": False,
                "gate_mode": "helper",
                "error": "",
                "hint": "",
                "device": st,
            }
        deadline = self._clock() + timeout_s
        changed = False
        if not was_enabled:
            try:
                response = self.backend.request("enable", timeout=max(2.0, min(15.0, timeout_s)))
            except DeviceGateError as exc:
                return {
                    "ok": False,
                    "skipped": False,
                    "fallback": False,
                    "changed": True,
                    "enabled_by_gate": True,
                    "gate_mode": "helper",
                    "code": exc.code,
                    "error": exc.message,
                    "hint": INSTALL_HINT if exc.code in {"helper_unavailable", "helper_timeout"} else "Check Windows Device Manager for the VDD device.",
                    "device": st,
                }
            if not response.get("ok"):
                return {
                    "ok": False,
                    "skipped": False,
                    "fallback": False,
                    "changed": False,
                    "enabled_by_gate": False,
                    "gate_mode": "helper",
                    "code": str(response.get("code") or "VDD_DEVICE_ENABLE_FAILED"),
                    "error": str(response.get("error") or "Could not enable the Virtual Display Driver PnP device."),
                    "hint": str(response.get("hint") or "Check Windows Device Manager for the VDD device."),
                    "device": st,
                }
            changed = bool(response.get("changed", True))
        last = st
        while True:
            last = self._status_uncached()
            if not last.get("helper_online"):
                return {
                    "ok": False,
                    "skipped": False,
                    "fallback": False,
                    "changed": changed or not was_enabled,
                    "enabled_by_gate": changed or not was_enabled,
                    "gate_mode": "helper",
                    "code": "VDD_DEVICE_HELPER_UNAVAILABLE",
                    "error": str(last.get("error") or "VDD device helper became unavailable while enabling the device."),
                    "hint": INSTALL_HINT,
                    "device": last,
                }
            if last.get("enabled") and (not self.require_child or last.get("child_monitor_present")):
                enabled_by_gate = bool(changed or (not was_enabled and last.get("enabled")))
                return {
                    "ok": True,
                    "skipped": False,
                    "fallback": False,
                    "changed": bool(changed),
                    "enabled_by_gate": enabled_by_gate,
                    "gate_mode": "helper",
                    "error": "",
                    "hint": "",
                    "device": last,
                }
            if self._clock() >= deadline:
                return {
                    "ok": False,
                    "skipped": False,
                    "fallback": False,
                    "changed": changed or not was_enabled,
                    "enabled_by_gate": changed or not was_enabled,
                    "gate_mode": "helper",
                    "code": "VDD_DEVICE_ENABLE_TIMEOUT",
                    "error": (
                        f"Timed out after {timeout_s:g}s waiting for the VDD device to become ready "
                        f"(status={last.get('status')!r}, problem={last.get('problem')}, "
                        f"child_monitor_present={last.get('child_monitor_present')})."
                    ),
                    "hint": "Check Windows Device Manager for the Virtual Display Driver device.",
                    "device": last,
                }
            self._sleep(self.poll_interval)

    def ensure_disabled(self, timeout: float | None = None, *, source: str = "route3") -> dict[str, Any]:
        started = time.perf_counter()
        timeout_s = self._enable_timeout() if timeout is None else max(0.05, float(timeout))
        with self._op_lock:
            result = self._ensure_disabled_locked(timeout_s)
            return self._finalize("disable", source, result, started)

    def _ensure_disabled_locked(self, timeout_s: float) -> dict[str, Any]:
        if not self.operational:
            return {
                "ok": True,
                "skipped": True,
                "fallback": False,
                "changed": False,
                "gate_mode": self.mode,
                "reason": f"gate_mode_{self.mode}",
                "error": "",
                "hint": "",
                "device": self.status(),
            }
        st = self._status_uncached()
        if not st.get("helper_online"):
            error = str(st.get("error") or "VDD device helper is unavailable")
            if self.mode == "helper":
                return self._disabled_result(code="VDD_DEVICE_HELPER_UNAVAILABLE", error=error, hint=INSTALL_HINT, device=st)
            return {
                "ok": True,
                "skipped": True,
                "fallback": True,
                "changed": False,
                "gate_mode": "topology-fallback",
                "error": error,
                "hint": FALLBACK_HINT,
                "device": st,
            }
        if not st.get("device_found"):
            error = str(st.get("error") or "Virtual Display Driver PnP device was not found.")
            if self.mode == "helper":
                return self._disabled_result(
                    code="VDD_DEVICE_NOT_FOUND",
                    error=error,
                    hint="Check that the signed MttVDD 'Virtual Display Driver' device is installed and unique.",
                    device=st,
                )
            return {
                "ok": True,
                "skipped": True,
                "fallback": True,
                "changed": False,
                "gate_mode": "topology-fallback",
                "error": error,
                "hint": FALLBACK_HINT,
                "device": st,
            }
        if st.get("disabled") is True:
            return {
                "ok": True,
                "skipped": False,
                "fallback": False,
                "changed": False,
                "already_disabled": True,
                "gate_mode": "helper",
                "error": "",
                "hint": "",
                "device": st,
            }
        deadline = self._clock() + timeout_s
        try:
            response = self.backend.request("disable", timeout=max(2.0, min(15.0, timeout_s)))
        except DeviceGateError as exc:
            return {
                "ok": False,
                "skipped": False,
                "fallback": False,
                "changed": False,
                "gate_mode": "helper",
                "code": exc.code,
                "error": exc.message,
                "hint": INSTALL_HINT if exc.code in {"helper_unavailable", "helper_timeout"} else "Check Windows Device Manager for the VDD device.",
                "device": st,
            }
        if not response.get("ok"):
            return {
                "ok": False,
                "skipped": False,
                "fallback": False,
                "changed": False,
                "gate_mode": "helper",
                "code": str(response.get("code") or "VDD_DEVICE_DISABLE_FAILED"),
                "error": str(response.get("error") or "Could not disable the Virtual Display Driver PnP device."),
                "hint": str(response.get("hint") or "Check Windows Device Manager for the VDD device."),
                "device": st,
            }
        changed = bool(response.get("changed", True))
        last = st
        while True:
            last = self._status_uncached()
            if not last.get("helper_online"):
                return {
                    "ok": False,
                    "skipped": False,
                    "fallback": False,
                    "changed": changed,
                    "gate_mode": "helper",
                    "code": "VDD_DEVICE_HELPER_UNAVAILABLE",
                    "error": str(last.get("error") or "VDD device helper became unavailable while disabling the device."),
                    "hint": INSTALL_HINT,
                    "device": last,
                }
            if last.get("disabled") is True:
                return {
                    "ok": True,
                    "skipped": False,
                    "fallback": False,
                    "changed": changed,
                    "gate_mode": "helper",
                    "error": "",
                    "hint": "",
                    "device": last,
                }
            if self._clock() >= deadline:
                return {
                    "ok": False,
                    "skipped": False,
                    "fallback": False,
                    "changed": changed,
                    "gate_mode": "helper",
                    "code": "VDD_DEVICE_DISABLE_TIMEOUT",
                    "error": (
                        f"Timed out after {timeout_s:g}s waiting for the VDD device to become disabled "
                        f"(status={last.get('status')!r}, problem={last.get('problem')})."
                    ),
                    "hint": "Check Windows Device Manager for the Virtual Display Driver device.",
                    "device": last,
                }
            self._sleep(self.poll_interval)


def redact_device_status(status: dict[str, Any] | None) -> dict[str, Any]:
    """Return a compact, JSON-safe subset of a VddDeviceGate status for CLI/doctor output."""
    data = status if isinstance(status, dict) else {}
    keys = (
        "configured_mode",
        "gate_mode",
        "operational",
        "fallback",
        "skipped",
        "device_found",
        "instance_id",
        "friendly",
        "status",
        "problem",
        "disabled",
        "enabled",
        "child_monitor_present",
        "helper_installed",
        "helper_online",
        "helper_version",
        "readonly_status",
        "last_action",
        "last_error",
        "hint",
    )
    out: dict[str, Any] = {}
    for key in keys:
        if key in data:
            out[key] = data[key]
    return out
