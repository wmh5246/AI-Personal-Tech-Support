"""Verify the read-only diagnostics with mocked Windows APIs."""

import ctypes
import json
import re
import subprocess
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from diagnostic_tools import (
    BYTES_PER_GIB,
    CIM_TIMEOUT_SECONDS,
    CPU_SAMPLE_SECONDS,
    MAX_ADAPTERS,
    NetworkAdapter,
    check_disk_space,
    check_network_status,
    check_system_resources,
    get_system_info,
)


class DiskSpaceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("diagnostic_tools.sys.platform", "win32"))
        windll = self.enterContext(patch("diagnostic_tools.ctypes.windll", create=True))
        self.get_directory = windll.kernel32.GetSystemWindowsDirectoryW
        self.get_directory.side_effect = self._provide_windows_directory
        self.windows_directory = r"d:\Windows"
        self.disk_usage = self.enterContext(patch("diagnostic_tools.shutil.disk_usage"))
        self.disk_usage.return_value = (80 * BYTES_PER_GIB, 52 * BYTES_PER_GIB, 28 * BYTES_PER_GIB)

    def _provide_windows_directory(self, buffer, size):
        buffer.value = self.windows_directory
        return len(buffer.value)

    def test_reads_only_the_root_of_the_drive_containing_windows(self):
        result = check_disk_space()
        self.get_directory.assert_called_once()
        self.disk_usage.assert_called_once_with("D:\\")
        self.assertEqual(result.status, "success")
        self.assertEqual(result.drive, "D:")
        self.assertIsNone(result.error)
        self.assertEqual(datetime.fromisoformat(result.collected_at).utcoffset(), timedelta(0))

    def test_reports_exact_byte_values_and_calculates_usage_as_a_percentage(self):
        result = check_disk_space()
        self.assertEqual(BYTES_PER_GIB, 1_073_741_824)
        self.assertEqual(result.total_bytes, 80 * 1_073_741_824)
        self.assertEqual(result.used_bytes, 52 * 1_073_741_824)
        self.assertEqual(result.available_bytes, 28 * 1_073_741_824)
        self.assertAlmostEqual(result.used_percent, 65.0)

    def test_accepts_empty_and_full_drives(self):
        for used in (0, 100):
            with self.subTest(used=used):
                self.disk_usage.return_value = (100, used, 100 - used)
                result = check_disk_space()
                self.assertEqual(result.status, "success")
                self.assertEqual(result.used_percent, float(used))

    def test_rejects_an_unrecognized_system_path(self):
        for directory in ("", r"D:Windows", r"\\example\share\Windows"):
            with self.subTest(directory=directory):
                self.windows_directory = directory
                result = check_disk_space()
                self.assertEqual(result.status, "error")
                self.assertIsNone(result.drive)
        self.disk_usage.assert_not_called()

    def test_handles_non_windows_platforms_without_looking_up_a_drive(self):
        with patch("diagnostic_tools.sys.platform", "linux"):
            result = check_disk_space()
        self.get_directory.assert_not_called()
        self.disk_usage.assert_not_called()
        self.assertEqual(result.status, "error")
        self.assertIn("only on Windows", result.error)

    def test_returns_a_readable_error_without_echoing_os_exception_details(self):
        self.disk_usage.side_effect = OSError("Sensitive detail from OS")
        result = check_disk_space()
        self.assertEqual(result.status, "error")
        self.assertEqual(result.drive, "D:")
        self.assertEqual(result.error, "Windows could not read the system drive's capacity.")
        self.assertIsNone(result.total_bytes)
        self.assertIsNone(result.used_bytes)
        self.assertIsNone(result.available_bytes)
        self.assertIsNone(result.used_percent)
        self.assertEqual(datetime.fromisoformat(result.collected_at).utcoffset(), timedelta(0))

    def test_rejects_malformed_or_inconsistent_capacity_readings(self):
        for usage in ((100, 60), (100, 60, 70), (0, 0, 0), (100, -1, 101), (100, 1.5, 98.5), (100, True, 99)):
            with self.subTest(usage=usage):
                self.disk_usage.return_value = usage
                result = check_disk_space()
                self.assertEqual(result.status, "error")
                self.assertIsNone(result.total_bytes)
                self.assertIsNone(result.used_percent)


class SystemInfoTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("diagnostic_tools.sys.platform", "win32"))
        self.enterContext(patch("diagnostic_tools.sys.getwindowsversion", create=True, return_value=SimpleNamespace(
            major=10, minor=0, build=22631,
        )))
        self.registry = self.enterContext(patch("diagnostic_tools._registry_value", side_effect=lambda _, name: {
            "DisplayVersion": "24H2",
            "CurrentBuildNumber": "26100",
            "ProcessorNameString": "  Example CPU  ",
        }.get(name)))
        self.cim = self.enterContext(patch("diagnostic_tools._read_cim_rows"))
        self.cim.return_value = [{"Name": "Example integrated graphics"}, {"Name": "Example integrated graphics"}]
        self.windows = self.enterContext(patch("diagnostic_tools.ctypes.windll", create=True)).kernel32
        self.windows.GetActiveProcessorCount.return_value = 12
        self.windows.GetPhysicallyInstalledSystemMemory.side_effect = self._provide_installed_memory
        self.windows.IsWow64Process2.side_effect = self._provide_architecture

    @staticmethod
    def _provide_installed_memory(memory):
        memory._obj.value = 32 * 1024**2
        return 1

    @staticmethod
    def _provide_architecture(process, current, native):
        current._obj.value = 0x8664
        native._obj.value = 0xAA64
        return 1

    def test_reads_native_architecture_build_and_installed_ram(self):
        result = get_system_info()
        self.assertEqual(result.status, "success")
        self.assertEqual((result.windows_version, result.windows_build), ("24H2", 26100))
        self.assertEqual((result.architecture, result.cpu_model, result.logical_cpu_count), ("ARM64", "Example CPU", 12))
        self.assertEqual(result.total_ram_bytes, 32 * BYTES_PER_GIB)
        self.assertEqual(result.gpu_models, ("Example integrated graphics",))
        self.assertEqual(datetime.fromisoformat(result.collected_at).utcoffset(), timedelta(0))
        self.assertIsNone(result.error)
        self.windows.GetActiveProcessorCount.assert_called_once_with(0xFFFF)
        query = self.cim.call_args.args[0]
        self.assertIn("SELECT Name FROM Win32_VideoController", query)
        self.assertNotIn("DeviceID", query)

    def test_missing_gpu_and_build_registry_use_partial_status(self):
        self.cim.return_value = None
        self.registry.side_effect = None
        self.registry.return_value = None
        result = get_system_info()
        self.assertEqual(result.status, "partial")
        self.assertEqual((result.windows_version, result.windows_build), ("10.0", 22631))
        self.assertIsNone(result.cpu_model)
        self.assertIsNone(result.gpu_models)
        self.assertEqual(result.total_ram_bytes, 32 * BYTES_PER_GIB)
        self.assertIn("could not be read", result.error)

    def test_complete_api_failure_returns_fixed_message(self):
        self.cim.return_value = None
        self.registry.side_effect = None
        self.registry.return_value = None
        self.windows.IsWow64Process2.side_effect = OSError("private native details")
        self.windows.GetActiveProcessorCount.side_effect = OSError("private processor details")
        self.windows.GetPhysicallyInstalledSystemMemory.side_effect = OSError("private memory details")
        with patch("diagnostic_tools.sys.getwindowsversion", side_effect=OSError("private runtime details"), create=True):
            result = get_system_info()
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "Windows could not provide system specifications.")
        self.assertIsNone(result.windows_build)
        self.assertIsNone(result.total_ram_bytes)


class SystemResourcesTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("diagnostic_tools.sys.platform", "win32"))
        self.windows = self.enterContext(patch("diagnostic_tools.ctypes.windll", create=True)).kernel32
        self.sleep = self.enterContext(patch("diagnostic_tools.time.sleep"))
        self.elapsed = self.enterContext(patch("diagnostic_tools.time.monotonic", side_effect=(123.0, 123.25)))
        self.windows.GetActiveProcessorGroupCount.return_value = 1
        self.windows.GetSystemTimes.side_effect = self._provide_cpu_counters
        self.windows.GlobalMemoryStatusEx.side_effect = self._provide_memory
        self.counters = iter(((2**32 + 100, 2**32 + 200, 2**32 + 300), (2**32 + 130, 2**32 + 240, 2**32 + 310)))

    def _provide_cpu_counters(self, idle, kernel, user):
        for pointer, counter in zip((idle, kernel, user), next(self.counters), strict=True):
            pointer._obj.dwHighDateTime, pointer._obj.dwLowDateTime = divmod(counter, 2**32)
        return 1

    def _provide_memory(self, pointer):
        self.assertEqual(pointer._obj.length, ctypes.sizeof(pointer._obj))
        pointer._obj.total_physical = 16 * BYTES_PER_GIB
        pointer._obj.available_physical = 4 * BYTES_PER_GIB
        return 1

    def test_calculates_busy_cpu_and_memory_from_one_short_sample(self):
        result = check_system_resources()
        self.assertEqual(result.status, "success")
        self.assertAlmostEqual(result.cpu_percent, 40.0)
        self.assertEqual(result.sampling_seconds, 0.25)
        self.assertEqual(result.total_memory_bytes, 16 * BYTES_PER_GIB)
        self.assertEqual(result.used_memory_bytes, 12 * BYTES_PER_GIB)
        self.assertEqual(result.available_memory_bytes, 4 * BYTES_PER_GIB)
        self.assertAlmostEqual(result.memory_percent, 75.0)
        self.assertEqual(datetime.fromisoformat(result.collected_at).utcoffset(), timedelta(0))
        self.assertIsNone(result.error)
        self.assertEqual(self.windows.GetSystemTimes.call_count, 2)
        self.sleep.assert_called_once_with(CPU_SAMPLE_SECONDS)

    def test_multi_group_cpu_is_unavailable_and_memory_is_preserved(self):
        self.windows.GetActiveProcessorGroupCount.return_value = 2
        result = check_system_resources()
        self.assertEqual(result.status, "partial")
        self.assertIsNone(result.cpu_percent)
        self.assertIsNone(result.sampling_seconds)
        self.assertEqual(result.used_memory_bytes, 12 * BYTES_PER_GIB)
        self.windows.GetSystemTimes.assert_not_called()
        self.sleep.assert_not_called()

    def test_partial_cpu_can_be_returned_with_no_memory_reading(self):
        self.windows.GlobalMemoryStatusEx.side_effect = OSError("private memory details")
        result = check_system_resources()
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.cpu_percent, 40.0)
        self.assertIsNone(result.total_memory_bytes)
        self.assertIsNone(result.memory_percent)
        self.assertIn("could not be read", result.error)
        self.assertNotIn("private memory details", result.error)

    def test_invalid_deltas_and_memory_failure_return_safe_error(self):
        self.counters = iter(((100, 200, 300), (120, 210, 310)))
        self.windows.GlobalMemoryStatusEx.side_effect = None
        self.windows.GlobalMemoryStatusEx.return_value = 0
        result = check_system_resources()
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "Windows could not provide resource measurements.")
        self.assertIsNone(result.cpu_percent)
        self.assertIsNone(result.available_memory_bytes)


class NetworkStatusTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("diagnostic_tools.sys.platform", "win32"))
        self.enterContext(patch("diagnostic_tools.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True))
        self.windows = self.enterContext(patch("diagnostic_tools.ctypes.windll", create=True)).kernel32
        self.windows.GetSystemDirectoryW.side_effect = self._provide_windows_directory
        self.run = self.enterContext(patch("diagnostic_tools.subprocess.run"))

    @staticmethod
    def _provide_windows_directory(buffer, size):
        buffer.value = r"D:\Windows\System32"
        return len(buffer.value)

    def _provide_adapters(self, rows):
        self.run.return_value.stdout = json.dumps(rows).encode("utf-8")

    def test_link_speed_and_status_use_only_anonymous_local_fields(self):
        self._provide_adapters([
            {
                "InterfaceType": 6, "InterfaceOperationalStatus": 1, "ReceiveLinkSpeed": 1_000_000_000,
                "Virtual": False, "InterfaceName": "ignored test interface", "NetworkAddresses": ["ignored address"],
            },
            {"InterfaceType": 71, "InterfaceOperationalStatus": 2, "ReceiveLinkSpeed": 5_000_000, "Virtual": False},
        ])
        result = check_network_status()
        self.assertEqual(result.status, "success")
        self.assertTrue(result.active_adapters_detected)
        self.assertEqual(result.adapters, (NetworkAdapter("Ethernet", "Up", 1000), NetworkAdapter("Wi-Fi", "Down", None)))
        self.assertEqual(result.external_connectivity, "not_tested")
        self.assertEqual(datetime.fromisoformat(result.collected_at).utcoffset(), timedelta(0))
        self.assertNotIn("ignored", repr(asdict(result)))
        self.run.assert_called_once()
        arguments = self.run.call_args.args[0]
        self.assertEqual(arguments[0], str(Path(r"D:\Windows\System32") / "WindowsPowerShell" / "v1.0" / "powershell.exe"))
        self.assertEqual(arguments[1:5], ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command"])
        self.assertIs(self.run.call_args.kwargs["shell"], False)
        self.assertEqual(self.run.call_args.kwargs["timeout"], CIM_TIMEOUT_SECONDS)
        command = arguments[-1]
        self.assertIn("SELECT InterfaceType, InterfaceOperationalStatus, ReceiveLinkSpeed, Virtual", command)
        for forbidden in ("-ComputerName", "InterfaceName", "NetworkAddresses", "MACAddress", "Test-Connection"):
            self.assertNotIn(forbidden, command)

    def test_partial_unknown_state_does_not_mean_inactive(self):
        self._provide_adapters([{"InterfaceType": 250, "InterfaceOperationalStatus": 4, "ReceiveLinkSpeed": 0}])
        result = check_network_status()
        self.assertEqual(result.status, "partial")
        self.assertIsNone(result.active_adapters_detected)
        self.assertEqual(result.adapters, (NetworkAdapter("Unknown", "Unknown", None),))
        self.assertEqual(result.external_connectivity, "not_tested")
        self.assertIn("could not be read", result.error)

    def test_unknown_speed_preserves_observed_active_adapter(self):
        self._provide_adapters([{
            "InterfaceType": 6, "InterfaceOperationalStatus": 1, "ReceiveLinkSpeed": 2**64 - 1, "Virtual": True,
        }])
        result = check_network_status()
        self.assertEqual(result.status, "partial")
        self.assertTrue(result.active_adapters_detected)
        self.assertEqual(result.adapters, (NetworkAdapter("Virtual", "Up", None),))

    def test_no_adapters_is_different_from_provider_failure(self):
        self._provide_adapters([])
        result = check_network_status()
        self.assertEqual(result.status, "success")
        self.assertIs(result.active_adapters_detected, False)
        self.assertEqual(result.adapters, ())

        self.run.side_effect = subprocess.TimeoutExpired("private provider details", timeout=CIM_TIMEOUT_SECONDS)
        result = check_network_status()
        self.assertEqual(result.status, "error")
        self.assertIsNone(result.active_adapters_detected)
        self.assertEqual(result.adapters, ())
        self.assertEqual(result.error, "Windows could not provide network adapter status.")

    def test_capped_adapter_list_cannot_rule_out_an_active_adapter(self):
        from diagnostic_registry import DIAGNOSTIC_TOOLS

        down = {"InterfaceType": 6, "InterfaceOperationalStatus": 2, "Virtual": False}
        up = {"InterfaceType": 71, "InterfaceOperationalStatus": 1, "ReceiveLinkSpeed": 300_000_000}
        rows = [down] * MAX_ADAPTERS + [up]

        def bounded_provider(command, **options):
            limit = int(re.search(r"Select-Object -First (\d+)", command[-1])[1])
            return SimpleNamespace(stdout=json.dumps(rows[:limit]).encode("utf-8"))

        self.run.side_effect = bounded_provider
        result = check_network_status()
        self.assertEqual(result.status, "partial")
        self.assertIsNone(result.active_adapters_detected)
        self.assertEqual(len(result.adapters), MAX_ADAPTERS)
        self.assertIn(str(MAX_ADAPTERS), result.error)
        self.assertEqual(result.external_connectivity, "not_tested")
        validated = DIAGNOSTIC_TOOLS["check_network_status"].run()
        self.assertEqual(validated.status, "partial")
        self.assertEqual(validated.error, result.error)
        self.assertIsNone(validated.measurements["active_adapters_detected"])

        # With the same cap, an observed active link is still a positive finding.
        rows.reverse()
        result = check_network_status()
        self.assertEqual(result.status, "partial")
        self.assertTrue(result.active_adapters_detected)

    def test_malformed_provider_output_is_rejected(self):
        for output in (b"", b"not json", b'{"unexpected":"data"}', b"[null]"):
            with self.subTest(output=output):
                self.run.return_value.stdout = output
                result = check_network_status()
                self.assertEqual(result.status, "error")
                self.assertEqual(result.adapters, ())


class UnsupportedPlatformTests(unittest.TestCase):
    def test_new_tools_return_safe_errors_without_collecting(self):
        with (
            patch("diagnostic_tools.sys.platform", "linux"),
            patch("diagnostic_tools.ctypes.windll", create=True) as windows,
            patch("diagnostic_tools.subprocess.run") as run,
        ):
            for collect in (get_system_info, check_system_resources, check_network_status):
                with self.subTest(tool=collect.__name__):
                    result = collect()
                    self.assertEqual(result.status, "error")
                    self.assertIn("only on Windows", result.error)
            self.assertEqual(windows.mock_calls, [])
            run.assert_not_called()
