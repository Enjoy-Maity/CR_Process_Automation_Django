"""WebSocket routes for the Mail Center pages."""

from django.urls import path

from dashboard.Mail.consumers import MailQueueConsumer

websocket_urlpatterns = [
    path("ws/mail/jobs/", MailQueueConsumer.as_asgi(), name="ws_mail_jobs"),
]
