"""Tests for Team Availability Analysis Excel/PowerPoint exports."""

import io
import tempfile
from datetime import date, timedelta
from pathlib import Path

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook
from pptx import Presentation

from dashboard.models import HolidayCalendar, TeamAvailability, UserManagement

_TMP_DIR = tempfile.TemporaryDirectory(prefix="ta-export-tests-")
_TMP_ROOT = Path(_TMP_DIR.name)
_HOST_DOWNLOAD = _TMP_ROOT / "PS_Core_Automation" / "Task_Wise_Automation"

XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)
PPTX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation"
)

EXPECTED_MEMBER_HEADERS = [
    "Member",
    "Role",
    "Available",
    "Buffer",
    "Training",
    "Total Availability",
    "Absent",
    "Availability %",
    "Holidays",
    "Weekends",
]


def tearDownModule():
    _TMP_DIR.cleanup()


def _stream_bytes(resp):
    data = b"".join(resp.streaming_content)
    resp.close()
    return data


@override_settings(HOST_DOWNLOAD_FOLDER=str(_HOST_DOWNLOAD))
class TeamAvailabilityExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.validator = UserManagement.objects.create_user(
            username="taexp-val",
            email="taexp-val@example.com",
            password="Pass#12345",
            role="Validator",
            employee_name="Val Export",
        )
        cls.admin = UserManagement.objects.create_user(
            username="taexp-adm",
            email="taexp-adm@example.com",
            password="Pass#12345",
            role="Admin",
            employee_name="Adm Export",
        )
        cls.executor = UserManagement.objects.create_user(
            username="taexp-exec",
            email="taexp-exec@example.com",
            password="Pass#12345",
            role="Executor",
            employee_name="Exec Export",
        )
        cls.member_a = UserManagement.objects.create_user(
            username="taexp-ma",
            email="taexp-ma@example.com",
            password="Pass#12345",
            role="Executor",
            employee_name="Member Alpha",
        )
        cls.member_b = UserManagement.objects.create_user(
            username="taexp-mb",
            email="taexp-mb@example.com",
            password="Pass#12345",
            role="Executor",
            employee_name="Member Beta",
        )

    def setUp(self):
        self.client.force_login(self.validator)
        self.url = reverse("team_availability_analysis_export")
        # Window end is a fixed Tuesday; range=1m covers 2026-11-16..2026-12-15.
        self.end_day = date(2026, 12, 15)
        self.working_day = date(2026, 12, 7)  # Monday
        self.working_day_2 = date(2026, 12, 8)  # Tuesday
        self.holiday_day = date(2026, 12, 9)  # Wednesday (holiday)
        self.weekend_day = date(2026, 12, 12)  # Saturday
        self.params = {
            "format": "xlsx",
            "range": "1m",
            "day_type": "working",
            "date": self.end_day.isoformat(),
        }
        self._seed_rows()

    def _seed_rows(self):
        HolidayCalendar.objects.using("default").all().delete()
        HolidayCalendar.objects.using("default").create(
            date=self.holiday_day,
            name="Export Test Holiday",
            office_location="India - Gurugram",
            year=self.holiday_day.year,
        )
        TeamAvailability.objects.using("default").all().delete()

        rows = [
            (self.member_a, self.working_day, "Available"),
            (self.member_a, self.working_day_2, "Buffer"),
            (self.member_a, self.holiday_day, "Available"),
            (self.member_a, self.weekend_day, "Training"),
            (self.member_b, self.working_day, "Absent"),
            (self.member_b, self.working_day_2, "Available"),
            (self.member_b, self.holiday_day, "Training"),
            (self.member_b, self.weekend_day, "Absent"),
        ]
        for user, day, status in rows:
            TeamAvailability.objects.using("default").create(
                user=user, date=day, status=status
            )

    def _role_dir(self, role_folder, username):
        today_label = timezone.localdate().strftime("%d-%b-%Y")
        return (
            _TMP_ROOT
            / "PS_Core_Automation"
            / role_folder
            / today_label
            / username
            / "Team Availability Analysis"
        )

    def _expected_filename(self, ext, day_type="working"):
        start = (self.end_day - timedelta(days=29)).isoformat()
        return (
            f"Team_Availability_Analysis_{start}_to_{self.end_day.isoformat()}_"
            f"{day_type}.{ext}"
        )

    def _get_export(self, params):
        resp = self.client.get(self.url, params)
        self.addCleanup(resp.close)
        return resp

    def _api_payload(self, day_type="working"):
        params = dict(self.params, day_type=day_type)
        params.pop("format")
        resp = self.client.get(reverse("team_availability_analysis_data"), params)
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_xlsx_export_returns_valid_workbook_matching_analysis(self):
        with self.assertLogs("dashboard", level="INFO") as captured:
            resp = self._get_export(self.params)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], XLSX_CONTENT_TYPE)
        filename = self._expected_filename("xlsx")
        self.assertIn(filename, resp["Content-Disposition"])
        self.assertIn("attachment", resp["Content-Disposition"])

        raw = _stream_bytes(resp)
        wb = load_workbook(io.BytesIO(raw))
        self.assertEqual(
            set(wb.sheetnames), {"Summary", "Members", "Insights"}
        )

        summary = wb["Summary"]
        summary_cells = {
            cell.value
            for row in summary.iter_rows()
            for cell in row
            if cell.value is not None
        }
        self.assertIn("Team Availability Analysis", summary_cells)
        self.assertIn("working", summary_cells)
        self.assertIn("Available", summary_cells)
        self.assertIn("Overall Availability %", summary_cells)

        payload = self._api_payload("working")
        summary_pairs = {
            summary.cell(row=r, column=1).value: summary.cell(row=r, column=2).value
            for r in range(1, summary.max_row + 1)
        }
        self.assertEqual(summary_pairs["Day Type"], "working")
        self.assertEqual(summary_pairs["Start"], payload["start"])
        self.assertEqual(summary_pairs["End"], payload["end"])
        self.assertEqual(summary_pairs["working"], payload["day_counts"]["working"])
        self.assertEqual(summary_pairs["holiday"], payload["day_counts"]["holiday"])
        self.assertEqual(summary_pairs["weekend"], payload["day_counts"]["weekend"])
        self.assertEqual(summary_pairs["Available"], payload["totals"]["Available"])
        self.assertEqual(summary_pairs["Absent"], payload["totals"]["Absent"])

        members_ws = wb["Members"]
        headers = [
            members_ws.cell(row=1, column=c).value
            for c in range(1, len(EXPECTED_MEMBER_HEADERS) + 1)
        ]
        self.assertEqual(headers, EXPECTED_MEMBER_HEADERS)

        api_by_name = {m["name"]: m for m in payload["members"]}
        sheet_rows = list(members_ws.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(sheet_rows), len(payload["members"]))
        for row in sheet_rows:
            name = row[0]
            self.assertIn(name, api_by_name)
            m = api_by_name[name]
            self.assertEqual(row[1], m["role"])
            self.assertEqual(row[2], m["Available"])
            self.assertEqual(row[3], m["Buffer"])
            self.assertEqual(row[4], m["Training"])
            self.assertEqual(row[5], m["total_availability"])
            self.assertEqual(row[6], m["Absent"])
            self.assertAlmostEqual(row[7], m["availability_pct"])
            self.assertEqual(row[8], m["holiday_available"])
            self.assertEqual(row[9], m["weekend_available"])

        # Cross-check our seeded numbers for member A on working days.
        member_a_row = next(r for r in sheet_rows if r[0] == "Member Alpha")
        self.assertEqual(member_a_row[2], 1)  # Available
        self.assertEqual(member_a_row[3], 1)  # Buffer
        self.assertEqual(member_a_row[5], 2)  # Total availability
        self.assertEqual(member_a_row[8], 1)  # Holidays available
        self.assertEqual(member_a_row[9], 1)  # Weekends available

        insights_ws = wb["Insights"]
        insights_text = " ".join(
            str(c.value) for row in insights_ws.iter_rows() for c in row if c.value
        )
        self.assertIn("Busiest category", insights_text)
        self.assertIn("Highest availability member", insights_text)
        self.assertIn("Lowest availability member", insights_text)
        self.assertIn("Members with absences", insights_text)

        # File persisted under <tmp>/PS_Core_Automation/Task_Wise_Automation/...
        expected_dir = self._role_dir("Task_Wise_Automation", self.validator.username)
        saved_file = expected_dir / filename
        self.assertTrue(saved_file.is_file(), f"Missing {saved_file}")

        # Exactly one INFO export line with task extra rendered by BridgeFormatter.
        # (assertLogs swaps in its own handler/formatter, so format the captured
        # LogRecords with the project's BridgeFormatter.)
        from dashboard.utils.log_format import BridgeFormatter

        formatter = BridgeFormatter()
        export_records = [
            r for r in captured.records if "Exported Team Availability Analysis" in r.getMessage()
        ]
        self.assertEqual(len(export_records), 1)
        self.assertEqual(export_records[0].levelname, "INFO")
        self.assertEqual(export_records[0].name, "dashboard")
        self.assertEqual(export_records[0].task, "Team Availability Analysis")
        line = formatter.format(export_records[0])
        self.assertIn("[Team Availability Analysis]", line)
        self.assertIn("[INFO]:-", line)

    def test_pptx_export_returns_deck_with_at_least_three_slides(self):
        params = dict(self.params, format="pptx", day_type="holiday")
        resp = self._get_export(params)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], PPTX_CONTENT_TYPE)
        filename = self._expected_filename("pptx", day_type="holiday")
        self.assertIn(filename, resp["Content-Disposition"])

        raw = _stream_bytes(resp)
        prs = Presentation(io.BytesIO(raw))
        self.assertGreaterEqual(len(prs.slides), 3)

        # Title slide mentions range and day type.
        title_text = "\n".join(
            shape.text for shape in prs.slides[0].shapes if shape.has_text_frame
        )
        self.assertIn("Team Availability Analysis", title_text)
        self.assertIn("holiday", title_text)

        # Member detail slide table has the expected headers.
        member_slide = prs.slides[2]
        tables = [s.table for s in member_slide.shapes if s.has_table]
        self.assertTrue(tables)
        table = tables[0]
        headers = [
            table.cell(0, c).text for c in range(len(EXPECTED_MEMBER_HEADERS))
        ]
        self.assertEqual(headers, EXPECTED_MEMBER_HEADERS)

        saved_file = (
            self._role_dir("Task_Wise_Automation", self.validator.username) / filename
        )
        self.assertTrue(saved_file.is_file())

    def test_admin_export_saved_under_manager_folder(self):
        self.client.force_login(self.admin)
        resp = self._get_export(self.params)
        self.assertEqual(resp.status_code, 200)
        raw = _stream_bytes(resp)
        wb = load_workbook(io.BytesIO(raw))
        self.assertIn("Summary", wb.sheetnames)
        saved_file = (
            self._role_dir("Manager", self.admin.username)
            / self._expected_filename("xlsx")
        )
        self.assertTrue(saved_file.is_file())

    def test_missing_or_invalid_format_returns_400(self):
        for bad in (None, "", "csv", "pdf", "XLSX"):
            with self.subTest(format=bad):
                params = dict(self.params)
                if bad is None:
                    params.pop("format")
                else:
                    params["format"] = bad
                resp = self.client.get(self.url, params)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())

    def test_invalid_range_day_type_or_date_returns_400(self):
        cases = [
            {"range": "10y"},
            {"day_type": "Holiday"},
            {"day_type": "bogus"},
            {"date": "not-a-date"},
            {"date": "2026-02-30"},
            {"date": "1899-01-01"},
        ]
        for override in cases:
            with self.subTest(**override):
                resp = self.client.get(self.url, dict(self.params, **override))
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())

    def test_non_get_returns_405(self):
        resp = self.client.post(self.url, data=self.params)
        self.assertEqual(resp.status_code, 405)
        self.assertIn("error", resp.json())

    def test_executor_forbidden_and_anonymous_redirected_to_login(self):
        exec_client = self.client.__class__()
        exec_client.force_login(self.executor)
        resp = exec_client.get(self.url, self.params)
        self.assertEqual(resp.status_code, 403)

        self.client.logout()
        anon_resp = self.client.get(self.url, self.params)
        self.assertEqual(anon_resp.status_code, 302)
        self.assertTrue(anon_resp["Location"].startswith("/"))

    def test_analysis_page_renders_export_buttons_and_url(self):
        resp = self.client.get(reverse("team_availability_analysis"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Download Excel")
        self.assertContains(resp, "Download PowerPoint")
        self.assertContains(resp, "data-export-url")
        self.assertContains(resp, self.url)
