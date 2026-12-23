"""WebSocket consumer broadcasting mail queue status changes.

Clients connect to ``ws/mail/jobs/`` and receive
``{"type": "mail.job", "payload": ...}`` when one of their own jobs changes
state (Admin users also receive every user's minimal job status).

Privacy: clients join per-user group ``mail_jobs_user_<id>`` and, only for the
``Admin`` role, the admin group ``mail_jobs_admin``. There is no shared
Validator-wide broadcast group. Only Admin/Validator users may connect.
"""

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from dashboard import access


class MailQueueConsumer(AsyncJsonWebsocketConsumer):
    USER_GROUP_PREFIX = "mail_jobs_user_"
    ADMIN_GROUP = "mail_jobs_admin"

    async def connect(self):
        user = self.scope.get("user")
        allowed = await database_sync_to_async(self._allowed)(user)
        if not allowed:
            await self.close(code=4403)
            return
        uid = getattr(user, "pk", None) or getattr(user, "id", None)
        self._groups = [f"{self.USER_GROUP_PREFIX}{uid}"]
        if access.user_role(user) == access.ROLE_ADMIN:
            self._groups.append(self.ADMIN_GROUP)
        for group in self._groups:
            await self.channel_layer.group_add(group, self.channel_name)
        await self.accept()

    async def disconnect(self, code):
        for group in getattr(self, "_groups", []):
            await self.channel_layer.group_discard(group, self.channel_name)
        self._groups = []

    async def mail_job(self, event):
        payload = event.get("payload", {})
        await self.send_json(
            {"type": "mail.job", "payload": payload if isinstance(payload, dict) else {}}
        )

    @staticmethod
    def _allowed(user) -> bool:
        if not user or not getattr(user, "is_authenticated", False):
            return False
        return access.role_at_least(access.user_role(user), access.ROLE_VALIDATOR)
