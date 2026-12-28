"""Offline multi-room channel. Replace receive()'s caller and _publish() with your SDK."""
import asyncio
from uuid import uuid4

from voice.channel_api import channel_profiles
from voice.channel_settings import PanelSettings


class Room:
    capabilities = {"owner", "commands", "post", "extensions"}
    voice_active = False
    receive_only = False

    @staticmethod
    def fields():
        return [
            dict(key="guild", label="空间 ID", default="example-space"),
            dict(key="user", label="绑定用户 ID", default="example-owner"),
            dict(key="channel", label="默认频道 ID", default="room-a"),
            dict(key="profiles", label="其他频道（名称=ID）", type="text", default="work=room-b"),
            dict(key="sample", label="连接时模拟一条本人消息（可留空）"),
        ]

    def __init__(self):
        self.inbox = asyncio.Queue()
        self.published = []
        self.grants = {}

    def configure(self, options):
        options = {**{field["key"]: field.get("default", "") for field in self.fields()}, **options}
        self.guild, self.user = options["guild"], options["user"]
        if not self.guild or not self.user:
            raise ValueError("请填写空间和绑定用户")
        self.profiles = channel_profiles(options)
        self.panel = PanelSettings(self.profiles, options)
        self.rooms = {p.channel_id for p in self.profiles.values()}
        self.default = options["channel"]
        self.sample = options.get("sample", "")

    def receive(self, guild, sender, room, body, message_id, *, forwarded=False, bot=False):
        # Use authenticated SDK metadata here, never an author name from the text.
        if bot or guild != self.guild or sender != self.user or room not in self.rooms:
            return
        self.inbox.put_nowait(dict(type="text", channel=room, text=body, id=message_id, forwarded=forwarded))

    async def events(self):
        yield dict(type="ready")
        if self.sample:
            self.receive(self.guild, self.user, self.default, self.sample, "sample")
        while True:
            yield await self.inbox.get()

    async def _publish(self, room, text):
        if room not in self.rooms:
            raise ValueError("未配置的目标")
        message_id = "local-" + uuid4().hex
        self.published.append((room, text, message_id))
        return message_id

    async def deliver(self, text):
        await self._publish(self.default, text)

    async def send_event(self, event):
        # Writes are immediate in memory. A real queue must also honor cancel_notice.
        if event["type"] == "grants":
            self.grants = event["grants"]
        if event["type"] != "text" or self.receive_only:
            return
        room = event["channel"]
        confirm = event.get("confirm", {})
        if confirm:
            purpose = confirm["purpose"]
            expected = dict(guild_id=self.guild, user_id=self.user, channel_id=room)
            if (confirm["target"] != expected or confirm["request_id"] != event["id"]
                    or purpose != "reply" and room not in self.grants.get(purpose, ())):
                self.inbox.put_nowait(dict(type="notice", id=event["id"], failed=True))
                return
        message_id = await self._publish(room, event["text"])
        if "id" in event:
            self.inbox.put_nowait(dict(type="sent", id=event["id"], message_id=message_id,
                                      gen=event.get("gen"), **confirm))

    async def close(self):
        self.grants.clear()
        self.published.clear()
