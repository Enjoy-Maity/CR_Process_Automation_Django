"""WebSocket consumer broadcasting team availability changes.

Clients connect to ``ws/team/availability/<YYYY-MM-DD>/`` and receive
``{"type": "availability.update", "payload": ...}`` whenever a member's status
changes for that date. Only Admin/Validator users may connect.
"""

import re

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from dashboard import access

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class TeamAvailabilityConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        user = self.scope.get("user")
        allowed = await database_sync_to_async(self._allowed)(user)
        if not allowed:
            await self.close(code=4403)
            return
        self.day = str(self.scope["url_route"]["kwargs"]["day"])
        if not _DAY_RE.fullmatch(self.day):
            await self.close(code=4400)
            return
        self.group_name = f"team_availability_{self.day}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, code):
        if getattr(self, "group_name", None):
            await self.channel_layer.group_discard(
                self.group_name, self.channel_name
            )

    async def availability_update(self, event):
        await self.send_json(
            {"type": "availability.update", "payload": event.get("payload", {})}
        )

    @staticmethod
    def _allowed(user) -> bool:
        if not user or not getattr(user, "is_authenticated", False):
            return False
        return access.role_at_least(access.user_role(user), access.ROLE_VALIDATOR)
