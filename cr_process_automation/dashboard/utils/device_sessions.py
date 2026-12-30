"""One active login session per user, identified by device fingerprint.

The device identity is a long-lived ``cr_device_id`` cookie combined with the
User-Agent. A ``UserDeviceSession`` row records which session is currently
allowed for each user; every new login replaces it and deletes the previous
session from the DB-backed session store, so the older device is signed out on
its next request.

This module only touches database state (plus ``RegionLock`` rows and
in-memory ``RUN_REGISTRY`` entries during supersession); the middleware and
the login/logout signals decide when to call it.

Enforcement note: ``device_fingerprint`` (SHA-256 of device id + normalised
User-Agent) and ``device_label`` are stored for audit/display. Request-time
single-session enforcement in ``SingleDeviceSessionMiddleware`` compares
``UserDeviceSession.session_key`` against the request's session key and logs
out the older session; ``close_other_sessions`` deletes the superseded DB
sessions so they cannot be reused.

Callers/importers: ``dashboard.middleware.SingleDeviceSessionMiddleware``
(cookie issuing/validation and active-session check) and ``dashboard.signals``
(``register_device_session`` on ``user_logged_in``, ``clear_device_session``
on ``user_logged_out``). All database queries use the ``default`` alias.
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
    """Return a valid device id (32 hex chars, lowercased) or ``''``.

    Strips and lowercases *value* and accepts it only when it matches
    ``^[a-f0-9]{32}$`` after lowering; never trusts an arbitrary cookie string.
    """
    text = str(value or "").strip().lower()
    return text if _DEVICE_ID_RE.match(text) else ""


def new_device_id() -> str:
    """Generate a new 32-character lowercase hex device id (``uuid4().hex``)."""
    return uuid.uuid4().hex


def device_label(user_agent: str) -> str:
    """Return a short human label such as ``'Edge on Windows'`` for logs/UI.

    Lowercases the User-Agent and picks the first matching OS token in fixed
    order and first matching browser token in fixed order, falling back to
    ``"Unknown OS"`` / ``"Browser"``. Purely cosmetic; not a security boundary.

    Args:
        user_agent: Raw ``User-Agent`` header value (``None`` tolerated).

    Returns:
        ``"<Browser> on <OS>"`` string.
    """
    ua = str(user_agent or "").lower()
    os_name = "Unknown OS"
    # Order matters: Android/iPhone UAs can also contain "linux" or "mac os".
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
    # Order matters: Edge/Chrome UAs also contain "chrome/" and "safari/".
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
    """Return SHA-256 hex of ``"<device_id>|<ua.strip().lower()>"``.

    *user_agent* is stripped and lowercased; *device_id* is used verbatim as
    passed (callers wanting cookie validation should call ``normalise_device_id``
    first). Does not salt with a secret: fingerprint is a device identifier,
    not a credential.

    Args:
        device_id: Device identifier string (possibly ``""``).
        user_agent: User-Agent header string (``None`` treated as ``""``).

    Returns:
        64-character lowercase hexadecimal digest.
    """
    raw = f"{device_id}|{str(user_agent or '').strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def fingerprint_for_request(request) -> Tuple[str, str]:
    """Return ``(fingerprint, device_label)`` for *request*.

    Prefers ``request.device_id`` when set (``SingleDeviceSessionMiddleware``
    sets it from a validated cookie or a newly issued UUID before login);
    otherwise reads and normalises the ``cr_device_id`` cookie. Uses
    ``request.META["HTTP_USER_AGENT"]`` (``""`` when absent).

    Args:
        request: Django ``HttpRequest``.

    Returns:
        Tuple of ``(64-char hex fingerprint, human device label)``.
    """
    device_id = getattr(request, "device_id", "") or normalise_device_id(
        request.COOKIES.get(DEVICE_COOKIE_NAME)
    )
    user_agent = request.META.get("HTTP_USER_AGENT", "") or ""
    return device_fingerprint(device_id, user_agent), device_label(user_agent)


def client_ip(request) -> str:
    """Return the client IP string for *request* (max 64 characters).

    Takes the first comma-separated entry of ``HTTP_X_FORWARDED_FOR`` (stripped)
    when non-empty, else ``REMOTE_ADDR``, else ``""``. The forwarded header is
    trusted verbatim without checking trusted proxies, so it is for audit
    display only.

    Args:
        request: Django ``HttpRequest``.

    Returns:
        IP string truncated to 64 characters.
    """
    forwarded = (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0]
    return (forwarded.strip() or request.META.get("REMOTE_ADDR") or "")[:64]


def release_user_state(user) -> None:
    """Drop the superseded login's region locks and in-memory runs.

    Deletes ``RegionLock`` rows with ``locked_by_id=user.pk`` on ``default``
    and calls ``RUN_REGISTRY.clear_all_for_user(user.pk)``. Each step has its
    own ``try/except Exception`` that logs and continues, so failure of one
    cleanup never prevents the other. Already-running worker threads are not
    terminated (their runtime contexts are only unregistered).

    Args:
        user: Django user whose state is being released.

    Returns:
        None.
    """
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
    """Delete every unexpired DB session of *user* except *keep_key*.

    Streams unexpired ``Session`` rows on ``default`` with ``.iterator()``,
    decodes each payload and matches ``_auth_user_id`` by string equality with
    ``str(user.pk)`` (sessions that fail to decode are skipped). Matching
    session keys other than ``keep_key`` are deleted in one bulk query; only
    when at least one such session existed does it call ``release_user_state``
    and log the count.

    Args:
        user: User whose other sessions are closed.
        keep_key: Session key to preserve (the current login's key).

    Returns:
        Number of session keys deleted (``0`` when nothing matched).
    """
    stale_keys = []
    # Session data is an encoded payload, so filter _auth_user_id in Python.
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
    """Record this login as the user's only active device session.

    Upserts the ``UserDeviceSession`` row for ``user.pk`` on ``default`` inside
    ``transaction.atomic`` with ``select_for_update()`` so two simultaneous
    logins serialise on that row; the last writer's ``session_key`` wins. Sets
    ``session_key`` (``""`` if ``request.session.session_key`` is ``None``),
    fingerprint, device label, ``user_agent`` (first 1000 chars), ``ip_address``
    and ``last_login_at``. After the transaction commits, calls
    ``close_other_sessions(user, keep_key=session_key)`` so all earlier DB
    sessions for this user are deleted and stale locks/runtimes released.

    Called from the ``user_logged_in`` signal receiver (which catches and logs
    any exception so a bookkeeping failure never blocks login).

    Args:
        request: Django ``HttpRequest`` for the new login (carries session and
            ``META`` headers).
        user: Authenticated Django ``User`` instance.

    Returns:
        The saved ``UserDeviceSession`` record instance.
    """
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
    """Delete the active device record only if it belongs to *session_key*.

    Deletes ``UserDeviceSession`` rows on ``default`` matching BOTH
    ``user_id=user.pk`` and ``session_key=session_key``. Matching by key is
    essential: a delayed logout signal from an older device must not clear
    the newer device's active record. Refuses (returns ``0`` without touching
    the DB) when *user* is ``None``/unauthenticated or *session_key* is empty,
    because an empty key must never wildcard-match other sessions.

    Args:
        user: Django user (or ``None``/AnonymousUser).
        session_key: Session key captured for the logging-out request (usually
            ``request._cr_active_session_key`` before session flush).

    Returns:
        Number of ``UserDeviceSession`` rows deleted (``0`` or ``1``).
    """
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
