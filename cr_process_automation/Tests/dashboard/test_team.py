"""Tests for Team Management: availability entry, bulk upsert, analysis and WS."""

import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from dashboard.Team.consumers import TeamAvailabilityConsumer
from dashboard.Team.views import OFFICE_LOCATIONS
from dashboard.models import HolidayCalendar, TeamAvailability, UserManagement


class TeamAvailabilityBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.validator = UserManagement.objects.create_user(
            username="ta-validator",
            email="ta-validator@example.com",
            password="Pass#12345",
            role="Validator",
            employee_name="Val One",
        )
        cls.admin = UserManagement.objects.create_user(
            username="ta-admin",
            email="ta-admin@example.com",
            password="Pass#12345",
            role="Admin",
            employee_name="Adm One",
        )
        cls.member_a = UserManagement.objects.create_user(
            username="ta-exec-a",
            email="ta-exec-a@example.com",
            password="Pass#12345",
            role="Executor",
            employee_name="Exec A",
        )
        cls.member_b = UserManagement.objects.create_user(
            username="ta-spoc-b",
            email="ta-spoc-b@example.com",
            password="Pass#12345",
            role="Night-SPOC",
            employee_name="Spoc B",
        )
        cls.inactive = UserManagement.objects.create_user(
            username="ta-inactive",
            email="ta-inactive@example.com",
            password="Pass#12345",
            role="Executor",
            is_active=False,
        )

    def make_client_for(self, user):
        from django.test import Client

        client = Client()
        client.force_login(user)
        return client


class TeamAvailabilityBulkUpdateTests(TeamAvailabilityBase):
    def setUp(self):
        self.client.force_login(self.validator)
        self.url = reverse("team_availability_bulk_update")
        self.day = timezone.localdate().isoformat()

    def _post(self, payload):
        return self.client.post(
            self.url, data=json.dumps(payload), content_type="application/json"
        )

    def _row(self, user, day=None):
        return TeamAvailability.objects.using("default").get(
            user=user, date=day or self.day
        )

    def test_first_save_creates_then_second_save_updates_same_row(self):
        first = self._post(
            {
                "date": self.day,
                "entries": [
                    {"user_id": self.member_a.id, "status": "Absent", "note": "Sick"}
                ],
            }
        )
        self.assertEqual(first.status_code, 200)
        body = first.json()
        self.assertEqual(body["date"], self.day)
        self.assertEqual(body["updated"], 1)
        self.assertIn("statuses", body)
        self.assertEqual(TeamAvailability.objects.using("default").count(), 1)

        row = self._row(self.member_a)
        self.assertEqual(row.status, "Absent")
        self.assertEqual(row.note, "Sick")
        self.assertEqual(row.updated_by_id, self.validator.id)

        second = self._post(
            {
                "date": self.day,
                "entries": [
                    {"user_id": self.member_a.id, "status": "Buffer", "note": "Half day"}
                ],
            }
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(TeamAvailability.objects.using("default").count(), 1)

        updated = self._row(self.member_a)
        self.assertEqual(updated.pk, row.pk)
        self.assertEqual(updated.status, "Buffer")
        self.assertEqual(updated.note, "Half day")

    def test_unique_constraint_enforced_at_database_level(self):
        from datetime import date

        day = date.fromisoformat(self.day)
        TeamAvailability.objects.using("default").create(
            user=self.member_a, date=day, status="Available"
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic(using="default"):
                TeamAvailability.objects.using("default").create(
                    user=self.member_a, date=day, status="Absent"
                )

    def test_all_four_statuses_accepted(self):
        users = [self.member_a, self.member_b, self.admin, self.validator]
        statuses = ["Available", "Absent", "Buffer", "Training"]
        entries = [
            {"user_id": u.id, "status": st, "note": f"note-{st}"}
            for u, st in zip(users, statuses)
        ]
        resp = self._post({"date": self.day, "entries": entries})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["updated"], 4)
        for u, st in zip(users, statuses):
            self.assertEqual(self._row(u).status, st)

    def test_note_optional_defaults_to_blank(self):
        resp = self._post(
            {
                "date": self.day,
                "entries": [{"user_id": self.member_a.id, "status": "Available"}],
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._row(self.member_a).note, "")

    def test_invalid_status_returns_400(self):
        for bad_status in ("Holiday", "available", "", None, 123):
            with self.subTest(status=bad_status):
                resp = self._post(
                    {
                        "date": self.day,
                        "entries": [
                            {"user_id": self.member_a.id, "status": bad_status}
                        ],
                    }
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())
        self.assertEqual(TeamAvailability.objects.using("default").count(), 0)

    def test_invalid_date_returns_400(self):
        for bad_date in ("not-a-date", "2026-02-30", "", None, 20261223):
            with self.subTest(date=bad_date):
                resp = self._post(
                    {
                        "date": bad_date,
                        "entries": [
                            {"user_id": self.member_a.id, "status": "Available"}
                        ],
                    }
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())
        missing = self._post(
            {"entries": [{"user_id": self.member_a.id, "status": "Available"}]}
        )
        self.assertEqual(missing.status_code, 400)

    def test_invalid_user_returns_400_without_partial_writes(self):
        cases = [
            [{"user_id": 999999, "status": "Available"}],
            [{"user_id": self.inactive.id, "status": "Available"}],
            [{"user_id": None, "status": "Available"}],
            [{"user_id": True, "status": "Available"}],
            [{"user_id": "abc", "status": "Available"}],
            [{"status": "Available"}],
        ]
        for bad_entries in cases:
            with self.subTest(entries=bad_entries):
                # Pair with a valid entry to prove the whole batch is rejected.
                resp = self._post(
                    {
                        "date": self.day,
                        "entries": bad_entries
                        + [{"user_id": self.member_b.id, "status": "Available"}],
                    }
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())
        self.assertEqual(TeamAvailability.objects.using("default").count(), 0)

    def test_empty_or_malformed_entries_and_body_return_400(self):
        payloads = [
            {"date": self.day, "entries": []},
            {"date": self.day, "entries": {}},
            {"date": self.day, "entries": None},
            {"date": self.day},
            {"date": self.day, "entries": ["not-a-dict"]},
            [],
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                resp = self._post(payload)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())

        invalid_json = self.client.post(
            self.url, data="{broken", content_type="application/json"
        )
        self.assertEqual(invalid_json.status_code, 400)

    def test_note_longer_than_255_returns_400(self):
        resp = self._post(
            {
                "date": self.day,
                "entries": [
                    {
                        "user_id": self.member_a.id,
                        "status": "Available",
                        "note": "x" * 256,
                    }
                ],
            }
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(TeamAvailability.objects.using("default").count(), 0)

    def test_non_post_method_returns_405(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_bulk_update_broadcasts_after_commit(self):
        mock_layer = MagicMock()
        mock_layer.group_send = AsyncMock(return_value=None)
        day = (timezone.localdate() + timedelta(days=1)).isoformat()
        entries = [
            {"user_id": self.member_a.id, "status": "Training", "note": "Course"},
            {"user_id": self.member_b.id, "status": "Absent", "note": ""},
        ]
        with patch(
            "dashboard.Team.views.get_channel_layer", return_value=mock_layer
        ):
            resp = self._post({"date": day, "entries": entries})

        self.assertEqual(resp.status_code, 200)
        mock_layer.group_send.assert_called_once()
        args, kwargs = mock_layer.group_send.call_args
        group_name = args[0] if args else kwargs.get("group")
        message = args[1] if len(args) > 1 else kwargs.get("message")

        self.assertEqual(group_name, f"team_availability_{day}")
        self.assertEqual(message["type"], "availability.update")
        payload = message["payload"]
        self.assertEqual(payload["date"], day)
        self.assertEqual(payload["updated_by"], self.validator.username)
        self.assertIn("at", payload)
        self.assertEqual(payload["entries"], entries)
        self.assertNotIn("client_nonce", payload)
        # Rows are committed and readable once the request completes.
        self.assertEqual(
            TeamAvailability.objects.using("default").filter(date=day).count(), 2
        )

    def test_validation_failure_does_not_broadcast(self):
        mock_layer = MagicMock()
        mock_layer.group_send = AsyncMock(return_value=None)
        with patch(
            "dashboard.Team.views.get_channel_layer", return_value=mock_layer
        ):
            resp = self._post(
                {
                    "date": self.day,
                    "entries": [{"user_id": self.member_a.id, "status": "Nope"}],
                }
            )
        self.assertEqual(resp.status_code, 400)
        mock_layer.group_send.assert_not_called()

    def test_user_id_bounds_rejected(self):
        too_big = 9223372036854775807
        for bad_uid in (
            0,
            -1,
            too_big + 1,
            str(too_big + 1),
            "9" * 19 + "9",
            "0",
            "-5",
        ):
            with self.subTest(user_id=bad_uid):
                resp = self._post(
                    {
                        "date": self.day,
                        "entries": [{"user_id": bad_uid, "status": "Available"}],
                    }
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())
        self.assertEqual(TeamAvailability.objects.using("default").count(), 0)

    def test_date_format_and_reasonable_range_enforced_on_api(self):
        today = timezone.localdate()
        # A plain weekday beyond tomorrow: weekends are now allowed ahead.
        plain_future = today + timedelta(days=2)
        while plain_future.weekday() >= 5:
            plain_future += timedelta(days=1)
        for bad_date in (
            today.strftime("%Y%m%d"),  # compact YYYYMMDD accepted by fromisoformat
            f"{today.isocalendar()[0]}-W{today.isocalendar()[1]:02d}-1",
            "2026-1-5",
            "23/12/2026",
            plain_future.isoformat(),
            (today - timedelta(days=5 * 365 + 1)).isoformat(),
        ):
            with self.subTest(date=bad_date):
                resp = self._post(
                    {
                        "date": bad_date,
                        "entries": [{"user_id": self.member_a.id, "status": "Available"}],
                    }
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())

        allowed_future = (today + timedelta(days=1)).isoformat()
        ok_resp = self._post(
            {
                "date": allowed_future,
                "entries": [{"user_id": self.member_a.id, "status": "Available"}],
            }
        )
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(ok_resp.json()["date"], allowed_future)
        self.assertEqual(TeamAvailability.objects.using("default").count(), 1)

    def test_note_must_be_string_if_present(self):
        for bad_note in (None, 123, [], {}):
            with self.subTest(note=bad_note):
                resp = self._post(
                    {
                        "date": self.day,
                        "entries": [
                            {
                                "user_id": self.member_a.id,
                                "status": "Available",
                                "note": bad_note,
                            }
                        ],
                    }
                )
                self.assertEqual(resp.status_code, 400)
        self.assertEqual(TeamAvailability.objects.using("default").count(), 0)

    def test_upsert_order_and_client_nonce_in_broadcast(self):
        mock_layer = MagicMock()
        mock_layer.group_send = AsyncMock(return_value=None)
        high_first = max(self.member_a.id, self.member_b.id)
        low_second = min(self.member_a.id, self.member_b.id)
        entries = [
            {"user_id": high_first, "status": "Buffer", "note": "B"},
            {"user_id": low_second, "status": "Available", "note": "A"},
        ]
        with patch(
            "dashboard.Team.views.get_channel_layer", return_value=mock_layer
        ):
            resp = self._post(
                {"date": self.day, "entries": entries, "client_nonce": "tab-nonce-1"}
            )
        self.assertEqual(resp.status_code, 200)
        args, _ = mock_layer.group_send.call_args
        payload = args[1]["payload"]
        self.assertEqual(payload["client_nonce"], "tab-nonce-1")
        self.assertEqual(
            [e["user_id"] for e in payload["entries"]],
            [low_second, high_first],
        )

    def test_group_send_exception_does_not_fail_committed_request(self):
        mock_layer = MagicMock()
        mock_layer.group_send = AsyncMock(
            side_effect=RuntimeError("channel layer unavailable")
        )
        with patch(
            "dashboard.Team.views.get_channel_layer", return_value=mock_layer
        ):
            resp = self._post(
                {
                    "date": self.day,
                    "entries": [
                        {"user_id": self.member_a.id, "status": "Absent", "note": "Sick"}
                    ],
                }
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["updated"], 1)
        self.assertEqual(self._row(self.member_a).status, "Absent")

        # Even if the channel layer lookup itself blows up, rows stay saved.
        with patch(
            "dashboard.Team.views.get_channel_layer",
            side_effect=RuntimeError("no channel layer"),
        ):
            resp2 = self._post(
                {
                    "date": self.day,
                    "entries": [
                        {"user_id": self.member_b.id, "status": "Buffer", "note": ""}
                    ],
                }
            )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(self._row(self.member_b).status, "Buffer")


class TeamAvailabilityAnalysisTests(TeamAvailabilityBase):
    def setUp(self):
        self.client.force_login(self.validator)
        self.url = reverse("team_availability_analysis_data")

    def test_range_math_for_each_range(self):
        today = timezone.localdate()
        # Exact N-day inclusive windows: end == today, start == today - (N - 1).
        expectations = [("day", 1), ("1m", 30), ("3m", 90), ("6m", 180), ("1y", 365)]
        for range_key, days in expectations:
            with self.subTest(range=range_key):
                resp = self.client.get(self.url, {"range": range_key})
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertEqual(data["range"], range_key)
                self.assertEqual(
                    data["start"], (today - timedelta(days=days - 1)).isoformat()
                )
                self.assertEqual(data["end"], today.isoformat())
                start = timezone.datetime.fromisoformat(data["start"]).date()
                end = timezone.datetime.fromisoformat(data["end"]).date()
                self.assertEqual((end - start).days + 1, days)

        default_resp = self.client.get(self.url)
        self.assertEqual(default_resp.status_code, 200)
        self.assertEqual(default_resp.json()["range"], "day")

    def test_range_window_boundaries_exact(self):
        today = timezone.localdate()
        expectations = [("day", 1), ("1m", 30), ("3m", 90), ("6m", 180), ("1y", 365)]
        for range_key, days in expectations:
            with self.subTest(range=range_key):
                TeamAvailability.objects.using("default").all().delete()
                start_day = today - timedelta(days=days - 1)
                before_start = start_day - timedelta(days=1)
                TeamAvailability.objects.using("default").create(
                    user=self.member_a, date=start_day, status="Available"
                )
                TeamAvailability.objects.using("default").create(
                    user=self.member_b, date=before_start, status="Available"
                )
                # No HolidayCalendar rows exist here: category is weekend or working.
                start_category = "weekend" if start_day.weekday() >= 5 else "working"
                data = self.client.get(
                    self.url, {"range": range_key, "day_type": start_category}
                ).json()
                self.assertEqual(data["start"], start_day.isoformat())
                self.assertEqual(data["end"], today.isoformat())
                self.assertEqual(data["day_type"], start_category)
                # Row exactly on start included; row on start - 1 day excluded.
                self.assertEqual(data["totals"]["Available"], 1)
                by_user = {m["user_id"]: m for m in data["members"]}
                self.assertEqual(by_user[self.member_a.id]["Available"], 1)
                self.assertEqual(by_user[self.member_a.id]["total"], 1)
                self.assertEqual(by_user[self.member_b.id]["Available"], 0)
                self.assertEqual(by_user[self.member_b.id]["total"], 0)
                self.assertEqual(by_user[self.member_b.id]["availability_pct"], 0.0)

                # Default day_type is "working": boundary row counts iff working.
                default_data = self.client.get(
                    self.url, {"range": range_key}
                ).json()
                self.assertEqual(default_data["day_type"], "working")
                self.assertEqual(
                    default_data["totals"]["Available"],
                    1 if start_category == "working" else 0,
                )

                # Other category never includes this date's boundary row.
                other_category = (
                    "working" if start_category == "weekend" else "weekend"
                )
                other_data = self.client.get(
                    self.url, {"range": range_key, "day_type": other_category}
                ).json()
                self.assertEqual(other_data["totals"]["Available"], 0)

    def test_analysis_aggregates_counts_and_availability_pct(self):
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        recent = today - timedelta(days=5)
        older_recent = today - timedelta(days=6)
        outside_1y = today - timedelta(days=400)

        def add(user, day, status):
            TeamAvailability.objects.using("default").create(
                user=user, date=day, status=status
            )

        add(self.member_a, today, "Available")
        add(self.member_a, yesterday, "Absent")
        add(self.member_a, recent, "Training")
        add(self.member_a, older_recent, "Buffer")
        add(self.member_a, outside_1y, "Absent")  # outside the 1y window

        add(self.member_b, today, "Available")
        add(self.member_b, yesterday, "Available")

        # Inactive user WITH rows in range must appear; without rows must not.
        inactive_with_rows = UserManagement.objects.create_user(
            username="ta-inactive-rows",
            email="ta-inactive-rows@example.com",
            password="Pass#12345",
            role="Executor",
            is_active=False,
        )
        add(inactive_with_rows, today, "Absent")

        # No HolidayCalendar rows exist: category depends on weekday only.
        in_window = [
            (self.member_a.id, today, "Available"),
            (self.member_a.id, yesterday, "Absent"),
            (self.member_a.id, recent, "Training"),
            (self.member_a.id, older_recent, "Buffer"),
            (self.member_b.id, today, "Available"),
            (self.member_b.id, yesterday, "Available"),
            (inactive_with_rows.id, today, "Absent"),
        ]
        statuses = ("Available", "Absent", "Buffer", "Training")

        def category_of(day):
            return "weekend" if day.weekday() >= 5 else "working"

        def expected_totals(day_type, only_day=None):
            totals = {st: 0 for st in statuses}
            for _uid, day, status in in_window:
                if category_of(day) == day_type and (
                    only_day is None or day == only_day
                ):
                    totals[status] += 1
            return totals

        def expected_member(uid, day_type, days):
            counts = {st: 0 for st in statuses}
            for row_uid, day, status in in_window:
                if row_uid == uid and category_of(day) == day_type:
                    counts[status] += 1
            total = sum(counts.values())
            # Availability % = (Available + Buffer + Training) / days in category.
            availability = counts["Available"] + counts["Buffer"] + counts["Training"]
            pct = round(availability * 100.0 / days, 2) if days else 0.0
            return counts, total, pct

        # Omitted day_type defaults to "working".
        resp = self.client.get(self.url, {"range": "1y"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["day_type"], "working")
        self.assertEqual(data["totals"], expected_totals("working"))

        members = {m["user_id"]: m for m in data["members"]}
        self.assertIn(self.member_a.id, members)
        self.assertIn(self.member_b.id, members)
        self.assertIn(inactive_with_rows.id, members)
        self.assertNotIn(self.inactive.id, members)

        ma_counts, ma_total, ma_pct = expected_member(
            self.member_a.id, "working", data["day_counts"]["working"]
        )
        ma = members[self.member_a.id]
        for st in statuses:
            self.assertEqual(ma[st], ma_counts[st])
        self.assertEqual(ma["total"], ma_total)
        self.assertAlmostEqual(ma["availability_pct"], ma_pct)
        self.assertEqual(ma["role"], self.member_a.role)
        self.assertTrue(ma["name"])

        mb_counts, mb_total, mb_pct = expected_member(
            self.member_b.id, "working", data["day_counts"]["working"]
        )
        mb = members[self.member_b.id]
        for st in statuses:
            self.assertEqual(mb[st], mb_counts[st])
        self.assertEqual(mb["total"], mb_total)
        self.assertAlmostEqual(mb["availability_pct"], mb_pct)

        # Explicit weekend and holiday categories only count their own dates.
        for day_type in ("weekend", "holiday"):
            typed = self.client.get(
                self.url, {"range": "1y", "day_type": day_type}
            ).json()
            self.assertEqual(typed["day_type"], day_type)
            self.assertEqual(typed["totals"], expected_totals(day_type))
            typed_members = {m["user_id"]: m for m in typed["members"]}
            for uid in (self.member_a.id, self.member_b.id, inactive_with_rows.id):
                counts, total, pct = expected_member(
                    uid, day_type, typed["day_counts"][day_type]
                )
                for st in statuses:
                    self.assertEqual(typed_members[uid][st], counts[st])
                self.assertEqual(typed_members[uid]["total"], total)
                self.assertAlmostEqual(typed_members[uid]["availability_pct"], pct)

        # Day range only counts today's rows (in the matching category).
        today_category = category_of(today)
        day_data = self.client.get(
            self.url, {"range": "day", "day_type": today_category}
        ).json()
        self.assertEqual(day_data["day_type"], today_category)
        self.assertEqual(
            day_data["totals"],
            expected_totals(today_category, only_day=today),
        )
        self.assertEqual(
            day_data["totals"],
            {"Available": 2, "Absent": 1, "Buffer": 0, "Training": 0},
        )
        day_members = {m["user_id"]: m for m in day_data["members"]}
        # Active user with zero rows today still present (admin / validator etc.).
        self.assertIn(self.admin.id, day_members)
        self.assertEqual(day_members[self.admin.id]["total"], 0)
        self.assertEqual(day_members[self.admin.id]["availability_pct"], 0.0)

    def test_unknown_range_returns_400_and_non_get_405(self):
        self.assertEqual(
            self.client.get(self.url, {"range": "10y"}).status_code, 400
        )
        self.assertEqual(
            self.client.post(self.url, data="{}", content_type="application/json").status_code,
            405,
        )

    def test_day_type_categorisation_excludes_other_categories(self):
        HolidayCalendar.objects.using("default").all().delete()
        today = timezone.localdate()
        start = today - timedelta(days=89)  # 3m == 90 inclusive days
        window_days = [start + timedelta(days=i) for i in range(90)]
        weekdays = [d for d in window_days if d.weekday() < 5]
        weekends = [d for d in window_days if d.weekday() >= 5]
        working_day, holiday_day = weekdays[0], weekdays[1]
        weekend_day, weekend_holiday_day = weekends[0], weekends[1]

        # Analysis holidays are the union across all offices (no office filter).
        HolidayCalendar.objects.using("default").create(
            date=holiday_day,
            name="Non-working Office Holiday",
            office_location="Sweden - Stockholm",
            year=holiday_day.year,
        )
        # Holiday on a weekend must be categorised as weekend (weekend first).
        HolidayCalendar.objects.using("default").create(
            date=weekend_holiday_day,
            name="Weekend Holiday",
            office_location="India - Gurugram",
            year=weekend_holiday_day.year,
        )

        def add(user, day, status):
            TeamAvailability.objects.using("default").create(
                user=user, date=day, status=status
            )

        add(self.member_a, working_day, "Available")
        add(self.member_b, working_day, "Available")
        add(self.validator, working_day, "Buffer")

        add(self.member_a, holiday_day, "Absent")
        add(self.member_b, holiday_day, "Training")

        add(self.member_a, weekend_day, "Buffer")

        add(self.member_b, weekend_holiday_day, "Absent")
        add(self.validator, weekend_holiday_day, "Absent")

        # Outside the 3m window: never counted for any day_type.
        add(self.member_a, start - timedelta(days=1), "Available")

        expected_day_counts = {"working": 0, "holiday": 0, "weekend": 0}
        for day in window_days:
            if day.weekday() >= 5:
                expected_day_counts["weekend"] += 1
            elif day in (holiday_day, weekend_holiday_day):
                expected_day_counts["holiday"] += 1
            else:
                expected_day_counts["working"] += 1

        statuses = ("Available", "Absent", "Buffer", "Training")
        expected_totals = {
            "working": {
                "Available": 2, "Absent": 0, "Buffer": 1, "Training": 0
            },
            "holiday": {
                "Available": 0, "Absent": 1, "Buffer": 0, "Training": 1
            },
            "weekend": {
                "Available": 0, "Absent": 2, "Buffer": 1, "Training": 0
            },
        }
        expected_by_user = {
            "working": {
                self.member_a.id: {"Available": 1},
                self.member_b.id: {"Available": 1},
                self.validator.id: {"Buffer": 1},
            },
            "holiday": {
                self.member_a.id: {"Absent": 1},
                self.member_b.id: {"Training": 1},
            },
            "weekend": {
                self.member_a.id: {"Buffer": 1},
                self.member_b.id: {"Absent": 1},
                self.validator.id: {"Absent": 1},
            },
        }

        for day_type in ("working", "holiday", "weekend"):
            with self.subTest(day_type=day_type):
                resp = self.client.get(
                    f"{self.url}?range=3m&day_type={day_type}"
                )
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertEqual(data["range"], "3m")
                self.assertEqual(data["day_type"], day_type)
                self.assertEqual(data["start"], start.isoformat())
                self.assertEqual(data["end"], today.isoformat())
                self.assertEqual(data["totals"], expected_totals[day_type])
                self.assertEqual(data["day_counts"], expected_day_counts)
                self.assertEqual(sum(data["day_counts"].values()), 90)

                by_user = {m["user_id"]: m for m in data["members"]}
                for uid in (self.member_a.id, self.member_b.id, self.validator.id):
                    exp_counts = expected_by_user[day_type].get(uid, {})
                    exp_total = sum(exp_counts.values())
                    exp_availability = (
                        exp_counts.get("Available", 0)
                        + exp_counts.get("Buffer", 0)
                        + exp_counts.get("Training", 0)
                    )
                    category_days = data["day_counts"][day_type]
                    exp_pct = (
                        round(exp_availability * 100.0 / category_days, 2)
                        if category_days
                        else 0.0
                    )
                    for st in statuses:
                        self.assertEqual(by_user[uid][st], exp_counts.get(st, 0))
                    self.assertEqual(by_user[uid]["total"], exp_total)
                    self.assertEqual(
                        by_user[uid]["total_availability"], exp_availability
                    )
                    self.assertAlmostEqual(by_user[uid]["availability_pct"], exp_pct)
                self.assertEqual(
                    sum(m["total"] for m in data["members"]),
                    sum(data["totals"].values()),
                )

        # Default day_type (omitted) matches day_type=working.
        default_data = self.client.get(self.url, {"range": "3m"}).json()
        self.assertEqual(default_data["day_type"], "working")
        self.assertEqual(default_data["totals"], expected_totals["working"])
        self.assertEqual(default_data["day_counts"], expected_day_counts)

    def test_analysis_date_param_shifts_window(self):
        target = timezone.localdate() - timedelta(days=40)
        data = self.client.get(
            self.url, {"range": "1m", "date": target.isoformat()}
        ).json()
        self.assertEqual(data["end"], target.isoformat())
        self.assertEqual(
            data["start"], (target - timedelta(days=29)).isoformat()
        )

    def test_analysis_invalid_date_returns_400(self):
        for bad in ("not-a-date", "2026-13-01", "01-01-2026"):
            with self.subTest(date=bad):
                resp = self.client.get(self.url, {"range": "1m", "date": bad})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())

    def test_day_type_one_month_day_counts_match_categories(self):
        HolidayCalendar.objects.using("default").all().delete()
        today = timezone.localdate()
        start = today - timedelta(days=29)
        non_weekend_days = [
            start + timedelta(days=i)
            for i in range(30)
            if (start + timedelta(days=i)).weekday() < 5
        ]
        holiday_day = non_weekend_days[0]
        HolidayCalendar.objects.using("default").create(
            date=holiday_day,
            name="1m Holiday",
            office_location="India - Gurugram",
            year=holiday_day.year,
        )

        expected = {"working": 0, "holiday": 0, "weekend": 0}
        for i in range(30):
            day = start + timedelta(days=i)
            if day.weekday() >= 5:
                expected["weekend"] += 1
            elif day == holiday_day:
                expected["holiday"] += 1
            else:
                expected["working"] += 1

        for day_type in ("working", "holiday", "weekend"):
            data = self.client.get(
                self.url, {"range": "1m", "day_type": day_type}
            ).json()
            self.assertEqual(data["day_counts"], expected)
            self.assertEqual(sum(data["day_counts"].values()), 30)

    def test_invalid_day_type_returns_400(self):
        for bad_day_type in (
            "invalid",
            "Holiday",
            "WEEKEND",
            "non-working",
            "0",
            "working,holiday",
            " holiday",
        ):
            with self.subTest(day_type=bad_day_type):
                resp = self.client.get(
                    self.url, {"range": "1m", "day_type": bad_day_type}
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())

        raw_qs = self.client.get(f"{self.url}?range=1m&day_type=bogus")
        self.assertEqual(raw_qs.status_code, 400)
        self.assertIn("error", raw_qs.json())

        for valid_day_type in ("working", "holiday", "weekend"):
            with self.subTest(valid_day_type=valid_day_type):
                resp = self.client.get(
                    self.url, {"range": "1m", "day_type": valid_day_type}
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["day_type"], valid_day_type)


class TeamAvailabilityPageTests(TeamAvailabilityBase):
    def test_team_availability_page_renders_for_validator_and_admin(self):
        for user in (self.validator, self.admin):
            with self.subTest(role=user.role):
                client = self.make_client_for(user)
                day = (timezone.localdate() - timedelta(days=3)).isoformat()
                TeamAvailability.objects.using("default").update_or_create(
                    user=self.member_a,
                    date=day,
                    defaults={"status": "Training", "note": "Certification"},
                )
                resp = client.get(reverse("team_availability"), {"date": day})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.context["selected_date"], day)
                self.assertEqual(resp.context["today"], timezone.localdate().isoformat())
                self.assertIn("status_choices", resp.context)
                self.assertIn("members", resp.context)
                self.assertEqual(
                    resp.context["availability"][self.member_a.id], "Training"
                )
                self.assertContains(resp, 'id="availability-table"')
                self.assertContains(resp, 'id="all-available-btn"')
                self.assertContains(resp, 'id="availability-submit-btn"')
                self.assertContains(resp, 'id="availability-date"')
                self.assertContains(resp, "Live updates")
                for _, label in TeamAvailability.STATUS_CHOICES:
                    self.assertContains(resp, label)

                default_resp = client.get(reverse("team_availability"))
                self.assertEqual(default_resp.status_code, 200)
                self.assertEqual(
                    default_resp.context["selected_date"],
                    timezone.localdate().isoformat(),
                )
                for bad_value in ("garbage", "20261223", "2026-W52-1"):
                    bad_date_resp = client.get(
                        reverse("team_availability"), {"date": bad_value}
                    )
                    self.assertEqual(bad_date_resp.status_code, 200)
                    self.assertEqual(
                        bad_date_resp.context["selected_date"],
                        timezone.localdate().isoformat(),
                    )

    def test_analysis_page_renders_range_buttons_and_containers(self):
        client = self.make_client_for(self.validator)
        resp = client.get(reverse("team_availability_analysis"))
        self.assertEqual(resp.status_code, 200)
        for rng in ("day", "1m", "3m", "6m", "1y"):
            self.assertContains(resp, f'data-range="{rng}"')
        self.assertContains(resp, "region-tab-btn")
        self.assertContains(resp, 'id="availability-analysis-panel"')

    def test_list_json_endpoint_supports_polling_fallback(self):
        client = self.make_client_for(self.validator)
        day = "2026-12-20"
        TeamAvailability.objects.using("default").create(
            user=self.member_a, date=day, status="Buffer", note="Support"
        )
        resp = client.get(
            reverse("team_availability"), {"date": day, "format": "json"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/json")
        data = resp.json()
        self.assertEqual(data["date"], day)
        entry = next(e for e in data["entries"] if e["user_id"] == self.member_a.id)
        self.assertEqual(entry["status"], "Buffer")
        self.assertEqual(entry["note"], "Support")

    def test_executor_and_night_spoc_get_403_on_pages_and_apis(self):
        bulk_url = reverse("team_availability_bulk_update")
        analysis_url = reverse("team_availability_analysis_data")
        for user in (
            UserManagement.objects.create_user(
                username="ta-exec-denied",
                email="ta-exec-denied@example.com",
                password="Pass#12345",
                role="Executor",
            ),
            self.member_b,
        ):
            client = self.make_client_for(user)
            with self.subTest(role=user.role):
                self.assertEqual(
                    client.get(reverse("team_availability")).status_code, 403
                )
                self.assertEqual(
                    client.get(reverse("team_availability_analysis")).status_code,
                    403,
                )
                bulk_resp = client.post(
                    bulk_url,
                    data=json.dumps(
                        {
                            "date": "2026-12-23",
                            "entries": [
                                {"user_id": user.id, "status": "Available"}
                            ],
                        }
                    ),
                    content_type="application/json",
                )
                self.assertEqual(bulk_resp.status_code, 403)
                self.assertEqual(
                    client.get(analysis_url, {"range": "day"}).status_code, 403
                )

    def test_anonymous_redirected_to_login(self):
        self.assertEqual(
            self.client.get(reverse("team_availability")).status_code, 302
        )
        self.assertEqual(
            self.client.get(reverse("team_availability_analysis")).status_code, 302
        )

    def test_merged_page_has_one_editor_and_no_legacy_markup(self):
        client = self.make_client_for(self.validator)
        resp = client.get(reverse("team_availability"), {"office": "India"})
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode("utf-8")

        for element_id in (
            "availability-live-indicator",
            "availability-save-status",
            "availability-remote-hint",
            "availability-table",
            "all-available-btn",
            "availability-submit-btn",
            "availability-toasts",
            "availability-date",
        ):
            self.assertEqual(
                content.count(f'id="{element_id}"'), 1, msg=element_id
            )
        self.assertIn(f'name="status-{self.member_a.id}"', content)
        self.assertIn("availability-note", content)
        self.assertNotIn('name="status_', content)
        self.assertNotIn("tc-", content)
        self.assertNotIn("tc-submit", content)
        self.assertNotIn("onchange=", content)
        self.assertNotIn("onsubmit=", content)
        self.assertNotIn(f'max="{timezone.localdate().isoformat()}"', content)

        # No inline <script> in the merged page markup; only external JS.
        start = content.index('id="team-availability-root"')
        end = content.index("<script", start)
        script_close = content.index("</script>", end) + len("</script>")
        script_tag = content[end:script_close]
        self.assertNotIn("<script", content[start:end])
        self.assertIn("team_availability.js", script_tag)
        self.assertIn("defer", script_tag)
        # External script only: nothing inline between the tags.
        self.assertEqual(script_tag.count("<script"), 1)
        inner = script_tag[script_tag.index(">") + 1 : script_tag.rindex("</script>")]
        self.assertEqual(inner.strip(), "")

        for marker in (
            'data-office="India"',
            f'data-upload-url="{reverse("team_holiday_upload")}"',
            f'data-bulk-url="{reverse("team_availability_bulk_update")}"',
            f'data-list-url="{reverse("team_availability")}"',
            'id="holiday-file"',
            'id="holiday-upload-btn"',
            "Import EGI Holidays",
            'id="holiday-status"',
        ):
            self.assertIn(marker, content)
        # ERIlink download is no longer exposed on the page.
        self.assertNotIn('data-sync-url=', content)
        self.assertNotIn('id="holiday-sync-btn"', content)

    def test_date_month_office_normalization_matrix(self):
        self.validator.office_location = "India"
        self.validator.save(using="default")
        client = self.make_client_for(self.validator)
        url = reverse("team_availability")
        today = timezone.localdate()
        today_iso = today.isoformat()
        today_month = today.strftime("%Y-%m")
        prev_month_day = (today.replace(day=1) - timedelta(days=1)).replace(day=10)
        prev_month_str = prev_month_day.strftime("%Y-%m")
        next_month_str = (today.replace(day=1) + timedelta(days=32)).strftime("%Y-%m")
        self.assertNotEqual(prev_month_str, today_month)
        self.assertNotEqual(next_month_str, today_month)

        cases = [
            # (label, params, expected selected_date, month_value, office)
            (
                "date wins over month",
                {"date": prev_month_day.isoformat(), "month": next_month_str},
                prev_month_day.isoformat(),
                prev_month_str,
                "India",
            ),
            (
                "invalid date and month fall back to today",
                {"date": "not-a-date", "month": "9999-99"},
                today_iso,
                today_month,
                "India",
            ),
            (
                "impossible calendar date with invalid month",
                {"date": "2026-02-30", "month": "bad"},
                today_iso,
                today_month,
                "India",
            ),
            (
                "date and month omitted",
                {},
                today_iso,
                today_month,
                "India",
            ),
            (
                "valid month with omitted date outside today month",
                {"month": next_month_str},
                f"{next_month_str}-01",
                next_month_str,
                "India",
            ),
            (
                "invalid date with valid month outside today month",
                {"date": "garbage", "month": next_month_str},
                f"{next_month_str}-01",
                next_month_str,
                "India",
            ),
            (
                "office omitted uses user office",
                {"date": prev_month_day.isoformat()},
                prev_month_day.isoformat(),
                prev_month_str,
                "India",
            ),
            (
                "explicit empty office means All offices",
                {"office": ""},
                today_iso,
                today_month,
                "",
            ),
            (
                "explicit office overrides user office",
                {"office": "Sweden"},
                today_iso,
                today_month,
                "Sweden",
            ),
        ]
        for label, params, exp_date, exp_month, exp_office in cases:
            with self.subTest(label=label):
                resp = client.get(url, params)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.context["selected_date"], exp_date)
                self.assertEqual(resp.context["month_value"], exp_month)
                self.assertEqual(resp.context["selected_office"], exp_office)
                content = resp.content.decode("utf-8")
                self.assertIn(f'data-office="{exp_office}"', content)
                self.assertIn(f'data-date="{exp_date}"', content)
                has_upload = 'id="holiday-upload-btn"' in content
                self.assertEqual(has_upload, bool(exp_office), msg=label)
                if exp_office:
                    self.assertNotIn('id="holiday-sync-btn"', content)
                    self.assertNotIn(
                        "Select an office to import holidays.",
                        content,
                    )
                else:
                    self.assertNotIn('id="holiday-file"', content)
                    self.assertNotIn('id="holiday-sync-btn"', content)
                    self.assertIn(
                        "Select an office to import holidays.",
                        content,
                    )

    def test_extreme_calendar_dates_do_not_crash(self):
        client = self.make_client_for(self.validator)
        url = reverse("team_availability")
        for params in (
            {"month": "0001-01"},
            {"month": "9999-12"},
            {"date": "0001-01-01"},
            {"date": "9999-12-31"},
        ):
            with self.subTest(params=params):
                resp = client.get(url, params)
                self.assertEqual(resp.status_code, 200)

    def test_office_dropdown_includes_constant_locations_without_db_rows(self):
        HolidayCalendar.objects.using("default").all().delete()
        self.validator.office_location = ""
        self.validator.save(using="default")
        client = self.make_client_for(self.validator)

        resp = client.get(reverse("team_availability"), {"office": ""})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(OFFICE_LOCATIONS), 74)
        self.assertEqual(len(set(OFFICE_LOCATIONS)), 74)
        self.assertIn("Sweden - Stockholm", resp.context["offices"])
        self.assertTrue(set(OFFICE_LOCATIONS).issubset(set(resp.context["offices"])))
        self.assertContains(
            resp, '<option value="Sweden - Stockholm">Sweden - Stockholm</option>'
        )

        content = resp.content.decode("utf-8")
        select_start = content.index('<select id="ta-office"')
        select_end = content.index("</select>", select_start)
        select_html = content[select_start:select_end]
        all_offices_pos = select_html.index('<option value="">All offices</option>')
        stockholm_pos = select_html.index('value="Sweden - Stockholm"')
        self.assertLess(all_offices_pos, stockholm_pos)

        # Union with DB-only offices also holds.
        HolidayCalendar.objects.using("default").create(
            date=timezone.localdate(),
            name="DB Only Holiday",
            office_location="DB Only Office",
            year=timezone.localdate().year,
        )
        resp2 = client.get(reverse("team_availability"), {"office": ""})
        self.assertIn("DB Only Office", resp2.context["offices"])
        self.assertIn("Sweden - Stockholm", resp2.context["offices"])

    def test_default_office_is_noida_unless_explicitly_cleared(self):
        self.validator.office_location = ""
        self.validator.save(using="default")
        client = self.make_client_for(self.validator)
        url = reverse("team_availability")

        resp = client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["selected_office"], "India - Noida")
        self.assertContains(
            resp, '<option value="India - Noida" selected>India - Noida</option>'
        )

        explicit_all = client.get(url, {"office": ""})
        self.assertEqual(explicit_all.status_code, 200)
        self.assertEqual(explicit_all.context["selected_office"], "")

        self.validator.office_location = "India - Chennai"
        self.validator.save(using="default")
        user_office = client.get(url)
        self.assertEqual(user_office.context["selected_office"], "India - Chennai")


class TeamAvailabilityNonWorkingDefaultTests(TeamAvailabilityBase):
    office = "India - Gurugram"

    def setUp(self):
        self.client.force_login(self.validator)
        self.url = reverse("team_availability")

    def _create_holiday(self, day, name="Gurugram Holiday"):
        return HolidayCalendar.objects.using("default").create(
            date=day,
            name=name,
            office_location=self.office,
            year=day.year,
        )

    def _statuses_by_user(self, resp):
        return {
            row["member"].id: row["status"]
            for row in resp.context["member_rows"]
        }

    def _working_day_without_holiday(self):
        today = timezone.localdate()
        for offset in range(61):
            candidate = today - timedelta(days=offset)
            if candidate.weekday() >= 5:
                continue
            if HolidayCalendar.objects.using("default").filter(
                date=candidate
            ).exists():
                continue
            return candidate
        self.fail("No holiday-free weekday found within 60 days of today")

    def test_holiday_date_page_defaults_member_rows_to_absent(self):
        today = timezone.localdate()
        self._create_holiday(today, name="Today Holiday")
        params = {"office": self.office}
        expected_reason = "Today Holiday"
        if today.weekday() >= 5:
            # Today is Sat/Sun: weekend wins over holiday; use a weekday too.
            today_resp = self.client.get(self.url, params)
            self.assertEqual(today_resp.context["selected_day_type"], "weekend")
            self.assertEqual(today_resp.context["default_status"], "Absent")
            holiday_day = self._working_day_without_holiday()
            self._create_holiday(holiday_day, name="Weekday Holiday")
            params["date"] = holiday_day.isoformat()
            expected_reason = "Weekday Holiday"

        resp = self.client.get(self.url, params)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["selected_day_type"], "holiday")
        self.assertEqual(resp.context["default_status"], "Absent")
        self.assertEqual(resp.context["selected_reason"], expected_reason)
        self.assertEqual(resp.context["availability"], {})
        self.assertTrue(resp.context["member_rows"])
        for row in resp.context["member_rows"]:
            self.assertEqual(row["status"], "Absent")
        self.assertContains(resp, 'data-day-category="holiday"')

    def test_weekend_date_page_defaults_to_absent_and_beats_holiday(self):
        today = timezone.localdate()
        days_ahead = (5 - today.weekday()) % 7 or 7  # next Saturday (weekday 5)
        saturday = today + timedelta(days=days_ahead)
        self.assertEqual(saturday.weekday(), 5)

        resp = self.client.get(
            self.url, {"date": saturday.isoformat(), "office": self.office}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["selected_date"], saturday.isoformat())
        self.assertEqual(resp.context["selected_day_type"], "weekend")
        self.assertEqual(resp.context["default_status"], "Absent")
        self.assertEqual(resp.context["selected_reason"], "Weekend")
        self.assertTrue(resp.context["member_rows"])
        for row in resp.context["member_rows"]:
            self.assertEqual(row["status"], "Absent")
        self.assertContains(resp, 'data-day-category="weekend"')

        # A holiday on the same Saturday still yields weekend precedence.
        self._create_holiday(saturday, name="Saturday Holiday")
        resp2 = self.client.get(
            self.url, {"date": saturday.isoformat(), "office": self.office}
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.context["selected_day_type"], "weekend")
        self.assertEqual(resp2.context["selected_reason"], "Weekend")
        self.assertEqual(resp2.context["default_status"], "Absent")
        for row in resp2.context["member_rows"]:
            self.assertEqual(row["status"], "Absent")

    def test_working_day_page_defaults_to_available(self):
        working_day = self._working_day_without_holiday()
        params = {"date": working_day.isoformat(), "office": self.office}
        resp = self.client.get(self.url, params)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["selected_date"], working_day.isoformat())
        self.assertEqual(resp.context["selected_day_type"], "working")
        self.assertEqual(resp.context["default_status"], "Available")
        self.assertIsNone(resp.context["selected_reason"])
        self.assertTrue(resp.context["member_rows"])
        for row in resp.context["member_rows"]:
            self.assertEqual(row["status"], "Available")
        self.assertContains(resp, 'data-day-category="working"')

    def test_saved_row_overrides_holiday_default(self):
        today = timezone.localdate()
        holiday_day = None
        for offset in range(10):
            candidate = today + timedelta(days=offset)
            if candidate.weekday() < 5:
                holiday_day = candidate
                break
        self.assertIsNotNone(holiday_day)
        self._create_holiday(holiday_day, name="Override Holiday")
        TeamAvailability.objects.using("default").create(
            user=self.member_a,
            date=holiday_day,
            status="Available",
            note="Covering shift",
        )

        resp = self.client.get(
            self.url, {"date": holiday_day.isoformat(), "office": self.office}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["selected_day_type"], "holiday")
        self.assertEqual(resp.context["default_status"], "Absent")
        statuses = self._statuses_by_user(resp)
        self.assertEqual(statuses[self.member_a.id], "Available")
        other_ids = [
            row["member"].id
            for row in resp.context["member_rows"]
            if row["member"].id != self.member_a.id
        ]
        self.assertTrue(other_ids)
        for uid in other_ids:
            self.assertEqual(statuses[uid], "Absent")
        self.assertEqual(resp.context["availability"], {self.member_a.id: "Available"})

    def test_saved_row_overrides_weekend_default(self):
        today = timezone.localdate()
        sunday = today + timedelta(days=(6 - today.weekday()) % 7 or 7)
        self.assertEqual(sunday.weekday(), 6)
        TeamAvailability.objects.using("default").create(
            user=self.member_b, date=sunday, status="Training"
        )
        resp = self.client.get(
            self.url, {"date": sunday.isoformat(), "office": self.office}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["selected_day_type"], "weekend")
        statuses = self._statuses_by_user(resp)
        self.assertEqual(statuses[self.member_b.id], "Training")
        for row in resp.context["member_rows"]:
            if row["member"].id != self.member_b.id:
                self.assertEqual(row["status"], "Absent")


class TeamAvailabilityConsumerTests(TeamAvailabilityBase):
    def test_allowed_logic_for_roles_and_anonymous(self):
        for role, expected in (
            ("Admin", True),
            ("Validator", True),
            ("Night-SPOC", False),
            ("Executor", False),
        ):
            with self.subTest(role=role):
                user = UserManagement(username=f"role-{role}", role=role)
                self.assertEqual(
                    TeamAvailabilityConsumer._allowed(user), expected
                )
        self.assertFalse(TeamAvailabilityConsumer._allowed(AnonymousUser()))
        self.assertFalse(TeamAvailabilityConsumer._allowed(None))

    def test_websocket_auth_and_group_broadcast(self):
        """Auth + group broadcast via WebsocketCommunicator over URLRouter.

        URLRouter is used directly (instead of the full AuthMiddlewareStack
        ASGI app) so the test can inject ``scope['user']`` without forging
        session cookies and so AllowedHostsOriginValidator does not reject
        test-client origins. Runs an isolated event loop via asyncio.run.
        """
        from dashboard.routing import websocket_urlpatterns

        day = "2026-12-25"
        app = URLRouter(websocket_urlpatterns)

        async def scenario():
            allowed_comm = WebsocketCommunicator(
                app, f"/ws/team/availability/{day}/"
            )
            allowed_comm.scope["user"] = self.validator
            connected, _ = await allowed_comm.connect()
            self.assertTrue(connected)

            denied_comm = WebsocketCommunicator(
                app, f"/ws/team/availability/{day}/"
            )
            denied_comm.scope["user"] = self.member_a  # Executor
            denied_connected, close_code = await denied_comm.connect()
            self.assertFalse(denied_connected)
            self.assertEqual(close_code, 4403)

            payload = {
                "date": day,
                "entries": [
                    {"user_id": self.member_b.id, "status": "Absent", "note": "PTO"}
                ],
                "updated_by": self.admin.username,
                "at": timezone.now().isoformat(),
            }
            layer = get_channel_layer()
            await layer.group_send(
                f"team_availability_{day}",
                {"type": "availability.update", "payload": payload},
            )
            received = await allowed_comm.receive_json_from(timeout=2)
            self.assertEqual(received["type"], "availability.update")
            self.assertEqual(received["payload"], payload)

            await allowed_comm.disconnect()

        async_to_sync(scenario)()

    def test_websocket_invalid_day_closes_4400(self):
        from dashboard.routing import websocket_urlpatterns

        app = URLRouter(websocket_urlpatterns)

        async def scenario():
            for bad_day in ("not-a-date", "20261225", "2026-1-5"):
                comm = WebsocketCommunicator(
                    app, f"/ws/team/availability/{bad_day}/"
                )
                comm.scope["user"] = self.validator
                connected, code = await comm.connect()
                self.assertFalse(connected, f"{bad_day} should be rejected")
                self.assertEqual(code, 4400)

        async_to_sync(scenario)()
