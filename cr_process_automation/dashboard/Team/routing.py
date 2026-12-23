"""WebSocket routes for the Team Management pages."""

from django.urls import path

from dashboard.Team.consumers import TeamAvailabilityConsumer

websocket_urlpatterns = [
    path(
        "ws/team/availability/<str:day>/",
        TeamAvailabilityConsumer.as_asgi(),
        name="ws_team_availability",
    ),
]
