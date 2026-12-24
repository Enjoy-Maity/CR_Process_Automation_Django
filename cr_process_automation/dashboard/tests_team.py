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
                data = self.client.get(self.url, {"range": range_key}).json()
                self.assertEqual(data["start"], start_day.isoformat())
                self.assertEqual(data["end"], today.isoformat())
                # Row exactly on start included; row on start - 1 day excluded.
                self.assertEqual(data["totals"]["Available"], 1)
                by_user = {m["user_id"]: m for m in data["members"]}
                self.assertEqual(by_user[self.member_a.id]["Available"], 1)
                self.assertEqual(by_user[self.member_a.id]["total"], 1)
                self.assertEqual(by_user[self.member_b.id]["Available"], 0)
                self.assertEqual(by_user[self.member_b.id]["total"], 0)
                self.assertEqual(by_user[self.member_b.id]["availability_pct"], 0.0)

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

        resp = self.client.get(self.url, {"range": "1y"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(
            data["totals"],
            {"Available": 3, "Absent": 2, "Buffer": 1, "Training": 1},
        )

        members = {m["user_id"]: m for m in data["members"]}
        self.assertIn(self.member_a.id, members)
        self.assertIn(self.member_b.id, members)
        self.assertIn(inactive_with_rows.id, members)
        self.assertNotIn(self.inactive.id, members)

        ma = members[self.member_a.id]
        self.assertEqual(ma["Available"], 1)
        self.assertEqual(ma["Absent"], 1)
        self.assertEqual(ma["Buffer"], 1)
        self.assertEqual(ma["Training"], 1)
        self.assertEqual(ma["total"], 4)
        self.assertAlmostEqual(ma["availability_pct"], 25.0)
        self.assertEqual(ma["role"], self.member_a.role)
        self.assertTrue(ma["name"])

        mb = members[self.member_b.id]
        self.assertEqual(mb["Available"], 2)
        self.assertEqual(mb["total"], 2)
        self.assertAlmostEqual(mb["availability_pct"], 100.0)

        # Day range only counts today's rows.
        day_data = self.client.get(self.url, {"range": "day"}).json()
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
            f'data-sync-url="{reverse("team_holiday_sync")}"',
            f'data-bulk-url="{reverse("team_availability_bulk_update")}"',
            f'data-list-url="{reverse("team_availability")}"',
            'id="holiday-file"',
            'id="holiday-upload-btn"',
            'id="holiday-sync-btn"',
            'id="holiday-status"',
        ):
            self.assertIn(marker, content)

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
                    self.assertIn('id="holiday-sync-btn"', content)
                    self.assertNotIn(
                        "Select an office to import or download holidays.",
                        content,
                    )
                else:
                    self.assertNotIn('id="holiday-file"', content)
                    self.assertNotIn('id="holiday-sync-btn"', content)
                    self.assertIn(
                        "Select an office to import or download holidays.",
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
