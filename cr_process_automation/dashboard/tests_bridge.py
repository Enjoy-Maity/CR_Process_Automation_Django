"""Tests for the Outlook client bridge downloads and the Mail ID Database page."""

import tempfile
import zipfile
from io import BytesIO
from pathlib import Path

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from dashboard.models import UserManagement


def _make_user(username, role):
    return UserManagement.objects.db_manager("default").create_user(
        username=username,
        password="test-pass-123",
        role=role,
        email=f"{username}@example.com",
    )


class ClientBridgeDownloadTests(TestCase):
    def setUp(self):
        self.validator = _make_user("bridge-val", "Validator")
        self.executor = _make_user("bridge-exec", "Executor")
        self.validator_client = Client()
        self.validator_client.force_login(self.validator)
        self.executor_client = Client()
        self.executor_client.force_login(self.executor)

    def _zip_names(self, response):
        return set(zipfile.ZipFile(BytesIO(response.content)).namelist())

    def test_downloads_json_requires_login(self):
        resp = Client().get(reverse("client_bridge_downloads"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp["Location"])

    def test_downloads_json_available_for_executor(self):
        resp = self.executor_client.get(reverse("client_bridge_downloads"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("extension", resp.json())

    def test_downloads_json_lists_available_files(self):
        resp = self.validator_client.get(reverse("client_bridge_downloads"))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["extension"]["available"])
        self.assertTrue(data["package"]["available"])
        self.assertEqual(
            data["extension"]["url"], reverse("client_bridge_extension_zip")
        )
        self.assertEqual(data["package"]["url"], reverse("client_bridge_package_zip"))
        self.assertEqual(data["helper_health_url"], "http://127.0.0.1:8765/health")

    def test_extension_zip_contains_the_extension(self):
        resp = self.validator_client.get(reverse("client_bridge_extension_zip"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/zip")
        self.assertIn("attachment;", resp["Content-Disposition"])
        names = self._zip_names(resp)
        self.assertIn("extension/manifest.json", names)
        self.assertIn("extension/background.js", names)
        self.assertIn("extension/content_bridge.js", names)

    def test_package_zip_contains_helper_and_installer(self):
        resp = self.validator_client.get(reverse("client_bridge_package_zip"))
        self.assertEqual(resp.status_code, 200)
        names = self._zip_names(resp)
        self.assertIn("native_host/native_host.py", names)
        self.assertIn("native_host/install.ps1", names)
        self.assertIn("native_host/Install-OutlookBridge.cmd", names)
        self.assertIn("CLIENT_GUIDE.md", names)
        self.assertIn("extension/manifest.json", names)
        # Developer-only files are pruned from the client package.
        self.assertNotIn("README.md", names)
        self.assertNotIn("native_host/run_host.bat", names)
        self.assertNotIn(
            "native_host/com.example.outlook_draft_helper.json", names
        )
        self.assertFalse(any("__pycache__" in name for name in names))

    def test_extension_zip_available_for_executor(self):
        resp = self.executor_client.get(reverse("client_bridge_extension_zip"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/zip")

    def test_missing_bridge_files_return_404_json(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(
            BASE_DIR=Path(tmp) / "cr_process_automation"
        ):
            resp = self.validator_client.get(reverse("client_bridge_package_zip"))
            self.assertEqual(resp.status_code, 404)
            self.assertIn("error", resp.json())
            meta = self.validator_client.get(reverse("client_bridge_downloads")).json()
            self.assertFalse(meta["extension"]["available"])
            self.assertFalse(meta["package"]["available"])

    def test_mail_id_database_page_no_longer_shows_bridge_widget(self):
        resp = self.validator_client.get(reverse("mail_id_database"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="mdb-form"')
        # The page-level bridge card is gone; the header control remains.
        self.assertNotContains(resp, "mdb-bridge-card")
        self.assertNotContains(resp, "data-bridge-downloads href")

    def test_mail_bridge_page_available_to_every_role(self):
        for role, client in (
            ("Executor", self.executor_client),
            ("Validator", self.validator_client),
        ):
            with self.subTest(role=role):
                resp = client.get(reverse("mail_bridge"))
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, "data-client-bridge")
                self.assertContains(resp, "CLIENT_GUIDE")

    def test_header_bridge_control_rendered_for_every_role(self):
        resp = self.executor_client.get(reverse("cr_execution"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'href="/mail-bridge/"')
        self.assertContains(resp, 'class="header-bridge-toggle nav-icon-link"')
        self.assertContains(resp, "data-bridge-dot")
        self.assertNotContains(resp, "header-bridge-panel")
        self.assertNotContains(resp, 'id="header-bridge-toggle"')
