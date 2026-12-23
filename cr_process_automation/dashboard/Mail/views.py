"""Mail Center and Mail ID Database views plus the JSON API.

Mail jobs are queued as ``MailJob`` rows and dispatched by the client page to
the Outlook COM bridge (browser extension/native host or the local helper on
``127.0.0.1:8765``); the bridge reports back through the result endpoint.
"""

import base64
import binascii
import json
import logging
import math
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
from django.utils.text import get_valid_filename

from dashboard import access
from dashboard.models import MailAttachment, MailInlineImage, MailJob, MailRecipient

logger = logging.getLogger(__name__)

MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024
MAX_INLINE_IMAGES = 20
MAX_UPLOAD_FILE_BYTES = 25 * 1024 * 1024
MAX_REQUEST_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_ATTACHMENTS = 20
MAX_UPLOADED_INLINE_IMAGES = 20
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_SUBJECT_LENGTH = 500
CLAIM_LEASE = timedelta(minutes=10)
_DATA_URI_RE = re.compile(
    r'src=(["\'])(?P<uri>data:image/(?P<subtype>[a-zA-Z0-9.+-]+);base64,(?P<data>[^"\']+))\1',
    re.IGNORECASE,
)
_ALLOWED_DATA_URI_SUBTYPES = {"png", "jpeg", "jpg", "gif", "webp"}
_ALLOWED_SERVED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_EMAIL_SPLIT_RE = re.compile(r"[,;\r\n]+")
_MAILBOX_TOKEN_RE = re.compile(r"[,;\r\n]+")
_MAILBOX_ANGLE_RE = re.compile(r'^\s*(?:"([^"<>]*)"|([^<>;]*?))?\s*<([^<>]+)>\s*$')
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


def _detect_image_format(header: bytes):
    """Identify raster image type from magic bytes -> (ext, content_type) or None."""
    if not header:
        return None
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return (".png", "image/png")
    if header.startswith(b"\xff\xd8\xff"):
        return (".jpg", "image/jpeg")
    if header.startswith(b"GIF87a") or header.startswith(b"GIF89a"):
        return (".gif", "image/gif")
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return (".webp", "image/webp")
    return None


def _safe_filename(raw_name, default_name="attachment") -> str:
    normalized = str(raw_name or "").replace("\\", "/")
    base = os.path.basename(normalized)
    base = get_valid_filename(base)
    if not base or base in (".", ".."):
        base = default_name
    return base[:255]


def _safe_image_filename(raw_name, ext, fallback_stem) -> str:
    base = _safe_filename(raw_name, fallback_stem)
    stem, _old_ext = os.path.splitext(base)
    stem = get_valid_filename(stem) or fallback_stem
    max_stem = max(1, 255 - len(ext))
    return f"{stem[:max_stem]}{ext}"


def _split_mailbox_tokens(value):
    parts = _MAILBOX_TOKEN_RE.split(str(value or ""))
    tokens = []
    buf = ""
    depth = 0
    for part in parts:
        piece = part.strip()
        if not piece and not buf:
            continue
        buf = f"{buf},{piece}" if buf else piece
        depth += piece.count("<") - piece.count(">")
        if depth <= 0:
            tokens.append(buf.strip())
            buf = ""
            depth = 0
    if buf.strip():
        tokens.append(buf.strip())
    return tokens


def _parse_mail_addresses(value, field_name):
    """Validate To/Cc/Bcc tokens (bare email or `Name <email>`), normalize lowercase."""
    tokens = _split_mailbox_tokens(value)
    normalized = []
    seen = set()
    for token in tokens:
        if not token:
            continue
        match = _MAILBOX_ANGLE_RE.match(token)
        if match:
            display = ((match.group(1) or match.group(2)) or "").strip()
            raw_email = match.group(3).strip()
        else:
            display = ""
            raw_email = token
        email = raw_email.strip().lower()
        try:
            validate_email(email)
        except ValidationError:
            raise ValueError(f"Invalid {field_name} recipient address: {token}") from None
        if email in seen:
            continue
        seen.add(email)
        if display:
            safe_display = " ".join(display.split())[:100]
            normalized.append(f"{safe_display} <{email}>" if safe_display else email)
        else:
            normalized.append(email)
    return "; ".join(normalized)


def _extract_data_uri_images(body: str):
    """Turn safe base64 data-URI images into ``cid:`` references.

    Whitelists PNG/JPEG/GIF/WebP, verifies base64 strictly and magic bytes, and
    raises ``ValueError`` on invalid/oversized/disallowed data URIs rather than
    leaving raw data URIs inline.
    """
    images = []
    max_b64_chars = math.ceil(MAX_INLINE_IMAGE_BYTES * 4 / 3) + 4

    def replace(match):
        if len(images) >= MAX_INLINE_IMAGES:
            raise ValueError(f"Too many inline data-URI images (maximum {MAX_INLINE_IMAGES}).")
        declared_subtype = match.group("subtype").lower()
        if declared_subtype not in _ALLOWED_DATA_URI_SUBTYPES:
            raise ValueError(
                f"Unsupported data-URI image type 'image/{declared_subtype}'; only PNG, JPEG, GIF and WebP are allowed."
            )
        raw = _WS_RE.sub("", match.group("data"))
        if len(raw) > max_b64_chars:
            raise ValueError("Data-URI inline image exceeds the maximum allowed size.")
        try:
            data = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise ValueError("Invalid base64 encoding in data-URI inline image.") from None
        if not data or len(data) > MAX_INLINE_IMAGE_BYTES:
            raise ValueError("Data-URI inline image is empty or exceeds the maximum allowed size.")
        detected = _detect_image_format(data[:32])
        if not detected:
            raise ValueError("Data-URI image content does not match a valid PNG, JPEG, GIF or WebP signature.")
        ext, content_type = detected
        content_id = _new_content_id()
        images.append(
            {
                "filename": f"inline-{len(images) + 1}{ext}",
                "content_type": content_type,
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

    subject = " ".join((request.POST.get("subject") or "").replace("\r", " ").replace("\n", " ").split()).strip()
    if len(subject) > MAX_SUBJECT_LENGTH:
        return JsonResponse({"error": f"Subject must be {MAX_SUBJECT_LENGTH} characters or fewer."}, status=400)

    try:
        to_value = _parse_mail_addresses(request.POST.get("to", ""), "to")
        cc_value = _parse_mail_addresses(request.POST.get("cc", ""), "cc")
        bcc_value = _parse_mail_addresses(request.POST.get("bcc", ""), "bcc")
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    if action == MailJob.ACTION_SEND and not to_value:
        return JsonResponse({"error": "At least one valid To address is required for action 'send'."}, status=400)

    raw_days = request.POST.get("reply_within_days")
    if raw_days is None or str(raw_days).strip() == "":
        reply_within_days = 7
    else:
        try:
            reply_within_days = min(max(int(str(raw_days).strip()), 1), 3650)
        except (TypeError, ValueError):
            return JsonResponse({"error": "reply_within_days must be an integer between 1 and 3650."}, status=400)

    body = request.POST.get("body", "") or ""
    if len(body.encode("utf-8")) > MAX_BODY_BYTES:
        return JsonResponse({"error": "Body exceeds the 2 MB size limit."}, status=400)

    body_is_html = _truthy(request.POST.get("body_is_html")) or _truthy(request.POST.get("html"))
    extracted_inline = []
    if body_is_html:
        try:
            body, extracted_inline = _extract_data_uri_images(body)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        if len(body.encode("utf-8")) > MAX_BODY_BYTES:
            return JsonResponse({"error": "Body exceeds the 2 MB size limit after inline image processing."}, status=400)

    uploaded_inline = list(request.FILES.getlist("inline_images"))
    attachments = list(request.FILES.getlist("attachments"))
    if not attachments and request.FILES.get("attachment") is not None:
        attachments.append(request.FILES["attachment"])

    if len(attachments) > MAX_ATTACHMENTS:
        return JsonResponse({"error": f"Too many attachments (maximum {MAX_ATTACHMENTS})."}, status=400)
    if len(uploaded_inline) > MAX_UPLOADED_INLINE_IMAGES:
        return JsonResponse({"error": f"Too many inline images (maximum {MAX_UPLOADED_INLINE_IMAGES})."}, status=400)

    total_upload_size = sum(int(getattr(f, "size", 0) or 0) for f in attachments + uploaded_inline)
    if total_upload_size > MAX_REQUEST_UPLOAD_BYTES:
        return JsonResponse({"error": "Total upload size exceeds the 50 MB limit."}, status=400)

    for f in attachments:
        if int(getattr(f, "size", 0) or 0) > MAX_UPLOAD_FILE_BYTES:
            return JsonResponse({"error": f"Attachment '{getattr(f, 'name', '')}' exceeds the 25 MB per-file limit."}, status=400)

    if uploaded_inline or extracted_inline:
        body_is_html = True

    # Validate uploaded inline images by magic bytes before opening a transaction.
    validated_inline = []
    inline_cids = request.POST.getlist("inline_image_cids")
    for index, uploaded in enumerate(uploaded_inline):
        if int(getattr(uploaded, "size", 0) or 0) > MAX_UPLOAD_FILE_BYTES:
            return JsonResponse({"error": f"Inline image '{uploaded.name}' exceeds the 25 MB per-file limit."}, status=400)
        try:
            header = uploaded.read(32)
            uploaded.seek(0)
        except (OSError, IOError) as exc:
            return JsonResponse({"error": f"Could not read inline image: {exc}"}, status=400)
        detected = _detect_image_format(header)
        if not detected:
            return JsonResponse(
                {"error": f"Inline image '{_safe_filename(uploaded.name)}' is not a valid PNG, JPEG, GIF or WebP (SVG/unknown rejected)."},
                status=400,
            )
        ext, content_type = detected
        safe_name = _safe_image_filename(uploaded.name, ext, f"inline-{index + 1}")
        uploaded.name = safe_name
        cid_source = inline_cids[index] if index < len(inline_cids) else ""
        content_id = _clean_content_id(cid_source) or _new_content_id()
        validated_inline.append((uploaded, safe_name, content_id, content_type))

    for uploaded in attachments:
        uploaded.name = _safe_filename(uploaded.name, "attachment")

    fields = {
        "channel": channel,
        "action": action,
        "to": to_value,
        "cc": cc_value,
        "bcc": bcc_value,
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
                MailAttachment.objects.using("default").create(
                    job=job, file=uploaded, original_name=uploaded.name
                )

            for uploaded, safe_name, content_id, content_type in validated_inline:
                MailInlineImage.objects.using("default").create(
                    job=job,
                    file=uploaded,
                    original_name=safe_name,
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
    except (ValueError, TypeError, DataError) as exc:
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
    response = FileResponse(
        att.file.open("rb"), as_attachment=True, filename=att.original_name
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response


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
    content_type = (
        img.content_type if img.content_type in _ALLOWED_SERVED_IMAGE_TYPES else "application/octet-stream"
    )
    response = FileResponse(
        img.file.open("rb"),
        as_attachment=False,
        filename=img.original_name,
        content_type=content_type,
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox"
    return response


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
    return text.casefold(), None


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
            dup_qs = MailRecipient.objects.using("default").filter(
                domain=cleaned["domain"], circle=cleaned["circle"], noc=cleaned["noc"]
            )
            if dup_qs.exists():
                return JsonResponse(
                    {"error": f"Duplicate recipient scope: ({cleaned['domain']}, {cleaned['circle']}, {cleaned['noc']}) already exists."},
                    status=400,
                )
            rec = MailRecipient.objects.using("default").create(
                **cleaned, updated_by=request.user
            )
    except IntegrityError:
        return JsonResponse(
            {"error": "Duplicate recipient scope: domain, circle and NOC must be unique."},
            status=400,
        )
    except DataError:
        return JsonResponse({"error": "Recipient data is invalid or too long."}, status=400)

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
            with transaction.atomic():
                dup_qs = (
                    MailRecipient.objects.using("default")
                    .filter(
                        domain=cleaned["domain"],
                        circle=cleaned["circle"],
                        noc=cleaned["noc"],
                    )
                    .exclude(pk=recipient.pk)
                )
                if dup_qs.exists():
                    return JsonResponse(
                        {"error": f"Duplicate recipient scope: ({cleaned['domain']}, {cleaned['circle']}, {cleaned['noc']}) already exists."},
                        status=400,
                    )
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
        except DataError:
            return JsonResponse({"error": "Recipient data is invalid or too long."}, status=400)
        recipient.updated_by = request.user
        return JsonResponse({"ok": True, "recipient": _serialize_recipient(recipient)})

    return JsonResponse({"error": "Method not allowed"}, status=405)
