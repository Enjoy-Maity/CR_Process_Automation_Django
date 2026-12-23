"""WebSocket consumer broadcasting mail queue status changes.

Clients connect to ``ws/mail/jobs/`` and receive
``{"type": "mail.job", "payload": ...}`` when a job is created or its status
changes. Only Admin/Validator users may connect.
"""

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from dashboard import access


class MailQueueConsumer(AsyncJsonWebsocketConsumer):
    GROUP_NAME = "mail_jobs"

    async def connect(self):
        user = self.scope.get("user")
        allowed = await database_sync_to_async(self._allowed)(user)
        if not allowed:
            await self.close(code=4403)
            return
        await self.channel_layer.group_add(self.GROUP_NAME, self.channel_name)
        await self.accept()

    async def disconnect(self, code):
        await self.channel_layer.group_discard(self.GROUP_NAME, self.channel_name)

    async def mail_job(self, event):
        await self.send_json({"type": "mail.job", "payload": event.get("payload", {})})

    @staticmethod
    def _allowed(user) -> bool:
        if not user or not getattr(user, "is_authenticated", False):
            return False
        return access.role_at_least(access.user_role(user), access.ROLE_VALIDATOR)
