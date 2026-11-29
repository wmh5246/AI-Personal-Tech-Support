"""Define the read-only tools the model may request and validate their results."""

import math
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from openai.types.responses import FunctionToolParam

import diagnostic_tools


ResultStatus = Literal["success", "partial", "error"]


@dataclass(frozen=True)
class DiagnosticResult:
    status: ResultStatus
    collected_at: str
    error: str | None
    measurements: dict[str, object]

    def as_payload(self) -> dict[str, object]:
        return {
            "status": self.status,
            "collected_at": self.collected_at,
            "error": self.error,
            **self.measurements,
        }


@dataclass(frozen=True)
class DiagnosticRecord:
    tool_name: str
    result: DiagnosticResult
    historical: bool = False


@dataclass(frozen=True)
class DiagnosticDisplayField:
    key: str
    label: str
    unit: str = ""


def format_diagnostic_value(value, unit: str) -> str:
    if value is None:
        return "Unavailable"
    if unit == "gib":
        return f"{value / diagnostic_tools.BYTES_PER_GIB:,.2f} GiB"
    if unit == "percent":
        return f"{value:.1f}%"
    if unit == "seconds":
        return f"{value:.2f} s"
    if unit == "boolean":
        return "Yes" if value else "No"
    if unit == "list":
        return ", ".join(value) if value else "None reported"
    if value == "not_tested":
        return "Not tested"
    return str(value)


@dataclass(frozen=True)
class DiagnosticTool:
    name: str
    title: str
    purpose: str
    collected_information: str
    privacy: str
    display_fields: tuple[DiagnosticDisplayField, ...]
    collect: Callable[[], object]
    result_type: type
    validate_measurements: Callable[[dict[str, object], ResultStatus], bool]

    def definition(self) -> FunctionToolParam:
        return {
            "type": "function",
            "name": self.name,
            "description": f"{self.purpose} The app asks for permission before the read-only check.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False, "required": []},
            "strict": True,
        }

    def run(self) -> DiagnosticResult:
        """Call the registered collector and return only an approved result shape."""
        try:
            result = self.collect()
            if type(result) is not self.result_type:
                return self._invalid_result()
            data = asdict(result)
            if data["status"] not in ("success", "partial", "error") or not _valid_timestamp(data["collected_at"]):
                return self._invalid_result()
            measurements = {field.key: data[field.key] for field in self.display_fields}
            if data["status"] == "error":
                message = data["error"] if data["error"] in SAFE_ERRORS else "This diagnostic could not complete."
                measurements = {key: None for key in measurements}
            elif not self.validate_measurements(measurements, data["status"]):
                return self._invalid_result()
            else:
                message = None
                if data["status"] == "partial":
                    message = data["error"] if data["error"] in SAFE_ERRORS else "Some measurements were unavailable."
            return DiagnosticResult(data["status"], data["collected_at"], message, measurements)
        except Exception:
            # OS or library failures must not expose a raw exception in chat or to OpenAI.
            return self._invalid_result()

    def _invalid_result(self) -> DiagnosticResult:
        return DiagnosticResult(
            "error",
            datetime.now(UTC).isoformat(timespec="seconds"),
            "This diagnostic could not provide a valid measurement.",
            {},
        )


SAFE_ERRORS = (
    "This diagnostic is available only on Windows.",
    "The Windows system drive could not be identified.",
    "Windows could not read the system drive's capacity.",
    "Windows returned incomplete capacity readings for the system drive.",
    "Windows returned inconsistent capacity readings for the system drive.",
    diagnostic_tools.SYSTEM_INFO_PARTIAL,
    diagnostic_tools.SYSTEM_INFO_ERROR,
    diagnostic_tools.RESOURCES_PARTIAL,
    diagnostic_tools.RESOURCES_ERROR,
    diagnostic_tools.NETWORK_PARTIAL,
    diagnostic_tools.NETWORK_ERROR,
    diagnostic_tools.NETWORK_TRUNCATED,
)
ADAPTER_TYPES = {"Ethernet", "Wi-Fi", "Cellular", "Loopback", "Tunnel", "Virtual", "Unknown"}
ADAPTER_STATES = {"Up", "Down", "Testing", "Unknown", "Dormant", "Not present", "Lower layer down"}


def _valid_timestamp(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() == timedelta(0)
    except ValueError:
        return False


def _is_positive_integer(value: object) -> bool:
    return type(value) is int and 0 < value < 2**64


def _is_nonnegative_integer(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**64


def _is_percentage(value: object) -> bool:
    return type(value) in (float, int) and 0 <= value <= 100


def _valid_totals(total: object, used: object, available: object, percent: object) -> bool:
    return (
        _is_positive_integer(total)
        and _is_nonnegative_integer(used)
        and _is_nonnegative_integer(available)
        and used + available == total
        and _is_percentage(percent)
        and math.isclose(percent, 100 * used / total, abs_tol=0.11)
    )


def _valid_hardware_label(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[\w ()+.,®™@-]{1,160}", value) is not None and bool(value.strip())


def _valid_disk_space(data: dict[str, object], status: ResultStatus) -> bool:
    drive = data["drive"]
    return (
        status == "success"
        and type(drive) is str
        and re.fullmatch(r"[A-Za-z]:", drive) is not None
        and _valid_totals(data["total_bytes"], data["used_bytes"], data["available_bytes"], data["used_percent"])
    )


def _valid_system_info(data: dict[str, object], status: ResultStatus) -> bool:
    models = data["gpu_models"]
    return (
        any(value is not None for value in data.values())
        and (status == "partial" or all(value is not None for value in data.values()))
        and all(
            data[key] is None or _valid_hardware_label(data[key])
            for key in ("windows_version", "architecture", "cpu_model")
        )
        and all(
            data[key] is None or _is_positive_integer(data[key])
            for key in ("windows_build", "logical_cpu_count", "total_ram_bytes")
        )
        and (
            models is None
            or type(models) is tuple and len(models) <= 32 and all(_valid_hardware_label(model) for model in models)
        )
    )


def _valid_system_resources(data: dict[str, object], status: ResultStatus) -> bool:
    memory = tuple(data[key] for key in ("total_memory_bytes", "used_memory_bytes", "available_memory_bytes", "memory_percent"))
    cpu, seconds = data["cpu_percent"], data["sampling_seconds"]
    has_cpu = _is_percentage(cpu) and type(seconds) in (float, int) and 0 < seconds < 2**64
    has_memory = _valid_totals(*memory)
    return (
        (has_cpu or has_memory)
        and (status == "partial" or (has_cpu and has_memory))
        and (has_cpu or cpu is None and seconds is None)
        and (has_memory or all(value is None for value in memory))
    )


def _valid_network_status(data: dict[str, object], result_status: ResultStatus) -> bool:
    adapters, active = data["adapters"], data["active_adapters_detected"]
    if data["external_connectivity"] != "not_tested" or type(adapters) is not tuple or len(adapters) > 128:
        return False
    statuses = []
    for adapter in adapters:
        if type(adapter) is not dict or adapter.keys() != {"adapter_type", "operational_status", "link_speed_mbps"}:
            return False
        status, adapter_type, speed = adapter["operational_status"], adapter["adapter_type"], adapter["link_speed_mbps"]
        if type(status) is not str or status not in ADAPTER_STATES or type(adapter_type) is not str or adapter_type not in ADAPTER_TYPES:
            return False
        if speed is not None and (status != "Up" or not _is_positive_integer(speed)):
            return False
        if result_status == "success" and (adapter_type == "Unknown" or status == "Unknown" or (status == "Up" and speed is None)):
            return False
        statuses.append(status)
    expected_active = True if "Up" in statuses else None if "Unknown" in statuses else False
    if result_status == "partial" and active is None and len(adapters) == diagnostic_tools.MAX_ADAPTERS:
        # A capped list can establish the presence of an active link, never its absence.
        return "Up" not in statuses
    return active is expected_active


LOCAL_PRIVACY = "This read-only check runs locally without contacting a network destination."


DIAGNOSTIC_TOOLS = {
    tool.name: tool
    for tool in (
        DiagnosticTool(
            "check_disk_space",
            "Check system drive disk space",
            "Check space on the Windows system drive when low capacity could affect installation or overall performance. "
            "This covers the system drive only.",
            "System drive letter, total capacity, used and available space, and usage percentage.",
            LOCAL_PRIVACY,
            (
                DiagnosticDisplayField("drive", "System drive"),
                DiagnosticDisplayField("total_bytes", "Total capacity", "gib"),
                DiagnosticDisplayField("used_bytes", "Used storage", "gib"),
                DiagnosticDisplayField("available_bytes", "Available storage", "gib"),
                DiagnosticDisplayField("used_percent", "Disk usage", "percent"),
            ),
            lambda: diagnostic_tools.check_disk_space(),
            diagnostic_tools.DiskSpaceResult,
            _valid_disk_space,
        ),
        DiagnosticTool(
            "get_system_info",
            "Check system specifications",
            "Check basic Windows and hardware specifications when hardware, Windows compatibility, or game requirements "
            "matter. This checks specifications and cannot show current system load.",
            "Windows version and build, system architecture, processor and logical core count, installed memory, "
            "and graphics models when available.",
            LOCAL_PRIVACY,
            (
                DiagnosticDisplayField("windows_version", "Windows version"),
                DiagnosticDisplayField("windows_build", "Windows build"),
                DiagnosticDisplayField("architecture", "System architecture"),
                DiagnosticDisplayField("cpu_model", "Processor model"),
                DiagnosticDisplayField("logical_cpu_count", "Logical processor count"),
                DiagnosticDisplayField("total_ram_bytes", "Installed RAM", "gib"),
                DiagnosticDisplayField("gpu_models", "Graphics models", "list"),
            ),
            lambda: diagnostic_tools.get_system_info(),
            diagnostic_tools.SystemInfoResult,
            _valid_system_info,
        ),
        DiagnosticTool(
            "check_system_resources",
            "Check current system resources",
            "Take a short snapshot of CPU and physical memory use when current slowdown, stutter, "
            "or resource pressure could inform the next step. This cannot identify individual processes or prove an intermittent problem has ended.",
            "Overall CPU percentage, sampling duration, and total, used, and available physical memory and its usage percentage.",
            LOCAL_PRIVACY,
            (
                DiagnosticDisplayField("cpu_percent", "CPU usage", "percent"),
                DiagnosticDisplayField("sampling_seconds", "CPU sampling duration", "seconds"),
                DiagnosticDisplayField("total_memory_bytes", "Total physical memory", "gib"),
                DiagnosticDisplayField("used_memory_bytes", "Used physical memory", "gib"),
                DiagnosticDisplayField("available_memory_bytes", "Available physical memory", "gib"),
                DiagnosticDisplayField("memory_percent", "Memory usage", "percent"),
            ),
            lambda: diagnostic_tools.check_system_resources(),
            diagnostic_tools.SystemResourcesResult,
            _valid_system_resources,
        ),
        DiagnosticTool(
            "check_network_status",
            "Check network adapter status",
            "Check local network adapters and link status when connectivity or link speed could inform troubleshooting. "
            "This does not test access to the internet, a website, or a server.",
            "Whether an active adapter was detected, plus adapter types, operating status, and link speeds when available.",
            "This read-only check uses local adapter information. It makes no external connectivity requests and "
            "does not include addresses, device identifiers, or network names.",
            (
                DiagnosticDisplayField("active_adapters_detected", "Active adapters detected", "boolean"),
                DiagnosticDisplayField("adapters", "Network adapters", "adapters"),
                DiagnosticDisplayField("external_connectivity", "External connectivity"),
            ),
            lambda: diagnostic_tools.check_network_status(),
            diagnostic_tools.NetworkStatusResult,
            _valid_network_status,
        ),
    )
}
