"""
Middleware to handle custom exceptions and convert them to JSON responses.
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
    """
    Middleware to catch CustomException and other exceptions,
    and convert them to appropriate JSON responses.
    """
    
    def process_exception(self, request, exception):
        # Log the exception
        logger.error(f"Exception: {type(exception).__name__}", exc_info=True)
        
        # Handle CustomException
        if isinstance(exception, CustomException):
            return JsonResponse(
                exception.to_dict(),
                status=exception.status_code
            )
        
        # Handle other exceptions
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
    """
    Expire a login after a period of real inactivity.

    Dashboard polling must NOT refresh the idle clock, otherwise an open tab
    keeps the session alive forever. Only non-polling requests do.
    """

    # These endpoints are polled by the browser; they must not keep a session alive.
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
        self.get_response = get_response
        self.idle_seconds = int(
            getattr(settings, 'USER_IDLE_TIMEOUT_SECONDS', 30 * 60)
        )

    def __call__(self, request):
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
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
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
