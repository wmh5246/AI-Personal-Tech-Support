"""Read-only diagnostics for the computer hosting the Streamlit app."""

import ctypes
import json
import re
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal


BYTES_PER_GIB = 1024**3
CPU_SAMPLE_SECONDS = 0.25
CIM_TIMEOUT_SECONDS = 6
MAX_ADAPTERS = 32

DiagnosticStatus = Literal["success", "partial", "error"]
WINDOWS_REQUIRED = "This diagnostic is available only on Windows."
SYSTEM_INFO_PARTIAL = "Some Windows system specifications could not be read."
SYSTEM_INFO_ERROR = "Windows could not provide system specifications."
RESOURCES_PARTIAL = "Some Windows resource measurements could not be read."
RESOURCES_ERROR = "Windows could not provide resource measurements."
NETWORK_PARTIAL = "Some network adapter details could not be read."
NETWORK_ERROR = "Windows could not provide network adapter status."
NETWORK_TRUNCATED = f"Only the first {MAX_ADAPTERS} visible adapters are shown. Other adapters may be active."

_GPU_QUERY = (
    "CimCmdlets\\Get-CimInstance -Namespace root/cimv2 -Query 'SELECT Name FROM Win32_VideoController' | "
    "Microsoft.PowerShell.Utility\\Select-Object -First 32 -Property Name"
)
_NETWORK_QUERY = (
    "CimCmdlets\\Get-CimInstance -Namespace root/StandardCimv2 "
    "-Query 'SELECT InterfaceType, InterfaceOperationalStatus, ReceiveLinkSpeed, Virtual FROM MSFT_NetAdapter "
    f"WHERE Hidden = FALSE' | Microsoft.PowerShell.Utility\\Select-Object -First {MAX_ADAPTERS + 1} "
    "-Property InterfaceType, InterfaceOperationalStatus, ReceiveLinkSpeed, Virtual"
)
_ADAPTER_TYPES = {6: "Ethernet", 24: "Loopback", 71: "Wi-Fi", 131: "Tunnel", 243: "Cellular", 244: "Cellular"}
_ADAPTER_STATUSES = {1: "Up", 2: "Down", 3: "Testing", 5: "Dormant", 6: "Not present", 7: "Lower layer down"}
_ARCHITECTURES = {0x014C: "x86", 0x01C4: "ARM", 0x8664: "x64", 0xAA64: "ARM64"}


@dataclass(frozen=True)
class DiskSpaceResult:
    status: Literal["success", "error"]
    drive: str | None
    total_bytes: int | None
    used_bytes: int | None
    available_bytes: int | None
    used_percent: float | None
    collected_at: str
    error: str | None


@dataclass(frozen=True)
class SystemInfoResult:
    status: DiagnosticStatus
    windows_version: str | None
    windows_build: int | None
    architecture: str | None
    cpu_model: str | None
    logical_cpu_count: int | None
    total_ram_bytes: int | None
    gpu_models: tuple[str, ...] | None
    collected_at: str
    error: str | None


@dataclass(frozen=True)
class SystemResourcesResult:
    status: DiagnosticStatus
    cpu_percent: float | None
    total_memory_bytes: int | None
    used_memory_bytes: int | None
    available_memory_bytes: int | None
    memory_percent: float | None
    sampling_seconds: float | None
    collected_at: str
    error: str | None


@dataclass(frozen=True)
class NetworkAdapter:
    adapter_type: str
    operational_status: str
    link_speed_mbps: int | None


@dataclass(frozen=True)
class NetworkStatusResult:
    status: DiagnosticStatus
    active_adapters_detected: bool | None
    adapters: tuple[NetworkAdapter, ...]
    external_connectivity: Literal["not_tested"]
    collected_at: str
    error: str | None


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.DWORD),
        ("memory_load", wintypes.DWORD),
        ("total_physical", ctypes.c_uint64),
        ("available_physical", ctypes.c_uint64),
        ("total_page_file", ctypes.c_uint64),
        ("available_page_file", ctypes.c_uint64),
        ("total_virtual", ctypes.c_uint64),
        ("available_virtual", ctypes.c_uint64),
        ("available_extended_virtual", ctypes.c_uint64),
    ]


def _get_windows_system_drive() -> str | None:
    """Ask Windows where the shared system directory is installed."""
    get_directory = ctypes.windll.kernel32.GetSystemWindowsDirectoryW
    get_directory.argtypes = (ctypes.c_wchar_p, ctypes.c_uint)
    get_directory.restype = ctypes.c_uint

    # Allow for Windows paths longer than the traditional 260-character limit.
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_directory(buffer, len(buffer))
    if not 0 < length < len(buffer):
        return None
    directory = re.fullmatch(r"([A-Za-z]:)(?:\\.*)?", buffer.value)
    return directory[1].upper() if directory else None


def _error_result(message: str, drive: str | None = None) -> DiskSpaceResult:
    return DiskSpaceResult(
        status="error",
        drive=drive,
        total_bytes=None,
        used_bytes=None,
        available_bytes=None,
        used_percent=None,
        collected_at=datetime.now(UTC).isoformat(timespec="seconds"),
        error=message,
    )


def check_disk_space() -> DiskSpaceResult:
    """Measure the Windows system drive using only OS-reported capacity statistics."""
    if sys.platform != "win32":
        return _error_result("This diagnostic is available only on Windows.")

    try:
        drive = _get_windows_system_drive()
    except (AttributeError, OSError):
        drive = None
    if drive is None:
        return _error_result("The Windows system drive could not be identified.")

    try:
        total, used, available = shutil.disk_usage(f"{drive}\\")
    except OSError:
        return _error_result("Windows could not read the system drive's capacity.", drive)
    except (TypeError, ValueError):
        return _error_result("Windows returned incomplete capacity readings for the system drive.", drive)

    if (
        any(type(value) is not int for value in (total, used, available))
        or total <= 0
        or min(used, available) < 0
        or used + available != total
    ):
        return _error_result("Windows returned inconsistent capacity readings for the system drive.", drive)

    return DiskSpaceResult(
        status="success",
        drive=drive,
        total_bytes=total,
        used_bytes=used,
        available_bytes=available,
        used_percent=100 * (used / total),
        collected_at=datetime.now(UTC).isoformat(timespec="seconds"),
        error=None,
    )


def _collected_at() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _whole_number(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _hardware_label(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    label = value.strip()
    if re.fullmatch(r"[\w ()+.,®™@-]{1,150}", label):
        return label
    return None


def _registry_value(path: str, name: str) -> object:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            return winreg.QueryValueEx(key, name)[0]
    except (ImportError, OSError):
        return None


def _windows_release() -> tuple[str | None, int | None]:
    path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
    display_version = _registry_value(path, "DisplayVersion")
    build_text = _registry_value(path, "CurrentBuildNumber")
    version = display_version if isinstance(display_version, str) and re.fullmatch(r"\d{2}H[12]|\d{4}", display_version) else None
    build = int(build_text) if isinstance(build_text, str) and re.fullmatch(r"\d{1,8}", build_text) else None
    if version is None or build is None:
        try:
            windows = sys.getwindowsversion()
        except (AttributeError, OSError):
            return version, build
        version = version or f"{windows.major}.{windows.minor}"
        build = build or windows.build
    return version, _whole_number(build)


def _windows_architecture() -> str | None:
    try:
        kernel32 = ctypes.windll.kernel32
        current_process = kernel32.GetCurrentProcess
        current_process.restype = wintypes.HANDLE
        machine_type = kernel32.IsWow64Process2
        machine_type.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.USHORT), ctypes.POINTER(wintypes.USHORT))
        machine_type.restype = wintypes.BOOL
        process_machine, native_machine = wintypes.USHORT(), wintypes.USHORT()
        if machine_type(current_process(), ctypes.byref(process_machine), ctypes.byref(native_machine)):
            return _ARCHITECTURES.get(native_machine.value)
    except (AttributeError, OSError):
        return None
    return None


def _logical_processor_count() -> int | None:
    try:
        active_count = ctypes.windll.kernel32.GetActiveProcessorCount
        active_count.argtypes = (wintypes.WORD,)
        active_count.restype = wintypes.DWORD
        return _whole_number(active_count(0xFFFF))  # ALL_PROCESSOR_GROUPS
    except (AttributeError, OSError):
        return None


def _installed_memory_bytes() -> int | None:
    try:
        installed_memory = ctypes.windll.kernel32.GetPhysicallyInstalledSystemMemory
        installed_memory.argtypes = (ctypes.POINTER(ctypes.c_uint64),)
        installed_memory.restype = wintypes.BOOL
        kilobytes = ctypes.c_uint64()
        if installed_memory(ctypes.byref(kilobytes)):
            return _whole_number(kilobytes.value * 1024)
    except (AttributeError, OSError):
        return None
    return None


def _read_cim_rows(query: str) -> list[dict] | None:
    """Run one fixed property projection against the local Windows CIM provider."""
    try:
        system_directory = ctypes.windll.kernel32.GetSystemDirectoryW
        system_directory.argtypes = (ctypes.c_wchar_p, wintypes.UINT)
        system_directory.restype = wintypes.UINT
        buffer = ctypes.create_unicode_buffer(32768)
        length = system_directory(buffer, len(buffer))
        if not 0 < length < len(buffer) or not re.fullmatch(r"[A-Za-z]:\\.+", buffer.value):
            return None
        powershell = Path(buffer.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        command = (
            "$ErrorActionPreference = 'Stop'; $PSModuleAutoloadingPreference = 'None'; "
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
            'Import-Module "$PSHOME\\Modules\\Microsoft.PowerShell.Utility\\Microsoft.PowerShell.Utility.psd1"; '
            'Import-Module "$PSHOME\\Modules\\CimCmdlets\\CimCmdlets.psd1"; '
            f"$rows = @({query}); "
            "Microsoft.PowerShell.Utility\\ConvertTo-Json -InputObject $rows -Compress"
        )
        completed = subprocess.run(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=CIM_TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        rows = json.loads(completed.stdout)
    except (AttributeError, OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
        return rows
    return None


def get_system_info() -> SystemInfoResult:
    """Read only public model/OS fields and installed memory from Windows."""
    if sys.platform != "win32":
        return SystemInfoResult("error", None, None, None, None, None, None, None, _collected_at(), WINDOWS_REQUIRED)

    version, build = _windows_release()
    architecture = _windows_architecture()
    cpu_model = _hardware_label(_registry_value(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString"))
    logical_count = _logical_processor_count()
    ram = _installed_memory_bytes()
    graphics_rows = _read_cim_rows(_GPU_QUERY)
    gpu_models = tuple(dict.fromkeys(
        label for row in graphics_rows or () if (label := _hardware_label(row.get("Name")))
    )) or None

    fields = (version, build, architecture, cpu_model, logical_count, ram, gpu_models)
    if all(value is not None for value in fields):
        return SystemInfoResult("success", *fields, _collected_at(), None)
    if any(value is not None for value in fields):
        return SystemInfoResult("partial", *fields, _collected_at(), SYSTEM_INFO_PARTIAL)
    return SystemInfoResult("error", *fields, _collected_at(), SYSTEM_INFO_ERROR)


def _cpu_times() -> tuple[int, int, int] | None:
    try:
        system_times = ctypes.windll.kernel32.GetSystemTimes
        system_times.argtypes = (ctypes.POINTER(wintypes.FILETIME),) * 3
        system_times.restype = wintypes.BOOL
        idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
        if system_times(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return tuple((value.dwHighDateTime << 32) | value.dwLowDateTime for value in (idle, kernel, user))
    except (AttributeError, OSError):
        return None
    return None


def _sample_cpu() -> tuple[float | None, float | None]:
    # GetSystemTimes measures only the calling thread's processor group on grouped systems.
    try:
        active_group_count = ctypes.windll.kernel32.GetActiveProcessorGroupCount
        active_group_count.restype = wintypes.WORD
        groups = active_group_count()
    except (AttributeError, OSError):
        return None, None
    if groups != 1:
        return None, None
    start = _cpu_times()
    if start is None:
        return None, None
    sample_started = time.monotonic()
    time.sleep(CPU_SAMPLE_SECONDS)
    end = _cpu_times()
    duration = time.monotonic() - sample_started
    if end is None or duration <= 0:
        return None, None
    idle, kernel, user = (later - earlier for earlier, later in zip(start, end, strict=True))
    # Kernel time already includes idle time, so subtract idle only from the busy total.
    total = kernel + user
    if min(idle, kernel, user) < 0 or idle > kernel or total <= 0:
        return None, None
    return 100 * (total - idle) / total, round(duration, 3)


def _physical_memory() -> tuple[int | None, int | None, int | None, float | None]:
    try:
        memory_status = ctypes.windll.kernel32.GlobalMemoryStatusEx
        memory_status.argtypes = (ctypes.POINTER(_MemoryStatus),)
        memory_status.restype = wintypes.BOOL
        memory = _MemoryStatus()
        memory.length = ctypes.sizeof(memory)
        if memory_status(ctypes.byref(memory)):
            total, available = memory.total_physical, memory.available_physical
            if total > 0 and available <= total:
                used = total - available
                return total, used, available, 100 * used / total
    except (AttributeError, OSError):
        pass
    return None, None, None, None


def check_system_resources() -> SystemResourcesResult:
    """Take one bounded CPU sample and a physical-memory snapshot."""
    if sys.platform != "win32":
        return SystemResourcesResult("error", None, None, None, None, None, None, _collected_at(), WINDOWS_REQUIRED)

    cpu_percent, sampling_seconds = _sample_cpu()
    total, used, available, memory_percent = _physical_memory()
    measurements = (cpu_percent, total, used, available, memory_percent, sampling_seconds)
    if cpu_percent is not None and total is not None:
        return SystemResourcesResult("success", *measurements, _collected_at(), None)
    if cpu_percent is not None or total is not None:
        return SystemResourcesResult("partial", *measurements, _collected_at(), RESOURCES_PARTIAL)
    return SystemResourcesResult("error", *measurements, _collected_at(), RESOURCES_ERROR)


def check_network_status() -> NetworkStatusResult:
    """Inspect visible local adapter states without probing any network destination."""
    if sys.platform != "win32":
        return NetworkStatusResult("error", None, (), "not_tested", _collected_at(), WINDOWS_REQUIRED)

    rows = _read_cim_rows(_NETWORK_QUERY)
    if rows is None:
        return NetworkStatusResult("error", None, (), "not_tested", _collected_at(), NETWORK_ERROR)

    adapters = []
    for row in rows[:MAX_ADAPTERS]:
        interface_type = _whole_number(row.get("InterfaceType"))
        adapter_type = "Virtual" if row.get("Virtual") is True else _ADAPTER_TYPES.get(interface_type, "Unknown")
        status = _ADAPTER_STATUSES.get(_whole_number(row.get("InterfaceOperationalStatus")), "Unknown")
        bits_per_second = _whole_number(row.get("ReceiveLinkSpeed"))
        speed = None
        if status == "Up" and bits_per_second is not None and 1_000_000 <= bits_per_second < 2**64 - 1:
            speed = bits_per_second // 1_000_000
        adapters.append(NetworkAdapter(adapter_type, status, speed))
    measured_adapters = tuple(adapters)
    active = any(adapter.operational_status == "Up" for adapter in measured_adapters)
    truncated = len(rows) > MAX_ADAPTERS
    if not active and (truncated or any(adapter.operational_status == "Unknown" for adapter in measured_adapters)):
        active = None
    if truncated:
        return NetworkStatusResult("partial", active, measured_adapters, "not_tested", _collected_at(), NETWORK_TRUNCATED)
    partial = any(
        adapter.adapter_type == "Unknown"
        or adapter.operational_status == "Unknown"
        or (adapter.operational_status == "Up" and adapter.link_speed_mbps is None)
        for adapter in measured_adapters
    )
    if partial:
        return NetworkStatusResult("partial", active, measured_adapters, "not_tested", _collected_at(), NETWORK_PARTIAL)
    return NetworkStatusResult("success", active, measured_adapters, "not_tested", _collected_at(), None)
