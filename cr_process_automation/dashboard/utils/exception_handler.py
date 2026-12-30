"""JSON exception handling decorators and ORM lookup helpers for views.

Views wrapped with ``handle_exceptions`` return JSON error payloads instead of
Django's HTML error pages: ``CustomException`` subclasses keep their own
status code and message, while any other ``Exception`` (including Django's
``Http404``) becomes a 500 ``Server Error`` JSON response. ``get_or_404``
therefore raises ``NotFoundException`` rather than ``Http404`` so missing rows
still produce a 404 JSON response when wrapped.

Imported by ``dashboard.views`` and
``dashboard.features.validator.team_availability_exports``.
"""
from functools import wraps
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from ..exceptions import CustomException
import logging
import traceback

logger = logging.getLogger(__name__)


def handle_exceptions(view_func):
    """Decorate a view to convert exceptions into JSON error responses.

    Catches ``CustomException`` (logged at WARNING, returning
    ``e.to_dict()`` with ``e.status_code``) and general ``Exception`` (logged at
    ERROR with traceback, returning status 500 with ``message`` set to
    ``str(e)``). Successful responses are returned unchanged. ``BaseException``
    subclasses (e.g. ``KeyboardInterrupt``) are not caught.

    Args:
        view_func: Django view callable accepting ``(request, *args, **kwargs)``.

    Returns:
        Wrapped view function preserving ``view_func`` metadata via
        ``functools.wraps``.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        try:
            return view_func(request, *args, **kwargs)
        except CustomException as e:
            logger.warning(f"Custom Exception in {view_func.__name__}: {str(e)}")
            return JsonResponse(e.to_dict(), status=e.status_code)
        except Exception as e:
            logger.error(f"Unexpected error in {view_func.__name__}: {str(e)}", exc_info=True)
            return JsonResponse(
                {
                    'ok': False,
                    'title': 'Server Error',
                    'message': str(e),
                    'status_code': 500
                },
                status=500
            )
    return wrapper


def get_or_404(model, **kwargs):
    """Fetch one model instance, raising ``NotFoundException`` when missing.

    Wraps ``model.objects.get(**kwargs)`` (default manager and database router)
    so ``DoesNotExist`` becomes ``NotFoundException`` (HTTP 404, title
    ``"Not Found"``) instead of Django's ``Http404``. Pair with
    ``handle_exceptions`` to serialise the 404 as JSON.

    Args:
        model: Django model class to query.
        **kwargs: Lookup keyword arguments passed to ``objects.get``.

    Returns:
        The single matching model instance.

    Raises:
        NotFoundException: If no row matches the lookup (message includes the
            model name and lookup kwargs). ``MultipleObjectsReturned`` is not
            caught and propagates to the caller.
    """
    from ..exceptions import NotFoundException
    try:
        return model.objects.get(**kwargs)
    except model.DoesNotExist:
        raise NotFoundException(
            f"{model.__name__} not found with parameters: {kwargs}"
        )
        