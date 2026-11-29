"""Verify the read-only disk diagnostic with mocked Windows APIs."""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from diagnostic_tools import BYTES_PER_GIB, check_disk_space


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
