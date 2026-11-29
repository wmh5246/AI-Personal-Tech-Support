"""Verify the boundary between operating-system collectors and diagnostic results."""

import unittest
from dataclasses import replace
from unittest.mock import patch

from diagnostic_registry import DIAGNOSTIC_TOOLS
from diagnostic_tools import (
    BYTES_PER_GIB,
    DiskSpaceResult,
    NetworkAdapter,
    NetworkStatusResult,
    SystemResourcesResult,
)


COLLECTED_AT = "2026-01-01T00:00:00+00:00"


class DiagnosticRegistryTests(unittest.TestCase):
    def test_keeps_available_fields_from_a_partial_resource_snapshot(self):
        reading = SystemResourcesResult(
            status="partial",
            cpu_percent=None,
            total_memory_bytes=16 * BYTES_PER_GIB,
            used_memory_bytes=12 * BYTES_PER_GIB,
            available_memory_bytes=4 * BYTES_PER_GIB,
            memory_percent=75,
            sampling_seconds=None,
            collected_at=COLLECTED_AT,
            error="Some Windows resource measurements could not be read.",
        )
        tool = DIAGNOSTIC_TOOLS["check_system_resources"]
        with patch("diagnostic_tools.check_system_resources", return_value=reading) as collector:
            result = tool.run()
        collector.assert_called_once_with()
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.as_payload()["collected_at"], COLLECTED_AT)
        self.assertIsNone(result.as_payload()["cpu_percent"])
        self.assertEqual(result.as_payload()["memory_percent"], 75)
        with patch("diagnostic_tools.check_system_resources", return_value=replace(reading, status="success")):
            self.assertEqual(tool.run().status, "error")

    def test_malformed_measurement_is_rejected(self):
        valid = DiskSpaceResult(
            "success", "C:", 16 * BYTES_PER_GIB, 12 * BYTES_PER_GIB,
            4 * BYTES_PER_GIB, 75.0, COLLECTED_AT, None,
        )
        tool = DIAGNOSTIC_TOOLS["check_disk_space"]
        malformed_results = [
            {"status": "success"},
            replace(valid, collected_at="2026-01-01T00:00:00"),
            replace(valid, used_percent=float("nan")),
            replace(valid, used_percent=24.0),
            replace(valid, total_bytes=BYTES_PER_GIB),
            replace(valid, drive="C:\\Users\\example"),
        ]
        for reading in malformed_results:
            with self.subTest(reading=reading):
                with patch("diagnostic_tools.check_disk_space", return_value=reading):
                    result = tool.run()
                self.assertEqual(result.status, "error")
                self.assertEqual(result.measurements, {})

    def test_impossible_os_counter_values_are_rejected_before_display_or_restore(self):
        outside_native_counter = 1 << 64
        disk = dict(drive="C:", total_bytes=outside_native_counter, used_bytes=0,
                    available_bytes=outside_native_counter, used_percent=0)
        resources = dict(cpu_percent=2, sampling_seconds=10**400,
                         total_memory_bytes=None, used_memory_bytes=None,
                         available_memory_bytes=None, memory_percent=None)
        for name, values, status in (("check_disk_space", disk, "success"),
                                     ("check_system_resources", resources, "partial")):
            with self.subTest(tool=name):
                self.assertFalse(DIAGNOSTIC_TOOLS[name].validate_measurements(values, status))

    def test_network_results_only_accept_standardized_adapter_fields_and_no_external_test(self):
        valid = NetworkStatusResult(
            "success", True, (NetworkAdapter("Wi-Fi", "Up", 300),), "not_tested", COLLECTED_AT, None,
        )
        tool = DIAGNOSTIC_TOOLS["check_network_status"]
        with patch("diagnostic_tools.check_network_status", return_value=valid):
            result = tool.run()
        self.assertEqual(result.status, "success")
        self.assertEqual(result.as_payload()["adapters"], (
            {"adapter_type": "Wi-Fi", "operational_status": "Up", "link_speed_mbps": 300},
        ))
        self.assertEqual(result.as_payload()["external_connectivity"], "not_tested")
        malformed_results = [
            replace(valid, active_adapters_detected=False),
            replace(valid, adapters=(NetworkAdapter("custom adapter name", "Up", 300),)),
            replace(valid, external_connectivity="online"),
        ]
        for reading in malformed_results:
            with self.subTest(reading=reading):
                with patch("diagnostic_tools.check_network_status", return_value=reading):
                    result = tool.run()
                self.assertEqual(result.status, "error")
                self.assertEqual(result.measurements, {})

    def test_suppresses_raw_collector_errors(self):
        tool = DIAGNOSTIC_TOOLS["check_disk_space"]
        private = "unexpected private error details"
        with patch("diagnostic_tools.check_disk_space", side_effect=OSError(private)):
            result = tool.run()
        self.assertEqual(result.status, "error")
        self.assertNotIn(private, str(result.as_payload()))

        reading = DiskSpaceResult("error", None, None, None, None, None, COLLECTED_AT, private)
        with patch("diagnostic_tools.check_disk_space", return_value=reading):
            result = tool.run()
        self.assertEqual(result.status, "error")
        self.assertNotIn(private, str(result.as_payload()))
