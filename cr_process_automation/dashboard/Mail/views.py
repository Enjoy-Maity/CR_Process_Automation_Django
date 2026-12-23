"""Mail Center and Mail ID Database views plus the JSON API.

Mail jobs are queued as ``MailJob`` rows and dispatched by the client page to
the Outlook COM bridge (browser extension/native host or the local helper on
``127.0.0.1:8765``); the bridge reports back through the result endpoint.
"""

import base64
import binascii
import json
import logging
import mimetypes
import os
import re
import uuid
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.validators import validate_email
from django.db import DataError, IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, JsonResponse, QueryDict
from django.shortcuts import render
from django.utils import timezone

from dashboard import access
from dashboard.models import MailAttachment, MailInlineImage, MailJob, MailRecipient

logger = logging.getLogger(__name__)

MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024
MAX_INLINE_IMAGES = 20
CLAIM_LEASE = timedelta(minutes=10)
_DATA_URI_RE = re.compile(
    r'src=(["\'])(?P<uri>data:image/(?P<subtype>[a-zA-Z0-9.+-]+);base64,(?P<data>[^"\']+))\1',
    re.IGNORECASE,
)
_EXT_BY_SUBTYPE = {
    "jpeg": ".jpg",
    "jpg": ".jpg",
    "png": ".png",
    "gif": ".gif",
    "webp": ".webp",
    "svg+xml": ".svg",
    "bmp": ".bmp",
}
_EMAIL_SPLIT_RE = re.compile(r"[,;\r\n]+")
_WS_RE = re.compile(r"\s+")


def _page_context(request, selected_option):
    """Shared shell context for pages extending ``base_module.html``."""
    return {
        "selected_option": selected_option,
        "user_name": request.user.get_full_name() or request.user.username,
        "user_role": access.user_role(request.user),
        "menu_items": access.menu_items_for_user(request.user),
        "menu_sections": access.nav_sections_for_user(request.user),
    }


def _not_found(message="Not found."):
    # CustomExceptionMiddleware converts uncaught Http404 into a 500 JSON error,
    # so return an explicit 404 JsonResponse instead of raising Http404.
    return JsonResponse({"error": message}, status=404)


def _is_admin(user) -> bool:
    return access.user_role(user) == access.ROLE_ADMIN


def _can_access_job(job, user) -> bool:
    if _is_admin(user):
        return True
    return job.created_by_id is not None and job.created_by_id == getattr(user, "pk", None)


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _parse_bool(value, default=False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _choice(value, choices, default):
    mapping = dict(choices)
    value = str(value or "").strip()
    return value if value in mapping else default


def _clean_content_id(value) -> str:
    text = str(value or "").strip().strip("<>").strip()
    text = _WS_RE.sub("", text)
    return text[:255]


def _new_content_id() -> str:
    return f"img-{uuid.uuid4().hex}@cr-process-automation.local"


def _extract_data_uri_images(body: str):
    """Turn base64 data-URI images embedded in HTML into ``cid:`` references."""
    images = []

    def replace(match):
        if len(images) >= MAX_INLINE_IMAGES:
            return match.group(0)
        raw = _WS_RE.sub("", match.group("data"))
        if len(raw) > MAX_INLINE_IMAGE_BYTES * 2:
            return match.group(0)
        try:
            data = base64.b64decode(raw, validate=False)
        except (binascii.Error, ValueError):
            return match.group(0)
        if not data or len(data) > MAX_INLINE_IMAGE_BYTES:
            return match.group(0)
        subtype = match.group("subtype").lower()
        ext = (
            _EXT_BY_SUBTYPE.get(subtype)
            or mimetypes.guess_extension(f"image/{subtype}")
            or ".img"
        )
        content_id = _new_content_id()
        images.append(
            {
                "filename": f"inline-{len(images) + 1}{ext}",
                "content_type": f"image/{subtype}",
                "content_id": content_id,
                "data": data,
            }
        )
        quote = match.group(1)
        return f"src={quote}cid:{content_id}{quote}"

    html = _DATA_URI_RE.sub(replace, body or "")
    return html, images


def _prefetch_job_related_on_default(job) -> None:
    """Populate prefetch cache from ``default`` so ``job.payload`` never reads ``replica``."""
    attachments = MailAttachment.objects.using("default").filter(job_id=job.pk)
    list(attachments)
    inline_images = MailInlineImage.objects.using("default").filter(job_id=job.pk)
    list(inline_images)
    job._prefetched_objects_cache = {
        "attachments": attachments,
        "inline_images": inline_images,
    }


def _serialize_job(job) -> dict:
    return {
        "id": job.pk,
        "created_by_id": job.created_by_id,
        "channel": job.channel,
        "action": job.action,
        "subject": job.subject,
        "to": job.to,
        "status": job.status,
        "error": job.error or "",
        "detail": job.detail or "",
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


def _serialize_recipient(rec) -> dict:
    updated_by = None
    if rec.updated_by_id:
        updated_by_obj = rec.updated_by
        updated_by = getattr(updated_by_obj, "username", None) or str(rec.updated_by_id)
    return {
        "id": rec.pk,
        "domain": rec.domain,
        "circle": rec.circle,
        "noc": rec.noc,
        "to_emails": rec.to_emails,
        "cc_emails": rec.cc_emails,
        "is_active": bool(rec.is_active),
        "updated_by": updated_by,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }


def _minimal_ws_summary(job) -> dict:
    """Minimal status-only summary safe to fan out over WebSockets."""
    return {
        "id": job.pk,
        "action": job.action,
        "status": job.status,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


def _send_broadcast(payload: dict, owner_id=None) -> None:
    """Fan out to the owning user's group and the admin-only group (never shared)."""
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        event = {"type": "mail.job", "payload": payload}
        groups = []
        if owner_id is not None:
            groups.append(f"mail_jobs_user_{owner_id}")
        groups.append("mail_jobs_admin")
        for group in groups:
            async_to_sync(layer.group_send)(group, event)
    except Exception:  # noqa: BLE001 - websocket fan-out must not fail the HTTP API
        logger.exception("Failed to broadcast mail queue event")


def _broadcast_job_after_commit(job, event_kind="job_updated") -> None:
    payload = {event_kind: _minimal_ws_summary(job)}
    owner_id = job.created_by_id
    transaction.on_commit(lambda: _send_broadcast(payload, owner_id))


@login_required(login_url="login")
@access.module_access("mail_center")
def mail_center_view(request):
    """Compose/dispatch page with the mail queue (Admin/Validator)."""
    jobs = MailJob.objects.using("default").order_by("-id")
    if not _is_admin(request.user):
        jobs = jobs.filter(created_by=request.user)
    recipients = (
        MailRecipient.objects.using("default")
        .filter(is_active=True)
        .order_by("domain", "circle", "noc")
    )
    recipient_list = list(recipients[:500])
    email_suggestions = sorted(
        {
            email.strip().lower()
            for rec in recipient_list
            for field in (rec.to_emails, rec.cc_emails)
            for email in _EMAIL_SPLIT_RE.split(field or "")
            if email.strip()
        }
    )
    ctx = _page_context(request, "mail_center")
    ctx.update(
        {
            "page_title": "Mail Center - CR Process Automation",
            "jobs": jobs[:50],
            "recipients": recipient_list,
            "email_suggestions": email_suggestions,
            "action_choices": MailJob.ACTION_CHOICES,
            "reply_target_choices": MailJob.REPLY_TARGET_CHOICES,
            "reply_match_choices": MailJob.REPLY_MATCH_CHOICES,
            "subject_match_choices": MailJob.SUBJECT_MATCH_CHOICES,
            "reply_mode_choices": MailJob.REPLY_MODE_CHOICES,
            "recipient_mode_choices": MailJob.RECIPIENT_MODE_CHOICES,
        }
    )
    return render(request, "dashboard/mail_center.html", ctx)


@login_required(login_url="login")
@access.module_access("mail_id_database")
def mail_id_database_view(request):
    """CRUD page for domain/circle/NOC To-Cc recipient mappings."""
    ctx = _page_context(request, "mail_id_database")
    recipients = list(
        MailRecipient.objects.using("default")
        .select_related("updated_by")
        .order_by("domain", "circle", "noc")
    )
    ctx["recipients"] = recipients
    ctx["recipients_payload"] = [_serialize_recipient(r) for r in recipients]
    ctx["page_title"] = "Mail ID Database - CR Process Automation"
    return render(request, "dashboard/mail_id_database.html", ctx)


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_jobs(request):
    """List (GET) or create (POST multipart) mail jobs."""
    if request.method == "GET":
        qs = MailJob.objects.using("default")
        if not _is_admin(request.user):
            qs = qs.filter(created_by=request.user)
        status_filter = request.GET.get("status")
        if status_filter:
            if status_filter not in dict(MailJob.STATUS_CHOICES):
                return JsonResponse({"error": f"Unknown status: {status_filter}"}, status=400)
            qs = qs.filter(status=status_filter)
        try:
            limit = int(request.GET.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 200))
        jobs = qs.order_by("-id")[:limit]
        return JsonResponse({"jobs": [_serialize_job(j) for j in jobs]})

    if request.method != "POST":
        return JsonResponse({"error": "GET or POST required"}, status=405)

    channel = (request.POST.get("channel") or MailJob.CHANNEL_CLIENT).strip()
    if channel not in dict(MailJob.CHANNEL_CHOICES):
        return JsonResponse({"error": f"Unknown channel: {channel}"}, status=400)
    action = (request.POST.get("action") or MailJob.ACTION_CREATE).strip()
    if action not in dict(MailJob.ACTION_CHOICES):
        return JsonResponse({"error": f"Unknown action: {action}"}, status=400)

    subject = (request.POST.get("subject") or "").strip()
    if len(subject) > 500:
        return JsonResponse({"error": "Subject must be 500 characters or fewer."}, status=400)

    raw_days = request.POST.get("reply_within_days")
    if raw_days is None or str(raw_days).strip() == "":
        reply_within_days = 7
    else:
        try:
            reply_within_days = max(1, int(raw_days))
        except (TypeError, ValueError):
            return JsonResponse({"error": "reply_within_days must be a positive integer."}, status=400)

    body = request.POST.get("body", "") or ""
    body_is_html = _truthy(request.POST.get("body_is_html")) or _truthy(request.POST.get("html"))
    extracted_inline = []
    if body_is_html:
        body, extracted_inline = _extract_data_uri_images(body)

    uploaded_inline = request.FILES.getlist("inline_images")
    if uploaded_inline or extracted_inline:
        body_is_html = True

    attachments = list(request.FILES.getlist("attachments"))
    if not attachments and request.FILES.get("attachment") is not None:
        attachments.append(request.FILES["attachment"])

    fields = {
        "channel": channel,
        "action": action,
        "to": (request.POST.get("to") or "").strip(),
        "cc": (request.POST.get("cc") or "").strip(),
        "bcc": (request.POST.get("bcc") or "").strip(),
        "subject": subject,
        "body": body,
        "body_is_html": body_is_html,
        "in_reply_to": (request.POST.get("in_reply_to") or "").strip(),
        "reply_match": _choice(
            request.POST.get("reply_match"),
            MailJob.REPLY_MATCH_CHOICES,
            MailJob.REPLY_MATCH_MESSAGE_ID,
        ),
        "subject_match": _choice(
            request.POST.get("subject_match"),
            MailJob.SUBJECT_MATCH_CHOICES,
            MailJob.SUBJECT_MATCH_ENDSWITH,
        ),
        "reply_within_days": reply_within_days,
        "reply_mode": _choice(
            request.POST.get("reply_mode"),
            MailJob.REPLY_MODE_CHOICES,
            MailJob.REPLY_MODE_REPLY,
        ),
        "recipient_mode": _choice(
            request.POST.get("recipient_mode"),
            MailJob.RECIPIENT_MODE_CHOICES,
            MailJob.RECIPIENT_KEEP,
        ),
        "reply_target": _choice(
            request.POST.get("reply_target"),
            MailJob.REPLY_TARGET_CHOICES,
            MailJob.REPLY_TARGET_CURRENT,
        ),
        "created_by": request.user,
        "status": MailJob.STATUS_PENDING,
    }

    try:
        with transaction.atomic():
            job = MailJob.objects.using("default").create(**fields)
            for uploaded in attachments:
                name = os.path.basename(uploaded.name or "")[:255] or "attachment"
                MailAttachment.objects.using("default").create(
                    job=job, file=uploaded, original_name=name
                )

            inline_cids = request.POST.getlist("inline_image_cids")
            for index, uploaded in enumerate(uploaded_inline):
                cid_source = inline_cids[index] if index < len(inline_cids) else ""
                content_id = _clean_content_id(cid_source) or _new_content_id()
                name = os.path.basename(uploaded.name or "")[:255] or f"inline-{index + 1}"
                content_type = (
                    getattr(uploaded, "content_type", "")
                    or mimetypes.guess_type(name)[0]
                    or "application/octet-stream"
                )[:100]
                MailInlineImage.objects.using("default").create(
                    job=job,
                    file=uploaded,
                    original_name=name,
                    content_id=content_id,
                    content_type=content_type,
                )
            for item in extracted_inline:
                MailInlineImage.objects.using("default").create(
                    job=job,
                    file=ContentFile(item["data"], name=item["filename"]),
                    original_name=item["filename"],
                    content_id=item["content_id"],
                    content_type=item["content_type"],
                )
    except (ValueError, TypeError) as exc:
        return JsonResponse({"error": f"Could not create mail job: {exc}"}, status=400)

    _prefetch_job_related_on_default(job)
    summary = _serialize_job(job)
    payload = job.payload(request)
    _broadcast_job_after_commit(job, "job_created")
    return JsonResponse(
        {"job_id": job.pk, "status": job.status, "job": summary, "payload": payload}
    )


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_job_payload(request, pk):
    """Payload handed to the Outlook COM bridge for job *pk*."""
    if request.method not in ("GET", "HEAD"):
        return JsonResponse({"error": "GET required"}, status=405)
    job = MailJob.objects.using("default").filter(pk=pk).first()
    if job is None:
        return _not_found("Mail job not found.")
    if not _can_access_job(job, request.user):
        return JsonResponse({"error": "forbidden"}, status=403)
    _prefetch_job_related_on_default(job)
    return JsonResponse(job.payload(request))


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_job_claim(request, pk):
    """Atomically claim a pending (or stale-lease processing) job for this client."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    job = MailJob.objects.using("default").filter(pk=pk).first()
    if job is None:
        return _not_found("Mail job not found.")
    if not _can_access_job(job, request.user):
        return JsonResponse({"error": "forbidden"}, status=403)

    now = timezone.now()
    lease_cutoff = now - CLAIM_LEASE
    claim_qs = MailJob.objects.using("default").filter(pk=pk)

    updated = claim_qs.filter(status=MailJob.STATUS_PENDING).update(
        status=MailJob.STATUS_PROCESSING, processed_at=now, updated_at=now
    )
    if updated == 0:
        updated = (
            claim_qs.filter(status=MailJob.STATUS_PROCESSING)
            .filter(Q(processed_at__lt=lease_cutoff) | Q(processed_at__isnull=True))
            .update(status=MailJob.STATUS_PROCESSING, processed_at=now, updated_at=now)
        )

    if updated == 0:
        current = MailJob.objects.using("default").filter(pk=pk).values("status", "processed_at").first()
        return JsonResponse(
            {
                "claimed": False,
                "error": "Job is already claimed or is not pending.",
                "status": current["status"] if current else None,
            },
            status=409,
        )

    job = MailJob.objects.using("default").filter(pk=pk).first()
    _prefetch_job_related_on_default(job)
    summary = _serialize_job(job)
    _broadcast_job_after_commit(job, "job_updated")
    return JsonResponse(
        {
            "claimed": True,
            "claim": {
                "job_id": job.pk,
                "status": job.status,
                "processed_at": job.processed_at.isoformat() if job.processed_at else None,
                "lease_seconds": int(CLAIM_LEASE.total_seconds()),
            },
            "job_id": job.pk,
            "status": job.status,
            "job": summary,
            "payload": job.payload(request),
        }
    )


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_job_result(request, pk):
    """Client bridge reports success/failure once while job is ``processing``."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    job = MailJob.objects.using("default").filter(pk=pk).first()
    if job is None:
        return _not_found("Mail job not found.")
    if not _can_access_job(job, request.user):
        return JsonResponse({"error": "forbidden"}, status=403)

    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "JSON object expected"}, status=400)

    raw_ok = data.get("ok", False)
    ok = _truthy(raw_ok) if isinstance(raw_ok, str) else bool(raw_ok)
    next_status = MailJob.STATUS_DONE if ok else MailJob.STATUS_FAILED
    if ok:
        resp_val = data.get("response")
        detail = resp_val if isinstance(resp_val, str) else json.dumps(
            resp_val if resp_val is not None else {}, default=str
        )
        detail_val = detail[:2000]
        error_val = ""
    else:
        detail_val = ""
        error_val = str(data.get("error") or "unknown error")[:2000]

    now = timezone.now()
    try:
        updated = (
            MailJob.objects.using("default")
            .filter(pk=job.pk, status=MailJob.STATUS_PROCESSING)
            .update(
                status=next_status,
                detail=detail_val,
                error=error_val,
                processed_at=now,
                updated_at=now,
            )
        )
    except DataError:
        return JsonResponse({"error": "Result data too large or invalid."}, status=400)

    if updated == 0:
        current = MailJob.objects.using("default").filter(pk=job.pk).values("status").first()
        return JsonResponse(
            {
                "ok": False,
                "error": "Job is not in processing state; late/duplicate result rejected.",
                "status": current["status"] if current else None,
            },
            status=409,
        )

    job = MailJob.objects.using("default").filter(pk=job.pk).first()
    _broadcast_job_after_commit(job, "job_updated")
    return JsonResponse(
        {"job_id": job.pk, "status": job.status, "ok": True, "job": _serialize_job(job)}
    )


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_attachment(request, pk, att_pk):
    if request.method not in ("GET", "HEAD"):
        return JsonResponse({"error": "GET required"}, status=405)
    att = (
        MailAttachment.objects.using("default")
        .select_related("job")
        .filter(pk=att_pk, job_id=pk)
        .first()
    )
    if att is None:
        return _not_found("Attachment not found.")
    if not _can_access_job(att.job, request.user):
        return JsonResponse({"error": "forbidden"}, status=403)
    return FileResponse(
        att.file.open("rb"), as_attachment=True, filename=att.original_name
    )


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_inline_image(request, pk, img_pk):
    if request.method not in ("GET", "HEAD"):
        return JsonResponse({"error": "GET required"}, status=405)
    img = (
        MailInlineImage.objects.using("default")
        .select_related("job")
        .filter(pk=img_pk, job_id=pk)
        .first()
    )
    if img is None:
        return _not_found("Inline image not found.")
    if not _can_access_job(img.job, request.user):
        return JsonResponse({"error": "forbidden"}, status=403)
    kwargs = {}
    if img.content_type:
        kwargs["content_type"] = img.content_type
    return FileResponse(
        img.file.open("rb"),
        as_attachment=False,
        filename=img.original_name,
        **kwargs,
    )


def _parse_email_list(value, field_name, required=False):
    if value is None:
        parts = []
    elif isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            parts.extend(_EMAIL_SPLIT_RE.split(str(item or "")))
    else:
        parts = _EMAIL_SPLIT_RE.split(str(value))

    cleaned = []
    seen = set()
    for part in parts:
        email = part.strip().lower()
        if not email:
            continue
        try:
            validate_email(email)
        except ValidationError:
            return None, f"Invalid {field_name} email address: {email}"
        if email not in seen:
            seen.add(email)
            cleaned.append(email)

    if required and not cleaned:
        return None, f"{field_name} must contain at least one valid email address."
    return ", ".join(cleaned), None


def _clean_scope_value(value, field_name, required=False, max_length=100):
    text = "" if value is None else str(value).strip()
    if required and not text:
        return None, f"{field_name} is required."
    if len(text) > max_length:
        return None, f"{field_name} must be {max_length} characters or fewer."
    return text, None


def _request_payload_dict(request):
    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        try:
            data = json.loads(request.body or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None
    if request.method in ("PUT", "PATCH"):
        if "application/x-www-form-urlencoded" in content_type:
            return QueryDict(request.body).dict()
        if "multipart/form-data" in content_type:
            return request.POST.dict() or QueryDict(request.body).dict()
    if request.POST:
        return request.POST.dict()
    if request.body:
        try:
            data = json.loads(request.body)
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
    return {}


def _validate_recipient_fields(data, instance=None):
    def source_value(key, default=None):
        if key in data:
            return data[key]
        if instance is not None:
            return getattr(instance, key)
        return default

    domain, err = _clean_scope_value(source_value("domain"), "domain", required=True)
    if err:
        return None, err
    circle, err = _clean_scope_value(source_value("circle"), "circle", required=True)
    if err:
        return None, err
    noc, err = _clean_scope_value(source_value("noc", ""), "noc", required=False)
    if err:
        return None, err
    to_emails, err = _parse_email_list(
        source_value("to_emails"), "to_emails", required=True
    )
    if err:
        return None, err
    cc_emails, err = _parse_email_list(
        source_value("cc_emails", ""), "cc_emails", required=False
    )
    if err:
        return None, err

    if "is_active" in data:
        is_active = _parse_bool(data["is_active"], default=True)
    elif instance is not None:
        is_active = bool(instance.is_active)
    else:
        is_active = True

    dup_qs = MailRecipient.objects.using("default").filter(
        domain=domain, circle=circle, noc=noc
    )
    if instance is not None and instance.pk is not None:
        dup_qs = dup_qs.exclude(pk=instance.pk)
    if dup_qs.exists():
        scope_label = f"{domain} / {circle} / {noc or '-'}"
        return None, f"Duplicate recipient scope ({scope_label}): it already exists."

    return (
        {
            "domain": domain,
            "circle": circle,
            "noc": noc,
            "to_emails": to_emails,
            "cc_emails": cc_emails,
            "is_active": is_active,
        },
        None,
    )


@login_required(login_url="login")
@access.module_access_json("mail_id_database")
def mail_recipients(request):
    """List (GET) or create (POST JSON) recipient mappings."""
    if request.method == "GET":
        qs = (
            MailRecipient.objects.using("default")
            .select_related("updated_by")
            .order_by("domain", "circle", "noc")
        )
        active_param = request.GET.get("active")
        if active_param is not None and active_param != "":
            qs = qs.filter(is_active=_parse_bool(active_param, default=True))
        return JsonResponse({"recipients": [_serialize_recipient(r) for r in qs]})

    if request.method != "POST":
        return JsonResponse({"error": "GET or POST required"}, status=405)

    data = _request_payload_dict(request)
    if data is None:
        return JsonResponse({"error": "Invalid request body."}, status=400)
    cleaned, err = _validate_recipient_fields(data)
    if err:
        return JsonResponse({"error": err}, status=400)

    try:
        with transaction.atomic():
            rec = MailRecipient.objects.using("default").create(
                **cleaned, updated_by=request.user
            )
    except IntegrityError:
        return JsonResponse(
            {"error": "Duplicate recipient scope: domain, circle and NOC must be unique."},
            status=400,
        )

    return JsonResponse({"ok": True, "recipient": _serialize_recipient(rec)})


@login_required(login_url="login")
@access.module_access_json("mail_id_database")
def mail_recipient_detail(request, pk):
    """Update (PUT/PATCH) or delete (DELETE) one recipient mapping."""
    recipient = (
        MailRecipient.objects.using("default")
        .select_related("updated_by")
        .filter(pk=pk)
        .first()
    )
    if recipient is None:
        return _not_found("Recipient mapping not found.")

    if request.method == "GET":
        return JsonResponse({"recipient": _serialize_recipient(recipient)})

    if request.method == "DELETE":
        recipient_id = recipient.pk
        recipient.delete(using="default")
        return JsonResponse({"ok": True, "deleted": True, "id": recipient_id})

    if request.method in ("PUT", "PATCH"):
        data = _request_payload_dict(request)
        if data is None:
            return JsonResponse({"error": "Invalid request body."}, status=400)
        cleaned, err = _validate_recipient_fields(data, instance=recipient)
        if err:
            return JsonResponse({"error": err}, status=400)

        for field, value in cleaned.items():
            setattr(recipient, field, value)
        recipient.updated_by = request.user
        try:
            recipient.save(
                update_fields=[
                    "domain",
                    "circle",
                    "noc",
                    "to_emails",
                    "cc_emails",
                    "is_active",
                    "updated_by",
                    "updated_at",
                ],
                using="default",
            )
        except IntegrityError:
            return JsonResponse(
                {"error": "Duplicate recipient scope: domain, circle and NOC must be unique."},
                status=400,
            )
        recipient.updated_by = request.user
        return JsonResponse({"ok": True, "recipient": _serialize_recipient(recipient)})

    return JsonResponse({"error": "Method not allowed"}, status=405)
