"""HTTP middleware for JSON exceptions, idle sessions, single-device login and log context.

Purpose:
    * ``CustomExceptionMiddleware``: converts uncaught view exceptions into JSON
      error responses.
    * ``SessionIdleTimeoutMiddleware``: expires sessions after inactivity and
      refreshes the idle clock only on real (non-polling) user requests.
    * ``SingleDeviceSessionMiddleware``: enforces one active login session per
      user and maintains the long-lived device cookie.
    * ``LogContextMiddleware``: binds the request's username and role to log
      records emitted while handling the request.

Who imports it:
    Registered by dotted path in ``cr_process_automation.settings.MIDDLEWARE``
    and instantiated by Django's middleware loader; views do not import these
    classes directly. Lazy imports inside the call methods resolve
    ``dashboard.models``, ``dashboard.access`` and ``dashboard.utils.*`` at
    request time so model and app-registry imports are safe.
"""
import json
import traceback
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import decorator_from_middleware
from django.utils.deprecation import MiddlewareMixin

from .exceptions import CustomException
from .utils.task_runtime import RUN_REGISTRY
import logging

logger = logging.getLogger(__name__)


class CustomExceptionMiddleware(MiddlewareMixin):
    """Convert uncaught view exceptions into JSON error responses.

    Uses ``MiddlewareMixin.process_exception``, so it only sees exceptions
    escaping a view (or inner middleware). Views decorated with
    ``dashboard.utils.exception_handler.handle_exceptions`` catch their own
    errors first and never reach this hook.

    Any non-``CustomException`` (including ``Http404`` and ``PermissionDenied``)
    is mapped to a generic HTTP 500 JSON payload rather than Django's HTML
    error pages. Listed last in ``MIDDLEWARE`` so its ``process_exception``
    hook runs first among middleware exception hooks.
    """
    
    def process_exception(self, request, exception):
        """Return a JSON response for an exception raised by the view.

        Args:
            request: The Django ``HttpRequest`` being processed (not mutated).
            exception: The exception instance raised downstream.

        Returns:
            JsonResponse: ``exception.to_dict()`` with ``exception.status_code``
            for ``CustomException``; otherwise HTTP 500 with ``{"ok": False,
            "title": "Server Error", "message": ..., "status_code": 500}``.
            Never returns ``None``.
        """
        # Log the exception
        logger.error(f"Exception: {type(exception).__name__}", exc_info=True)
        
        # Handle CustomException
        if isinstance(exception, CustomException):
            return JsonResponse(
                exception.to_dict(),
                status=exception.status_code
            )
        
        # Handle other exceptions
        # (including Http404) become a generic 500 so internal details do not leak.
        return JsonResponse(
            {
                'ok': False,
                'title': 'Server Error',
                'message': 'An unexpected error occurred. Please try again later.',
                'status_code': 500
            },
            status=500
        )


class SessionIdleTimeoutMiddleware:
    """Expire a login after a period of real inactivity.

    Dashboard polling must NOT refresh the idle clock, otherwise an open tab
    keeps the session alive forever. Only non-polling requests do.

    Reads ``USER_IDLE_TIMEOUT_SECONDS`` from ``settings`` (default 1800 seconds)
    at construction time and stores the idle deadline in the session via
    ``request.session.set_expiry``. The last-activity timestamp is kept in
    ``request.session["last_activity"]`` as an ISO-8601 string.

    On expiry, clears the user's in-memory ``RUN_REGISTRY`` contexts, deletes
    the user's ``RegionLock`` rows, and calls ``logout(request)`` (flushing the
    session and making ``request.user`` anonymous). It does not short-circuit
    the response: the request continues downstream, where login gates such as
    ``@login_required`` redirect the now-anonymous caller to ``login``.

    Mutates ``request.session`` (``last_activity`` and expiry, or flushes it on
    logout) and ``request.user`` via ``logout``; session cookie changes are
    emitted by Django's ``SessionMiddleware``.
    """

    # These endpoints are polled by the browser; they must not keep a session alive.
    # Matched by exact request.path (not prefix): parameterised URLs such as
    # /api/replica-sync-status/<sync_id>/ are NOT exempted by the bare entry here.
    NON_ACTIVITY_PATHS = {
        '/api/task/dashboard-data/',
        '/api/task-dashboard-data/',
        '/api/admin/dashboard-data/',
        '/api/admin/user-logs/',
        '/health',
        '/health/',
        '/night-execution/status-result/',
        '/api/replica-sync-status/',
        '/api/region-locks/status/',
    }

    def __init__(self, get_response):
        """Store the downstream handler and resolve the idle timeout in seconds.

        Args:
            get_response: Callable taking ``request`` and returning a response.
        """
        self.get_response = get_response
        self.idle_seconds = int(
            getattr(settings, 'USER_IDLE_TIMEOUT_SECONDS', 30 * 60)
        )

    def __call__(self, request):
        """Enforce idle timeout for authenticated users, then call the view.

        Args:
            request: Django ``HttpRequest`` with ``user`` and ``session`` set by
                upstream ``AuthenticationMiddleware`` and ``SessionMiddleware``.

        Returns:
            The response returned by ``self.get_response(request)``.
        """
        user = getattr(request, 'user', None)

        if user and user.is_authenticated:
            now = timezone.now()
            raw_last = request.session.get('last_activity')
            last = parse_datetime(raw_last) if raw_last else None

            if last and now - last > timedelta(seconds=self.idle_seconds):
                RUN_REGISTRY.clear_all_for_user(user.id)
                # Idle expiry must clear the same state as explicit logout:
                # persisted region selections (in the session) and region locks.
                try:
                    from .models import RegionLock

                    RegionLock.objects.using("default").filter(
                        locked_by_id=user.id
                    ).delete()
                except Exception:
                    logger.exception("Failed to release region locks on idle timeout")
                logout(request)  # flushes the session and logs the user out

            # logout() makes request.user anonymous, so refresh only if still
            # authenticated. Otherwise an expired session would immediately
            # create a fresh anonymous one with a last_activity stamp.
            if (
                request.user.is_authenticated
                and request.path not in self.NON_ACTIVITY_PATHS
            ):
                request.session['last_activity'] = now.isoformat()
                request.session.set_expiry(self.idle_seconds)

        return self.get_response(request)


class SingleDeviceSessionMiddleware:
    """Allow only one active login per user.

    Every response also carries the long-lived device cookie the fingerprint
    is built from. When a newer login has replaced the recorded session, the
    older session is logged out here and sent back to the login page.

    On the request, sets ``request.device_id`` (validated ``cr_device_id``
    cookie or a freshly generated id) and ``request._cr_active_session_key``
    (the session key before any logout flushes it, read by the
    ``user_logged_out`` signal receiver in ``dashboard.signals``).

    For authenticated users, compares the current session key against the
    ``UserDeviceSession`` row maintained on each login. A mismatch means this
    session was superseded: ``logout(request)`` runs and the response is a
    redirect to ``/login/?reason=other-device`` without calling downstream
    views or inner middleware. When no ``UserDeviceSession`` row exists for
    the user (``active_key`` empty), no mismatch is enforced here.

    On the response, sets the ``cr_device_id`` cookie only when a new id was
    issued during this request (``httponly=True``, ``samesite="Lax"``,
    ``secure=settings.SESSION_COOKIE_SECURE``, ``max_age=DEVICE_COOKIE_MAX_AGE``).
    """

    def __init__(self, get_response):
        """Store the downstream WSGI-style handler callable.

        Args:
            get_response: Callable taking ``request`` and returning a response.
        """
        self.get_response = get_response

    def __call__(self, request):
        """Attach device context, evict superseded sessions, set device cookie.

        Args:
            request: Django ``HttpRequest`` (gains ``device_id`` and
                ``_cr_active_session_key`` attributes; may be logged out).

        Returns:
            HttpResponse: either the redirect to ``login?reason=other-device``
            for a superseded session or ``self.get_response(request)``'s
            response, with ``cr_device_id`` set if a new id was issued.
        """
        from .utils.device_sessions import (
            DEVICE_COOKIE_MAX_AGE,
            DEVICE_COOKIE_NAME,
            new_device_id,
            normalise_device_id,
        )

        device_id = normalise_device_id(request.COOKIES.get(DEVICE_COOKIE_NAME))
        issued_device_id = ""
        if not device_id:
            device_id = issued_device_id = new_device_id()
        request.device_id = device_id

        # Remembered so the logout signal can tell which record belongs to this
        # request after the session has been flushed.
        request._cr_active_session_key = (
            getattr(request.session, "session_key", "") or ""
        )

        response = None
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            from .models import UserDeviceSession

            # One active record per user; rewritten by the user_logged_in signal.
            active_key = (
                UserDeviceSession.objects.using("default")
                .filter(user_id=user.pk)
                .values_list("session_key", flat=True)
                .first()
            )
            current_key = request.session.session_key or ""
            if active_key and active_key != current_key:
                logger.info(
                    "Session %s for user %s was superseded by a newer login",
                    current_key[:8],
                    user.pk,
                )
                logout(request)
                response = redirect(f"{reverse('login')}?reason=other-device")

        if response is None:
            response = self.get_response(request)

        if issued_device_id:
            response.set_cookie(
                DEVICE_COOKIE_NAME,
                issued_device_id,
                max_age=DEVICE_COOKIE_MAX_AGE,
                httponly=True,
                samesite="Lax",
                secure=getattr(settings, "SESSION_COOKIE_SECURE", False),
            )
        return response


class LogContextMiddleware:
    """Attach the request's user and role to every log record it emits.

    The canonical line format is documented in ``dashboard.utils.log_format``:
    ``[timestamp] - [user] - [role] - [task] - [LEVEL]:- message``.

    Sets ``contextvars.ContextVar`` values via ``set_log_context`` (user, role,
    and task reset to ``"-"``) and restores the previous values in a ``finally``
    block via ``clear_log_context(tokens)`` so context never leaks into other
    requests sharing the thread. Anonymous or missing users log as ``"-"`` for
    both user and role; ``dashboard.access.user_role`` supplies the role.

    Mutates neither ``request`` nor ``response``.
    """

    def __init__(self, get_response):
        """Store the downstream handler callable.

        Args:
            get_response: Callable taking ``request`` and returning a response.
        """
        self.get_response = get_response

    def __call__(self, request):
        """Bind user/role log context for ``self.get_response(request)``.

        Args:
            request: Django ``HttpRequest`` (read-only access to ``user``).

        Returns:
            The response returned by ``self.get_response(request)``.
        """
        from . import access
        from .utils.log_format import clear_log_context, set_log_context

        user = getattr(request, "user", None)
        authenticated = bool(user is not None and user.is_authenticated)
        tokens = set_log_context(
            user=getattr(user, "username", "") if authenticated else "-",
            role=access.user_role(user) if authenticated else "-",
        )
        try:
            return self.get_response(request)
        finally:
            clear_log_context(tokens)
