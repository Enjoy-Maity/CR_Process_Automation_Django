"""Aggregate WebSocket routing for the dashboard app.

Each feature package owns its own ``routing.py`` so parallel work never edits
the same file.
"""

from dashboard.Mail.routing import websocket_urlpatterns as mail_ws
from dashboard.Team.routing import websocket_urlpatterns as team_ws

websocket_urlpatterns = team_ws + mail_ws
