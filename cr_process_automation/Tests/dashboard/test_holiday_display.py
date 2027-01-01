"""Tests for office vs global holiday attribution and display."""

from datetime import date

from django.test import Client, TestCase
from django.urls import reverse

from dashboard.models import HolidayCalendar, HolidayMaster, UserManagement
from dashboard.utils.working_days import (
    holiday_map_for_range,
    holiday_source_map,
)


def _make_calendar_row(day, name, office):
    return HolidayCalendar.objects.using("default").create(
        date=day,
        name=name,
        office_location=office,
        year=day.year,
    )


def _make_master_row(day, name):
    return HolidayMaster.objects.using("default").create(
        date=day,
        name=name,
        year=day.year,
    )


class HolidaySourceMapTests(TestCase):
    def setUp(self):
        self.start = date(2026, 3, 1)
        self.end = date(2026, 3, 31)
        self.d_office = date(2026, 3, 2)
        self.d_global = date(2026, 3, 3)
        self.d_both = date(2026, 3, 4)
        self.d_other = date(2026, 3, 5)
        self.d_other_and_global = date(2026, 3, 6)

        _make_calendar_row(self.d_office, "Noida Holiday", "India - Noida")
        _make_master_row(self.d_global, "Global Holiday")
        _make_master_row(self.d_both, "Global Both")
        _make_calendar_row(self.d_both, "Noida Both", "india - noida")
        _make_calendar_row(
            self.d_other, "Stockholm Holiday", "Sweden - Stockholm"
        )
        _make_master_row(self.d_other_and_global, "Global Shared")
        _make_calendar_row(
            self.d_other_and_global, "Stockholm Shared", "Sweden - Stockholm"
        )

    def test_office_only_is_office(self):
        sources = holiday_source_map("India - Noida", self.start, self.end)
        self.assertEqual(sources[self.d_office], "office")

    def test_global_only_is_ignored_when_office_has_rows(self):
        sources = holiday_source_map("India - Noida", self.start, self.end)
        self.assertNotIn(self.d_global, sources)

    def test_both_is_office_and_office_match_is_case_insensitive(self):
        sources = holiday_source_map("INDIA - NOIDA", self.start, self.end)
        self.assertEqual(sources[self.d_both], "office")
        self.assertEqual(sources[self.d_office], "office")

    def test_other_office_row_not_attributed_to_selected_office(self):
        # With no rows for the selected office, only the shared calendar is
        # shown - another office's specific holiday stays hidden.
        sources = holiday_source_map("Poland - Warsaw", self.start, self.end)
        self.assertNotIn(self.d_other, sources)
        self.assertEqual(sources[self.d_global], "global")
        self.assertEqual(sources[self.d_other_and_global], "global")
        self.assertNotIn(self.d_office, sources)

    def test_empty_office_counts_any_office_row(self):
        for office in ("", None):
            sources = holiday_source_map(office, self.start, self.end)
            self.assertEqual(sources[self.d_office], "office")
            self.assertEqual(sources[self.d_other], "office")
            self.assertEqual(sources[self.d_other_and_global], "office")
            self.assertEqual(sources[self.d_global], "global")
            self.assertEqual(sources[self.d_both], "office")

    def test_absent_and_range_keys_match_holiday_map(self):
        sources = holiday_source_map("India - Noida", self.start, self.end)
        self.assertNotIn(date(2026, 3, 10), sources)
        self.assertEqual(
            set(sources),
            set(holiday_map_for_range("India - Noida", self.start, self.end)),
        )
        narrow = holiday_source_map("India - Noida", self.d_global, self.d_global)
        self.assertEqual(narrow, {})
        fallback = holiday_source_map("Poland - Warsaw", self.d_global, self.d_global)
        self.assertEqual(fallback, {self.d_global: "global"})


class TeamAvailabilityHolidayDisplayTests(TestCase):
    def setUp(self):
        self.validator = UserManagement.objects.db_manager("default").create_user(
            username="holiday-display-val",
            password="test-pass-123",
            role="Validator",
            email="holiday-display-val@example.com",
            office_location="India - Noida",
        )
        self.client = Client()
        self.client.force_login(self.validator)

        self.d_global = date(2026, 3, 11)  # Wednesday
        self.d_office = date(2026, 3, 12)  # Thursday
        self.d_both = date(2026, 3, 13)  # Friday

        _make_master_row(self.d_global, "Global Only Day")
        _make_calendar_row(self.d_office, "Noida Office Day", "India - Noida")
        _make_master_row(self.d_both, "Master Overlap")
        _make_calendar_row(self.d_both, "Office Overlap", "India - Noida")

    def _get_page(self, day, office):
        resp = self.client.get(
            reverse("team_availability"),
            {
                "month": "2026-03",
                "date": day.isoformat(),
                "office": office,
            },
        )
        self.assertEqual(resp.status_code, 200)
        return resp

    def _cell(self, resp, day):
        for week in resp.context["weeks"]:
            for cell in week:
                if cell["day"] == day:
                    return cell
        self.fail(f"{day} not found on grid")

    def test_global_holiday_renders_global_marker_on_cell_and_chip(self):
        # The global calendar is the fallback for offices without their own rows.
        resp = self._get_page(self.d_global, "Poland - Warsaw")
        cell = self._cell(resp, self.d_global)
        self.assertEqual(cell["reason"], "Global Only Day")
        self.assertEqual(cell["holiday_source"], "global")
        self.assertContains(
            resp,
            '<span class="ta-badge ta-badge-holiday ta-badge-global" '
            'title="Global Only Day (global)">Global Only Day (global)</span>',
        )
        self.assertContains(
            resp,
            '<span class="ta-badge ta-badge-holiday ta-badge-global" '
            'title="Global Only Day (global)">11 Mar · Global Only Day (global)</span>',
        )
        # holidays_in_view keeps its original (day, name) shape.
        self.assertIn((self.d_global, "Global Only Day"), resp.context["holidays_in_view"])

    def test_office_holiday_renders_normal_badge(self):
        resp = self._get_page(self.d_office, "India - Noida")
        cell = self._cell(resp, self.d_office)
        self.assertEqual(cell["reason"], "Noida Office Day")
        self.assertEqual(cell["holiday_source"], "office")
        self.assertContains(
            resp,
            '<span class="ta-badge ta-badge-holiday" '
            'title="Noida Office Day">Noida Office Day</span>',
        )
        self.assertContains(
            resp,
            '<span class="ta-badge ta-badge-holiday" '
            'title="Noida Office Day">12 Mar · Noida Office Day</span>',
        )
        # Only 11 Mar (cell + chip) is global on this grid; 12 Mar is not.
        self.assertEqual(
            resp.content.count(b"ta-badge-holiday ta-badge-global"), 0
        )

    def test_mumbai_uses_pune_maharashtra_calendar(self):
        from dashboard.utils.office_mapping import office_calendar_names

        self.assertEqual(
            set(office_calendar_names("India - Mumbai")),
            {"India - Pune", "India - Mumbai"},
        )
        self.assertEqual(office_calendar_names("India - Noida"), ("India - Noida",))

        day = date(2026, 3, 16)
        _make_calendar_row(day, "Maharashtra Holiday", "India - Pune")
        self.assertEqual(
            holiday_map_for_range("India - Mumbai", day, day),
            {day: "Maharashtra Holiday"},
        )
        self.assertEqual(
            holiday_source_map("India - Mumbai", day, day), {day: "office"}
        )

    def test_global_only_hidden_when_office_has_calendar(self):
        # The reported bug: Pongal/Makar Sankranti appeared for Noida only
        # because they were in the shared calendar.
        resp = self._get_page(self.d_global, "India - Noida")
        cell = self._cell(resp, self.d_global)
        self.assertIsNone(cell["reason"])
        self.assertEqual(cell["holiday_source"], "")
        self.assertNotContains(resp, "Global Only Day")

    def test_both_office_and_global_uses_office_badge(self):
        resp = self._get_page(self.d_both, "India - Noida")
        cell = self._cell(resp, self.d_both)
        self.assertEqual(cell["reason"], "Office Overlap")
        self.assertEqual(cell["holiday_source"], "office")
        self.assertContains(
            resp,
            '<span class="ta-badge ta-badge-holiday" '
            'title="Office Overlap">Office Overlap</span>',
        )
        self.assertNotContains(resp, "Master Overlap")

    def test_selected_office_with_no_rows_still_shows_global_holidays(self):
        office = "Poland - Warsaw"
        self.assertFalse(
            HolidayCalendar.objects.using("default")
            .filter(office_location=office)
            .exists()
        )
        resp = self._get_page(self.d_global, office)
        global_cell = self._cell(resp, self.d_global)
        self.assertEqual(global_cell["reason"], "Global Only Day")
        self.assertEqual(global_cell["holiday_source"], "global")
        self.assertContains(
            resp,
            '<span class="ta-badge ta-badge-holiday ta-badge-global" '
            'title="Global Only Day (global)">11 Mar · Global Only Day (global)</span>',
        )

        # Another office's specific holiday is not shown for this office.
        office_cell = self._cell(resp, self.d_office)
        self.assertIsNone(office_cell["reason"])
        self.assertEqual(office_cell["holiday_source"], "")
