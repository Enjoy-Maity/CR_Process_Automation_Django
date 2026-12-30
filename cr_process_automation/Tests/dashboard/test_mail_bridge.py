"""Tests for the Outlook bridge (helper HTTP, native host helpers, installer).

The bridge lives outside the Django project in ``outlook_bridge/``; modules are
loaded by path so the app packages stay untouched.
"""

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from io import BytesIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from dashboard.models import UserManagement

REPO_ROOT = Path(settings.BASE_DIR).parent
BRIDGE_ROOT = REPO_ROOT / "outlook_bridge"

# The helper writes logs on import, so keep that out of the real profile folder.
os.environ.setdefault("OUTLOOK_HELPER_LOG_DIR", tempfile.mkdtemp(prefix="outlook_bridge_tests_"))


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


helper = _load_module("outlook_bridge_helper", BRIDGE_ROOT / "local_helper" / "helper.py")
native_host = helper.native_host
installer_core = _load_module(
    "outlook_bridge_installer_core",
    BRIDGE_ROOT / "installer" / "installer_core.py",
)


class HelperServerTests(unittest.TestCase):
    """HTTP contract of the loopback helper (Outlook itself is mocked)."""

    @classmethod
    def setUpClass(cls):
        cls.server = helper.HelperServer(("127.0.0.1", 0), helper.Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _request(self, method, path, data=None, headers=None):
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers or {}, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_health_endpoint(self):
        status, _headers, body = self._request("GET", "/health")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["service"], "outlook-local-helper")
        self.assertIn("pid", payload)

    def test_mail_task_delegates_to_native_host(self):
        expected = {"ok": True, "message": "draft created"}
        with mock.patch.object(
            helper.native_host, "handle", return_value=expected
        ) as handle:
            status, _headers, body = self._request(
                "POST",
                "/mail-task",
                data=json.dumps({"action": "create", "to": "a@b"}).encode(),
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), expected)
        handle.assert_called_once_with({"action": "create", "to": "a@b"})

    def test_invalid_json_and_non_object_rejected(self):
        for payload in (b"{not json", b"[1, 2]"):
            status, _headers, body = self._request("POST", "/mail-task", data=payload)
            self.assertEqual(status, 400, payload)
            self.assertFalse(json.loads(body)["ok"])

    def test_unknown_path_returns_404(self):
        status, _headers, _body = self._request("GET", "/nope")
        self.assertEqual(status, 404)

    def test_oversized_body_returns_413(self):
        with mock.patch.object(helper, "MAX_BODY_BYTES", 10):
            status, _headers, body = self._request("POST", "/mail-task", data=b"x" * 20)
        self.assertEqual(status, 413)
        self.assertFalse(json.loads(body)["ok"])

    def test_public_origin_denied_by_default(self):
        with mock.patch.object(helper, "ALLOWED_ORIGINS", []):
            status, _headers, _body = self._request(
                "GET", "/health", headers={"Origin": "https://evil.example"}
            )
        self.assertEqual(status, 403)

    def test_loopback_origin_allowed_by_default(self):
        origin = "http://127.0.0.1:8000"
        with mock.patch.object(helper, "ALLOWED_ORIGINS", []):
            status, headers, _body = self._request(
                "GET", "/health", headers={"Origin": origin}
            )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), origin)

    def test_explicit_allowlist_wins(self):
        allowed = "https://cr-app.internal"
        with mock.patch.object(helper, "ALLOWED_ORIGINS", [allowed]):
            ok_status, _h, _b = self._request(
                "GET", "/health", headers={"Origin": allowed}
            )
            denied_status, _h, _b = self._request(
                "GET", "/health", headers={"Origin": "http://127.0.0.1:8000"}
            )
        self.assertEqual(ok_status, 200)
        self.assertEqual(denied_status, 403)

    def test_preflight_options(self):
        status, headers, _body = self._request(
            "OPTIONS",
            "/mail-task",
            headers={
                "Origin": "http://127.0.0.1:8000",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(status, 204)
        self.assertIn("POST", headers.get("Access-Control-Allow-Methods", ""))


class NativeHostHelperTests(unittest.TestCase):
    """Pure helpers of native_host.py (no Outlook COM)."""

    def test_normalize_subject_strips_prefixes_and_case(self):
        self.assertEqual(
            native_host.normalize_subject("RE: FW:  Hello   World "),
            "hello world",
        )

    def test_subject_match_modes(self):
        candidate = "RE: Planning sheet for CR 123"
        self.assertTrue(native_host.subject_matches(candidate, "CR 123"))
        self.assertTrue(
            native_host.subject_matches(candidate, "planning", mode="startswith")
        )
        self.assertTrue(
            native_host.subject_matches(candidate, "sheet", mode="contains")
        )
        self.assertTrue(
            native_host.subject_matches(candidate, "planning sheet for cr 123", mode="exact")
        )
        self.assertFalse(native_host.subject_matches(candidate, "planning", mode="endswith"))
        # Unknown modes fall back to endswith.
        self.assertTrue(native_host.subject_matches(candidate, "CR 123", mode="bogus"))

    def test_parse_address_list_handles_quotes_and_brackets(self):
        value = '"Doe, John" <john@example.com>; jane@example.com, Name <name@x>'
        self.assertEqual(
            native_host.parse_address_list(value),
            ["john@example.com", "jane@example.com", "name@x"],
        )
        self.assertEqual(native_host.parse_address_list(""), [])


class InstallerCoreTests(unittest.TestCase):
    """Installer logic without touching the real registry or startup folder."""

    def test_registry_paths_per_browser(self):
        browsers = [
            installer_core.BROWSER_BY_KEY["chrome"],
            installer_core.BROWSER_BY_KEY["edge"],
        ]
        self.assertEqual(
            installer_core.native_host_registry_paths(browsers),
            [
                r"Software\Google\Chrome\NativeMessagingHosts\com.example.outlook_draft_helper",
                r"Software\Microsoft\Edge\NativeMessagingHosts\com.example.outlook_draft_helper",
            ],
        )

    def test_detect_browsers_with_injected_paths(self):
        environ = {
            "LOCALAPPDATA": r"C:\Users\test\AppData\Local",
            "PROGRAMFILES": r"C:\Program Files",
            "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
        }
        chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        detected = installer_core.detect_browsers(
            exists=lambda path: path == chrome, environ=environ
        )
        self.assertEqual([browser.key for browser in detected], ["chrome"])

    def test_copy_payload_writes_extension_host_and_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "outlook_bridge"
            (source / "extension" / "icons").mkdir(parents=True)
            (source / "extension" / "manifest.json").write_text("{}")
            (source / "extension" / "icons" / "icon16.png").write_bytes(b"png")
            (source / "native_host").mkdir()
            (source / "native_host" / "native_host.py").write_text("# host")
            (source / "local_helper").mkdir()
            (source / "local_helper" / "helper.py").write_text("# helper")

            install_dir = Path(tmp) / "install"
            copied = installer_core.copy_payload(source, install_dir)

            self.assertTrue((install_dir / "extension" / "manifest.json").is_file())
            self.assertTrue(copied["native_host.py"].is_file())
            self.assertTrue(copied["helper.py"].is_file())

    def test_manifest_and_launcher_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp)
            launcher = installer_core.write_host_launcher(
                install_dir, r"C:\Python\python.exe"
            )
            manifest_path = installer_core.write_manifest(install_dir, launcher)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["name"], installer_core.HOST_NAME)
            self.assertEqual(manifest["path"], str(launcher))
            self.assertEqual(
                manifest["allowed_origins"],
                [f"chrome-extension://{installer_core.EXTENSION_ID}/"],
            )
            self.assertIn(r"C:\Python\python.exe", launcher.read_text(encoding="ascii"))

    def test_pythonw_path_prefers_windowed_interpreter(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "python.exe").write_text("")
            (folder / "pythonw.exe").write_text("")
            self.assertEqual(
                installer_core.pythonw_path(str(folder / "python.exe")),
                folder / "pythonw.exe",
            )
            self.assertEqual(
                installer_core.pythonw_path(str(folder / "other.exe")),
                folder / "other.exe",
            )

    def test_autostart_command_points_at_pythonw_and_helper(self):
        install_dir = Path(r"C:\Users\test\AppData\Local\CRProcessAutomation\OutlookBridge")
        command = installer_core.autostart_command(
            install_dir, r"C:\Python\pythonw.exe"
        )
        self.assertIn(r"C:\Python\pythonw.exe", command)
        self.assertIn("helper.py", command)
        self.assertNotIn("wscript", command)

    def test_register_native_host_dry_run(self):
        browsers = [installer_core.BROWSER_BY_KEY["brave"]]
        paths = installer_core.register_native_host(
            browsers, Path("manifest.json"), dry_run=True
        )
        self.assertEqual(
            paths,
            [
                r"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\com.example.outlook_draft_helper"
            ],
        )

    def test_install_autostart_writes_run_value(self):
        fake_winreg = mock.MagicMock()
        fake_winreg.HKEY_CURRENT_USER = "HKCU"
        fake_winreg.KEY_SET_VALUE = 1
        fake_winreg.REG_SZ = 2
        with mock.patch.object(installer_core, "winreg", fake_winreg):
            command = installer_core.install_autostart(Path(r"C:\install"))
        self.assertIn("helper.py", command)
        fake_winreg.SetValueEx.assert_called_once()
        args = fake_winreg.SetValueEx.call_args[0]
        self.assertEqual(args[1], installer_core.HELPER_RUN_VALUE)
        self.assertEqual(args[4], command)

    def test_install_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp) / "install"
            report = installer_core.install(
                [installer_core.BROWSER_BY_KEY["chrome"]],
                install_dir=install_dir,
                dry_run=True,
            )
            self.assertFalse(install_dir.exists())
            self.assertEqual(report["browsers"], ["chrome"])
            self.assertTrue(report["autostart"])


class ClientBridgeDownloadTests(TestCase):
    """The downloadable client package ships the installer and the helper."""

    def setUp(self):
        self.user = UserManagement.objects.create_user(
            username="bridge-downloader",
            email="bridge-downloader@example.com",
            password="Pass#12345",
            role="Validator",
            employee_name="Bridge Downloader",
        )
        self.client.force_login(self.user)

    def test_package_zip_contains_installer_and_helper(self):
        response = self.client.get(reverse("client_bridge_package_zip"))
        self.assertEqual(response.status_code, 200)
        names = zipfile.ZipFile(BytesIO(response.content)).namelist()
        self.assertIn("installer/outlook_bridge_installer.py", names)
        self.assertIn("installer/installer_core.py", names)
        self.assertIn("local_helper/helper.py", names)
        self.assertIn("extension/manifest.json", names)

    def test_extension_zip_contains_manifest(self):
        response = self.client.get(reverse("client_bridge_extension_zip"))
        self.assertEqual(response.status_code, 200)
        names = zipfile.ZipFile(BytesIO(response.content)).namelist()
        self.assertIn("extension/manifest.json", names)
