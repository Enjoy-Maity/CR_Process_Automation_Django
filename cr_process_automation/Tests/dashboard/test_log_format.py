"""Tests for the canonical log format, role-based output paths and log parsing."""

import logging
import re
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.test import SimpleTestCase, override_settings

from dashboard import access, views
from dashboard.utils.log_format import (
    BridgeFormatter,
    clear_log_context,
    format_log_line,
    set_log_context,
)
from dashboard.utils.role_paths import (
    ROLE_OUTPUT_FOLDERS,
    automation_root,
    role_folder,
    role_output_dir,
    safe_folder_name,
)

DOWNLOAD_ROOT = Path(r"C:\Automation\PS_Core_Automation\Task_Wise_Automation")


class LogFormatTests(SimpleTestCase):
    def test_format_log_line_exact(self):
        self.assertEqual(
            format_log_line(
                datetime(2026, 12, 30, 11, 27, 0),
                "docs-admin",
                "Admin",
                "Team Availability",
                "info",
                "Exported analysis",
            ),
            "[30-Dec-2026, 11:27:00 AM] - [docs-admin] - [Admin] - "
            "[Team Availability] - [INFO]:- Exported analysis",
        )

    def test_formatter_uses_context_vars(self):
        tokens = set_log_context(user="ctx-user", role="Validator", task="Task A")
        try:
            record = logging.LogRecord(
                "dashboard", logging.WARNING, __file__, 1, "hello %s", ("world",), None
            )
            line = BridgeFormatter().format(record)
        finally:
            clear_log_context(tokens)
        self.assertIn(
            "[ctx-user] - [Validator] - [Task A] - [WARNING]:- hello world", line
        )
        self.assertRegex(
            line, r"^\[\d{2}-[A-Z][a-z]{2}-\d{4}, \d{2}:\d{2}:\d{2} [AP]M\]"
        )

    def test_record_extra_overrides_context(self):
        record = logging.LogRecord(
            "dashboard", logging.ERROR, __file__, 1, "boom", (), None
        )
        record.user = "explicit-user"
        record.role = "Admin"
        record.task = "Night Execution"
        line = BridgeFormatter().format(record)
        self.assertTrue(
            line.startswith("[")
            and "[explicit-user] - [Admin] - [Night Execution] - [ERROR]:- boom" in line
        )

    def test_context_is_cleared(self):
        tokens = set_log_context(user="u", role="r", task="t")
        clear_log_context(tokens)
        record = logging.LogRecord("dashboard", logging.INFO, __file__, 1, "m", (), None)
        self.assertIn("[-] - [-] - [-]", BridgeFormatter().format(record))


class RolePathTests(SimpleTestCase):
    def test_role_folder_mapping(self):
        self.assertEqual(role_folder(access.ROLE_ADMIN), "Manager")
        self.assertEqual(role_folder(access.ROLE_NIGHT_SPOC), "Night_SPOC")
        self.assertEqual(role_folder(access.ROLE_EXECUTOR), "Executor")
        self.assertEqual(role_folder(access.ROLE_VALIDATOR), "Task_Wise_Automation")
        self.assertEqual(set(ROLE_OUTPUT_FOLDERS), set(access.ROLE_ORDER))

    def test_role_output_dir_hierarchy(self):
        user = mock.Mock(
            role=access.ROLE_NIGHT_SPOC, username="docs-spoc"
        )
        with override_settings(HOST_DOWNLOAD_FOLDER=str(DOWNLOAD_ROOT)):
            path = role_output_dir(user, "Log Review", date(2026, 12, 30))
        self.assertEqual(
            path,
            Path(r"C:\Automation\PS_Core_Automation\Night_SPOC")
            / "30-Dec-2026"
            / "docs-spoc"
            / "Log Review",
        )

    def test_automation_root_is_parent_of_download_folder(self):
        with override_settings(HOST_DOWNLOAD_FOLDER=str(DOWNLOAD_ROOT)):
            self.assertEqual(
                automation_root(), Path(r"C:\Automation\PS_Core_Automation")
            )

    def test_safe_folder_name(self):
        cleaned = safe_folder_name('Team/Analysis: "Q4"')
        self.assertEqual(cleaned, "Team_Analysis_ _Q4_")
        self.assertEqual(safe_folder_name("   "), "General")


class LogParsingTests(SimpleTestCase):
    def test_split_log_canonical(self):
        parsed = views._split_log(
            "[30-Dec-2026, 11:27:00 AM] - [docs-admin] - [Admin] - "
            "[Team Availability] - [ERROR]:- boom"
        )
        self.assertEqual(parsed["timestamp"], "30-Dec-2026, 11:27:00 AM")
        self.assertEqual(parsed["user"], "docs-admin")
        self.assertEqual(parsed["role"], "Admin")
        self.assertEqual(parsed["task"], "Team Availability")
        self.assertEqual(parsed["level"], "ERROR")
        self.assertEqual(parsed["message"], "boom")

    def test_split_log_legacy_fallback(self):
        parsed = views._split_log("[user] message ---- 2026-12-30 11:27:00")
        self.assertEqual(parsed["message"], "[user] message")
        self.assertEqual(parsed["timestamp"], "2026-12-30 11:27:00")
        self.assertNotIn("level", parsed)

    def test_infer_log_level(self):
        self.assertEqual(views._infer_log_level("Failed to start task"), "ERROR")
        self.assertEqual(views._infer_log_level("Traceback (most recent call last)"), "ERROR")
        self.assertEqual(views._infer_log_level("Region skipped: locked"), "WARNING")
        self.assertEqual(views._infer_log_level("Task started"), "INFO")

    def test_write_user_log_file_uses_canonical_line(self):
        with TemporaryDirectory() as tmp:
            with override_settings(LOGS_DIR=tmp):
                views._write_user_log_file(
                    "docs-admin",
                    "hello",
                    role="Admin",
                    task="Team Availability",
                    level="WARNING",
                )
                content = (
                    Path(tmp) / "user_logs" / "docs-admin.log"
                ).read_text(encoding="utf-8")
        self.assertRegex(
            content,
            r"^\[\d{2}-[A-Z][a-z]{2}-\d{4}, \d{2}:\d{2}:\d{2} [AP]M\] - "
            r"\[docs-admin\] - \[Admin\] - \[Team Availability\] - "
            r"\[WARNING\]:- hello\n$",
        )
