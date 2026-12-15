"""One active login session per user, identified by device fingerprint.

The device identity is a long-lived ``cr_device_id`` cookie combined with the
User-Agent. A ``UserDeviceSession`` row records which session is currently
allowed for each user; every new login replaces it and deletes the previous
session from the DB-backed session store, so the older device is signed out on
its next request.

This module only touches database state; the middleware and the login/logout
signals decide when to call it.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from typing import Tuple

from django.contrib.sessions.models import Session
from django.utils import timezone

logger = logging.getLogger(__name__)

DEVICE_COOKIE_NAME = "cr_device_id"
DEVICE_COOKIE_MAX_AGE = 60 * 60 * 24 * 400  # ~13 months

_DEVICE_ID_RE = re.compile(r"^[a-f0-9]{32}$")


def normalise_device_id(value) -> str:
    """Return a valid device id or '' (never trust the cookie blindly)."""
    text = str(value or "").strip().lower()
    return text if _DEVICE_ID_RE.match(text) else ""


def new_device_id() -> str:
    return uuid.uuid4().hex


def device_label(user_agent: str) -> str:
    """Short human label such as 'Edge on Windows' for logs and the record."""
    ua = str(user_agent or "").lower()
    os_name = "Unknown OS"
    for token, name in (
        ("windows", "Windows"),
        ("android", "Android"),
        ("iphone", "iPhone"),
        ("ipad", "iPad"),
        ("mac os", "macOS"),
        ("linux", "Linux"),
    ):
        if token in ua:
            os_name = name
            break

    browser = "Browser"
    for token, name in (
        ("edg/", "Edge"),
        ("chrome/", "Chrome"),
        ("firefox/", "Firefox"),
        ("safari/", "Safari"),
    ):
        if token in ua:
            browser = name
            break
    return f"{browser} on {os_name}"


def device_fingerprint(device_id: str, user_agent: str) -> str:
    raw = f"{device_id}|{str(user_agent or '').strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def fingerprint_for_request(request) -> Tuple[str, str]:
    """(fingerprint, device label) for *request*."""
    device_id = getattr(request, "device_id", "") or normalise_device_id(
        request.COOKIES.get(DEVICE_COOKIE_NAME)
    )
    user_agent = request.META.get("HTTP_USER_AGENT", "") or ""
    return device_fingerprint(device_id, user_agent), device_label(user_agent)


def client_ip(request) -> str:
    forwarded = (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0]
    return (forwarded.strip() or request.META.get("REMOTE_ADDR") or "")[:64]


def release_user_state(user) -> None:
    """Drop the superseded login's region locks and in-memory runs."""
    try:
        from dashboard.models import RegionLock

        RegionLock.objects.using("default").filter(locked_by_id=user.pk).delete()
    except Exception:
        logger.exception("Failed to release region locks for user %s", user.pk)
    try:
        from dashboard.utils.task_runtime import RUN_REGISTRY

        RUN_REGISTRY.clear_all_for_user(user.pk)
    except Exception:
        logger.exception("Failed to clear runtimes for user %s", user.pk)


def close_other_sessions(user, keep_key: str = "") -> int:
    """Delete every stored login session of *user* except *keep_key*."""
    stale_keys = []
    for session in (
        Session.objects.using("default")
        .filter(expire_date__gt=timezone.now())
        .iterator()
    ):
        if keep_key and session.session_key == keep_key:
            continue
        try:
            data = session.get_decoded()
        except Exception:
            continue
        if str(data.get("_auth_user_id", "")) != str(user.pk):
            continue
        stale_keys.append(session.session_key)

    if stale_keys:
        Session.objects.using("default").filter(
            session_key__in=stale_keys
        ).delete()
        release_user_state(user)
        logger.info(
            "Closed %s earlier session(s) for user %s after a new login",
            len(stale_keys),
            user.pk,
        )
    return len(stale_keys)


def register_device_session(request, user):
    """Record this login as the user's only active device session."""
    from django.db import transaction

    from dashboard.models import UserDeviceSession

    session_key = request.session.session_key or ""
    fingerprint, label = fingerprint_for_request(request)
    now = timezone.now()

    with transaction.atomic(using="default"):
        record = (
            UserDeviceSession.objects.using("default")
            .select_for_update()
            .filter(user_id=user.pk)
            .first()
        )
        if record is None:
            record = UserDeviceSession(user_id=user.pk)
        record.session_key = session_key
        record.fingerprint = fingerprint
        record.device_label = label
        record.user_agent = (request.META.get("HTTP_USER_AGENT") or "")[:1000]
        record.ip_address = client_ip(request)
        record.last_login_at = now
        record.save(using="default")

    # Anything else this user still has open is now a second device.
    close_other_sessions(user, keep_key=session_key)
    logger.info(
        "Active device session for user %s: %s (%s)",
        user.pk,
        label,
        fingerprint[:12],
    )
    return record


def clear_device_session(user, session_key: str) -> int:
    """Forget the active record only if it belongs to *session_key*."""
    from dashboard.models import UserDeviceSession

    if user is None or not getattr(user, "is_authenticated", False):
        return 0
    if not session_key:
        # Never guess: an empty key could belong to the other device.
        return 0
    deleted, _ = (
        UserDeviceSession.objects.using("default")
        .filter(user_id=user.pk, session_key=session_key)
        .delete()
    )
    return deleted
