"""
ASGI config for cr_process_automation project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/asgi/

Serving:
- Plain HTTP: WSGI launcher (Waitress/Gunicorn) still works as before.
- WebSockets (Channels): run with daphne, e.g.
  ``python -m daphne -b 0.0.0.0 -p 9000 cr_process_automation.asgi:application``
  or gunicorn with an ASGI worker. The frontend falls back to polling when
  WebSockets are unavailable.

Copy-on-Write (CoW) Optimization:
- gc.freeze() prevents Python's ref-count updates from triggering memory page
  copies when the master process forks multiple worker processes.
"""

import gc
import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'cr_process_automation.settings')

django_asgi_application = get_asgi_application()

from channels.auth import AuthMiddlewareStack  # noqa: E402
from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import AllowedHostsOriginValidator  # noqa: E402

from dashboard.routing import websocket_urlpatterns  # noqa: E402

application = ProtocolTypeRouter(
    {
        'http': django_asgi_application,
        'websocket': AllowedHostsOriginValidator(
            AuthMiddlewareStack(URLRouter(websocket_urlpatterns))
        ),
    }
)

gc.freeze()
gc.collect()
