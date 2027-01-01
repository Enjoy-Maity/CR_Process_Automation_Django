"""Tests for holiday import, weekend helpers and the merged calendar page."""

import io
import json
import os
import tempfile
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock, skipUnless

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from dashboard.models import HolidayCalendar, HolidayMaster, UserManagement
from dashboard.utils.holiday_import import (
    OFFICE_ALIASES,
    download_holiday_calendar,
    import_holiday_data,
    parse_matrix_rows,
    parse_rows,
    rows_from_bytes,
)
from dashboard.utils.working_days import (
    holiday_map_for_range,
    is_weekend,
    month_grid,
    non_working_reason,
)


def _make_user(username, role):
    return UserManagement.objects.db_manager("default").create_user(
        username=username,
        password="test-pass-123",
        role=role,
        email=f"{username}@example.com",
    )


def _xlsx_bytes(rows):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


REAL_HOLIDAY_FILE = (
    r"C:\Users\emaienj\OneDrive - Ericsson\Downloads\Holiday Calendar 2027.xlsx"
)
REAL_EGI_PDF = (
    r"C:\Users\emaienj\OneDrive - Ericsson\Downloads\EGI Holiday Calendar- Year 2026.pdf"
)


def _matrix_rows():
    return [
        ("Holiday Calendar 2027", None, None, None, None, None, None),
        (
            "Occasion", "Date", "Day",
            "UP /Noida/ Uttrakhand", "DEL/HR", "Punjab", "Custom   Label",
        ),
        ("New Year", datetime(2027, 1, 1), "Friday", "√", "H", "√", None),
        ("Founders Day", "1-Jan-2027", "Friday", "√", None, None, None),
        ("Holi", datetime(2027, 3, 23), "Tuesday", "√", None, "√", "√"),
        ("Buddha Purnima", "20-May", "Thursday", None, "√", None, None),
        ("Next New Year", datetime(2028, 1, 1), "Saturday", "√", "√", None, None),
        ("Total weekday holidays", None, None, 12, 12, 12, 12),
        (None, None, None, None, None, None, None),
        (
            "Holiday Name", "Applicable State/Group", "Date", "Day",
            "Remarks", None, None,
        ),
        (
            "NetaJi Birthday", "West Bengal", datetime(2027, 1, 23),
            "Saturday", None, None, None,
        ),
    ]


class WorkingDaysTests(SimpleTestCase):
    def test_weekends_are_saturday_and_sunday(self):
        # 2026-01-03 is a Saturday, 2026-01-04 a Sunday, 2026-01-05 a Monday.
        self.assertTrue(is_weekend(date(2026, 1, 3)))
        self.assertTrue(is_weekend(date(2026, 1, 4)))
        self.assertFalse(is_weekend(date(2026, 1, 5)))

    def test_month_grid_is_six_monday_first_weeks(self):
        grid = month_grid(date(2026, 1, 15))
        self.assertEqual(len(grid), 42)
        self.assertEqual(grid[0]["day"].weekday(), 0)  # Monday
        in_month = [cell["day"] for cell in grid if cell["in_month"]]
        self.assertEqual(in_month[0], date(2026, 1, 1))
        self.assertEqual(in_month[-1], date(2026, 1, 31))

    def test_non_working_reason_prefers_weekend_then_holiday(self):
        saturday = date(2026, 1, 3)
        monday = date(2026, 1, 26)
        holiday_map = {monday: "Republic Day", saturday: "Some Holiday"}
        self.assertEqual(non_working_reason(saturday, holiday_map), "Weekend")
        self.assertEqual(non_working_reason(monday, holiday_map), "Republic Day")
        self.assertIsNone(non_working_reason(date(2026, 1, 27), holiday_map))


class HolidayParserTests(SimpleTestCase):
    def test_parse_rows_skips_headers_and_dedupes(self):
        rows = [
            ("Holiday", "Date"),
            ("Republic Day", "26-Jan-2026"),
            ("Founders Day", "26-Jan-2026"),
            ("Independence Day", "15/08/2026"),
            (None, None),
            ("Random text", "not a date"),
        ]
        pairs = parse_rows(rows, default_year=2026)
        self.assertEqual(
            pairs,
            [
                (date(2026, 1, 26), "Founders Day"),
                (date(2026, 8, 15), "Independence Day"),
            ],
        )

    def test_parse_rows_uses_default_year_for_yearless_dates(self):
        pairs = parse_rows([("New Year", "1-Jan")], default_year=2026)
        self.assertEqual(pairs, [(date(2026, 1, 1), "New Year")])

    def test_office_is_required(self):
        with self.assertRaises(ValueError):
            import_holiday_data(b"", "x.csv", office="")

    def test_legacy_xls_rejected(self):
        with self.assertRaises(ValueError):
            import_holiday_data(b"junk", "old.xls", office="India")

    def test_parse_matrix_rows_aliases_unmapped_and_merge(self):
        self.assertEqual(OFFICE_ALIASES["UP /Noida/ Uttrakhand"], "India - Noida")
        self.assertEqual(OFFICE_ALIASES["UP.Noida/ Uthakhand"], "India - Noida")
        self.assertEqual(OFFICE_ALIASES["KK"], "India - Bengaluru")
        triples = parse_matrix_rows(_matrix_rows(), default_year=2027)
        self.assertIsNotNone(triples)
        mapping = {(day, office): name for day, office, name in triples}
        self.assertEqual(len(triples), len(mapping))  # unique per date+office
        self.assertEqual(
            mapping[(date(2027, 1, 1), "India - Noida")],
            "New Year; Founders Day",
        )
        self.assertEqual(
            mapping[(date(2027, 1, 1), "India - Gurugram")], "New Year"
        )
        self.assertEqual(mapping[(date(2027, 1, 1), "Punjab")], "New Year")
        self.assertEqual(mapping[(date(2027, 3, 23), "Custom Label")], "Holi")
        self.assertEqual(
            mapping[(date(2027, 5, 20), "India - Gurugram")], "Buddha Purnima"
        )
        self.assertNotIn("Day", {office for _, office, _ in triples})
        self.assertFalse(any("Total weekday" in name for name in mapping.values()))
        self.assertFalse(any("NetaJi" in name for name in mapping.values()))

    def test_parse_matrix_rows_returns_none_for_pair_layout(self):
        self.assertIsNone(
            parse_matrix_rows(
                [("Holiday", "Date"), ("Republic Day", "26-Jan-2027")],
                default_year=2027,
            )
        )

    def test_parse_matrix_rows_pdf_layout_with_occassion_header(self):
        rows = [
            ("Holiday Calendar 2026", None, None, None, None, None),
            (
                "Occassion", "Date", "Day", "DEL/HR", "UP /Noida/ Uttrakhand",
                "TN", "",
                "Please note- Mandatory Holiday highlighted in orange colour",
                "",
            ),
            ("New Year", "1 January 2026", "Thursday", "√", "√", "√", "", "", None),
            ("Pongal", "15 January 2026", "Thursday", "", "", "√", "", "", None),
            ("Total weekday holidays", None, None, 12, 12, 12),
            (None, "Holiday", "State", "Date", "Day", "Abbreviation"),
            (
                None, "Id-ul-Fitar", "PAN India", "Saturday", "21st Mar 2026",
                "TN : Tamil Nadu",
            ),
        ]
        triples = parse_matrix_rows(rows, default_year=2026)
        self.assertIsNotNone(triples)
        mapping = {(day, office): name for day, office, name in triples}
        self.assertEqual(
            mapping[(date(2026, 1, 1), "India - Gurugram")], "New Year"
        )
        self.assertEqual(mapping[(date(2026, 1, 1), "India - Noida")], "New Year")
        self.assertEqual(mapping[(date(2026, 1, 1), "India - Chennai")], "New Year")
        self.assertEqual(mapping[(date(2026, 1, 15), "India - Chennai")], "Pongal")
        self.assertFalse(any("please note" in office.lower() for _, office, _ in triples))
        self.assertFalse(any("Total weekday" in name for name in mapping.values()))
        self.assertFalse(any("Id-ul-Fitar" in name for name in mapping.values()))

    def test_rows_from_bytes_rejects_invalid_pdf(self):
        with self.assertRaises(ValueError):
            list(rows_from_bytes(b"not a pdf", "holidays.pdf"))


class HolidayImportTests(TestCase):
    def setUp(self):
        self.data = _xlsx_bytes(
            [
                ("Holiday", "Date"),
                ("Republic Day", "26-Jan-2026"),
                ("Holi", "3-Mar-2026"),
            ]
        )

    def test_import_creates_then_updates_rows(self):
        summary = import_holiday_data(
            self.data, "holidays.xlsx", office="India", year=2026
        )
        self.assertEqual(summary["parsed"], 2)
        self.assertEqual(summary["created"], 2)
        self.assertEqual(summary["updated"], 0)
        self.assertEqual(
            HolidayCalendar.objects.using("default").filter(
                office_location="India"
            ).count(),
            2,
        )

        renamed = _xlsx_bytes([("Holiday", "Date"), ("Holi festival", "3-Mar-2026")])
        summary = import_holiday_data(
            renamed, "holidays.xlsx", office="India", year=2026
        )
        self.assertEqual(summary["created"], 0)
        self.assertEqual(summary["updated"], 1)
        row = HolidayCalendar.objects.using("default").get(
            date=date(2026, 3, 3), office_location="India"
        )
        self.assertEqual(row.name, "Holi festival")

    def test_same_date_for_two_offices_is_allowed(self):
        import_holiday_data(self.data, "h.xlsx", office="India", year=2026)
        import_holiday_data(self.data, "h.xlsx", office="Sweden", year=2026)
        self.assertEqual(
            HolidayCalendar.objects.using("default").filter(
                date=date(2026, 1, 26)
            ).count(),
            2,
        )

    def test_year_filter_and_dry_run(self):
        summary = import_holiday_data(
            self.data, "h.xlsx", office="India", year=2025, dry_run=True
        )
        self.assertEqual(summary["parsed"], 0)
        self.assertEqual(HolidayCalendar.objects.using("default").count(), 0)

        summary = import_holiday_data(
            self.data, "h.xlsx", office="India", year=2026, dry_run=True
        )
        self.assertEqual(summary["parsed"], 2)
        self.assertEqual(HolidayCalendar.objects.using("default").count(), 0)


class HolidayMatrixImportTests(TestCase):
    def setUp(self):
        self.data = _xlsx_bytes(_matrix_rows())

    def _stored(self):
        return {
            (row.date, row.office_location): row.name
            for row in HolidayCalendar.objects.using("default").all()
        }

    def test_matrix_import_stores_office_rows_and_filters_year(self):
        summary = import_holiday_data(
            self.data, "matrix.xlsx", office="India - Noida", year=2027
        )
        self.assertEqual(summary["parsed"], 7)
        self.assertEqual(summary["created"], 7)
        self.assertEqual(summary["updated"], 0)
        stored = self._stored()
        self.assertEqual(len(stored), 7)
        self.assertEqual(
            stored[(date(2027, 1, 1), "India - Noida")],
            "New Year; Founders Day",
        )
        self.assertEqual(stored[(date(2027, 1, 1), "India - Gurugram")], "New Year")
        self.assertEqual(stored[(date(2027, 1, 1), "Punjab")], "New Year")
        self.assertEqual(stored[(date(2027, 3, 23), "Custom Label")], "Holi")
        self.assertFalse(any(year_row.year == 2028 for year_row in
                            HolidayCalendar.objects.using("default").all()))
        # Every stored row keeps its own calendar year in the year field.
        for row in HolidayCalendar.objects.using("default").all():
            self.assertEqual(row.year, row.date.year)

    def test_matrix_import_without_year_filter_keeps_other_years(self):
        summary = import_holiday_data(
            self.data, "matrix.xlsx", office="India - Noida", year=None
        )
        # 6 fully dated 2027 pairs + 2 fully dated 2028 pairs; the yearless
        # "20-May" row is skipped because no default year is available.
        self.assertEqual(summary["parsed"], 8)
        self.assertEqual(len(self._stored()), 8)
        self.assertEqual(
            self._stored()[(date(2028, 1, 1), "India - Noida")],
            "Next New Year",
        )

    def test_matrix_import_dry_run_writes_nothing(self):
        summary = import_holiday_data(
            self.data, "matrix.xlsx", office="India - Noida", year=2027,
            dry_run=True,
        )
        self.assertEqual(summary["parsed"], 7)
        self.assertEqual(HolidayCalendar.objects.using("default").count(), 0)

    def test_kk_and_variant_columns_store_canonical_offices(self):
        data = _xlsx_bytes(
            [
                ("Occasion", "Date", "Day", "KK", "DELHR"),
                ("Ugadi", "19-Mar-2027", "Friday", "√", "√"),
            ]
        )
        summary = import_holiday_data(
            data, "matrix.xlsx", office="India - Noida", year=2027
        )
        self.assertEqual(summary["created"], 2)
        self.assertEqual(
            self._stored(),
            {
                (date(2027, 3, 19), "India - Bengaluru"): "Ugadi",
                (date(2027, 3, 19), "India - Gurugram"): "Ugadi",
            },
        )

    def test_pair_file_still_uses_office_argument(self):
        data = _xlsx_bytes(
            [("Holiday", "Date"), ("Republic Day", "26-Jan-2027")]
        )
        summary = import_holiday_data(
            data, "pair.xlsx", office="Sweden - Stockholm", year=2027
        )
        self.assertEqual(summary["created"], 1)
        self.assertTrue(
            HolidayCalendar.objects.using("default").filter(
                date=date(2027, 1, 26),
                office_location="Sweden - Stockholm",
                name="Republic Day",
            ).exists()
        )


@skipUnless(
    os.path.exists(REAL_HOLIDAY_FILE),
    "Real Ericsson Holiday Calendar 2027 workbook not present",
)
class RealHolidayMatrixFileTests(TestCase):
    def test_real_2027_workbook_parses_noida_rows(self):
        data = Path(REAL_HOLIDAY_FILE).read_bytes()
        summary = import_holiday_data(
            data, "Holiday Calendar 2027.xlsx",
            office="India - Noida", year=2027,
        )
        self.assertGreater(summary["parsed"], 0)
        rows = HolidayCalendar.objects.using("default").filter(year=2027)
        self.assertEqual(summary["parsed"], rows.count())
        noida = rows.filter(office_location="India - Noida")
        self.assertGreater(noida.count(), 0)
        self.assertTrue(
            noida.filter(date=date(2027, 1, 1), name="New Year").exists()
        )
        # Footer totals and the weekly-off side table must not leak in.
        self.assertFalse(
            rows.filter(name__icontains="Total weekday").exists()
        )


class HolidayMasterImportTests(TestCase):
    """The uploaded calendar is also stored once per date for every user."""

    def test_import_saves_every_parsed_date_globally(self):
        data = _xlsx_bytes(
            [
                ("Holiday", "Date"),
                ("Republic Day", "26-Jan-2026"),
                ("Holi", "3-Mar-2026"),
            ]
        )
        summary = import_holiday_data(data, "h.xlsx", office="India", year=2026)
        self.assertEqual(summary["global"], 2)
        masters = list(HolidayMaster.objects.using("default").order_by("date"))
        self.assertEqual(
            [(row.date, row.name) for row in masters],
            [(date(2026, 1, 26), "Republic Day"), (date(2026, 3, 3), "Holi")],
        )

    def test_import_dry_run_writes_no_global_rows(self):
        data = _xlsx_bytes([("Holiday", "Date"), ("Republic Day", "26-Jan-2026")])
        import_holiday_data(
            data, "h.xlsx", office="India", year=2026, dry_run=True
        )
        self.assertFalse(HolidayMaster.objects.using("default").exists())

    def test_matrix_import_also_saves_global_calendar(self):
        summary = import_holiday_data(
            _xlsx_bytes(_matrix_rows()),
            "matrix.xlsx",
            office="India - Noida",
            year=2027,
        )
        self.assertGreater(summary["global"], 0)
        self.assertTrue(
            HolidayMaster.objects.using("default")
            .filter(date=date(2027, 1, 1))
            .exists()
        )

    def test_global_holiday_visible_for_every_office(self):
        HolidayMaster.objects.using("default").create(
            date=date(2026, 1, 26), name="Republic Day", year=2026
        )
        for office in ("", "India - Noida", "Sweden - Stockholm"):
            with self.subTest(office=office):
                mapping = holiday_map_for_range(
                    office, date(2026, 1, 1), date(2026, 1, 31)
                )
                self.assertEqual(mapping.get(date(2026, 1, 26)), "Republic Day")

    def test_office_specific_holiday_wins_over_global(self):
        HolidayMaster.objects.using("default").create(
            date=date(2026, 1, 26), name="Global Name", year=2026
        )
        HolidayCalendar.objects.using("default").create(
            date=date(2026, 1, 26),
            name="Office Name",
            office_location="India",
            year=2026,
        )
        mapping = holiday_map_for_range("India", date(2026, 1, 1), date(2026, 1, 31))
        self.assertEqual(mapping[date(2026, 1, 26)], "Office Name")


@skipUnless(
    os.path.exists(REAL_EGI_PDF),
    "Real EGI Holiday Calendar 2026 PDF not present",
)
class RealEgiPdfHolidayTests(TestCase):
    def test_real_2026_pdf_imports_matrix_rows(self):
        data = Path(REAL_EGI_PDF).read_bytes()
        summary = import_holiday_data(
            data, "EGI Holiday Calendar- Year 2026.pdf",
            office="India - Gurugram", year=2026,
        )
        self.assertGreaterEqual(summary["parsed"], 150)
        rows = HolidayCalendar.objects.using("default").filter(year=2026)
        self.assertEqual(summary["parsed"], rows.count())
        gurugram = rows.filter(office_location="India - Gurugram")
        self.assertTrue(
            gurugram.filter(date=date(2026, 1, 26), name="Republic Day").exists()
        )
        self.assertTrue(
            rows.filter(
                office_location="India - Noida",
                date=date(2026, 1, 1),
                name="New Year",
            ).exists()
        )
        # Footer totals and the weekly-off side table must not leak in.
        self.assertFalse(rows.filter(name__icontains="Total weekday").exists())

    def test_upload_view_accepts_pdf(self):
        user = _make_user("pdf-uploader", "Validator")
        user.office_location = "India - Gurugram"
        user.save(using="default")
        client = Client()
        client.force_login(user)
        upload = SimpleUploadedFile(
            "EGI Holiday Calendar- Year 2026.pdf",
            Path(REAL_EGI_PDF).read_bytes(),
            content_type="application/pdf",
        )
        resp = client.post(
            reverse("team_holiday_upload"),
            {"holiday_file": upload, "office": "India - Gurugram", "year": "2026"},
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertGreaterEqual(payload["parsed"], 150)


class SyncHolidaysCommandTests(TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.path = Path(self.tmpdir) / "holidays.xlsx"
        self.path.write_bytes(
            _xlsx_bytes([("Holiday", "Date"), ("Republic Day", "26-Jan-2026")])
        )

    def test_imports_from_file(self):
        call_command(
            "sync_holidays", file=str(self.path), office="India", year=2026
        )
        self.assertTrue(
            HolidayCalendar.objects.using("default")
            .filter(date=date(2026, 1, 26), office_location="India")
            .exists()
        )

    def test_dry_run_writes_nothing(self):
        call_command(
            "sync_holidays",
            file=str(self.path),
            office="India",
            year=2026,
            dry_run=True,
        )
        self.assertEqual(HolidayCalendar.objects.using("default").count(), 0)

    def test_requires_a_source(self):
        with self.assertRaises(CommandError):
            call_command("sync_holidays", office="India", url="")

    def test_url_source_uses_downloader(self):
        data = self.path.read_bytes()
        with mock.patch(
            "dashboard.utils.holiday_import.download_holiday_calendar",
            return_value=(data, "holidays.xlsx"),
        ) as downloader:
            call_command(
                "sync_holidays",
                url="https://example.invalid/calendar",
                cookie="session=abc",
                office="India",
                year=2026,
            )
        downloader.assert_called_once()
        self.assertEqual(
            HolidayCalendar.objects.using("default").count(),
            1,
        )


class HolidayDownloadTests(SimpleTestCase):
    def _response(self, payload):
        response = mock.MagicMock()
        response.read.return_value = payload
        response.headers = {"Content-Disposition": 'attachment; filename="Holidays.xlsx"'}
        response.__enter__.return_value = response
        return response

    def test_download_returns_bytes_and_filename(self):
        with mock.patch(
            "urllib.request.urlopen", return_value=self._response(b"payload")
        ) as urlopen:
            data, filename = download_holiday_calendar(
                "https://erilink.internal/calendar", cookie="session=abc"
            )
        self.assertEqual(data, b"payload")
        self.assertEqual(filename, "Holidays.xlsx")
        request = urlopen.call_args[0][0]
        self.assertEqual(request.get_header("Cookie"), "session=abc")

    def test_download_explains_login_requirement_on_403(self):
        error = urllib.error.HTTPError(
            "https://erilink.internal/calendar", 403, "Forbidden", {}, None
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(ValueError) as ctx:
                download_holiday_calendar("https://erilink.internal/calendar")
        self.assertIn("cookie", str(ctx.exception).lower())


class TeamCalendarPageTests(TestCase):
    def setUp(self):
        HolidayCalendar.objects.using("default").create(
            date=date(2026, 1, 26),
            name="Republic Day",
            office_location="India",
            year=2026,
        )
        self.validator = _make_user("cal-val", "Validator")
        self.validator.office_location = "India"
        self.validator.save(using="default")
        self.executor = _make_user("cal-exec", "Executor")
        self.validator_client = Client()
        self.validator_client.force_login(self.validator)
        self.executor_client = Client()
        self.executor_client.force_login(self.executor)

    def test_page_renders_month_weekends_and_holidays(self):
        resp = self.validator_client.get(
            reverse("team_availability"),
            {"month": "2026-01", "date": "2026-01-26", "office": "India"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "January 2026")
        self.assertContains(resp, "Weekend")
        self.assertContains(resp, "Republic Day")
        self.assertContains(resp, "ta-badge ta-badge-holiday")

    def test_weekend_day_reason_chip_and_legacy_redirect(self):
        resp = self.validator_client.get(
            reverse("team_availability"),
            {"month": "2026-01", "date": "2026-01-03", "office": "India"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "ta-reason-chip weekend")
        self.assertContains(resp, "All Available")

        legacy = self.validator_client.get(
            reverse("team_calendar"),
            {
                "month": "2026-01",
                "date": "2026-01-26",
                "office": "",
                "format": "json",
                "extra": "drop-me",
            },
        )
        self.assertEqual(legacy.status_code, 302)
        self.assertEqual(
            legacy["Location"],
            reverse("team_availability") + "?month=2026-01&date=2026-01-26&office=",
        )
        followed = self.validator_client.get(legacy["Location"])
        self.assertEqual(followed.status_code, 200)
        self.assertEqual(followed.context["selected_office"], "")
        self.assertContains(followed, "Republic Day")

    def test_executor_forbidden_and_anonymous_redirected(self):
        self.assertEqual(
            self.executor_client.get(reverse("team_calendar")).status_code, 403
        )
        self.assertEqual(
            self.executor_client.get(reverse("team_availability")).status_code,
            403,
        )
        expected_403 = {"error": "forbidden", "required_role": "Validator"}
        upload_resp = self.executor_client.post(
            reverse("team_holiday_upload"),
            {"office": "India", "year": "2026"},
        )
        self.assertEqual(upload_resp.status_code, 403)
        self.assertEqual(upload_resp.json(), expected_403)
        sync_resp = self.executor_client.post(
            reverse("team_holiday_sync"),
            data=json.dumps({"office": "India", "year": 2026}),
            content_type="application/json",
        )
        self.assertEqual(sync_resp.status_code, 403)
        self.assertEqual(sync_resp.json(), expected_403)

        for url_name in ("team_calendar", "team_availability"):
            resp = Client().get(reverse(url_name))
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login/", resp["Location"])


class HolidayUploadTests(TestCase):
    def setUp(self):
        self.validator = _make_user("up-val", "Validator")
        self.executor = _make_user("up-exec", "Executor")
        self.validator_client = Client()
        self.validator_client.force_login(self.validator)
        self.executor_client = Client()
        self.executor_client.force_login(self.executor)
        self.data = _xlsx_bytes(
            [("Holiday", "Date"), ("Republic Day", "26-Jan-2026")]
        )

    def _post(self, client, data=None, office="India"):
        upload = SimpleUploadedFile(
            "holidays.xlsx",
            data if data is not None else self.data,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        return client.post(
            reverse("team_holiday_upload"),
            {"holiday_file": upload, "office": office, "year": "2026"},
        )

    def test_validator_upload_imports(self):
        resp = self._post(self.validator_client)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["created"], 1)
        self.assertTrue(
            HolidayCalendar.objects.using("default")
            .filter(date=date(2026, 1, 26), office_location="India")
            .exists()
        )

    def test_executor_upload_forbidden(self):
        self.assertEqual(self._post(self.executor_client).status_code, 403)

    def test_missing_file_and_bad_file_rejected(self):
        resp = self.validator_client.post(reverse("team_holiday_upload"), {})
        self.assertEqual(resp.status_code, 400)

        resp = self._post(self.validator_client, data=b"\x00\x01not a workbook")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(HolidayCalendar.objects.using("default").count(), 0)

    def test_office_required(self):
        resp = self._post(self.validator_client, office="")
        self.assertEqual(resp.status_code, 400)


class AvailabilityDateWindowTests(TestCase):
    def setUp(self):
        self.validator = _make_user("win-val", "Validator")
        self.member = _make_user("win-member", "Executor")
        self.client.force_login(self.validator)

    def _post(self, day):
        return self.client.post(
            reverse("team_availability_bulk_update"),
            data={
                "date": day.isoformat(),
                "entries": [{"user_id": self.member.id, "status": "Available"}],
            },
            content_type="application/json",
        )

    def test_holiday_and_weekend_future_dates_allowed(self):
        today = timezone.localdate()
        # Find a Saturday at least 10 days ahead.
        saturday = today + timedelta(days=10)
        while not is_weekend(saturday):
            saturday += timedelta(days=1)
        self.assertEqual(self._post(saturday).status_code, 200)

        holiday = today + timedelta(days=20)
        while is_weekend(holiday):
            holiday += timedelta(days=1)
        HolidayCalendar.objects.using("default").create(
            date=holiday, name="Founders Day", office_location="India", year=holiday.year
        )
        self.assertEqual(self._post(holiday).status_code, 200)

    def test_plain_future_weekday_rejected(self):
        today = timezone.localdate()
        weekday = today + timedelta(days=14)
        while is_weekend(weekday):
            weekday += timedelta(days=1)
        resp = self._post(weekday)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("outside the allowed window", resp.json()["error"])

    def test_far_future_weekend_rejected(self):
        today = timezone.localdate()
        far = date(today.year + 2, 1, 1)
        while not is_weekend(far):
            far += timedelta(days=1)
        self.assertEqual(self._post(far).status_code, 400)


class HolidaySyncTests(TestCase):
    def setUp(self):
        self.year = date.today().year
        self.validator = _make_user("sync-val", "Validator")
        self.validator.office_location = "India"
        self.validator.save(using="default")
        self.executor = _make_user("sync-exec", "Executor")
        self.client.force_login(self.validator)
        self.executor_client = Client()
        self.executor_client.force_login(self.executor)
        self.url = "https://erilink.internal/holidays"
        self.env = {
            "ERICSSON_HOLIDAY_URL": self.url,
            "ERLINK_COOKIE": "session=abc",
            "ERLINK_COOKIE_FILE": "",
        }

    def _post(self, client=None, payload=None):
        if payload is None:
            payload = {"office": "India", "year": self.year}
        return (client or self.client).post(
            reverse("team_holiday_sync"),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_sync_downloads_and_imports_for_office(self):
        data = _xlsx_bytes(
            [
                ("Holiday", "Date"),
                ("Republic Day", f"26-Jan-{self.year}"),
                ("Founders Day", f"15-Mar-{self.year}"),
            ]
        )
        with mock.patch.dict(os.environ, self.env), mock.patch(
            "dashboard.utils.holiday_import.download_holiday_calendar",
            return_value=(data, "holidays.xlsx"),
        ) as downloader:
            resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["created"], 2)
        downloader.assert_called_once_with(self.url, cookie="session=abc")
        rows = HolidayCalendar.objects.using("default").filter(
            office_location="India", year=self.year
        )
        self.assertEqual(rows.count(), 2)
        self.assertTrue(
            rows.filter(date=date(self.year, 1, 26), name="Republic Day").exists()
        )
        self.assertTrue(
            rows.filter(date=date(self.year, 3, 15), name="Founders Day").exists()
        )

    def test_missing_env_url_returns_400(self):
        env = dict(self.env, ERICSSON_HOLIDAY_URL="")
        with mock.patch.dict(os.environ, env), mock.patch(
            "dashboard.utils.holiday_import.download_holiday_calendar"
        ) as downloader:
            resp = self._post()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("ERICSSON_HOLIDAY_URL", resp.json()["error"])
        downloader.assert_not_called()

    def test_missing_cookie_returns_400(self):
        env = dict(self.env, ERLINK_COOKIE="", ERLINK_COOKIE_FILE="")
        with mock.patch.dict(os.environ, env):
            resp = self._post()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("ERLINK_COOKIE", resp.json()["error"])

    def test_cookie_file_used_when_env_cookie_missing(self):
        data = _xlsx_bytes(
            [("Holiday", "Date"), ("Republic Day", f"26-Jan-{self.year}")]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_path = Path(tmpdir) / "cookies.txt"
            cookie_path.write_text(
                ".erilink.internal\tTRUE\t/\tTRUE\t0\tJSESSIONID\txyz\n",
                encoding="utf-8",
            )
            env = dict(
                self.env, ERLINK_COOKIE="", ERLINK_COOKIE_FILE=str(cookie_path)
            )
            with mock.patch.dict(os.environ, env), mock.patch(
                "dashboard.utils.holiday_import.download_holiday_calendar",
                return_value=(data, "holidays.xlsx"),
            ) as downloader:
                resp = self._post()
        self.assertEqual(resp.status_code, 200)
        downloader.assert_called_once_with(
            self.url, cookie="JSESSIONID=xyz"
        )

    def test_downloader_value_error_returns_400(self):
        with mock.patch.dict(os.environ, self.env), mock.patch(
            "dashboard.utils.holiday_import.download_holiday_calendar",
            side_effect=ValueError("ERIlink refused the download"),
        ):
            resp = self._post()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"], "ERIlink refused the download")

    def test_executor_forbidden_and_get_not_allowed(self):
        with mock.patch.dict(os.environ, self.env):
            resp = self._post(client=self.executor_client)
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(
                self.client.get(reverse("team_holiday_sync")).status_code, 405
            )

    def test_office_missing_and_user_has_no_office_returns_400(self):
        self.validator.office_location = ""
        self.validator.save(using="default")
        with mock.patch.dict(os.environ, self.env):
            resp = self._post(payload={"office": "", "year": self.year})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("office", resp.json()["error"].lower())

    def test_office_falls_back_to_user_office(self):
        data = _xlsx_bytes(
            [("Holiday", "Date"), ("Republic Day", f"26-Jan-{self.year}")]
        )
        with mock.patch.dict(os.environ, self.env), mock.patch(
            "dashboard.utils.holiday_import.download_holiday_calendar",
            return_value=(data, "holidays.xlsx"),
        ):
            resp = self._post(payload={"year": self.year})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["office"], "India")

    def test_year_filter_excludes_other_years(self):
        other_year = self.year - 1
        data = _xlsx_bytes(
            [
                ("Holiday", "Date"),
                ("Republic Day", f"26-Jan-{self.year}"),
                ("Founders Day", f"15-Mar-{self.year}"),
                ("Old Year Day", f"10-May-{other_year}"),
            ]
        )
        with mock.patch.dict(os.environ, self.env), mock.patch(
            "dashboard.utils.holiday_import.download_holiday_calendar",
            return_value=(data, "holidays.xlsx"),
        ):
            resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["created"], 2)
        rows = HolidayCalendar.objects.using("default").filter(
            office_location="India"
        )
        self.assertEqual(rows.count(), 2)
        self.assertFalse(rows.filter(year=other_year).exists())

    def test_invalid_year_returns_400(self):
        with mock.patch.dict(os.environ, self.env):
            for bad_year in ("not-a-year", 0, -5, True):
                resp = self._post(
                    payload={"office": "India", "year": bad_year}
                )
                self.assertEqual(resp.status_code, 400)
