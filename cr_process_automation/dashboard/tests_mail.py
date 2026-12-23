"""Tests for Mail Center, Mail ID Database and the Outlook client-bridge APIs."""

import atexit
import base64
import json
import shutil
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from dashboard.models import (
    MailAttachment,
    MailInlineImage,
    MailJob,
    MailRecipient,
    UserManagement,
)

_TEST_MEDIA_ROOT = tempfile.mkdtemp(prefix="cr_mail_tests_")
atexit.register(shutil.rmtree, _TEST_MEDIA_ROOT, ignore_errors=True)


def _make_user(username, role="Validator"):
    return UserManagement.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="MailTest#12345",
        role=role,
    )


@override_settings(MEDIA_ROOT=_TEST_MEDIA_ROOT)
class MailTestCaseBase(TestCase):
    def setUp(self):
        super().setUp()
        self.fake_layer = SimpleNamespace(group_send=AsyncMock(return_value=None))
        patcher = patch(
            "dashboard.Mail.views.get_channel_layer",
            return_value=self.fake_layer,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def broadcast_events(self):
        return [call.args[1] for call in self.fake_layer.group_send.await_args_list]


class MailJobApiTests(MailTestCaseBase):
    def setUp(self):
        super().setUp()
        self.validator = _make_user("mail-val-1", "Validator")
        self.other = _make_user("mail-val-2", "Validator")
        self.admin = _make_user("mail-admin-1", "Admin")
        self.client.force_login(self.validator)

        self.other_client = Client()
        self.other_client.force_login(self.other)

        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

        self.jobs_url = reverse("mail_jobs")
        self.recipients_url = reverse("mail_recipients")

    def test_create_job_with_attachment_and_payload_absolute_url(self):
        upload = SimpleUploadedFile("notes.txt", b"attachment payload", content_type="text/plain")
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                self.jobs_url,
                data={
                    "channel": "client",
                    "action": "create",
                    "to": "dest@example.com",
                    "cc": "cc@example.com",
                    "bcc": "",
                    "subject": "Test attachment mail",
                    "body": "Body text",
                    "body_is_html": "0",
                    "attachments": [upload],
                },
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        job = MailJob.objects.using("default").get(pk=data["job_id"])
        self.assertEqual(job.created_by_id, self.validator.pk)
        self.assertEqual(job.status, MailJob.STATUS_PENDING)
        self.assertEqual(MailAttachment.objects.using("default").filter(job=job).count(), 1)

        payload_resp = self.client.get(reverse("mail_job_payload", args=[job.pk]))
        self.assertEqual(payload_resp.status_code, 200)
        payload = payload_resp.json()
        self.assertEqual(payload["job_id"], job.pk)
        self.assertEqual(payload["action"], "create")
        self.assertEqual(len(payload["attachments"]), 1)
        att_info = payload["attachments"][0]
        att = MailAttachment.objects.using("default").filter(job=job).first()
        expected_url = f"http://testserver{reverse('mail_attachment', args=[job.pk, att.pk])}"
        self.assertEqual(att_info["url"], expected_url)
        self.assertTrue(att_info["url"].startswith("http://"))
        self.assertEqual(att_info["name"], "notes.txt")

        dl = self.client.get(reverse("mail_attachment", args=[job.pk, att.pk]))
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(b"".join(dl.streaming_content), b"attachment payload")

        events = self.broadcast_events()
        self.assertTrue(events)
        created_events = [e for e in events if "job_created" in e.get("payload", {})]
        self.assertTrue(created_events)
        self.assertEqual(created_events[-1]["payload"]["job_created"]["id"], job.pk)
        for call in self.fake_layer.group_send.await_args_list:
            self.assertEqual(call.args[0], "mail_jobs")

    def test_html_data_uri_extraction_creates_inline_image_with_cid(self):
        raw_bytes = b"\x89PNG\r\n\x1a\nfake-png-bytes-for-cid"
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        html_body = f'<p>Report below</p><img src="data:image/png;base64,{b64}" alt="pic">'

        resp = self.client.post(
            self.jobs_url,
            data={
                "channel": "client",
                "action": "send",
                "to": "inline@example.com",
                "subject": "Inline image",
                "body": html_body,
                "body_is_html": "true",
            },
        )
        self.assertEqual(resp.status_code, 200)
        job = MailJob.objects.using("default").get(pk=resp.json()["job_id"])
        self.assertTrue(job.body_is_html)
        self.assertNotIn("data:image", job.body)
        self.assertIn("cid:", job.body)

        images = MailInlineImage.objects.using("default").filter(job=job)
        self.assertEqual(images.count(), 1)
        img = images.first()
        self.assertIn(f"cid:{img.content_id}", job.body)
        self.assertEqual(img.content_type, "image/png")
        self.assertEqual(img.file.read(), raw_bytes)

        p = self.client.get(reverse("mail_job_payload", args=[job.pk])).json()
        self.assertTrue(p["html"])
        self.assertEqual(len(p["inline_images"]), 1)
        self.assertEqual(p["inline_images"][0]["content_id"], img.content_id)
        self.assertTrue(p["inline_images"][0]["url"].startswith("http://testserver/"))

        dl = self.client.get(reverse("mail_inline_image", args=[job.pk, img.pk]))
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(b"".join(dl.streaming_content), raw_bytes)

    def test_uploaded_inline_images_create_cid_references_and_html_flag(self):
        upload = SimpleUploadedFile("logo.png", b"logo-bytes", content_type="image/png")
        resp = self.client.post(
            self.jobs_url,
            data={
                "channel": "client",
                "action": "create",
                "to": "a@example.com",
                "subject": "With upload",
                "body": '<img src="cid:logo-cid">',
                "body_is_html": "0",
                "inline_images": [upload],
                "inline_image_cids": ["<logo-cid>"],
            },
        )
        self.assertEqual(resp.status_code, 200)
        job = MailJob.objects.using("default").get(pk=resp.json()["job_id"])
        self.assertTrue(job.body_is_html)
        self.assertEqual(MailInlineImage.objects.using("default").filter(job=job).count(), 1)
        img = MailInlineImage.objects.using("default").filter(job=job).first()
        self.assertEqual(img.content_id, "logo-cid")

    def test_create_job_invalid_action_or_channel_returns_400(self):
        for extra in (
            {"action": "explode"},
            {"channel": "smtp"},
            {"action": "reply", "reply_within_days": "not-a-number"},
        ):
            with self.subTest(extra=extra):
                base = {
                    "channel": "client",
                    "action": "create",
                    "to": "a@example.com",
                    "subject": "S",
                    "body": "B",
                }
                base.update(extra)
                resp = self.client.post(self.jobs_url, data=base)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())
        self.assertEqual(MailJob.objects.using("default").count(), 0)
        self.fake_layer.group_send.assert_not_called()

    def test_result_endpoint_updates_status_and_broadcasts(self):
        job = MailJob.objects.using("default").create(
            channel=MailJob.CHANNEL_CLIENT,
            action=MailJob.ACTION_CREATE,
            to="a@example.com",
            subject="Result test",
            body="hello",
            created_by=self.validator,
            status=MailJob.STATUS_PENDING,
        )
        result_url = reverse("mail_job_result", args=[job.pk])

        with self.captureOnCommitCallbacks(execute=True):
            ok_resp = self.client.post(
                result_url,
                data=json.dumps({"ok": True, "response": {"message": "Draft created", "to": "a@example.com"}}),
                content_type="application/json",
            )
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(ok_resp.json()["status"], MailJob.STATUS_DONE)
        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_DONE)
        self.assertIsNotNone(job.processed_at)
        self.assertEqual(job.error, "")
        self.assertIn("Draft created", job.detail)

        events = self.broadcast_events()
        self.assertTrue(events)
        updated_payload = [e for e in events if "job_updated" in e.get("payload", {})]
        self.assertTrue(updated_payload)
        self.assertEqual(updated_payload[-1]["payload"]["job_updated"]["status"], MailJob.STATUS_DONE)

        fail_resp = self.client.post(
            result_url,
            data=json.dumps({"ok": False, "error": "Outlook busy"}),
            content_type="application/json",
        )
        self.assertEqual(fail_resp.status_code, 200)
        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_FAILED)
        self.assertEqual(job.error, "Outlook busy")
        self.assertIsNotNone(job.processed_at)

        self.assertEqual(self.client.get(result_url).status_code, 405)
        bad_json = self.client.post(result_url, data="{not-json", content_type="application/json")
        self.assertEqual(bad_json.status_code, 400)

    def test_ownership_enforced_on_payload_result_and_downloads(self):
        job = MailJob.objects.using("default").create(
            channel=MailJob.CHANNEL_CLIENT,
            action=MailJob.ACTION_CREATE,
            to="owner@example.com",
            subject="Private job",
            body="body",
            created_by=self.validator,
            status=MailJob.STATUS_PENDING,
        )
        att = MailAttachment.objects.using("default").create(
            job=job,
            file=ContentFile(b"secret attachment", name="secret.txt"),
            original_name="secret.txt",
        )
        img = MailInlineImage.objects.using("default").create(
            job=job,
            file=ContentFile(b"secret image", name="secret.png"),
            original_name="secret.png",
            content_id="secret-cid",
            content_type="image/png",
        )

        urls_and_checks = [
            ("GET", reverse("mail_job_payload", args=[job.pk]), None),
            (
                "POST",
                reverse("mail_job_result", args=[job.pk]),
                json.dumps({"ok": True, "response": {"message": "stolen"}}),
            ),
            ("GET", reverse("mail_attachment", args=[job.pk, att.pk]), None),
            ("GET", reverse("mail_inline_image", args=[job.pk, img.pk]), None),
        ]
        for method, url, body in urls_and_checks:
            with self.subTest(url=url):
                if method == "POST":
                    resp = self.other_client.post(url, data=body, content_type="application/json")
                else:
                    resp = self.other_client.get(url)
                self.assertIn(resp.status_code, (403, 404))

        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_PENDING, "Other user must not update job status")

        # Owner and Admin can access.
        self.assertEqual(self.client.get(urls_and_checks[0][1]).status_code, 200)
        self.assertEqual(self.admin_client.get(urls_and_checks[0][1]).status_code, 200)
        self.assertEqual(
            self.admin_client.get(reverse("mail_attachment", args=[job.pk, att.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.admin_client.get(reverse("mail_inline_image", args=[job.pk, img.pk])).status_code,
            200,
        )

        # Mismatched attachment/job pairing 404s even for owner.
        other_job = MailJob.objects.using("default").create(
            subject="Other", created_by=self.validator
        )
        self.assertEqual(
            self.client.get(reverse("mail_attachment", args=[other_job.pk, att.pk])).status_code,
            404,
        )

    def test_queue_listing_filter_and_newest_first(self):
        j1 = MailJob.objects.using("default").create(
            action="create", subject="First", status="pending", created_by=self.validator
        )
        j2 = MailJob.objects.using("default").create(
            action="send", subject="Other user job", status="done", created_by=self.other
        )
        j3 = MailJob.objects.using("default").create(
            action="reply", subject="Third", status="failed", error="boom", created_by=self.validator
        )

        resp = self.client.get(self.jobs_url)
        self.assertEqual(resp.status_code, 200)
        jobs = resp.json()["jobs"]
        self.assertEqual([j["id"] for j in jobs], [j3.pk, j1.pk])
        self.assertNotIn(j2.pk, [j["id"] for j in jobs])
        for item in jobs:
            for key in ("id", "action", "subject", "status", "updated_at", "error"):
                self.assertIn(key, item)
        self.assertEqual(jobs[0]["error"], "boom")

        admin_jobs = self.admin_client.get(self.jobs_url).json()["jobs"]
        self.assertEqual([j["id"] for j in admin_jobs[:3]], [j3.pk, j2.pk, j1.pk])

        # Non-POST/GET methods rejected.
        self.assertEqual(self.client.put(self.jobs_url, data="{}", content_type="application/json").status_code, 405)


class MailRecipientApiTests(MailTestCaseBase):
    def setUp(self):
        super().setUp()
        self.validator = _make_user("recip-val", "Validator")
        self.executor = _make_user("recip-exec", "Executor")
        self.client.force_login(self.validator)
        self.executor_client = Client()
        self.executor_client.force_login(self.executor)
        self.list_url = reverse("mail_recipients")

    def detail_url(self, pk):
        return reverse("mail_recipient_detail", args=[pk])

    def post_json(self, url, payload, method="post"):
        return getattr(self.client, method)(
            url, data=json.dumps(payload), content_type="application/json"
        )

    def test_recipient_create_and_normalization(self):
        resp = self.post_json(
            self.list_url,
            {
                "domain": "  RAN  ",
                "circle": " TN ",
                "noc": " NOC-1 ",
                "to_emails": "Alice@Example.com; Bob@example.com\nalice@example.com",
                "cc_emails": "Carol@Example.COM, DAVE@example.com;carol@example.com",
            },
        )
        self.assertEqual(resp.status_code, 200)
        rec_data = resp.json()["recipient"]
        self.assertEqual(rec_data["domain"], "RAN")
        self.assertEqual(rec_data["circle"], "TN")
        self.assertEqual(rec_data["noc"], "NOC-1")
        self.assertEqual(rec_data["to_emails"], "alice@example.com, bob@example.com")
        self.assertEqual(rec_data["cc_emails"], "carol@example.com, dave@example.com")
        self.assertTrue(rec_data["is_active"])

        rec = MailRecipient.objects.using("default").get(pk=rec_data["id"])
        self.assertEqual(rec.updated_by_id, self.validator.pk)

        listed = self.client.get(self.list_url)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()["recipients"]), 1)
        self.assertEqual(listed.json()["recipients"][0]["id"], rec.pk)

    def test_recipient_validation_errors_return_400(self):
        base = {
            "domain": "RAN",
            "circle": "TN",
            "noc": "",
            "to_emails": "ok@example.com",
            "cc_emails": "",
        }
        invalid_payloads = [
            dict(base, domain="   "),
            dict(base, domain=""),
            dict(base, circle=""),
            dict(base, to_emails=""),
            dict(base, to_emails="valid@example.com, not-an-email"),
            dict(base, to_emails="ok@example.com; alsobad"),
            dict(base, cc_emails="bad_cc_address"),
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                resp = self.post_json(self.list_url, payload)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())
        self.assertEqual(MailRecipient.objects.using("default").count(), 0)

    def test_recipient_duplicate_scope_returns_400(self):
        first = self.post_json(
            self.list_url,
            {"domain": "RAN", "circle": "TN", "noc": "N1", "to_emails": "a@example.com"},
        )
        self.assertEqual(first.status_code, 200)

        dup = self.post_json(
            self.list_url,
            {"domain": "RAN", "circle": "TN", "noc": "N1", "to_emails": "other@example.com"},
        )
        self.assertEqual(dup.status_code, 400)
        self.assertIn("error", dup.json())
        self.assertEqual(MailRecipient.objects.using("default").count(), 1)

        # Same domain/circle with different NOC is a distinct scope.
        second = self.post_json(
            self.list_url,
            {"domain": "RAN", "circle": "TN", "noc": "N2", "to_emails": "b@example.com"},
        )
        self.assertEqual(second.status_code, 200)

        # Updating second into first's scope must also fail cleanly with 400.
        update_dup = self.post_json(
            self.detail_url(second.json()["recipient"]["id"]),
            {"noc": "N1"},
            method="patch",
        )
        self.assertEqual(update_dup.status_code, 400)

    def test_recipient_update_and_delete(self):
        created = self.post_json(
            self.list_url,
            {
                "domain": "RAN",
                "circle": "TN",
                "noc": "",
                "to_emails": "a@example.com",
                "cc_emails": "",
                "is_active": True,
            },
        ).json()["recipient"]
        url = self.detail_url(created["id"])

        put_resp = self.post_json(
            url,
            {
                "domain": "RAN",
                "circle": "KA",
                "noc": "BLR",
                "to_emails": "X@Example.com; y@example.com",
                "cc_emails": "Z@Example.com",
                "is_active": False,
            },
            method="put",
        )
        self.assertEqual(put_resp.status_code, 200)
        rec = MailRecipient.objects.using("default").get(pk=created["id"])
        self.assertEqual(rec.circle, "KA")
        self.assertEqual(rec.noc, "BLR")
        self.assertEqual(rec.to_emails, "x@example.com, y@example.com")
        self.assertEqual(rec.cc_emails, "z@example.com")
        self.assertFalse(rec.is_active)
        self.assertEqual(rec.updated_by_id, self.validator.pk)

        patch_resp = self.post_json(
            url, {"to_emails": "Only@Example.com"}, method="patch"
        )
        self.assertEqual(patch_resp.status_code, 200)
        rec.refresh_from_db(using="default")
        self.assertEqual(rec.to_emails, "only@example.com")
        self.assertEqual(rec.circle, "KA", "PATCH should preserve omitted fields")

        bad_put = self.post_json(url, {"to_emails": "bad"}, method="put")
        self.assertEqual(bad_put.status_code, 400)

        del_resp = self.client.delete(url)
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(MailRecipient.objects.using("default").filter(pk=created["id"]).exists())
        self.assertEqual(self.client.delete(url).status_code, 404)

    def test_recipient_api_requires_module_role(self):
        self.assertEqual(self.executor_client.get(self.list_url).status_code, 403)
        self.assertEqual(
            self.executor_client.post(
                self.list_url,
                data=json.dumps({"domain": "A", "circle": "B", "to_emails": "a@example.com"}),
                content_type="application/json",
            ).status_code,
            403,
        )


class MailPageAccessTests(MailTestCaseBase):
    def setUp(self):
        super().setUp()
        self.validator = _make_user("page-val", "Validator")
        self.executor = _make_user("page-exec", "Executor")
        self.validator_client = Client()
        self.validator_client.force_login(self.validator)
        self.executor_client = Client()
        self.executor_client.force_login(self.executor)

    def test_pages_render_200_for_validator_and_403_for_executor(self):
        center_url = reverse("mail_center")
        db_url = reverse("mail_id_database")

        center = self.validator_client.get(center_url)
        self.assertEqual(center.status_code, 200)
        self.assertContains(center, "Mail Center")
        self.assertContains(center, 'id="mail-compose-form"')
        self.assertContains(center, 'name="reply_target"')
        self.assertContains(center, 'name="reply_match"')
        self.assertContains(center, 'name="subject_match"')
        self.assertContains(center, 'name="reply_within_days"')
        self.assertContains(center, 'name="reply_mode"')
        self.assertContains(center, 'name="recipient_mode"')
        self.assertContains(center, "mail-recipient-datalist")
        self.assertContains(center, "mail_bridge.js")
        self.assertContains(center, "mail_center.js")

        db = self.validator_client.get(db_url)
        self.assertEqual(db.status_code, 200)
        self.assertContains(db, "Mail ID Database")
        self.assertContains(db, 'id="mdb-form"')

        self.assertEqual(self.executor_client.get(center_url).status_code, 403)
        self.assertEqual(self.executor_client.get(db_url).status_code, 403)

        # Anonymous users are sent to login.
        self.assertEqual(Client().get(center_url).status_code, 302)

    def test_mail_center_page_renders_existing_recipient_and_job_context(self):
        MailRecipient.objects.using("default").create(
            domain="RAN", circle="TN", noc="", to_emails="team@example.com"
        )
        MailJob.objects.using("default").create(
            subject="Visible to owner", created_by=self.validator
        )
        MailJob.objects.using("default").create(
            subject="Other user private subject", created_by=self.executor
        )
        resp = self.validator_client.get(reverse("mail_center"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "team@example.com")
        self.assertContains(resp, "Visible to owner")
        self.assertNotContains(resp, "Other user private subject")
