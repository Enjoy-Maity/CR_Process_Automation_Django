"""Tests for Mail Center, Mail ID Database and the Outlook client-bridge APIs."""

import atexit
import base64
import json
import shutil
import tempfile
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from channels.layers import InMemoryChannelLayer
from channels.testing import WebsocketCommunicator
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from dashboard.models import (
    MailAttachment,
    MailInlineImage,
    MailJob,
    MailRecipient,
    UserManagement,
)

_TEST_MEDIA_ROOT = tempfile.mkdtemp(prefix="cr_mail_tests_")
atexit.register(shutil.rmtree, _TEST_MEDIA_ROOT, ignore_errors=True)

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64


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
        called_groups = {call.args[0] for call in self.fake_layer.group_send.await_args_list}
        self.assertEqual(
            called_groups,
            {f"mail_jobs_user_{self.validator.pk}", "mail_jobs_admin"},
        )
        self.assertNotIn("mail_jobs", called_groups)
        for event in events:
            self.assertEqual(event["type"], "mail.job")
            for summary in event["payload"].values():
                self.assertEqual(
                    set(summary.keys()),
                    {"id", "action", "status", "updated_at"},
                )
                self.assertEqual(summary["id"], job.pk)
        created_events = [e for e in events if "job_created" in e.get("payload", {})]
        self.assertTrue(created_events)
        self.assertEqual(created_events[-1]["payload"]["job_created"]["id"], job.pk)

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
        upload = SimpleUploadedFile("logo.png", _PNG_BYTES, content_type="image/png")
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

    def test_claim_and_result_cas_and_late_result_rejected(self):
        job = MailJob.objects.using("default").create(
            channel=MailJob.CHANNEL_CLIENT,
            action=MailJob.ACTION_CREATE,
            to="a@example.com",
            subject="Result test",
            body="hello",
            created_by=self.validator,
            status=MailJob.STATUS_PENDING,
        )
        claim_url = reverse("mail_job_claim", args=[job.pk])
        result_url = reverse("mail_job_result", args=[job.pk])

        # Result on an unclaimed (pending) job is rejected with 409.
        unclaimed = self.client.post(
            result_url,
            data=json.dumps({"ok": True, "response": {"message": "too early"}}),
            content_type="application/json",
        )
        self.assertEqual(unclaimed.status_code, 409)

        # Non-POST claim rejected with 405.
        self.assertEqual(self.client.get(claim_url).status_code, 405)

        with self.captureOnCommitCallbacks(execute=True):
            claim_resp = self.client.post(claim_url)
        self.assertEqual(claim_resp.status_code, 200)
        claim_data = claim_resp.json()
        self.assertTrue(claim_data["claimed"])
        self.assertEqual(claim_data["status"], MailJob.STATUS_PROCESSING)
        self.assertIn("payload", claim_data)
        self.assertEqual(claim_data["payload"]["job_id"], job.pk)
        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_PROCESSING)
        self.assertIsNotNone(job.processed_at)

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
        done_processed_at = job.processed_at
        done_detail = job.detail
        done_updated_at = job.updated_at

        # Late/duplicate result must return 409 and NEVER overwrite done.
        late = self.client.post(
            result_url,
            data=json.dumps({"ok": False, "error": "late failure overwrite attempt"}),
            content_type="application/json",
        )
        self.assertEqual(late.status_code, 409)
        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_DONE)
        self.assertEqual(job.detail, done_detail)
        self.assertEqual(job.error, "")
        self.assertEqual(job.processed_at, done_processed_at)
        self.assertEqual(job.updated_at, done_updated_at)

        events = self.broadcast_events()
        updated_payload = [e for e in events if "job_updated" in e.get("payload", {})]
        self.assertTrue(updated_payload)
        self.assertEqual(updated_payload[-1]["payload"]["job_updated"]["status"], MailJob.STATUS_DONE)

    def test_failed_result_from_processing_job(self):
        job = MailJob.objects.using("default").create(
            action=MailJob.ACTION_SEND,
            subject="Fail job",
            created_by=self.validator,
            status=MailJob.STATUS_PENDING,
        )
        self.assertEqual(
            self.client.post(reverse("mail_job_claim", args=[job.pk])).status_code, 200
        )
        fail_resp = self.client.post(
            reverse("mail_job_result", args=[job.pk]),
            data=json.dumps({"ok": False, "error": "Outlook busy"}),
            content_type="application/json",
        )
        self.assertEqual(fail_resp.status_code, 200)
        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_FAILED)
        self.assertEqual(job.error, "Outlook busy")
        self.assertIsNotNone(job.processed_at)

        # Second result cannot flip failed -> done.
        second = self.client.post(
            reverse("mail_job_result", args=[job.pk]),
            data=json.dumps({"ok": True, "response": {"message": "late ok"}}),
            content_type="application/json",
        )
        self.assertEqual(second.status_code, 409)
        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_FAILED)
        self.assertEqual(job.error, "Outlook busy")

        self.assertEqual(
            self.client.get(reverse("mail_job_result", args=[job.pk])).status_code, 405
        )
        claimed_job = MailJob.objects.using("default").create(
            subject="Bad json", created_by=self.validator, status=MailJob.STATUS_PROCESSING
        )
        bad_json = self.client.post(
            reverse("mail_job_result", args=[claimed_job.pk]),
            data="{not-json",
            content_type="application/json",
        )
        self.assertEqual(bad_json.status_code, 400)

    def test_claim_cas_race_and_stale_lease_reclaim(self):
        job = MailJob.objects.using("default").create(
            action="send", subject="Race", created_by=self.validator, status=MailJob.STATUS_PENDING
        )
        claim_url = reverse("mail_job_claim", args=[job.pk])

        # Non-owner non-Admin is rejected by ownership check before CAS.
        self.assertEqual(self.other_client.post(claim_url).status_code, 403)

        # Two authorised clients race (owner and Admin); exactly one CAS wins.
        first = self.client.post(claim_url)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()["claimed"])

        admin_second = self.admin_client.post(claim_url)
        self.assertEqual(admin_second.status_code, 409)
        self.assertFalse(admin_second.json()["claimed"])
        same_user_second = self.client.post(claim_url)
        self.assertEqual(same_user_second.status_code, 409)

        # Simulate lease expiry (> 10 minutes since processed_at heartbeat).
        old_ts = timezone.now() - timedelta(minutes=11)
        MailJob.objects.using("default").filter(pk=job.pk).update(
            status=MailJob.STATUS_PROCESSING, processed_at=old_ts
        )
        reclaim = self.admin_client.post(claim_url)
        self.assertEqual(reclaim.status_code, 200)
        self.assertTrue(reclaim.json()["claimed"])
        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_PROCESSING)
        self.assertGreater(job.processed_at, old_ts)

        # Admin (current lease holder) reports result; late result from original owner gets 409.
        admin_done = self.admin_client.post(
            reverse("mail_job_result", args=[job.pk]),
            data=json.dumps({"ok": True, "response": {"message": "admin reclaimer done"}}),
            content_type="application/json",
        )
        self.assertEqual(admin_done.status_code, 200)
        late_original = self.client.post(
            reverse("mail_job_result", args=[job.pk]),
            data=json.dumps({"ok": False, "error": "original owner late fail"}),
            content_type="application/json",
        )
        self.assertEqual(late_original.status_code, 409)
        job.refresh_from_db(using="default")
        self.assertEqual(job.status, MailJob.STATUS_DONE)
        self.assertIn("admin reclaimer done", job.detail)
        self.assertEqual(job.error, "")

    def test_recipient_ownership_on_claim_and_result(self):
        job = MailJob.objects.using("default").create(
            subject="Owned", created_by=self.validator, status=MailJob.STATUS_PROCESSING
        )
        self.assertEqual(self.other_client.post(reverse("mail_job_claim", args=[job.pk])).status_code, 403)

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
            ("POST", reverse("mail_job_claim", args=[job.pk]), "{}"),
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
                    resp = self.other_client.post(url, data=body or "{}", content_type="application/json")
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

    def test_svg_and_spoofed_inline_rejected_magic_bytes_and_download_headers(self):
        # SVG upload rejected outright.
        svg = SimpleUploadedFile("evil.svg", b'<svg onload="alert(1)"></svg>', content_type="image/svg+xml")
        resp = self.client.post(
            self.jobs_url,
            data={
                "action": "create", "to": "a@example.com", "subject": "svg",
                "body": '<img src="cid:x">', "body_is_html": "1",
                "inline_images": [svg], "inline_image_cids": ["x"],
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(MailJob.objects.using("default").count(), 0)

        # HTML bytes disguised as image/png rejected by magic bytes.
        fake = SimpleUploadedFile("evil.png", b"<html><script>alert(1)</script></html>", content_type="image/png")
        resp_fake = self.client.post(
            self.jobs_url,
            data={
                "action": "create", "to": "a@example.com", "subject": "fake",
                "body": '<img src="cid:x">', "body_is_html": "1",
                "inline_images": [fake], "inline_image_cids": ["x"],
            },
        )
        self.assertEqual(resp_fake.status_code, 400)
        self.assertEqual(MailJob.objects.using("default").count(), 0)

        # Valid PNG bytes named .svg with text/svg MIME: accepted by magic bytes,
        # content_type and extension derived server-side.
        disguised = SimpleUploadedFile("picture.svg", _PNG_BYTES, content_type="image/svg+xml")
        ok = self.client.post(
            self.jobs_url,
            data={
                "action": "create", "to": "a@example.com", "subject": "ok png",
                "body": '<img src="cid:pic1">', "body_is_html": "1",
                "inline_images": [disguised], "inline_image_cids": ["pic1"],
            },
        )
        self.assertEqual(ok.status_code, 200)
        job_id = ok.json()["job_id"]
        img = MailInlineImage.objects.using("default").filter(job_id=job_id).get()
        self.assertTrue(img.original_name.endswith(".png"))
        self.assertEqual(img.content_type, "image/png")

        dl = self.client.get(reverse("mail_inline_image", args=[job_id, img.pk]))
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl["X-Content-Type-Options"], "nosniff")
        self.assertEqual(dl["Content-Security-Policy"], "sandbox")
        self.assertEqual(dl["Content-Type"], "image/png")
        b"".join(dl.streaming_content)

        # JPEG magic bytes with bogus declared MIME -> derived image/jpeg and .jpg.
        jpg = SimpleUploadedFile("weird.bin", _JPEG_BYTES, content_type="application/octet-stream")
        ok_jpg = self.client.post(
            self.jobs_url,
            data={
                "action": "create", "to": "a@example.com", "subject": "jpg",
                "body": '<img src="cid:pic2">', "body_is_html": "1",
                "inline_images": [jpg], "inline_image_cids": ["pic2"],
            },
        )
        self.assertEqual(ok_jpg.status_code, 200)
        jpg_img = MailInlineImage.objects.using("default").filter(job_id=ok_jpg.json()["job_id"]).get()
        self.assertEqual(jpg_img.content_type, "image/jpeg")
        self.assertTrue(jpg_img.original_name.endswith(".jpg"))

        # Data-URI rejections: SVG, malformed base64, non-image bytes.
        svg_b64 = base64.b64encode(b"<svg></svg>").decode()
        nonimg_b64 = base64.b64encode(b"this is plain text not an image").decode()
        bad_bodies = [
            f'<img src="data:image/svg+xml;base64,{svg_b64}">',
            '<img src="data:image/png;base64,!!!not-valid-base64!!!">',
            f'<img src="data:image/png;base64,{nonimg_b64}">',
        ]
        for body in bad_bodies:
            with self.subTest(body=body[:50]):
                r = self.client.post(
                    self.jobs_url,
                    data={"action": "create", "to": "a@example.com", "subject": "bad", "body": body, "body_is_html": "1"},
                )
                self.assertEqual(r.status_code, 400)

    def test_upload_and_body_and_data_uri_size_caps(self):
        # Per-file cap (patched small to keep test fast, exact size check logic).
        with patch("dashboard.Mail.views.MAX_UPLOAD_FILE_BYTES", 1024):
            big_file = SimpleUploadedFile("big.bin", b"x" * 2048)
            r = self.client.post(self.jobs_url, data={"action": "create", "to": "a@example.com", "subject": "s", "attachments": [big_file]})
            self.assertEqual(r.status_code, 400)

        # Total request upload cap (each file under per-file cap, sum over total cap).
        with patch("dashboard.Mail.views.MAX_UPLOAD_FILE_BYTES", 1024), patch("dashboard.Mail.views.MAX_REQUEST_UPLOAD_BYTES", 1500):
            f1 = SimpleUploadedFile("a.bin", b"a" * 900)
            f2 = SimpleUploadedFile("b.bin", b"b" * 900)
            r2 = self.client.post(self.jobs_url, data={"action": "create", "to": "a@example.com", "subject": "s", "attachments": [f1, f2]})
            self.assertEqual(r2.status_code, 400)
        self.assertEqual(MailJob.objects.using("default").count(), 0)

        # Max 20 attachments.
        many_atts = [SimpleUploadedFile(f"f{i}.txt", b"x") for i in range(21)]
        r3 = self.client.post(self.jobs_url, data={"action": "create", "to": "a@example.com", "subject": "s", "attachments": many_atts})
        self.assertEqual(r3.status_code, 400)

        # Max 20 uploaded inline images.
        many_imgs = [SimpleUploadedFile(f"i{i}.png", _PNG_BYTES, content_type="image/png") for i in range(21)]
        r4 = self.client.post(self.jobs_url, data={"action": "create", "to": "a@example.com", "subject": "s", "inline_images": many_imgs, "body": "x"})
        self.assertEqual(r4.status_code, 400)

        # Body length cap (2 MB).
        r5 = self.client.post(
            self.jobs_url,
            data={"action": "create", "to": "a@example.com", "subject": "s", "body": "x" * (2 * 1024 * 1024 + 10)},
        )
        self.assertEqual(r5.status_code, 400)
        self.assertEqual(MailJob.objects.using("default").count(), 0)

        # Oversized data-URI rejected (ceil(size*4/3)+4 pre-check), never left inline.
        b64_img = base64.b64encode(_PNG_BYTES + b"0" * 200).decode()
        with patch("dashboard.Mail.views.MAX_INLINE_IMAGE_BYTES", 64):
            r6 = self.client.post(
                self.jobs_url,
                data={
                    "action": "create", "to": "a@example.com", "subject": "s",
                    "body": f'<img src="data:image/png;base64,{b64_img}">', "body_is_html": "1",
                },
            )
            self.assertEqual(r6.status_code, 400)
        self.assertEqual(MailJob.objects.using("default").count(), 0)

    def test_mail_field_email_validation_send_to_and_days_clamp(self):
        base = {"action": "create", "to": "ok@example.com", "subject": "S"}
        # Invalid to/cc/bcc rejected.
        for field, val in (("to", "not-an-email"), ("cc", "bad,ok@example.com"), ("bcc", "nope")):
            payload = dict(base)
            payload[field] = val
            with self.subTest(field=field):
                r = self.client.post(self.jobs_url, data=payload)
                self.assertEqual(r.status_code, 400)

        # Send requires To.
        r_send_no_to = self.client.post(self.jobs_url, data={"action": "send", "subject": "S", "to": ""})
        self.assertEqual(r_send_no_to.status_code, 400)
        r_send_bad_to = self.client.post(self.jobs_url, data={"action": "send", "subject": "S", "to": "invalid"})
        self.assertEqual(r_send_bad_to.status_code, 400)

        # Normalized valid recipients (bare + display name, semicolon/comma separators).
        r_ok = self.client.post(
            self.jobs_url,
            data={
                "action": "send",
                "to": "Alice@Example.com; Bob <BOB@example.com>",
                "cc": "Carol@Example.com, carol@example.com",
                "bcc": "Dan@Example.com\n",
                "subject": "  Multi   line\nsubject  ",
                "reply_within_days": "99999",
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        job = MailJob.objects.using("default").get(pk=r_ok.json()["job_id"])
        self.assertIn("alice@example.com", job.to)
        self.assertIn("bob@example.com", job.to)
        self.assertEqual(job.cc, "carol@example.com")
        self.assertEqual(job.bcc, "dan@example.com")
        self.assertNotIn("\n", job.subject)
        self.assertEqual(job.reply_within_days, 3650)

        # Clamp lower bound to 1 and reject non-integer.
        r_low = self.client.post(self.jobs_url, data={"action": "create", "subject": "S", "reply_within_days": "-3"})
        self.assertEqual(r_low.status_code, 200)
        self.assertEqual(MailJob.objects.using("default").get(pk=r_low.json()["job_id"]).reply_within_days, 1)
        r_zero = self.client.post(self.jobs_url, data={"action": "create", "subject": "S", "reply_within_days": "0"})
        self.assertEqual(r_zero.status_code, 200)
        self.assertEqual(MailJob.objects.using("default").get(pk=r_zero.json()["job_id"]).reply_within_days, 1)
        self.assertEqual(self.client.post(self.jobs_url, data={"action": "create", "subject": "S", "reply_within_days": "abc"}).status_code, 400)
        self.assertEqual(self.client.post(self.jobs_url, data={"action": "create", "subject": "S" * 501}).status_code, 400)

    def test_attachment_filenames_sanitized(self):
        f1 = SimpleUploadedFile("..\\..\\evil name?.pdf", b"abc")
        f2 = SimpleUploadedFile("C:\\fakepath\\notes.txt", b"def")
        r = self.client.post(
            self.jobs_url,
            data={"action": "create", "to": "a@example.com", "subject": "files", "attachments": [f1, f2]},
        )
        self.assertEqual(r.status_code, 200)
        names = sorted(MailAttachment.objects.using("default").filter(job_id=r.json()["job_id"]).values_list("original_name", flat=True))
        for name in names:
            self.assertNotIn("\\", name)
            self.assertNotIn("/", name)
            self.assertNotIn("?", name)
            self.assertFalse(name.startswith(".."))
        self.assertIn("notes.txt", names)
        self.assertTrue(any(name.endswith(".pdf") for name in names))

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

    def test_status_filter_on_jobs_list(self):
        MailJob.objects.using("default").create(
            subject="P1", status="pending", created_by=self.validator
        )
        MailJob.objects.using("default").create(
            subject="P2", status="pending", created_by=self.other
        )
        MailJob.objects.using("default").create(
            subject="D1", status="done", created_by=self.validator
        )
        resp = self.client.get(self.jobs_url + "?status=pending&limit=200")
        self.assertEqual(resp.status_code, 200)
        jobs = resp.json()["jobs"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["subject"], "P1")
        self.assertEqual(jobs[0]["status"], "pending")

        done = self.client.get(self.jobs_url + "?status=done")
        self.assertEqual([j["status"] for j in done.json()["jobs"]], ["done"])
        self.assertEqual(self.client.get(self.jobs_url + "?status=bogus").status_code, 400)


@override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
)
class MailQueueWsPrivacyTests(TestCase):
    def test_user_and_admin_groups_isolate_job_events(self):
        from channels.layers import get_channel_layer

        from dashboard.Mail.consumers import MailQueueConsumer

        async def assert_nothing(comm, label, timeout=0.15):
            # receive_output(timeout) cancels the ASGI app task on timeout; use
            # receive_nothing which polls the output queue without side effects.
            if not await comm.receive_nothing(timeout=timeout):
                raise AssertionError(f"{label} unexpectedly received a message")

        async def run():
            app = MailQueueConsumer.as_asgi()
            comms = {}
            users = {
                "v1": SimpleNamespace(id=101, pk=101, is_authenticated=True, role="Validator"),
                "v2": SimpleNamespace(id=102, pk=102, is_authenticated=True, role="Validator"),
                "admin": SimpleNamespace(id=103, pk=103, is_authenticated=True, role="Admin"),
            }
            try:
                for key, user in users.items():
                    comm = WebsocketCommunicator(app, "/ws/mail/jobs/")
                    comm.scope["user"] = user
                    connected, _ = await comm.connect()
                    if not connected:
                        raise AssertionError(f"{key} should be allowed to connect")
                    comms[key] = comm

                exec_comm = WebsocketCommunicator(app, "/ws/mail/jobs/")
                exec_comm.scope["user"] = SimpleNamespace(
                    id=104, pk=104, is_authenticated=True, role="Executor"
                )
                exec_connected, exec_code = await exec_comm.connect()
                if exec_connected:
                    await exec_comm.disconnect()
                    raise AssertionError("Executor must not connect to mail queue WS")
                if exec_code != 4403:
                    raise AssertionError(f"Expected close code 4403, got {exec_code}")

                layer = get_channel_layer()
                if not isinstance(layer, InMemoryChannelLayer):
                    raise AssertionError("Expected InMemoryChannelLayer in test")

                # Broadcast to user 101's group only.
                v1_payload = {"job_updated": {"id": 1, "action": "send", "status": "processing", "updated_at": "t"}}
                await layer.group_send(
                    "mail_jobs_user_101", {"type": "mail.job", "payload": v1_payload}
                )
                msg_v1 = await comms["v1"].receive_json_from(timeout=2)
                if msg_v1 != {"type": "mail.job", "payload": v1_payload}:
                    raise AssertionError(f"v1 did not receive own event: {msg_v1}")
                await assert_nothing(comms["v2"], "v2")
                await assert_nothing(comms["admin"], "admin (non-member of user 101 group)")

                # Admin group receives admin fan-out; ordinary users do not.
                admin_payload = {"job_created": {"id": 2, "action": "create", "status": "pending", "updated_at": "t2"}}
                await layer.group_send(
                    "mail_jobs_admin", {"type": "mail.job", "payload": admin_payload}
                )
                msg_admin = await comms["admin"].receive_json_from(timeout=2)
                if msg_admin != {"type": "mail.job", "payload": admin_payload}:
                    raise AssertionError(f"Admin did not receive admin-group event: {msg_admin}")
                await assert_nothing(comms["v1"], "v1 (admin group)")
                await assert_nothing(comms["v2"], "v2 (admin group)")

                # Legacy shared group must not exist / deliver to anyone.
                await layer.group_send(
                    "mail_jobs", {"type": "mail.job", "payload": {"leak": True}}
                )
                for name in ("v1", "v2", "admin"):
                    await assert_nothing(comms[name], f"{name} (legacy group)")
            finally:
                for comm in comms.values():
                    try:
                        await comm.disconnect()
                    except Exception:  # noqa: BLE001 - best-effort cleanup
                        pass

        async_to_sync(run)()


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

    def test_recipient_case_insensitive_duplicates(self):
        r1 = self.post_json(
            self.list_url,
            {"domain": "RAN", "circle": "TN", "noc": "N1", "to_emails": "a@example.com"},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["recipient"]["domain"], "ran")
        self.assertEqual(r1.json()["recipient"]["circle"], "tn")
        self.assertEqual(r1.json()["recipient"]["noc"], "n1")

        # Different case / surrounding whitespace maps to the exact same stored scope.
        for variant in (
            {"domain": "ran", "circle": "tn", "noc": "n1"},
            {"domain": "RAN", "circle": "tn", "noc": "N1"},
            {"domain": "  Ran ", "circle": " TN\t", "noc": " N1 "},
        ):
            payload = {"to_emails": "b@example.com"}
            payload.update(variant)
            dup = self.post_json(self.list_url, payload)
            self.assertEqual(dup.status_code, 400)
        self.assertEqual(MailRecipient.objects.using("default").count(), 1)

        # Self-exclusion on update and cross-row collision on update.
        r2 = self.post_json(
            self.list_url,
            {"domain": "RAN", "circle": "TN", "noc": "N2", "to_emails": "c@example.com"},
        )
        self.assertEqual(r2.status_code, 200)
        id2 = r2.json()["recipient"]["id"]
        same_self = self.post_json(self.detail_url(id2), {"domain": "ran", "circle": "TN", "noc": "n2"}, method="patch")
        self.assertEqual(same_self.status_code, 200)
        collide = self.post_json(self.detail_url(id2), {"domain": "RAN", "noc": "N1"}, method="patch")
        self.assertEqual(collide.status_code, 400)
        rec2 = MailRecipient.objects.using("default").get(pk=id2)
        self.assertEqual(rec2.noc, "n2")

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
        self.assertEqual(rec_data["domain"], "ran")
        self.assertEqual(rec_data["circle"], "tn")
        self.assertEqual(rec_data["noc"], "noc-1")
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
        self.assertEqual(rec.circle, "ka")
        self.assertEqual(rec.noc, "blr")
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
        self.assertEqual(rec.circle, "ka", "PATCH should preserve omitted fields")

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
