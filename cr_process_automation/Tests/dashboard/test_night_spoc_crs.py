"""Tests for the Night-SPOC planned CR board and ITSM status endpoints."""

import json
import time
from datetime import date, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from dashboard.Night_Execution import views as night_views
from dashboard.models import MasterCRDatabase, UserManagement

DEFAULT_ITSM_PAYLOAD = {"ok": True, "statuses": {}}


class NightSpocCrBoardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.spoc = UserManagement.objects.create_user(
            username="nspoc-board",
            email="nspoc-board@example.com",
            password="Pass#12345",
            role="Night-SPOC",
            employee_name="Night Spoc",
        )
        cls.admin = UserManagement.objects.create_user(
            username="nspoc-admin",
            email="nspoc-admin@example.com",
            password="Pass#12345",
            role="Admin",
            employee_name="Admin User",
        )
        cls.executor = UserManagement.objects.create_user(
            username="nspoc-exec",
            email="nspoc-exec@example.com",
            password="Pass#12345",
            role="Executor",
            employee_name="Exec User",
        )

    def setUp(self):
        self.crs_url = reverse("night_spoc_crs")
        self.status_url = reverse("night_spoc_cr_status")
        self.result_url = reverse("night_cr_status_result")
        self.t_plus_1 = timezone.localdate() + timedelta(days=1)
        self._preexisting_jobs = set(night_views._JOBS.keys())

    def tearDown(self):
        with night_views._JOBS_LOCK:
            for job_id in set(night_views._JOBS.keys()) - self._preexisting_jobs:
                night_views._JOBS.pop(job_id, None)

    def _make_cr(self, cr_no, exec_date=None, region="North", **kwargs):
        defaults = {
            "execution_date": exec_date or self.t_plus_1,
            "region": region,
            "circle": "Circle-" + region,
            "priority": "P2",
            "risk": "Medium",
            "activity_description": "Upgrade node " + cr_no,
            "activity_executor": "Exec A",
            "planning_status": "Planned",
        }
        defaults.update(kwargs)
        return MasterCRDatabase.objects.create(cr_no=cr_no, **defaults)

    def _make_inactive_cr(self, cr_no, exec_date=None, region="North", **kwargs):
        row = self._make_cr(cr_no, exec_date=exec_date, region=region, **kwargs)
        # CoWModel.save forces is_active=True on inserts; bypass via queryset update.
        MasterCRDatabase.objects.filter(pk=row.pk).update(is_active=False)
        row.is_active = False
        return row

    def _post_status(self, payload, raw=None):
        data = raw if raw is not None else json.dumps(payload)
        return self.client.post(
            self.status_url, data=data, content_type="application/json"
        )

    def _wait_for_job(self, job_id, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = night_views._get_job(job_id)
            if job and job.get("done"):
                return job
            time.sleep(0.02)
        self.fail(f"Status job {job_id} did not finish within {timeout}s")


class NightSpocCrsGetTests(NightSpocCrBoardTests):
    def test_role_gating(self):
        for user, expected in (
            (self.spoc, 200),
            (self.admin, 200),
            (self.executor, 403),
        ):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                resp = self.client.get(self.crs_url)
                self.assertEqual(resp.status_code, expected)

        self.client.logout()
        resp = self.client.get(self.crs_url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("login"), resp.url)

    def test_default_date_is_t_plus_1(self):
        self._make_cr("CR-TOM-1", self.t_plus_1, region="North")
        self._make_cr("CR-TODAY-1", timezone.localdate(), region="North")
        self._make_cr("CR-T2-1", self.t_plus_1 + timedelta(days=1), region="North")
        self._make_inactive_cr("CR-INACT-1", self.t_plus_1, region="North")

        self.client.force_login(self.spoc)
        resp = self.client.get(self.crs_url)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["date"], self.t_plus_1.isoformat())
        self.assertEqual(data["count"], 1)
        self.assertEqual([c["cr_no"] for c in data["crs"]], ["CR-TOM-1"])
        self.assertEqual(data["message"], f"Found 1 CR(s) for {self.t_plus_1.isoformat()}")

    def test_explicit_date_filter_and_global_regions(self):
        target = date(2026, 12, 20)
        other = date(2026, 12, 21)
        for region in ("South", "North", "East", "West"):
            self._make_cr(f"CR-{region}-20", target, region=region)
        self._make_cr("CR-North-21", other, region="North")

        self.client.force_login(self.spoc)
        resp = self.client.get(self.crs_url, {"date": target.isoformat()})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["date"], target.isoformat())
        self.assertEqual(data["count"], 4)
        self.assertEqual(
            {c["region"] for c in data["crs"]}, {"North", "South", "East", "West"}
        )
        self.assertTrue(all(c["cr_no"].endswith("-20") for c in data["crs"]))

    def test_invalid_date_returns_400(self):
        self.client.force_login(self.spoc)
        for bad in ("not-a-date", "2026-13-45", "20-12-2026"):
            with self.subTest(date=bad):
                resp = self.client.get(self.crs_url, {"date": bad})
                self.assertEqual(resp.status_code, 400)
                data = resp.json()
                self.assertFalse(data["ok"])
                self.assertTrue(data["message"])

    def test_serialised_fields_order_and_localised_datetimes(self):
        start = timezone.make_aware(datetime(2026, 12, 31, 23, 15, 45))
        end = timezone.make_aware(datetime(2027, 1, 1, 1, 5, 10))

        self._make_cr(
            "CR-200",
            self.t_plus_1,
            region="South",
            circle="C-S",
            priority="P1",
            risk="High",
            activity_description="Activity south",
            activity_executor="Exec S",
            planning_status="Approved",
            scheduled_start_date=start,
            scheduled_end_date=end,
        )
        self._make_cr(
            "CR-300",
            self.t_plus_1,
            region="North",
            scheduled_start_date=start,
            scheduled_end_date=None,
        )
        self._make_cr("CR-100", self.t_plus_1, region="North")

        self.client.force_login(self.spoc)
        resp = self.client.get(self.crs_url, {"date": self.t_plus_1.isoformat()})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["count"], 3)
        self.assertEqual(
            [(c["region"], c["cr_no"]) for c in data["crs"]],
            [("North", "CR-100"), ("North", "CR-300"), ("South", "CR-200")],
        )

        expected_keys = {
            "cr_no",
            "region",
            "circle",
            "priority",
            "risk",
            "activity_description",
            "activity_executor",
            "planning_status",
            "scheduled_start_date",
            "scheduled_end_date",
        }
        for item in data["crs"]:
            self.assertEqual(set(item.keys()), expected_keys)

        first = data["crs"][0]
        self.assertIsNone(first["scheduled_start_date"])
        self.assertIsNone(first["scheduled_end_date"])

        south = data["crs"][2]
        self.assertEqual(south["circle"], "C-S")
        self.assertEqual(south["priority"], "P1")
        self.assertEqual(south["risk"], "High")
        self.assertEqual(south["activity_description"], "Activity south")
        self.assertEqual(south["activity_executor"], "Exec S")
        self.assertEqual(south["planning_status"], "Approved")
        self.assertEqual(south["scheduled_start_date"], "31-12-2026 23:15:45")
        self.assertEqual(south["scheduled_end_date"], "01-01-2027 01:05:10")

        north_partial = data["crs"][1]
        self.assertEqual(north_partial["scheduled_start_date"], "31-12-2026 23:15:45")
        self.assertIsNone(north_partial["scheduled_end_date"])


class NightSpocCrStatusPostTests(NightSpocCrBoardTests):
    def test_role_gating(self):
        self._make_cr("CR-GATE-1", self.t_plus_1)
        for user, expected in (
            (self.spoc, 200),
            (self.admin, 200),
            (self.executor, 403),
        ):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                with patch(
                    "dashboard.features.night_spoc.cr_board.build_cr_status_payload_from_itsm",
                    return_value=(DEFAULT_ITSM_PAYLOAD, []),
                ):
                    resp = self._post_status({"cr_numbers": ["CR-GATE-1"]})
                self.assertEqual(resp.status_code, expected)
                if expected == 200:
                    self._wait_for_job(resp.json()["job_id"])

        self.client.logout()
        resp = self._post_status({"cr_numbers": ["CR-GATE-1"]})
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("login"), resp.url)

    def test_invalid_json_returns_400(self):
        self.client.force_login(self.spoc)
        for raw in ('{"cr_numbers": ', "not json", "[1, 2]"):
            with self.subTest(raw=raw):
                resp = self._post_status(None, raw=raw)
                self.assertEqual(resp.status_code, 400)
                self.assertFalse(resp.json()["ok"])

    def test_invalid_cr_numbers_return_400(self):
        self.client.force_login(self.spoc)
        for payload in (
            {},
            {"cr_numbers": []},
            {"cr_numbers": "CR-1"},
            {"cr_numbers": [123]},
            {"cr_numbers": [""]},
            {"cr_numbers": ["   "]},
        ):
            with self.subTest(payload=payload):
                resp = self._post_status(payload)
                self.assertEqual(resp.status_code, 400)
                self.assertFalse(resp.json()["ok"])

    def test_unknown_or_inactive_crs_return_400(self):
        self._make_cr("CR-KNOWN-1", self.t_plus_1)
        self._make_inactive_cr("CR-INACT-2", self.t_plus_1)

        self.client.force_login(self.spoc)
        for crs in (["CR-UNKNOWN-9"], ["CR-KNOWN-1", "CR-UNKNOWN-9"], ["CR-INACT-2"]):
            with self.subTest(crs=crs):
                resp = self._post_status({"cr_numbers": crs})
                self.assertEqual(resp.status_code, 400)
                data = resp.json()
                self.assertFalse(data["ok"])
                for cr in crs:
                    if cr != "CR-KNOWN-1":
                        self.assertIn(cr, data["message"])

    def test_date_scoped_validation_and_any_active_without_date(self):
        target = date(2026, 12, 10)
        self._make_cr("CR-D10", target)
        self._make_cr("CR-D11", target + timedelta(days=1))

        self.client.force_login(self.spoc)
        resp = self._post_status(
            {"cr_numbers": ["CR-D10", "CR-D11"], "date": target.isoformat()}
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("CR-D11", resp.json()["message"])

        resp = self._post_status({"cr_numbers": ["CR-D10"], "date": "bad-date"})
        self.assertEqual(resp.status_code, 400)

        # Without date, any active CR is accepted even if not on T+1.
        with patch(
            "dashboard.features.night_spoc.cr_board.build_cr_status_payload_from_itsm",
            return_value=(DEFAULT_ITSM_PAYLOAD, []),
        ):
            resp = self._post_status({"cr_numbers": ["CR-D11"]})
        self.assertEqual(resp.status_code, 200)
        job = self._wait_for_job(resp.json()["job_id"])
        self.assertIsNotNone(job)

    def test_valid_post_runs_worker_and_polls_result(self):
        self._make_cr("CR-W1", self.t_plus_1, region="East")
        self._make_cr("CR-W2", self.t_plus_1, region="West")
        self.client.force_login(self.spoc)

        seen = {}

        def fake_build(
            cr_numbers,
            logs,
            task,
            runtime,
            headless_arg,
            timestamp_fn,
            user_email,
        ):
            seen.update(
                {
                    "cr_numbers": cr_numbers,
                    "task_name": task["name"],
                    "headless_arg": headless_arg,
                    "runtime": runtime,
                    "user_email": user_email,
                    "has_timestamp_fn": callable(timestamp_fn),
                }
            )
            logs.append("fetched from ITSM")
            return (
                {
                    "ok": True,
                    "statuses": {cr: "Open" for cr in cr_numbers},
                },
                [],
            )

        with patch(
            "dashboard.features.night_spoc.cr_board.build_cr_status_payload_from_itsm",
            side_effect=fake_build,
        ):
            resp = self._post_status(
                {
                    "cr_numbers": ["CR-W1", "CR-W2"],
                    "date": self.t_plus_1.isoformat(),
                    "user_email": "override@example.com",
                }
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["ok"])
            job_id = body["job_id"]
            self.assertIn(job_id, night_views._JOBS)

            job = self._wait_for_job(job_id)

        self.assertEqual(job["payload"]["statuses"], {"CR-W1": "Open", "CR-W2": "Open"})
        self.assertEqual(job["runtime"]["status"], "Completed")
        self.assertEqual(job["runtime"]["user_id"], self.spoc.id)
        self.assertIn("fetched from ITSM", job["logs"])
        self.assertEqual(seen["cr_numbers"], ["CR-W1", "CR-W2"])
        self.assertEqual(seen["task_name"], "Night-SPOC CR Status Fetch")
        self.assertFalse(seen["headless_arg"])
        self.assertIs(seen["runtime"], job["runtime"])
        self.assertEqual(seen["user_email"], "override@example.com")
        self.assertTrue(seen["has_timestamp_fn"])

        poll = self.client.get(self.result_url, {"job_id": job_id})
        self.assertEqual(poll.status_code, 200)
        pdata = poll.json()
        self.assertTrue(pdata["ok"])
        self.assertTrue(pdata["done"])
        self.assertEqual(pdata["payload"]["statuses"]["CR-W1"], "Open")
        self.assertIn("fetched from ITSM", pdata["logs"])

    def test_user_email_defaults_to_request_user(self):
        self._make_cr("CR-EMAIL-1", self.t_plus_1)
        self.client.force_login(self.spoc)

        with patch(
            "dashboard.features.night_spoc.cr_board.build_cr_status_payload_from_itsm",
            return_value=(DEFAULT_ITSM_PAYLOAD, []),
        ) as mocked:
            resp = self._post_status({"cr_numbers": ["CR-EMAIL-1"]})
            self.assertEqual(resp.status_code, 200)
            self._wait_for_job(resp.json()["job_id"])

        self.assertEqual(
            mocked.call_args.kwargs["user_email"], self.spoc.email
        )
