"""Read-only diagnostics for the computer hosting the Streamlit app."""

import ctypes
import re
import shutil
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal


BYTES_PER_GIB = 1024**3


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
