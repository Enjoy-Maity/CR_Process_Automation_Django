"""Browser-level functional tests for the Team Availability page.

These drive the real page in Playwright's Chromium (the build under
``cr_process_automation/pw-browsers``) against Django's live server, so the
page JavaScript, fetch calls, CSRF handling and navigation links are exercised
end to end. They are skipped when no Chromium build is installed.

Run them on their own with a file-backed test database (the live server threads
otherwise deadlock the default in-memory SQLite shared-cache DB)::

    $env:DJANGO_TEST_DB_NAME = "test_db.sqlite3"
    python manage.py test Tests.dashboard.test_team_functional -v 2
"""

import json
import os
import re
import unittest
from datetime import timedelta
from io import BytesIO
from urllib.parse import parse_qs, urlencode, urlparse

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse
from django.utils import timezone

from dashboard.models import (
    HolidayCalendar,
    HolidayMaster,
    MasterCRDatabase,
    NIAMTicketGenerationTable,
    TeamAvailability,
    UserManagement,
)

from playwright.sync_api import expect

# Playwright's sync API runs an event loop in this thread; Django would
# otherwise refuse ORM calls with SynchronousOnlyOperation. This is the
# documented escape hatch for sync-API browser tests.
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")

BROWSER_PATH = os.environ.get("BROWSER_PATH", "")
BROWSER_AVAILABLE = bool(BROWSER_PATH) and os.path.exists(BROWSER_PATH)


def _xlsx_bytes(rows):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@unittest.skipUnless(
    BROWSER_AVAILABLE, "Playwright Chromium is not installed under pw-browsers"
)
@tag("browser")
class TeamAvailabilityFunctionalTests(StaticLiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from playwright.sync_api import sync_playwright

        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(
            executable_path=BROWSER_PATH, headless=True
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()

    def setUp(self):
        self.today = timezone.localdate()
        self.validator = UserManagement.objects.create_user(
            username="ta-browser-validator",
            email="ta-browser-validator@example.com",
            password="Pass#12345",
            role="Validator",
            employee_name="Browser Validator",
            office_location="India - Gurugram",
        )
        self.member = UserManagement.objects.create_user(
            username="ta-browser-exec",
            email="ta-browser-exec@example.com",
            password="Pass#12345",
            role="Executor",
            employee_name="Browser Exec",
        )
        self.context = self.browser.new_context(
            viewport={"width": 1440, "height": 900}
        )
        self.page = self.context.new_page()
        # Log in through the real login page so the session, device cookie and
        # single-device bookkeeping behave exactly like a user's browser.
        self.page.goto(self.live_server_url + reverse("login"))
        self.page.fill("#id_username", self.validator.username)
        self.page.fill("#id_password", "Pass#12345")
        with self.page.expect_navigation():
            self.page.click(".login-submit-btn")

    def tearDown(self):
        self.context.close()

    # -- helpers ---------------------------------------------------------
    def _page_url(self, **params):
        url = reverse("team_availability")
        if params:
            url += "?" + urlencode(params)
        return self.live_server_url + url

    def _open(self, **params):
        self.page.goto(self._page_url(**params))
        self.page.wait_for_load_state("load")
        return self.page

    def _member_row(self):
        return self.page.locator(f"tr[data-user-id='{self.member.id}']")

    def _create_holiday_for_today(self, name="Functional Warning Holiday"):
        return HolidayCalendar.objects.using("default").create(
            date=self.today,
            name=name,
            office_location="India - Gurugram",
            year=self.today.year,
        )

    def _isolate_from_polling(self):
        """Keep background polling from overwriting unsaved UI state.

        The JSON list branch defaults unsaved members to Available even on
        holidays/weekends, and applyEntries() overwrites non-dirty rows. Stub
        those poll responses with no entries so modal tests stay deterministic.
        """

        def handle(route):
            parsed = urlparse(route.request.url)
            if (
                parsed.path.endswith("/team/availability/")
                and parse_qs(parsed.query).get("format") == ["json"]
            ):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {"date": self.today.isoformat(), "entries": []}
                    ),
                )
            else:
                route.continue_()

        self.page.route("**/*", handle)

    # -- rendering -------------------------------------------------------
    def test_page_renders_calendar_grid_and_controls(self):
        page = self._open()
        self.assertEqual(page.locator(".ta-table th").count(), 7)
        self.assertEqual(page.locator(".ta-cell").count(), 42)
        self.assertTrue(page.locator("a[aria-label='Previous month']").is_visible())
        self.assertTrue(page.locator("a[aria-label='Next month']").is_visible())
        self.assertTrue(page.locator("#ta-office").is_visible())
        self.assertTrue(page.locator("#availability-date").is_visible())
        self.assertTrue(page.locator("#all-available-btn").is_visible())
        self.assertTrue(page.locator("#availability-submit-btn").is_visible())
        self.assertEqual(self._member_row().count(), 1)
        # EGI file import only: the ERIlink download button was removed.
        self.assertEqual(
            page.inner_text("#holiday-upload-btn").strip(), "Import EGI Holidays"
        )
        self.assertEqual(page.locator("#holiday-sync-btn").count(), 0)

    def test_calendar_marks_weekend_and_holiday(self):
        holiday_day = self.today.replace(day=10)
        HolidayCalendar.objects.using("default").create(
            date=holiday_day,
            name="Functional Holiday",
            office_location="India - Gurugram",
            year=holiday_day.year,
        )
        page = self._open()
        self.assertGreaterEqual(page.locator(".ta-badge-weekend").count(), 1)
        holiday_badges = page.locator(".ta-badge-holiday")
        self.assertGreaterEqual(holiday_badges.count(), 1)
        titles = holiday_badges.evaluate_all(
            "els => els.map(e => (e.getAttribute('title') || '') + e.textContent)"
        )
        self.assertTrue(any("Functional Holiday" in text for text in titles))

    # -- month navigation (regression: arrows used to keep the date param,
    #    which made the view ignore the requested month) -------------------
    def test_month_navigation_arrows_change_month(self):
        page = self._open()
        start_label = page.inner_text(".ta-month-label")

        page.click("a[aria-label='Next month']")
        page.wait_for_load_state("load")
        next_label = page.inner_text(".ta-month-label")
        self.assertNotEqual(next_label, start_label)

        page.click("a[aria-label='Previous month']")
        page.wait_for_load_state("load")
        self.assertEqual(page.inner_text(".ta-month-label"), start_label)

    # -- calendar cells --------------------------------------------------
    def test_calendar_day_click_selects_day(self):
        page = self._open()
        cell = page.locator(".ta-cell:not(.is-out)").nth(10)
        href = cell.get_attribute("href")
        expected = parse_qs(urlparse(href).query)["date"][0]
        cell.click()
        page.wait_for_load_state("load")
        self.assertEqual(page.inner_text(".ta-day-head h3"), expected)
        self.assertIn("is-selected", page.locator(".ta-cell.is-selected").first.get_attribute("class"))

    # -- GET filters -----------------------------------------------------
    def test_office_filter_change_reloads_with_office(self):
        page = self._open()
        with page.expect_navigation():
            page.select_option("#ta-office", "India - Noida")
        self.assertEqual(page.input_value("#ta-office"), "India - Noida")
        self.assertIn("India - Noida", page.inner_text(".ta-upload-title"))

    def test_date_input_change_reloads_with_day(self):
        page = self._open()
        target = self.today.replace(day=1)
        with page.expect_navigation():
            page.fill("#availability-date", target.isoformat())
            page.dispatch_event("#availability-date", "change")
        self.assertEqual(page.inner_text(".ta-day-head h3"), target.isoformat())

    # -- availability editing -------------------------------------------
    def test_all_available_sets_every_row(self):
        page = self._open()
        page.click("#all-available-btn")
        checked = self._member_row().locator(
            "input.availability-status:checked"
        ).evaluate_all("els => els.map(e => e.value)")
        self.assertEqual(checked, ["Available"])
        self.assertIn(
            "All set to Available locally", page.inner_text("#availability-save-status")
        )
        self.assertGreaterEqual(page.locator("#availability-toasts .ta-toast").count(), 1)

    def test_submit_persists_availability(self):
        page = self._open()
        row = self._member_row()
        row.locator("label:has(input[value='Absent'])").click()
        row.locator(".availability-note").fill("Functional test note")
        page.click("#availability-submit-btn")
        expect(page.locator("#availability-save-status")).to_contain_text(
            "Saved", timeout=15000
        )
        saved = TeamAvailability.objects.using("default").get(
            user=self.member, date=self.today
        )
        self.assertEqual(saved.status, "Absent")
        self.assertEqual(saved.note, "Functional test note")

    def test_dirty_note_survives_remote_update(self):
        page = self._open()
        row = self._member_row()
        row.locator(".availability-note").fill("local edit")
        page.evaluate(
            "(uid) => window.TeamAvailability.applyEntries("
            "[{user_id: uid, status: 'Absent', note: 'remote note'}])",
            self.member.id,
        )
        self.assertEqual(row.locator(".availability-note").input_value(), "local edit")
        self.assertTrue(page.locator("#availability-remote-hint").is_visible())

    # -- holiday tools ---------------------------------------------------
    def test_holiday_upload_requires_file(self):
        page = self._open()
        page.click("#holiday-upload-btn")
        self.assertEqual(page.inner_text("#holiday-status"), "Choose a file first.")

    def test_holiday_upload_imports_excel(self):
        target = self.today.replace(month=1, day=26)
        page = self._open()
        page.set_input_files(
            "#holiday-file",
            files=[
                {
                    "name": "functional-holidays.xlsx",
                    "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "buffer": _xlsx_bytes(
                        [
                            ("Holiday", "Date"),
                            ("Functional Upload Day", target.strftime("%d-%b-%Y")),
                        ]
                    ),
                }
            ],
        )
        page.click("#holiday-upload-btn")
        expect(page.locator("#holiday-status")).to_contain_text("Imported", timeout=15000)
        self.assertTrue(
            HolidayCalendar.objects.using("default")
            .filter(
                date=target,
                office_location="India - Gurugram",
                name="Functional Upload Day",
            )
            .exists()
        )
        # The same upload feeds the shared global calendar.
        self.assertTrue(
            HolidayMaster.objects.using("default").filter(date=target).exists()
        )

    def test_holiday_file_picker_shows_chosen_filename(self):
        page = self._open()
        expect(page.locator("#holiday-file-name")).to_have_text("No file selected")
        page.set_input_files(
            "#holiday-file",
            files=[
                {
                    "name": "holidays.xlsx",
                    "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "buffer": _xlsx_bytes(
                        [("Holiday", "Date"), ("Picker Day", "26-Jan-2026")]
                    ),
                }
            ],
        )
        expect(page.locator("#holiday-file-name")).to_have_text("holidays.xlsx")

    # -- non-working-day warning ------------------------------------------
    def test_holiday_warning_cancel_reverts(self):
        self._create_holiday_for_today()
        self._isolate_from_polling()
        page = self._open(
            date=self.today.isoformat(), office="India - Gurugram"
        )
        self.assertEqual(
            page.get_attribute("#team-availability-root", "data-day-category"),
            "holiday",
        )
        row = self._member_row()
        expect(row.locator("input[value='Absent']")).to_be_checked()

        page.click("#all-available-btn")
        expect(page.locator("#ta-holiday-warning")).to_be_visible()
        warning_text = page.locator("#ta-warning-text")
        expect(warning_text).to_contain_text("holiday")
        expect(warning_text).to_contain_text("Do you still want to proceed?")

        page.click("#ta-warning-cancel")
        expect(page.locator("#ta-holiday-warning")).to_be_hidden()
        expect(row.locator("input[value='Absent']")).to_be_checked()

    def test_holiday_warning_proceed_applies(self):
        self._create_holiday_for_today()
        self._isolate_from_polling()
        page = self._open(
            date=self.today.isoformat(), office="India - Gurugram"
        )
        row = self._member_row()
        expect(row.locator("input[value='Absent']")).to_be_checked()

        page.click("#all-available-btn")
        expect(page.locator("#ta-holiday-warning")).to_be_visible()
        page.click("#ta-warning-proceed")

        expect(page.locator("#ta-holiday-warning")).to_be_hidden()
        expect(row.locator("input[value='Available']")).to_be_checked()
        expect(page.locator("#availability-save-status")).to_contain_text(
            "Available"
        )

    # -- analysis day-type filter ------------------------------------------
    def test_analysis_day_type_switch_updates_caption(self):
        page = self.page
        page.goto(
            self.live_server_url + reverse("team_availability_analysis")
        )
        page.wait_for_selector("#availability-daytype-buttons")
        holiday_btn = page.locator(
            "#availability-daytype-buttons [data-day-type='holiday']"
        )

        api_path = reverse("team_availability_analysis_data")
        with page.expect_response(
            lambda resp: api_path in resp.url and "day_type=holiday" in resp.url,
            timeout=15000,
        ) as response_info:
            holiday_btn.click()

        self.assertEqual(response_info.value.status, 200)
        self.assertIn(
            "active", (holiday_btn.get_attribute("class") or "").split()
        )
        caption = page.locator("#analysis-range-caption")
        # Date range only: a single date when start == end (Today / one day).
        expect(caption).to_have_text(
            re.compile(r"^\d{1,2}-[A-Z][a-z]{2}-\d{4}$"),
            timeout=15000,
        )
        expect(page.locator("#analysis-daytype-chip")).to_contain_text(
            "Holidays (", timeout=15000
        )

    def test_analysis_date_picker_shifts_window(self):
        page = self.page
        page.goto(
            self.live_server_url + reverse("team_availability_analysis")
        )
        page.wait_for_selector("#analysis-date")
        caption = page.locator("#analysis-range-caption")
        expect(caption).to_contain_text(
            str(self.today.day) + "-" + self.today.strftime("%b-%Y"),
            timeout=15000,
        )

        target = self.today - timedelta(days=40)
        api_path = reverse("team_availability_analysis_data")
        with page.expect_response(
            lambda resp: api_path in resp.url
            and f"date={target.isoformat()}" in resp.url,
            timeout=15000,
        ) as response_info:
            page.fill("#analysis-date", target.isoformat())
            page.dispatch_event("#analysis-date", "change")

        self.assertEqual(response_info.value.status, 200)
        expect(caption).to_contain_text(
            str(target.day) + "-" + target.strftime("%b-%Y"), timeout=15000
        )

    def test_cr_history_interval_buttons_stay_enabled(self):
        page = self.page
        page.goto(self.live_server_url + reverse("cr_history"))
        page.wait_for_selector(".history-range-checkbox")
        boxes = page.locator(".history-range-checkbox")
        self.assertEqual(boxes.count(), 4)
        for index in range(4):
            self.assertTrue(boxes.nth(index).is_enabled())

        # Selecting one period keeps every other period usable.
        page.locator(".history-range-option").nth(0).click()
        self.assertTrue(boxes.nth(0).is_checked())
        for index in range(4):
            self.assertTrue(boxes.nth(index).is_enabled())

        # Picking a date unchecks periods but never disables them.
        page.fill("#crhistorydate", self.today.isoformat())
        page.dispatch_event("#crhistorydate", "change")
        for index in range(4):
            self.assertFalse(boxes.nth(index).is_checked())
            self.assertTrue(boxes.nth(index).is_enabled())

        # Checking a period again clears the date.
        page.locator(".history-range-option").nth(1).click()
        self.assertTrue(boxes.nth(1).is_checked())
        self.assertEqual(page.input_value("#crhistorydate"), "")

    def test_cr_history_sorts_execution_date_ascending_by_default(self):
        page = self.page
        page.goto(self.live_server_url + reverse("cr_history"))
        page.wait_for_selector("#history-cr-table-body")
        page.add_script_tag(content="""
            HISTORY_ROWS = [
                {id: 1, execution_date: '29-12-2026', cr_no: 'CR2002'},
                {id: 2, execution_date: '27-12-2026', cr_no: 'CR1001'},
                {id: 3, execution_date: '28-12-2026', cr_no: 'CR3003'}
            ];
            renderHistoryTable(HISTORY_ROWS);
        """)
        first_row_date = page.locator("#history-cr-table-body tr").nth(0).locator("td").nth(0)
        self.assertEqual(first_row_date.inner_text(), "27-12-2026")
        header = page.locator('th[data-sort-key="execution_date"]')
        self.assertEqual(header.get_attribute("aria-sort"), "ascending")

        # Clicking the header flips the order to descending.
        header.locator(".history-sort-btn").click()
        self.assertEqual(header.get_attribute("aria-sort"), "descending")
        self.assertEqual(
            page.locator("#history-cr-table-body tr").nth(0).locator("td").nth(0).inner_text(),
            "29-12-2026",
        )

    def test_cr_history_cache_serves_repeats_and_expires(self):
        page = self.page
        page.goto(self.live_server_url + reverse("cr_history"))
        page.wait_for_selector("#history-cr-table-body")
        page.add_script_tag(content="""
            writeHistoryCache('demo-key', [{id: 1}, {id: 2}], 'cached message');
            const hit = readHistoryCache('demo-key');
            document.getElementById('history-cr-table-meta').textContent =
                hit ? 'HIT ' + hit.rows.length + ' ' + hit.message : 'MISS';
        """)
        self.assertEqual(
            page.locator("#history-cr-table-meta").inner_text(),
            "HIT 2 cached message",
        )

        page.add_script_tag(content="""
            HISTORY_CACHE.get('demo-key').timestamp =
                Date.now() - (HISTORY_CACHE_TTL_MS + 1000);
            document.getElementById('history-cr-table-meta').textContent =
                readHistoryCache('demo-key') ? 'STILL CACHED' : 'EXPIRED';
        """)
        self.assertEqual(
            page.locator("#history-cr-table-meta").inner_text(), "EXPIRED"
        )

    def test_night_spoc_page_shows_planned_crs_and_niam_tickets(self):
        execution_date = self.today + timedelta(days=1)
        MasterCRDatabase.objects.using("default").create(
            cr_no="CR-NSPOC-1",
            execution_date=execution_date,
            region="north",
            circle="DL",
            priority="High",
            risk="Low",
            activity_description="Night SPOC demo",
        )
        NIAMTicketGenerationTable.objects.using("default").create(
            execution_date=execution_date,
            sr_or_change_number="SR-NSPOC-1",
            activity_title="NIAM demo",
            niam_ticket_status="Pending",
        )

        page = self.page
        page.goto(self.live_server_url + reverse("night_spoc"))
        crs_panel = page.locator("#night-spoc-crs-panel")
        niam_panel = page.locator("#night-spoc-niam-panel")
        expect(crs_panel).to_contain_text("CR-NSPOC-1", timeout=15000)
        expect(niam_panel).to_contain_text("SR-NSPOC-1", timeout=15000)
        expect(niam_panel).to_contain_text("Pending", timeout=15000)

    def test_team_availability_marks_global_holidays(self):
        weekdays = []
        cursor = self.today.replace(day=1)
        while len(weekdays) < 2:
            if cursor.weekday() < 5:
                weekdays.append(cursor)
            cursor += timedelta(days=1)
        global_day, office_day = weekdays
        HolidayMaster.objects.using("default").create(
            date=global_day, name="Global Holiday", year=global_day.year
        )
        HolidayCalendar.objects.using("default").create(
            date=office_day,
            name="Office Holiday",
            office_location="India - Gurugram",
            year=office_day.year,
        )

        page = self._open(office="Poland - Warsaw")
        self.assertGreaterEqual(page.locator(".ta-badge-global").count(), 1)
        chips = page.locator(".ta-holiday-chips")
        expect(chips).to_contain_text("(global)", timeout=15000)

        # A selected office with its own calendar hides global-only holidays.
        page = self._open(office="India - Gurugram")
        expect(page.locator(".ta-holiday-chips")).to_contain_text(
            "Office Holiday", timeout=15000
        )
        self.assertEqual(page.locator(".ta-badge-global").count(), 0)

    # -- live updates ----------------------------------------------------
    def test_live_indicator_falls_back_to_polling(self):
        page = self._open()
        expect(page.locator("#availability-live-indicator")).to_have_text(
            "Polling", timeout=15000
        )
