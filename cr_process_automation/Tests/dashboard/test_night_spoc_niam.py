"""Tests for the Night-SPOC NIAM tickets API and dashboard partial."""

from datetime import date, timedelta

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from dashboard.models import NIAMTicketGenerationTable, UserManagement

EXPECTED_FIELDS = {
    "id",
    "sr_or_change_number",
    "activity_title",
    "node_details",
    "requested_for_email",
    "domain",
    "access_type",
    "niam_ticket_status",
    "failure_reason",
    "project_name",
    "request_for",
}


class NightSpocNiamTicketsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.spoc = UserManagement.objects.create_user(
            username="ns-niam-spoc",
            email="ns-niam-spoc@example.com",
            password="Pass#12345",
            role="Night-SPOC",
            employee_name="Night Spoc",
        )
        cls.admin = UserManagement.objects.create_user(
            username="ns-niam-admin",
            email="ns-niam-admin@example.com",
            password="Pass#12345",
            role="Admin",
            employee_name="Admin User",
        )
        cls.executor = UserManagement.objects.create_user(
            username="ns-niam-exec",
            email="ns-niam-exec@example.com",
            password="Pass#12345",
            role="Executor",
            employee_name="Exec User",
        )

    def setUp(self):
        self.url = reverse("night_spoc_niam_tickets")
        self.t_plus_1 = timezone.localdate() + timedelta(days=1)

    def _client_for(self, user):
        client = Client()
        client.force_login(user)
        return client

    def _make_ticket(self, execution_date=None, **overrides):
        defaults = {
            "execution_date": (
                self.t_plus_1 if execution_date is None else execution_date
            ),
            "sno": 1,
            "sr_or_change_number": "CR-100",
            "activity_title": "Activity title",
            "node_details": "NODE1, NODE2",
            "requested_for_email": "requester@example.com",
            "domain": "IP",
            "access_type": "Read",
            "niam_ticket_status": "Success",
            "failure_reason": "",
            "project_name": "Project X",
            "request_for": "User A",
        }
        defaults.update(overrides)
        return NIAMTicketGenerationTable.objects.create(**defaults)

    def test_night_spoc_and_admin_get_200(self):
        for user in (self.spoc, self.admin):
            with self.subTest(role=user.role):
                resp = self._client_for(user).get(self.url)
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(resp.json()["ok"])

    def test_executor_gets_403(self):
        resp = self._client_for(self.executor).get(self.url)
        self.assertEqual(resp.status_code, 403)

    def test_anonymous_redirects_302(self):
        resp = Client().get(self.url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("login"), resp.url)

    def test_default_date_is_t_plus_1(self):
        matching = self._make_ticket(execution_date=self.t_plus_1, sr_or_change_number="CR-T1")
        other = self._make_ticket(
            execution_date=self.t_plus_1 + timedelta(days=1),
            sr_or_change_number="CR-T2",
        )
        today_row = self._make_ticket(
            execution_date=timezone.localdate(),
            sr_or_change_number="CR-T0",
        )
        null_row = NIAMTicketGenerationTable.objects.create(
            execution_date=None, sr_or_change_number="CR-NULL"
        )

        resp = self._client_for(self.spoc).get(self.url)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["date"], self.t_plus_1.isoformat())
        self.assertEqual(data["count"], 1)
        ids = {t["id"] for t in data["tickets"]}
        self.assertIn(matching.id, ids)
        self.assertNotIn(other.id, ids)
        self.assertNotIn(today_row.id, ids)
        self.assertNotIn(null_row.id, ids)

    def test_explicit_date_filters_rows(self):
        target_day = date(2026, 12, 28)
        wanted = self._make_ticket(
            execution_date=target_day, sr_or_change_number="CR-WANT"
        )
        other = self._make_ticket(
            execution_date=self.t_plus_1, sr_or_change_number="CR-OTHER"
        )

        resp = self._client_for(self.admin).get(self.url, {"date": target_day.isoformat()})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["date"], target_day.isoformat())
        self.assertEqual(data["count"], 1)
        ids = {t["id"] for t in data["tickets"]}
        self.assertIn(wanted.id, ids)
        self.assertNotIn(other.id, ids)
        self.assertEqual(
            [t["sr_or_change_number"] for t in data["tickets"]], ["CR-WANT"]
        )

    def test_invalid_date_returns_400(self):
        for raw in ("not-a-date", "2026-13-40", "2026/12/31"):
            with self.subTest(date=raw):
                resp = self._client_for(self.spoc).get(self.url, {"date": raw})
                self.assertEqual(resp.status_code, 400)
                data = resp.json()
                self.assertFalse(data["ok"])
                self.assertTrue(data["message"])

    def test_summary_counts_normalised_and_blank_to_pending(self):
        self._make_ticket(niam_ticket_status="Success", sr_or_change_number="CR-1")
        self._make_ticket(niam_ticket_status="Success", sr_or_change_number="CR-2")
        self._make_ticket(niam_ticket_status=" Failure ", sr_or_change_number="CR-3")
        self._make_ticket(niam_ticket_status="", sr_or_change_number="CR-4")
        self._make_ticket(niam_ticket_status=None, sr_or_change_number="CR-5")
        self._make_ticket(niam_ticket_status="   ", sr_or_change_number="CR-6")
        self._make_ticket(niam_ticket_status="In Progress", sr_or_change_number="CR-7")
        self._make_ticket(
            execution_date=self.t_plus_1 + timedelta(days=1),
            niam_ticket_status="Success",
            sr_or_change_number="CR-OTHER-DATE",
        )

        resp = self._client_for(self.spoc).get(self.url)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["count"], 7)
        self.assertEqual(
            data["summary"],
            {
                "Failure": 1,
                "In Progress": 1,
                "Pending": 3,
                "Success": 2,
                "total": 7,
            },
        )

    def test_empty_result_returns_count_zero_and_total_zero(self):
        empty_day = self.t_plus_1 + timedelta(days=10)
        self._make_ticket(execution_date=self.t_plus_1, sr_or_change_number="CR-ELSEWHERE")

        resp = self._client_for(self.spoc).get(self.url, {"date": empty_day.isoformat()})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["date"], empty_day.isoformat())
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["summary"], {"total": 0})
        self.assertEqual(data["summary"]["total"], 0)
        self.assertEqual(data["tickets"], [])
        self.assertTrue(data["message"])

    def test_payload_fields_present_and_values(self):
        row = self._make_ticket(
            sno=4,
            sr_or_change_number="SR-42",
            activity_title="Node upgrade",
            node_details="N1, N2",
            requested_for_email="person@example.com",
            domain="RAN",
            access_type="Read-Write",
            niam_ticket_status="Raised",
            failure_reason="",
            project_name="Project Y",
            request_for="Team RAN",
        )
        resp = self._client_for(self.spoc).get(self.url)
        self.assertEqual(resp.status_code, 200)
        tickets = resp.json()["tickets"]
        self.assertEqual(len(tickets), 1)
        payload = tickets[0]
        self.assertEqual(set(payload.keys()), EXPECTED_FIELDS)
        self.assertEqual(payload["id"], row.id)
        self.assertEqual(payload["sr_or_change_number"], "SR-42")
        self.assertEqual(payload["activity_title"], "Node upgrade")
        self.assertEqual(payload["node_details"], "N1, N2")
        self.assertEqual(payload["requested_for_email"], "person@example.com")
        self.assertEqual(payload["domain"], "RAN")
        self.assertEqual(payload["access_type"], "Read-Write")
        self.assertEqual(payload["niam_ticket_status"], "Raised")
        self.assertEqual(payload["failure_reason"], "")
        self.assertEqual(payload["project_name"], "Project Y")
        self.assertEqual(payload["request_for"], "Team RAN")

    def test_ordering_by_sr_then_sno_nulls_last(self):
        r_sr2 = self._make_ticket(sr_or_change_number="SR-002", sno=2)
        r_sr1_sno3 = self._make_ticket(sr_or_change_number="SR-001", sno=3)
        r_sr1_sno1 = self._make_ticket(sr_or_change_number="SR-001", sno=1)
        r_sr1_sno_null = self._make_ticket(sr_or_change_number="SR-001", sno=None)
        r_sr_null = self._make_ticket(sr_or_change_number=None, sno=5)

        resp = self._client_for(self.spoc).get(self.url)
        self.assertEqual(resp.status_code, 200)
        ordered_ids = [t["id"] for t in resp.json()["tickets"]]
        self.assertEqual(
            ordered_ids,
            [
                r_sr1_sno1.id,
                r_sr1_sno3.id,
                r_sr1_sno_null.id,
                r_sr2.id,
                r_sr_null.id,
            ],
        )

    def test_night_spoc_page_renders_niam_partial(self):
        resp = self._client_for(self.spoc).get(reverse("night_spoc"))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode("utf-8")
        self.assertIn('id="night-spoc-niam-panel"', content)
        self.assertIn("Fetch NIAM Tickets", content)
        self.assertIn(f'value="{self.t_plus_1.isoformat()}"', content)
