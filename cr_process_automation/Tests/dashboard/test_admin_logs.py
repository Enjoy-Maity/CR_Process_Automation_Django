"""Tests for admin log file listing, tail viewing, download and Logs UI."""

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.http import FileResponse
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from dashboard.features.admin import logs
from dashboard.models import UserManagement


class AdminLogsTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.temp_root = Path(self._tmp.name)
        self.logs_dir = self.temp_root / "logs"
        self.user_logs_dir = self.logs_dir / "user_logs"
        self.user_logs_dir.mkdir(parents=True)
        self.enterContext(override_settings(LOGS_DIR=self.logs_dir))

        self.app_lines = [
            "[30-Dec-2026, 11:27:00 AM] - [alice] - [Admin] - [Hygiene] - [INFO]:- start",
            "[30-Dec-2026, 11:27:01 AM] - [bob] - [Executor] - [Plans] - [WARNING]:- slow",
            "legacy raw line without canonical format",
            "[30-Dec-2026, 11:27:03 AM] - [alice] - [Admin] - [Approvals] - [ERROR]:- failed",
            "[30-Dec-2026, 11:27:04 AM] - [bob] - [Admin] - [Debug] - [DEBUG]:- trace",
        ]
        (self.logs_dir / "app.log").write_text(
            "\n".join(self.app_lines) + "\n", encoding="utf-8"
        )
        (self.logs_dir / "app.log.1").write_text(
            "rotated line one\nrotated line two\n", encoding="utf-8"
        )
        (self.logs_dir / "errors.log").write_text(
            self.app_lines[3] + "\n", encoding="utf-8"
        )
        (self.logs_dir / "notice_timing.log").write_text(
            "notice timing entry\n", encoding="utf-8"
        )
        (self.logs_dir / "notes.txt").write_text("ignore me\n", encoding="utf-8")
        (self.logs_dir / "folder.log").mkdir()

        (self.user_logs_dir / "alice.log").write_text(
            "alice line 1\nalice line 2\n", encoding="utf-8"
        )
        (self.user_logs_dir / "bob.log").write_text(
            "bob line 1\n", encoding="utf-8"
        )

        self.outside_dir = self.temp_root / "outside"
        self.outside_dir.mkdir()
        (self.outside_dir / "secret.log").write_text(
            "TOP SECRET\n", encoding="utf-8"
        )

        self._users = {}
        self._clients = {}

    def _user(self, label):
        specs = {
            "admin_staff": ("Admin", True),
            "admin_nonstaff": ("Admin", False),
            "validator_staff": ("Validator", True),
            "validator_nonstaff": ("Validator", False),
        }
        if label not in self._users:
            role, is_staff = specs[label]
            user = UserManagement.objects.create_user(
                username=f"log-{label}",
                email=f"{label}@example.com",
                password="Pass#12345",
                role=role,
                is_staff=is_staff,
            )
            self._users[label] = user
        return self._users[label]

    def _client(self, label=None):
        if label is None:
            return Client()
        if label not in self._clients:
            client = Client()
            client.force_login(self._user(label))
            self._clients[label] = client
        return self._clients[label]

    def _urls(self):
        return [
            reverse("admin_log_files"),
            reverse("admin_log_view"),
            reverse("admin_log_download"),
        ]

    def test_urls_reverse_to_expected_paths(self):
        self.assertEqual(reverse("admin_log_files"), "/admin/logs/files/")
        self.assertEqual(reverse("admin_log_view"), "/admin/logs/view/")
        self.assertEqual(
            reverse("admin_log_download"), "/admin/logs/download/"
        )

    def test_list_log_files_returns_paths_categories_and_sorted_order(self):
        entries = logs.list_log_files()
        self.assertEqual(
            [entry["path"] for entry in entries],
            [
                "app.log",
                "app.log.1",
                "errors.log",
                "notice_timing.log",
                "user_logs/alice.log",
                "user_logs/bob.log",
            ],
        )
        categories = {entry["path"]: entry["category"] for entry in entries}
        self.assertEqual(categories["app.log.1"], "app")
        self.assertEqual(categories["user_logs/alice.log"], "user")
        for entry in entries:
            self.assertEqual(
                set(entry),
                {"path", "name", "category", "size", "modified"},
            )
            self.assertGreater(entry["size"], 0)
            self.assertIn("T", entry["modified"])
            self.assertEqual(entry["name"], Path(entry["path"]).name)

        self.assertNotIn("notes.txt", [e["path"] for e in entries])
        self.assertNotIn("folder.log", [e["path"] for e in entries])

    def test_list_log_files_endpoint_returns_files_json(self):
        response = self._client("admin_staff").get(reverse("admin_log_files"))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(
            [entry["path"] for entry in body["files"]],
            [entry["path"] for entry in logs.list_log_files()],
        )

    def test_list_log_files_missing_directory_returns_empty(self):
        with override_settings(LOGS_DIR=self.temp_root / "does-not-exist"):
            self.assertEqual(logs.list_log_files(), [])

    def test_symlink_escaping_root_is_ignored_and_rejected(self):
        link = self.logs_dir / "escape.log"
        try:
            os.symlink(self.outside_dir / "secret.log", link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlinks unavailable on this host: {exc}")

        self.assertNotIn(
            "escape.log", [entry["path"] for entry in logs.list_log_files()]
        )
        with self.assertRaises(ValueError):
            logs.read_log_file("escape.log")
        response = self._client("admin_staff").get(
            reverse("admin_log_view"), {"path": "escape.log"}
        )
        self.assertEqual(response.status_code, 400)

    def test_read_log_file_returns_tail_lines(self):
        self.assertEqual(logs.read_log_file("app.log"), self.app_lines)
        self.assertEqual(
            logs.read_log_file("app.log", max_lines=2), self.app_lines[-2:]
        )
        self.assertEqual(
            logs.read_log_file("app.log.1", max_lines=1), ["rotated line two"]
        )
        self.assertEqual(
            logs.read_log_file("user_logs/alice.log", max_lines=1),
            ["alice line 2"],
        )

    def test_admin_log_view_endpoint_returns_tail_and_handles_limits(self):
        client = self._client("admin_staff")
        view_url = reverse("admin_log_view")

        response = client.get(view_url, {"path": "app.log", "max_lines": 3})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["lines"], self.app_lines[-3:])
        self.assertEqual(body["name"], "app.log")

        response = client.get(view_url, {"path": "user_logs/bob.log"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["lines"], ["bob line 1"])

        # max_lines is clamped to >= 1
        response = client.get(
            view_url, {"path": "app.log", "max_lines": 0}
        )
        self.assertEqual(response.status_code, 400)

    def test_traversal_and_absolute_paths_are_rejected(self):
        bad_paths = [
            "../outside/secret.log",
            "..\\..\\outside\\secret.log",
            "user_logs/../../outside/secret.log",
            str((self.outside_dir / "secret.log").resolve()),
            str((self.logs_dir / "app.log").resolve()),
            "/etc/passwd",
            r"C:\Windows\win.ini",
        ]
        client = self._client("admin_staff")
        for bad in bad_paths:
            with self.subTest(path=bad):
                with self.assertRaises(ValueError):
                    logs.read_log_file(bad)
                with self.assertRaises(ValueError):
                    logs.download_log_file(bad)

                view_resp = client.get(
                    reverse("admin_log_view"), {"path": bad}
                )
                self.assertEqual(view_resp.status_code, 400)
                self.assertFalse(view_resp.json()["ok"])
                self.assertNotIn(b"TOP SECRET", view_resp.content)

                dl_resp = client.get(
                    reverse("admin_log_download"), {"path": bad}
                )
                self.assertEqual(dl_resp.status_code, 400)
                self.assertNotIn(b"TOP SECRET", dl_resp.content)

    def test_missing_file_returns_404_and_missing_or_bad_params_400(self):
        client = self._client("admin_staff")
        view_url = reverse("admin_log_view")
        dl_url = reverse("admin_log_download")

        with self.assertRaises(FileNotFoundError):
            logs.read_log_file("missing.log")

        self.assertEqual(
            client.get(view_url, {"path": "missing.log"}).status_code, 404
        )
        self.assertEqual(
            client.get(dl_url, {"path": "missing.log"}).status_code, 404
        )

        self.assertEqual(client.get(view_url).status_code, 400)
        self.assertEqual(client.get(dl_url).status_code, 400)
        self.assertEqual(
            client.get(
                view_url, {"path": "app.log", "max_lines": "abc"}
            ).status_code,
            400,
        )

    def test_download_returns_attachment_headers_and_full_body(self):
        direct = logs.download_log_file("user_logs/alice.log")
        try:
            self.assertIsInstance(direct, FileResponse)
            self.assertIn("attachment", direct["Content-Disposition"])
            self.assertIn("alice.log", direct["Content-Disposition"])
            self.assertEqual(direct["Content-Type"], "text/plain")
        finally:
            direct.close()

        client = self._client("admin_staff")
        for rel_path in ("app.log", "app.log.1", "user_logs/alice.log"):
            expected = (self.logs_dir / rel_path).read_bytes()
            with self.subTest(path=rel_path):
                response = client.get(
                    reverse("admin_log_download"), {"path": rel_path}
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn("attachment", response["Content-Disposition"])
                self.assertIn(Path(rel_path).name, response["Content-Disposition"])
                self.assertTrue(
                    response["Content-Type"].startswith("text/plain")
                )
                body = b"".join(response.streaming_content)
                response.close()
                self.assertEqual(body, expected)

    def test_permissions_for_all_endpoints(self):
        cases = [
            (None, 302),
            ("validator_nonstaff", 403),
            ("validator_staff", 403),
            ("admin_nonstaff", 403),
            ("admin_staff", 200),
        ]
        query_by_url = {
            reverse("admin_log_files"): {},
            reverse("admin_log_view"): {"path": "app.log"},
            reverse("admin_log_download"): {"path": "app.log"},
        }
        for label, expected in cases:
            client = self._client(label)
            for url, params in query_by_url.items():
                with self.subTest(user=label, url=url):
                    response = client.get(url, params)
                    self.assertEqual(response.status_code, expected)
                    if expected == 302:
                        self.assertTrue(
                            response["Location"].startswith("/login/")
                        )
                        self.assertIn("next=", response["Location"])
                    elif expected == 403:
                        self.assertIn(
                            "application/json", response["Content-Type"]
                        )
                    elif url.endswith("/download/"):
                        response.close()

    def test_non_get_requests_rejected_with_405(self):
        client = self._client("admin_staff")
        for url in self._urls():
            with self.subTest(url=url):
                self.assertEqual(client.post(url).status_code, 405)

    def test_admin_dashboard_html_contains_logs_section_ids(self):
        snapshot = {
            "night": "",
            "total_crs": 0,
            "planned_crs": 0,
            "regions": [],
            "task_health": [],
            "active_runs": [],
            "locks": [],
            "users_by_role": [],
            "recent_runs": [],
            "users": [],
        }
        with (
            patch("dashboard.views._common_context", return_value={}),
            patch(
                "dashboard.views._admin_dashboard_snapshot",
                return_value=snapshot,
            ),
        ):
            response = self._client("admin_staff").get(
                reverse("admin_dashboard")
            )

        self.assertEqual(response.status_code, 200)
        for marker in (
            'id="admin-logs-section"',
            "<h3>Logs</h3>",
            'id="admin-log-file-select"',
            'id="admin-log-file-refresh"',
            'id="admin-log-file-download"',
            'id="admin-log-file-viewer"',
            'id="admin-log-file-error"',
            'id="admin-log-level-filter"',
            'title="Go to the home hub"',
        ):
            self.assertContains(response, marker)

        html = response.content.decode("utf-8")
        self.assertIn("/admin/logs/files/", html)
        self.assertIn("/admin/logs/view/", html)
        self.assertIn("/admin/logs/download/", html)
        self.assertNotIn("innerHTML", html.split('id="admin-logs-section"')[1])
